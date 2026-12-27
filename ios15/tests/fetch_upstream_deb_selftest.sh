#!/bin/bash
# Does fetch_upstream_deb.sh fetch, check, unpack and copy as it says, against a package repository made here?
#   fetch_upstream_deb_selftest.sh
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
TOOL=$HERE/../tools/fetch_upstream_deb.sh
TMP=$(mktemp -d "${TMPDIR:-/tmp}/fetch-upstream-selftest.XXXXXX")
TMP=$(cd "$TMP" && pwd)     # one spelling of the path: it becomes part of a URL
trap '[ -n "${KEEP:-}" ] || rm -rf "$TMP"' EXIT     # KEEP=1 leaves the repository and logs for looking into
fails=0
expect() {     # expect STATUS WHAT COMMAND... : run it, compare the exit status, go on either way
    local want=$1 what=$2 got; shift 2
    "$@"; got=$?
    if [ "$got" = "$want" ]; then echo "ok    $what"; else echo "FAIL  $what (exit $got, wanted $want)"; fails=$((fails + 1)); fi
}
hold() {     # hold LOG WHAT COMMAND... : the same with the output kept in LOG
    local log=$1 what=$2; shift 2
    "$@" > "$log" 2>&1; local got=$?
    if [ "$got" = "$want" ]; then echo "ok    $what"; else echo "FAIL  $what (exit $got, wanted $want)"; fails=$((fails + 1)); fi
    want=
}
says() {     # says LOG TEXT WHAT
    if grep -q -- "$2" "$1"; then echo "ok    $3"; else echo "FAIL  $3"; fails=$((fails + 1)); fi
}

# A repository with one good package, laid out as the real one: debs/NAME, described by Packages.
REPO=$TMP/repo
mkdir -p "$REPO/debs" "$TMP/data/var/jb/usr/lib/encore-lite" "$TMP/data/var/jb/Library/MobileSubstrate/DynamicLibraries" "$TMP/data/var/jb/usr/libexec/encore-lite"
for f in EncoreApps16.dylib libswiftObservation.dylib libswiftSynchronization.dylib libswift_errno.dylib libswift_stdio.dylib \
         libswift_signal.dylib ImagePlayground ContactProvider; do echo "library $f" > "$TMP/data/var/jb/usr/lib/encore-lite/$f"; done
echo "uikit" > "$TMP/data/var/jb/Library/MobileSubstrate/DynamicLibraries/EncoreUIKit16.dylib"
echo "decrypt" > "$TMP/data/var/jb/usr/libexec/encore-lite/decrypt"
(cd "$TMP/data" && tar -cJf "$TMP/data.tar.xz" .)
NAME=dev.px86.encore-lite_9.9.9_iphoneos-arm64.deb
printf '2.0\n' > "$TMP/debian-binary"; printf 'control' > "$TMP/control.tar.xz"
# The package itself is written here: this Mac's ar makes an empty archive.
python3 -I - "$REPO/debs/$NAME" "$TMP" <<'PY'
import sys
out = b'!<arch>\n'
for name in ('debian-binary', 'control.tar.xz', 'data.tar.xz'):
    data = open(sys.argv[2] + '/' + name, 'rb').read()
    out += ('%-16s%-12d%-6d%-6d%-8s%-10d`\n' % (name, 0, 0, 0, '100644', len(data))).encode() + data + b'\n' * (len(data) % 2)
open(sys.argv[1], 'wb').write(out)
PY
printf 'not a deb.\n' > "$REPO/debs/dev.px86.encore-lite_9.9.9_iphoneos-arm.deb"
cat > "$REPO/Packages" <<EOF
Package: dev.px86.encore-lite
Version: 9.9.9
Architecture: iphoneos-arm64
Filename: debs/$NAME
Size: $(stat -f %z "$REPO/debs/$NAME")
SHA256: $(shasum -a 256 "$REPO/debs/$NAME" | cut -d' ' -f1)

