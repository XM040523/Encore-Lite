#!/usr/bin/env bash
# Build the per-library symbol export lists of one iOS version, for the iOS 15 port's symbol baseline.
#
#   ios15/tools/fetch_exports.sh --version 15.4.1 \
#       --url https://updates.cdn-apple.com/.../iPhone14,4_15.4.1_19E258_Restore.ipsw \
#       --out /Volumes/DATA/ZCode/cache/ipsw
#
# In order:
#   1. look the version up on ipsw.me for the build, the expected SHA-1 and the file size;
#   2. download the IPSW under <out>/ipsws, resuming an interrupted .part, and verify the hashes;
#   3. extract the arm64e dyld shared cache under <out>/dyld/<version> with `ipsw extract`;
#   4. write <out>/exports/<version>/*.symbols and manifest.json with dsc_exports.py;
#   5. copy manifest.json to ios15/data/manifests/<version>.json.
#
# An IPSW and its cache are several GB each, so everything but the manifest stays outside the repository.
# Every step is skipped when its output already exists and checks out, so the script can be re-run.
#
# Environment overrides: IPSW_BIN (default `ipsw` on PATH), ENCORE_PYTHON (default python3; it needs numpy,
# which scripts/modern/relink27/dsc.py imports), TMPDIR (where `ipsw extract` mounts the IPSW's DMG).
set -euo pipefail

usage() {
    sed -n '2,19p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

die() { echo "fetch_exports: $*" >&2; exit 1; }
log() { echo "fetch_exports: $*"; }
size_of() { wc -c < "$1" | tr -d ' '; }

VERSION='' URL='' OUT='' DEVICE='iPhone14,4' ARCH='arm64e' EXPECTED_SHA1='' SKIP_DOWNLOAD=0
MANIFEST_DIR=''
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
ARGS=("$@")

while [[ $# -gt 0 ]]; do
    case "$1" in
        --version|--url|--out|--device|--arch|--sha1|--manifest-dir)
            [[ $# -ge 2 ]] || { usage >&2; exit 2; }
            case "$1" in
                --version) VERSION=$2 ;;
                --url) URL=$2 ;;
                --out) OUT=$2 ;;
                --device) DEVICE=$2 ;;
                --arch) ARCH=$2 ;;
                --sha1) EXPECTED_SHA1=$2 ;;   # skips the ipsw.me lookup (offline, or a file ipsw.me does not list)
                --manifest-dir) MANIFEST_DIR=$2 ;;
            esac
            shift 2 ;;
        --skip-download) SKIP_DOWNLOAD=1; shift ;;   # fail instead of downloading; still verifies what is on disk
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done
[[ -n "$VERSION" && -n "$OUT" ]] || { usage >&2; exit 2; }
[[ "$VERSION" =~ ^[0-9]+(\.[0-9]+)+$ ]] || die "invalid --version: $VERSION (expected e.g. 15.4.1)"
[[ "$DEVICE" =~ ^[A-Za-z0-9,]+$ ]] || die "invalid --device: $DEVICE"
[[ "$ARCH" =~ ^[A-Za-z0-9_]+$ ]] || die "invalid --arch: $ARCH"
[[ "$SKIP_DOWNLOAD" -eq 1 || -n "$URL" ]] || { usage >&2; exit 2; }
[[ "$SKIP_DOWNLOAD" -eq 0 || -n "$URL" ]] || die "--skip-download needs --url (it names the file and looks up the hashes)"
OUT_ARG=$OUT
OUT=$(cd "$OUT_ARG" 2>/dev/null && pwd) || die "--out directory does not exist: $OUT_ARG"
MANIFEST_DIR=${MANIFEST_DIR:-$REPO/ios15/data/manifests}
IPSW_BIN=${IPSW_BIN:-ipsw}
PYTHON=${ENCORE_PYTHON:-python3}
command -v "$IPSW_BIN" >/dev/null || die "ipsw not found; set IPSW_BIN"
command -v curl >/dev/null || die "curl not found"
command -v "$PYTHON" >/dev/null || die "python not found: $PYTHON"
"$PYTHON" -I -c 'import numpy' 2>/dev/null \
    || die "$PYTHON has no numpy (dsc.py needs it); for example: python3 -m venv /path/venv && /path/venv/bin/pip install numpy, then ENCORE_PYTHON=/path/venv/bin/python3"

