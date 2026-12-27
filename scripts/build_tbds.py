#!/usr/bin/env python3
"""Generate TAPI .tbd export stubs for the frameworks, the Swift overlays and the dylibs in /usr/lib of a dyld shared cache.

  build_tbds.py --cache PATH --out DIR [--arch arm64-ios] [--force]

Generalized from build_ios16_tbds.py: cache and output are arguments, so the same exporter
builds the iOS 15, 16, 17, or 18 stub set for a port. rewrite_app treats a library without
a stub as unknown: a symbol the target OS lacks there is neither redirected to the overlay
that exports it nor given a stand-in. Existing stubs are never overwritten unless --force.

The dylibs directly in /usr/lib (libSystem, libobjc, libz, ...) are included as well: where
the original folder started from the stubs of an older SDK, a port's folder has the cache
alone, and scripts/build_decrypt_helper.sh links against libSystem and libz stubs.
"""
import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts/modern/relink27'))
import dsc  # noqa: E402


def exports(cache, path, seen=None):
    """Names a load of path provides: its own export trie and whatever it re-exports."""
    seen = seen if seen is not None else set()
    if path in seen or path not in cache.by_path:
        return set()
    seen.add(path)
    image = cache.by_path[path].parse()
    names = set(image.exports())
    for kind, dep in ((d[0], d[1]) for d in image.deps):
        if kind == 'reexport':
            names |= exports(cache, dep, seen)
    return names


def wanted(path):
    if path.startswith('/usr/lib/swift/'):
        return True
    if path.startswith('/usr/lib/') and path.count('/') == 3:      # /usr/lib/libSystem.B.dylib, not a subfolder of it
        return path.endswith('.dylib')
    parts = path.split('/')
    return (path.startswith(('/System/Library/Frameworks/', '/System/Library/PrivateFrameworks/'))
            and len(parts) >= 3 and parts[-2] == parts[-1] + '.framework')


def write_tbds(cache, out, arch='arm64-ios', force=False):
    """Write one .tbd per wanted library. Returns (written, skipped_existing)."""
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    written = 0
    skipped = 0
    for path in sorted(cache.by_path):
        if not wanted(path):
            continue
        target = out / (path.rsplit('/', 1)[-1] + '.tbd')
        if target.exists() and not force:
            skipped += 1
            continue
        names = sorted(exports(cache, path))
        if not names:
            continue
        target.write_text(
            "--- !tapi-tbd\ntbd-version: 4\ntargets: [ %s ]\ninstall-name: '%s'\nexports:\n"
            "  - targets: [ %s ]\n    symbols: [ %s ]\n...\n"
            % (arch, path, arch, ', '.join("'%s'" % n for n in names))
        )
        written += 1
    return written, skipped


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--cache', type=Path, required=True, help='dyld_shared_cache_arm64(e) path')
    ap.add_argument('--out', type=Path, required=True, help='directory for the .tbd files')
    ap.add_argument('--arch', default='arm64-ios', help='TAPI target triple (default: arm64-ios)')
    ap.add_argument('--force', action='store_true', help='overwrite existing .tbd files')
    args = ap.parse_args(argv)
    cache = dsc.Cache(str(args.cache))
    written, skipped = write_tbds(cache, args.out, args.arch, args.force)
    print('wrote %d stubs into %s (skipped %d existing)' % (written, args.out, skipped))
    return 0


if __name__ == '__main__':
    sys.exit(main())
