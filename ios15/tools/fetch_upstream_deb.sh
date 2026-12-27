#!/bin/bash
# Fetch an upstream Encore Lite package from the repository that publishes it, check it against the index, unpack it, and
# put its ready-made components where tweak/build.py takes them from. Upstream cannot publish the sources of everything in
# its compatibility library, so a port builds its own tools and tweaks around the library of the package of the same version.
#
#   fetch_upstream_deb.sh VERSION [--arch ARCHITECTURE] [--repo URL] [--out DIR] [--components REPO] [--force]
#
# VERSION is what tweak/package/control names, such as 0.4.12. ARCHITECTURE is iphoneos-arm64 (the default: rootless),
# iphoneos-arm or iphoneos-arm64e. The package is looked up in the repository index, downloaded, and accepted only when
# its SHA-256 and size are those of the index. It is unpacked under DIR/VERSION/ARCHITECTURE (DIR is
# REPO/build/upstream-deb by default); an unpacked package is not replaced without --force. --components copies the
# libraries of the package into REPO/build (EncoreApps16, the Swift libraries, ImagePlayground, ContactProvider,
# EncoreUIKit16); decrypt and widget-memory are left alone, tweak/build.py compiles them.
set -euo pipefail

REPO=$(cd "$(dirname "$0")/../.." && pwd)
ARCH=iphoneos-arm64
OUT=
REPO_URL=https://repo.px86.dev
COMPONENTS=
FORCE=
while [ $# -gt 0 ]; do
    case "$1" in
        --arch) ARCH=$2; shift 2 ;;
        --repo) REPO_URL=$2; shift 2 ;;
        --out) OUT=$2; shift 2 ;;
        --components) COMPONENTS=$2; shift 2 ;;
        --force) FORCE=1; shift ;;
        -h | --help) awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "$0"; exit 0 ;;
        -*) echo "unknown option $1" >&2; exit 2 ;;
        *) VERSION=$1; shift ;;
    esac
done
case "${VERSION:-}" in
    *[!0-9.]* | '' | . | .* | *..* | *.) echo "usage: fetch_upstream_deb.sh VERSION [--arch ARCHITECTURE] [--repo URL] [--out DIR] [--components REPO] [--force]" >&2; exit 2 ;;
esac
case "$ARCH" in iphoneos-arm | iphoneos-arm64 | iphoneos-arm64e) ;; *) echo "unknown architecture $ARCH" >&2; exit 2 ;; esac
case "$REPO_URL" in http://* | https://* | file://*) ;; *) echo "unknown repository $REPO_URL" >&2; exit 2 ;; esac
OUT=${OUT:-$REPO/build/upstream-deb}
mkdir -p "$OUT"
OUT=$(cd "$OUT" && pwd)
DIR=$OUT/$VERSION/$ARCH
case "$DIR" in "$OUT"/[0-9.]*/iphoneos-arm | "$OUT"/[0-9.]*/iphoneos-arm64 | "$OUT"/[0-9.]*/iphoneos-arm64e) ;;
    *) echo "refusing to replace $DIR" >&2; exit 2 ;; esac     # only ever this package's own folder
if [ -e "$DIR/x" ] && [ -z "$FORCE" ]; then
    echo "$DIR/x exists; --force replaces it" >&2
    exit 1
fi
# Refuse symbolic links on any component we would delete or unpack into: rm -rf follows a link in a parent directory.
[ ! -L "$OUT/$VERSION" ] || { echo "$OUT/$VERSION is a link" >&2; exit 2; }
[ ! -L "$DIR" ] || { echo "$DIR is a link" >&2; exit 2; }
rm -rf "$DIR"
mkdir -p "$DIR"
[ ! -L "$OUT/$VERSION" ] || { echo "$OUT/$VERSION became a link" >&2; exit 2; }

# The index says which file carries the version and architecture, and what its bytes are.
NAME=dev.px86.encore-lite_${VERSION}_${ARCH}.deb
curl -fsS --max-time 60 "$REPO_URL/./Packages" -o "$DIR/Packages"
read -r FILENAME SIZE SHA256 < <(python3 -I - "$DIR/Packages" "$NAME" "$VERSION" <<'PY'
import sys
wanted, version = sys.argv[2], sys.argv[3]
for block in open(sys.argv[1]).read().split('\n\n'):
    fields = dict(line.split(': ', 1) for line in block.splitlines() if ': ' in line and not line[0].isspace())
    if (fields.get('Filename', '').endswith('/' + wanted) and fields.get('Package') == 'dev.px86.encore-lite'
            and fields.get('Version') == version):
        print(fields['Filename'], fields['Size'], fields['SHA256'])
        break
PY
) || true            # a version the index does not have reads nothing
[ -n "${FILENAME:-}" ] || { echo "$NAME is not in the index of $REPO_URL" >&2; exit 1; }
case "$FILENAME" in debs/*) ;; *) echo "the index names $FILENAME, which is not under debs/" >&2; exit 1 ;; esac
case "${FILENAME#debs/}" in '' | */* | *..* | *\\* | .*) echo "the index names an unsafe file path $FILENAME" >&2; exit 1 ;; esac
case "$SHA256" in *[!0-9a-f]* | '') echo "bad SHA256 in index" >&2; exit 1 ;; esac
[ "${#SHA256}" -eq 64 ] || { echo "bad SHA256 length in index" >&2; exit 1; }
case "$SIZE" in *[!0-9]* | '') echo "bad Size in index" >&2; exit 1 ;; esac
curl -fsS --max-time 300 "$REPO_URL/$FILENAME" -o "$DIR/$NAME"
echo "$SHA256  $DIR/$NAME" | shasum -a 256 -c - >/dev/null || { echo "$NAME is not what the index says" >&2; exit 1; }
[ "$(stat -f %z "$DIR/$NAME")" = "$SIZE" ] || { echo "$NAME has $(stat -f %z "$DIR/$NAME") bytes, the index says $SIZE" >&2; exit 1; }

# An unpacked package is data: nothing in it is run.
mkdir -p "$DIR/x"
(cd "$DIR" && ar x "$NAME" data.tar.xz && tar -xJf data.tar.xz -C x && rm data.tar.xz)
echo "$DIR/x"

[ -n "$COMPONENTS" ] || exit 0
COMPONENTS=$(cd "$COMPONENTS" && pwd)
copy() {   # copy FILE IN-THE-PACKAGE DIRECTORY-IN-THE-REPO'S-BUILD
    local found
    found=$(cd "$DIR/x" && find . -type f -path "*/$1" | head -1)
    [ -n "$found" ] || { echo "the package has no $1" >&2; exit 1; }
    mkdir -p "$COMPONENTS/build/$2"
    cp "$DIR/x/$found" "$COMPONENTS/build/$2/$1"
    echo "$2/$1  $(shasum -a 256 "$COMPONENTS/build/$2/$1" | cut -c1-16)"
}
copy EncoreApps16.dylib mobile
copy libswiftObservation.dylib observation
copy libswiftSynchronization.dylib synchronization
copy libswift_errno.dylib swift-darwin
copy libswift_stdio.dylib swift-darwin
copy libswift_signal.dylib swift-signal
copy ImagePlayground image-playground
copy ContactProvider contacts
copy EncoreUIKit16.dylib uikit