tmpdir=$(mktemp -d "${TMPDIR:-/tmp}/fetch_exports.XXXXXX")
trap 'rm -rf "$tmpdir"' EXIT
ipsws_dir=$OUT/ipsws
mkdir -p "$ipsws_dir"

# --- 1. expected hashes -------------------------------------------------------------------------
if [[ -z "$EXPECTED_SHA1" ]]; then
    # ipsw.me's field names are sha1sum / sha256sum / filesize, not sha1 / size. The reply is parsed from a
    # private copy: runs started at the same moment would otherwise read a shared file the other is writing.
    api_json=$tmpdir/ipswme.json
    curl -fsS --retry 5 --max-time 120 "https://api.ipsw.me/v4/device/${DEVICE}?type=ipsw" -o "$api_json"
    cp "$api_json" "$ipsws_dir/ipswme-${DEVICE//,/_}.json"   # kept as the record of what ipsw.me said
    read -r BUILDID EXPECTED_SHA1 EXPECTED_SHA256 EXPECTED_SIZE RELEASEDATE < <(
        "$PYTHON" -I - "$api_json" "$VERSION" "$URL" <<'PY'
import json, sys
path, version, url = sys.argv[1:4]
firmwares = json.load(open(path, encoding='utf-8'))['firmwares']
found = [f for f in firmwares if f['version'] == version]
if url:   # a version can have more than one build (17.4.1 does); the URL picks the one
    found = [f for f in found if f.get('url') == url] or found
if len(found) != 1:
    sys.exit('ipsw.me lists %d builds for %s: %s' % (len(found), version, [f['buildid'] for f in found]))
f = found[0]
print(f['buildid'], f['sha1sum'], f['sha256sum'], f['filesize'], f['releasedate'])
PY
    )
else
    BUILDID=unknown EXPECTED_SHA256='' EXPECTED_SIZE='' RELEASEDATE=''
