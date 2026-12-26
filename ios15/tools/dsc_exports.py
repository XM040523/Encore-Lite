#!/usr/bin/env python3
"""Write one sorted symbol list per library of a dyld shared cache, read with scripts/modern/relink27/dsc.py.

  dsc_exports.py --cache /path/dyld_shared_cache_arm64e --out DIR [--meta key=value ...]

The cache is what `ipsw extract --dyld` leaves: the main file plus its subcaches (.01, .02, ..., .27.dylddata,
.28.dyldlinkedit, ...). For every image in it, two lists:

  <install path with / replaced by _>.symbols        what a load of the library provides: the names in its
                                                    own export trie plus those of the libraries it re-exports
  <install path with / replaced by _>.own.symbols    only the names in the library's own export trie

An umbrella such as UIKit has an empty trie of its own and re-exports UIKitCore, so the first list is what a
linker sees; the second is the names in the library's own export trie (which can itself contain re-export entries).
One symbol per line, sorted by code point
(the same order as UTF-8 bytes), LF line ends. manifest.json holds the --meta pairs and the counts;
libraries.json maps each install path to its files and counts.

Run it with `python3 -I`: the cache is downloaded data, the script and dsc.py are in the repository.
"""
import argparse
import datetime
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
import uuid

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, 'scripts', 'modern', 'relink27'))
import dsc  # noqa: E402

ALL = '.symbols'
OWN = '.own.symbols'


def stem(path):
    """Install path -> file name stem: drop the leading slash, then every / becomes _."""
    return path.lstrip('/').replace('/', '_')


def write_list(path, names):
    with open(path, 'w', encoding='utf-8', newline='\n') as fh:
        fh.writelines(name + '\n' for name in sorted(names))


def write_json(path, value, **kwargs):
    """Write JSON through a sibling temp file so an interrupted run never leaves half a manifest."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or '.', prefix='.tmp-', text=True)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8', newline='\n') as fh:
            json.dump(value, fh, **kwargs)
            fh.write('\n')
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def provided(cache, path):
    """(own names, provided names, libraries in the re-export chain, re-export targets absent from the cache)."""
    image = cache.by_path[path]
    own = set(image.parse().exports())
    names, pending, chain, absent = set(own), [path], set(), []
    while pending:
        p = pending.pop()
        if p in chain:
            continue
        chain.add(p)
        image = cache.by_path.get(p)
        if image is None:              # LC_REEXPORT_DYLIB of something this cache does not hold
            absent.append(p)
            continue
        image.parse()
        names.update(image.exports())
        pending.extend(dep for kind, dep in image.deps if kind == 'reexport')
    return own, names, chain, absent


def sha256_of(path):
    with open(path, 'rb') as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--cache', required=True, help='main dyld_shared_cache_<arch> file; subcaches are looked up next to it')
    ap.add_argument('--out', required=True, help='directory for the lists, manifest.json and libraries.json')
    ap.add_argument('--meta', action='append', default=[], metavar='KEY=VALUE',
                    help='goes into manifest.json; version and buildid are required')
    args = ap.parse_args()
    meta = {key: int(value) if value.isdigit() else value for key, value in (item.split('=', 1) for item in args.meta)}
    missing_meta = [key for key in ('version', 'buildid') if not meta.get(key)]
    if missing_meta:
        ap.error('--meta is missing ' + ', '.join(missing_meta))

    started = time.time()
    cache = dsc.Cache(args.cache)
    os.makedirs(args.out, exist_ok=True)
    for stale in os.listdir(args.out):        # lists from an earlier run must not outlive their library
        if stale.endswith(ALL):
            os.remove(os.path.join(args.out, stale))

    libraries, failures, absent_all, stems, distinct = {}, [], set(), {}, set()
    for path in sorted(cache.by_path):
        name = stem(path)
        if stems.setdefault(name, path) != path:
            sys.exit('%s and %s both map to %s.symbols' % (stems[name], path, name))
        try:
            own, names, chain, absent = provided(cache, path)
        except Exception as e:                # keep going; the manifest names what could not be read
            failures.append({'path': path, 'error': '%s: %s' % (type(e).__name__, e)})
            continue
        write_list(os.path.join(args.out, name + ALL), names)
        write_list(os.path.join(args.out, name + OWN), own)
        libraries[path] = {'file': name + ALL, 'own_file': name + OWN, 'symbols': len(names), 'own_symbols': len(own),
                           'reexports': sorted(chain - {path})}
        distinct.update(own)
        absent_all.update((path, target) for target in absent)

    with open(args.cache, 'rb') as fh:
        header = fh.read(0x1C8)
    write_json(os.path.join(args.out, 'libraries.json'), libraries, indent=1, sort_keys=True)
    commit = subprocess.run(['git', '-C', REPO, 'rev-parse', 'HEAD'], capture_output=True, text=True).stdout.strip()
    manifest = dict(meta)
    manifest.update({
        # the dyld cache header: magic "dyld_v1  arm64e", UUID at 0x58, images count at 0x1C4
        'arch': header[:16].rstrip(b'\0').split()[-1].decode(),
        'cache': {'path': args.cache, 'uuid': str(uuid.UUID(bytes=header[0x58:0x68])),
                  'header_image_count': int.from_bytes(header[0x1C4:0x1C8], 'little'),
                  'files': [{'path': f, 'bytes': os.path.getsize(f)} for f in sorted(cache.files)]},
        'library_count': len(cache.images),
        'libraries_with_symbols': sum(1 for lib in libraries.values() if lib['symbols']),
        'total_symbol_count': sum(lib['symbols'] for lib in libraries.values()),
        'total_own_symbol_count': sum(lib['own_symbols'] for lib in libraries.values()),
        'distinct_own_symbol_count': len(distinct),
        'counts_note': 'total_symbol_count sums the .symbols lists, so a re-exported symbol counts once per '
                       'library that provides it; total_own_symbol_count sums the .own.symbols lists.',
        'failed_libraries': failures,
        'absent_reexport_targets': sorted([lib, target] for lib, target in absent_all),
        'generated_at': datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'generator': {'python': platform.python_version(), 'numpy': dsc.np.__version__,
                      'dsc_py': dsc.__file__, 'dsc_py_sha256': sha256_of(dsc.__file__),
                      'dsc_exports_py_sha256': sha256_of(os.path.abspath(__file__)), 'repo_commit': commit or None},
        'duration_seconds': round(time.time() - started, 1),
    })
    write_json(os.path.join(args.out, 'manifest.json'), manifest, indent=1, sort_keys=True, ensure_ascii=False)
    print('dsc_exports: %s %s: %d libraries, %d symbols (%d own) in %s; %d failed'
          % (meta['version'], meta['buildid'], len(cache.images), manifest['total_symbol_count'],
             manifest['total_own_symbol_count'], args.out, len(failures)))
    if failures:
        print('dsc_exports: %d libraries failed; see %s'
              % (len(failures), os.path.join(args.out, 'manifest.json')), file=sys.stderr)
        sys.exit(1)


if __name__ == '__main__':
    main()