Package: dev.px86.encore-lite
Version: 9.9.9
Architecture: iphoneos-arm
Filename: debs/dev.px86.encore-lite_9.9.9_iphoneos-arm.deb
Size: 12
SHA256: 0000000000000000000000000000000000000000000000000000000000000000
EOF
mkdir -p "$TMP/project/build/mobile"
echo "old" > "$TMP/project/build/mobile/EncoreApps16.dylib"
URL=file://$REPO
fetch() { "$TOOL" "$@" --repo "$URL" --out "$TMP/out"; }

want=0 hold "$TMP/first.log" "fetch, check, unpack and copy" fetch 9.9.9 --arch iphoneos-arm64 --components "$TMP/project"
expect 0 "unpacked under VERSION/ARCHITECTURE" test -f "$TMP/out/9.9.9/iphoneos-arm64/x/var/jb/usr/lib/encore-lite/EncoreApps16.dylib"
expect 0 "the component replaced the old one" test "$(cat "$TMP/project/build/mobile/EncoreApps16.dylib")" = "library EncoreApps16.dylib"
expect 0 "EncoreUIKit16 came from the MobileSubstrate folder" test "$(cat "$TMP/project/build/uikit/EncoreUIKit16.dylib")" = uikit
expect 0 "decrypt is not copied" test ! -e "$TMP/project/build/decrypt"
expect 0 "one line per component" test "$(grep -c '^[a-z-]*/[^ ]*  [0-9a-f]\{16\}$' "$TMP/first.log")" -eq 9
expect 0 "the archive is removed after unpacking" test ! -e "$TMP/out/9.9.9/iphoneos-arm64/data.tar.xz"

want=1 hold "$TMP/second.log" "an unpacked package is not replaced" fetch 9.9.9 --arch iphoneos-arm64
says "$TMP/second.log" '--force replaces it' "and says why"
want=0 hold "$TMP/third.log" "--force replaces it" fetch 9.9.9 --arch iphoneos-arm64 --force

want=1 hold "$TMP/fourth.log" "a version the index lacks" fetch 8.8.8
says "$TMP/fourth.log" 'is not in the index' "and says so"
want=1 hold "$TMP/fifth.log" "a package that is not what the index says" fetch 9.9.9 --arch iphoneos-arm
says "$TMP/fifth.log" 'not what the index says' "and says so"

# Malicious or malformed index entries must never write outside $OUT/VERSION/ARCH.
REPO2=$TMP/repo_bad
mkdir -p "$REPO2"
cp -R "$REPO/debs" "$REPO2/"
GOOD_SHA=$(shasum -a 256 "$REPO/debs/$NAME" | cut -d' ' -f1)
GOOD_SIZE=$(stat -f %z "$REPO/debs/$NAME")
bad_index() {   # bad_index FILENAME [SHA] [SIZE] : index with a custom Filename and a good package behind it
    printf 'Package: dev.px86.encore-lite\nVersion: 9.9.9\nArchitecture: iphoneos-arm64\nFilename: %s\nSize: %s\nSHA256: %s\n' \
        "$1" "${3:-$GOOD_SIZE}" "${2:-$GOOD_SHA}" > "$REPO2/Packages"
}
for bad_file in "debs/../../debs/$NAME" "debs/sub/$NAME" "debs/./$NAME" "debs/../$NAME"; do
    bad_index "$bad_file"
    want=1 hold "$TMP/refused.log" "index file path '$bad_file' is refused" "$TOOL" 9.9.9 --repo "file://$REPO2" --out "$TMP/out2" --force
    says "$TMP/refused.log" 'unsafe file path' "and says the path is unsafe (reaches the path check)"
done
bad_index "elsewhere/$NAME"
want=1 hold "$TMP/refused.log" "index file path outside debs/ is refused" "$TOOL" 9.9.9 --repo "file://$REPO2" --out "$TMP/out2" --force
says "$TMP/refused.log" 'not under debs/' "and says it is not under debs/"
expect 0 "nothing escaped outside debs/" test ! -e "$TMP/escape.deb"
expect 0 "nothing was written under repo root" test -z "$(find "$REPO2" -maxdepth 1 -name '*.deb')"