fi
[[ ${#EXPECTED_SHA1} -eq 40 ]] || die "not a SHA-1: $EXPECTED_SHA1"

# --- 2. download and verify ---------------------------------------------------------------------
if [[ -n "$URL" ]]; then
    ipsw_name=$(basename -- "${URL%%\?*}")
    [[ -n "$ipsw_name" && "$ipsw_name" != "." && "$ipsw_name" != ".." ]] || die "invalid IPSW URL: $URL"
    ipsw_file=$ipsws_dir/$ipsw_name
    part=$ipsw_file.part
    hashes_of() {   # sets SHA1 and SHA256; each digest reads the whole file, so run both at once
        shasum -a 1 "$1" | awk '{print $1}' > "$tmpdir/sha1" &
        shasum -a 256 "$1" | awk '{print $1}' > "$tmpdir/sha256" &
        wait
        SHA1=$(cat "$tmpdir/sha1") SHA256=$(cat "$tmpdir/sha256")
    }
    check_hashes() {
        [[ "$SHA1" == "$EXPECTED_SHA1" ]] || { rm -f "$1"; die "SHA-1 of $1 is $SHA1, expected $EXPECTED_SHA1"; }
        [[ -z "$EXPECTED_SHA256" || "$SHA256" == "$EXPECTED_SHA256" ]] \
            || { rm -f "$1"; die "SHA-256 of $1 is $SHA256, ipsw.me says $EXPECTED_SHA256"; }
    }
    verified=0
    if [[ -f "$ipsw_file" ]]; then
        hashes_of "$ipsw_file"
        if [[ "$SHA1" == "$EXPECTED_SHA1" && ( -z "$EXPECTED_SHA256" || "$SHA256" == "$EXPECTED_SHA256" ) \
              && ( -z "$EXPECTED_SIZE" || $(size_of "$ipsw_file") -eq "$EXPECTED_SIZE" ) ]]; then
            verified=1
            log "IPSW present, hashes match: $ipsw_file"
        else
            log "$ipsw_file has the wrong hash or size; downloading again"
            rm -f "$ipsw_file"
        fi
    fi
    if [[ $verified -eq 0 ]]; then
        if [[ ! -f "$part" ]] || [[ $(size_of "$part") -ne ${EXPECTED_SIZE:-0} ]]; then
            [[ $SKIP_DOWNLOAD -eq 0 ]] || die "no complete $ipsw_file and --skip-download was given"
            # -C - resumes whatever an interrupted run left in .part; --retry-all-errors also retries
            # a connection dropped mid-body, which long CDN downloads hit now and then.
            log "downloading $URL"
            curl -fsSL -C - --retry 10 --retry-delay 5 --retry-all-errors --connect-timeout 30 -o "$part" "$URL"
        fi
        part_size=$(size_of "$part")
        [[ -z "$EXPECTED_SIZE" || "$part_size" -eq "$EXPECTED_SIZE" ]] \
            || { rm -f "$part"; die "size of $part is $part_size, ipsw.me says $EXPECTED_SIZE"; }
        hashes_of "$part"
        check_hashes "$part"
        mv "$part" "$ipsw_file"
        log "IPSW verified: $(basename -- "$ipsw_file") sha1=$SHA1 sha256=$SHA256"
    fi
else
    die "no --url: nothing to verify"
fi

# --- 3. extract the shared cache ----------------------------------------------------------------
cache_dir=$OUT/dyld/$VERSION
mkdir -p "$OUT/logs"
if [[ -z "$(find "$cache_dir" -type f -name "dyld_shared_cache_$ARCH" 2>/dev/null)" ]]; then
    rm -rf "$cache_dir"
    mkdir -p "$cache_dir"
    log "extracting the $ARCH dyld shared cache into $cache_dir"
    # --flat drops the DMG's System/Library/Cryptexes/OS/System/Library/dyld/ prefix: the cache files
    # are found by name afterwards and dsc.py looks for subcaches next to the main file.
    if ! "$IPSW_BIN" extract --dyld --dyld-arch "$ARCH" --flat -o "$cache_dir" "$ipsw_file" 2>&1 \
        | tee "$OUT/logs/$VERSION-extract.log"; then
        rm -rf "$cache_dir"
        die "extracting the $ARCH dyld shared cache failed (see $OUT/logs/$VERSION-extract.log)"
    fi
fi
main_cache=$(find "$cache_dir" -type f -name "dyld_shared_cache_$ARCH" -print -quit)
[[ -n "$main_cache" ]] || die "no dyld_shared_cache_$ARCH under $cache_dir (see $OUT/logs/$VERSION-extract.log)"

# --- 4. export lists ----------------------------------------------------------------------------
exports_dir=$OUT/exports/$VERSION
mkdir -p "$exports_dir"
command_line=$(printf '%q ' "${ARGS[@]}")
"$PYTHON" -I "$HERE/dsc_exports.py" --cache "$main_cache" --out "$exports_dir" \
    --meta "version=$VERSION" --meta "buildid=$BUILDID" --meta "device=$DEVICE" --meta "arch=$ARCH" \
    --meta "releasedate=$RELEASEDATE" --meta "ipsw_url=$URL" --meta "ipsw_path=$ipsw_file" \
    --meta "ipsw_sha1=$SHA1" --meta "ipsw_sha256=$SHA256" --meta "ipsw_size_bytes=$(size_of "$ipsw_file")" \
    --meta "cache_dir=$cache_dir" --meta "repo_commit=$(git -C "$REPO" rev-parse HEAD 2>/dev/null || echo unknown)" \
    --meta "command=ios15/tools/fetch_exports.sh $command_line"

# --- 5. manifest into the repository ------------------------------------------------------------
mkdir -p "$MANIFEST_DIR"
cp "$exports_dir/manifest.json" "$MANIFEST_DIR/$VERSION.json"
log "manifest copied to $MANIFEST_DIR/$VERSION.json"