bad_index "debs/$NAME" 'not-a-sha256' "$GOOD_SIZE"
want=1 hold "$TMP/refused.log" "a non-hex SHA256 is refused" "$TOOL" 9.9.9 --repo "file://$REPO2" --out "$TMP/out2"
says "$TMP/refused.log" 'bad SHA256' "and names the SHA256 check"
bad_index "debs/$NAME" "$GOOD_SHA" '12abc'
want=1 hold "$TMP/refused.log" "a non-numeric Size is refused" "$TOOL" 9.9.9 --repo "file://$REPO2" --out "$TMP/out2"
says "$TMP/refused.log" 'bad Size' "and names the Size check"
printf 'Package: other.package\nVersion: 9.9.9\nArchitecture: iphoneos-arm64\nFilename: debs/%s\nSize: %s\nSHA256: %s\n' "$NAME" "$GOOD_SIZE" "$GOOD_SHA" > "$REPO2/Packages"
want=1 hold "$TMP/refused.log" "a package of another name in the index is not used" "$TOOL" 9.9.9 --repo "file://$REPO2" --out "$TMP/out2"
says "$TMP/refused.log" 'is not in the index' "and says not in index"
printf 'Package: dev.px86.encore-lite\nVersion: 9.9.8\nArchitecture: iphoneos-arm64\nFilename: debs/%s\nSize: %s\nSHA256: %s\n' "$NAME" "$GOOD_SIZE" "$GOOD_SHA" > "$REPO2/Packages"
want=1 hold "$TMP/refused.log" "a block of another Version is not used for 9.9.9" "$TOOL" 9.9.9 --repo "file://$REPO2" --out "$TMP/out2"

# A symbolic link at VERSION (or ARCH) pointing somewhere else must not be followed by rm -rf or unpacking.
VICTIM=$TMP/victim
mkdir -p "$VICTIM/iphoneos-arm64" "$TMP/symout" "$TMP/linkout/7.7.7"
echo "keep" > "$VICTIM/iphoneos-arm64/important.txt"
ln -s "$VICTIM" "$TMP/symout/9.9.9"
want=2 hold "$TMP/refused.log" "a symlink at VERSION is refused" "$TOOL" 9.9.9 --repo "file://$REPO" --out "$TMP/symout" --force
expect 0 "victim's file through VERSION link survives" test "$(cat "$VICTIM/iphoneos-arm64/important.txt")" = "keep"
ln -s "$VICTIM" "$TMP/linkout/7.7.7/iphoneos-arm64"
want=2 hold "$TMP/refused.log" "a symlink at ARCH is refused" "$TOOL" 7.7.7 --repo "file://$REPO" --out "$TMP/linkout" --force
expect 0 "victim's file through ARCH link survives" test -f "$VICTIM/iphoneos-arm64/important.txt"

for bad in '../escape' '1/../..' '' '1 2' '1;2' '$(id)'; do
    want=2 hold "$TMP/refused.log" "version '$bad' is refused" fetch "$bad"
done
expect 0 "nothing was written outside the output folder" test -z "$(find "$TMP" -name 'escape*' -o -name id)"
want=2 hold "$TMP/refused.log" "an unknown architecture is refused" fetch 9.9.9 --arch 'arm64;id'
want=2 hold "$TMP/refused.log" "an unknown kind of repository is refused" "$TOOL" 9.9.9 --repo 'ftp://x' --out "$TMP/out"
want=0 hold "$TMP/help.txt" "--help" "$TOOL" --help
says "$TMP/help.txt" 'fetch_upstream_deb.sh VERSION' "and prints the usage"
expect 0 "without a version" test "$("$TOOL" > /dev/null 2>&1; echo $?)" = 2

if [ "$fails" != 0 ]; then      # what the tool said, for the failures
    for log in first second fourth fifth; do echo "--- $log.log"; sed 's/^/    /' "$TMP/$log.log" 2> /dev/null | head -12; done
    [ -z "${KEEP:-}" ] || echo "kept $TMP"
fi
echo "$fails failed"
[ "$fails" = 0 ]
