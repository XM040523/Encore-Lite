#!/usr/bin/env python3
"""Prepare upstream's ready-made components so the package built by tweak/build.py runs on iOS 15.

  prepare_ios15.py VERSION --exports15 DIR --exports16 DIR --cache16 DSC [options]

What it does, in order, never modifying the unpacked originals (Copy-first: inputs come from the unpacked deb in --cache):

1. Unless --no-fetch, runs fetch_upstream_deb.sh VERSION to fetch, SHA-256/size-check and unpack upstream's package from
   its repository into CACHE/VERSION/ARCH/x (without --components; this script installs components itself).
2. On iOS 15, three upstream libraries lack imports that need our libraries (others are checked to need nothing strong):
     * EncoreApps16.dylib (bound by LC_DYLD_INFO) -> adapted with adapt_library.py (bind opcodes rewritten, adapter
       library and other system providers loaded in place of absent libraries);
     * libswiftSynchronization.dylib and ContactProvider (chained fixups) -> imports that are STRONG and unsatisfied on
       15.4.1 are re-pointed to the adapter library by renaming an unused weak load command (a library they import
       nothing from, preferring one iOS 15 does not ship at all) to the adapter's install name and setting those import
       table entries' lib_ordinal to its ordinal. Weak-unsatisfied imports are left so dyld leaves them NULL.
     Every other upstream component that goes into the package is checked to have 0 unsatisfied strong imports on
     15.4.1; if a future upstream version adds one, this fails loudly instead of shipping a library that cannot load.
3. Builds libEncore15.dylib (thin arm64, install name /usr/lib/libEncore15.dylib, like EncoreApps16.dylib) with
   scripts/build_shim15.py over the UNION of strong symbols all three adapted libraries now bind on it. Provider dylibs
   for classification are taken from --providers (if given) or extracted with ipsw from the iOS 16 cache --cache16
   (symbols mapped to their owning library through --exports16).
4. Checks that 15.4.1 plus libEncore15 satisfy every strong import of all three adapted libraries.
5. Unless --stage-only: copies (temp file + os.replace) the components into the paths tweak/build.py reads
   (build/mobile, build/observation, build/synchronization, build/swift-darwin, build/swift-signal,
   build/image-playground, build/contacts, build/lib15) and rebuilds the catalog build/sdk/SDK16.tsv with
   scripts/build_sdk_catalog.py against the adapted EncoreApps16.dylib.

Running it again for the same upstream VERSION (or a newer one) is idempotent: every input comes fresh from the
unpacked package, so an upstream update is: this script VERSION + tweak/build.py.
"""
import argparse
import json
import os
import shutil
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT / 'scripts'))
import adapt_library  # noqa: E402
import build_shim15  # noqa: E402
import macho  # noqa: E402
import missing_imports as mi  # noqa: E402

ADAPTER = '/usr/lib/libEncore15.dylib'
LC_LOAD_DYLIB, LC_LOAD_WEAK_DYLIB, LC_ID_DYLIB = 0xC, 0x80000018, 0xD

FETCH_TOOL = TOOLS / 'fetch_upstream_deb.sh'
ADAPT_TOOL = TOOLS / 'adapt_library.py'
SHIM_TOOL = ROOT / 'scripts/build_shim15.py'
CATALOG_TOOL = ROOT / 'scripts/build_sdk_catalog.py'

# (path inside var/jb/ of the unpacked package, destination under build/, how it is prepared)
COMPONENTS = (
    ('usr/lib/encore-lite/EncoreApps16.dylib', 'mobile/EncoreApps16.dylib', 'adapt'),
    ('usr/lib/encore-lite/libswiftObservation.dylib', 'observation/libswiftObservation.dylib', 'plain'),
    ('usr/lib/encore-lite/libswiftSynchronization.dylib', 'synchronization/libswiftSynchronization.dylib', 'repoint'),
    ('usr/lib/encore-lite/libswift_errno.dylib', 'swift-darwin/libswift_errno.dylib', 'plain'),
    ('usr/lib/encore-lite/libswift_stdio.dylib', 'swift-darwin/libswift_stdio.dylib', 'plain'),
    ('usr/lib/encore-lite/libswift_signal.dylib', 'swift-signal/libswift_signal.dylib', 'plain'),
    ('usr/lib/encore-lite/ImagePlayground', 'image-playground/ImagePlayground', 'plain'),
    ('usr/lib/encore-lite/ContactProvider', 'contacts/ContactProvider', 'repoint'),
)


def load_command_items(data):
    """Every load command: dict(offset, command, size, string, path, ordinal). ordinal is 1-based over macho.DYLIB_CMDS
    (LC_ID_DYLIB does not take an ordinal; its items have ordinal None)."""
    ncmds, _size = struct.unpack_from('<II', data, 16)
    off = 32
    items, ordinal = [], 0
    for _ in range(ncmds):
        command, size = struct.unpack_from('<II', data, off)
        item = dict(offset=off, command=command, size=size, string=None, path=None, ordinal=None)
        if command in macho.DYLIB_CMDS or command == LC_ID_DYLIB:
            string, = struct.unpack_from('<I', data, off + 8)
            end = data.index(b'\0', off + string)
            item['string'] = string
            item['path'] = bytes(data[off + string:end]).decode('utf-8', 'replace')
            if command in macho.DYLIB_CMDS:
                ordinal += 1
                item['ordinal'] = ordinal
        items.append(item)
        off += size
    return items


def slot_for(data, items, system_has, target_path):
    """(ordinal, item_or_None) for the adapter: an existing load command of it, else a weak-loaded library with
    0 imports (preferring one the target system lacks) whose load command fits the adapter's install name."""
    for it in items:
        if it['command'] in macho.DYLIB_CMDS and it['path'] == target_path:
            return it['ordinal'], None
    raw = macho.parse_imports(bytes(data))
    used_ordinals = {e['libord'] for e in raw['entries']}
    candidates = []
    for it in items:
        if it['command'] != LC_LOAD_WEAK_DYLIB or it['ordinal'] is None or it['ordinal'] >= 0xFD:
            continue
        if it['ordinal'] in used_ordinals:
            continue
        room = it['size'] - it['string'] - 1
        if room < len(target_path.encode()):
            continue
        absent = 1 if it['path'] not in system_has else 0
        candidates.append((absent, -it['size'], it))
    if not candidates:
        raise SystemExit('no unused weak load command has room for %s' % target_path)
    candidates.sort(key=lambda t: (-t[0], t[1], t[2]['offset']))
    best = candidates[0][2]
    return best['ordinal'], best


def repoint_chained_missing(data, system, target_path=ADAPTER):
    """Re-point strong unsatisfied imports of a chained-fixups dylib to `target_path`. Returns
    (new_bytes, moves: {name: old_lib_path}, info_dict). Leaves weak unsatisfied imports alone."""
    data = bytearray(data)
    about = mi.image(bytes(data))
    items = load_command_items(data)
    dylibs = [it for it in items if it['command'] in macho.DYLIB_CMDS]
    ord_libs = [it['path'] for it in dylibs]
    weak_paths = {it['path'] for it in dylibs if it['command'] == LC_LOAD_WEAK_DYLIB}
    system_has = set(system.libraries)
    slot_ord, slot_item = slot_for(bytes(data), items, system_has, target_path)
    raw = macho.parse_imports(bytes(data))
    targets, moves = {}, {}
    for e in raw['entries']:
        libord = e['libord']
        if not (1 <= libord <= len(ord_libs)):
            continue
        libpath = ord_libs[libord - 1]
        if not libpath.startswith(mi.SYSTEM) or libpath == target_path:
            continue
        is_weak_lib = libpath in weak_paths
        me = mi.entry(e['name'], libpath, int(e['weak']), int(is_weak_lib))
        status = system.status(me, about)
        if status not in ('missing', 'no-library'):
            continue
        if e['weak'] or (is_weak_lib and status == 'no-library'):
            continue            # dyld leaves this null; moving it would make it required
        # Formats 1 and 2 both have an 8-bit lib_ordinal (even though fmt 2 records are 8 bytes: addend follows); only
        # fmt 3 (addend64) has a 16-bit lib_ordinal. macho.set_import_ordinal branches on e['fmt'], not record width.
        if slot_ord >= 0xFD or slot_ord < 1:
            raise ValueError('slot ordinal %d cannot be encoded as a library ordinal' % slot_ord)
        macho.set_import_ordinal(data, e, slot_ord)
        macho.set_import_strong(data, e)
        targets[libord, e['name']] = slot_ord
        moves[e['name']] = libpath
    if not moves:
        return bytes(data), moves, {}
    if slot_item is not None:
        encoded = target_path.encode() + b'\0'
        start = slot_item['offset'] + slot_item['string']
        room = slot_item['size'] - slot_item['string']
        data[start:start + room] = encoded + b'\0' * (room - len(encoded))
        struct.pack_into('<I', data, slot_item['offset'], LC_LOAD_DYLIB)   # strong load: imports depend on it
    adapt_library.update_symtab_ordinals(data, targets)
    return bytes(data), moves, dict(slot_ordinal=slot_ord, slot_old_name=slot_item['path'] if slot_item else None,
                                    slot_new_name=target_path)


def system_strong_missing(path, system):
    """(strong_missing_names, total_import_count) for a thin arm64 library against `system`."""
    entries, about = mi.imports(path)
    strong = []
    for e in entries:
        status = system.status(e, about)
        weak = bool(e['weak'] or (e.get('libweak') and status == 'no-library'))
        if status in ('missing', 'no-library') and not weak:
            strong.append(e['name'])
    return strong, len(entries)


def symbol_owners16(exports16, symbols):
    """{symbol: install_path_of_owner_dylib_on_16} read from exports16's own_file symbol lists."""
    libraries = json.loads((Path(exports16) / 'libraries.json').read_text())
    remaining = set(symbols)
    owners = {}
    for path, info in sorted(libraries.items()):
        if not remaining:
            break
        names = set((Path(exports16) / info['own_file']).read_text().splitlines()) - {''}
        for s in remaining & names:
            if s not in owners or len(path) < len(owners[s]):
                owners[s] = path
    return owners


def provider_cache(cached_folder):
    return build_shim15.collect_info([cached_folder])


def ensure_providers(symbols, args, providers_root):
    """Make sure every symbol in `symbols` has a provider dylib extracted under providers_root (cached between runs)."""
    providers_root = Path(providers_root)
    providers_root.mkdir(parents=True, exist_ok=True)
    have = set(provider_cache(providers_root).keys()) if any(providers_root.iterdir()) else set()
    missing = sorted(set(symbols) - have)
    if not missing:
        return
    owners = symbol_owners16(args.exports16, missing)
    still = [s for s in missing if s not in owners]
    if still:
        raise SystemExit('cannot find which 16.6.1 library owns these symbols (needed for func/data kind): %s' % still[:15])
    libs = sorted({owners[s] for s in missing})
    for libpath in libs:
        dest = providers_root / Path(libpath).name
        target = dest / Path(libpath).name
        if target.is_file():
            continue
        temp_out = providers_root / ('.extracting-' + Path(libpath).name)
        if temp_out.exists():
            shutil.rmtree(temp_out)
        temp_out.mkdir(parents=True)
        p = subprocess.run(['/usr/bin/env', args.ipsw, 'dyld', 'extract', str(args.cache16), libpath,
                            '-o', str(temp_out)], shell=False, capture_output=True, text=True)
        if p.returncode != 0:
            raise SystemExit('ipsw dyld extract failed for %s (%d): %s' % (libpath, p.returncode, p.stderr[-1500:]))
        extracted = [f for f in temp_out.rglob('*') if f.is_file()]
        if not extracted:
            raise SystemExit('ipsw extracted nothing for %s' % libpath)
        main_file = next((f for f in extracted if f.name == Path(libpath).name), extracted[0])
        dest.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.unlink()
        shutil.copyfile(main_file, target)
        shutil.rmtree(temp_out)
    info = provider_cache(providers_root)
    lost = [s for s in missing if s not in info]
    if lost:
        raise SystemExit('extracted providers still lack these symbols: %s' % lost[:15])


def atomic_copy(src, dst):
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + '.tmp-%d' % os.getpid())
    shutil.copyfile(src, tmp)
    os.chmod(tmp, 0o755)
    os.replace(tmp, dst)


def code_sign(path):
    p = subprocess.run(['codesign', '-f', '-s', '-', str(path)], shell=False, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit('codesign failed on %s: %s' % (path, p.stderr[-500:]))


def fetch_package(args):
    if args.repo:
        p = subprocess.run(['bash', str(FETCH_TOOL), args.version, '--arch', args.arch, '--out', str(args.cache),
                            '--force', '--repo', args.repo], shell=False, capture_output=True, text=True)
    else:
        p = subprocess.run(['bash', str(FETCH_TOOL), args.version, '--arch', args.arch, '--out', str(args.cache),
                            '--force'], shell=False, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit('fetch_upstream_deb.sh failed (%d):\n%s' % (p.returncode, p.stderr[-1500:]))


def run_adapt(args, src, out, report):
    p = subprocess.run(['python3', '-I', str(ADAPT_TOOL), '--exports', str(args.exports15), '--library', str(src),
                        '--out', str(out), '--adapter', ADAPTER, '--report', str(report)],
                       shell=False, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit('adapt_library.py failed (%d):\n%s' % (p.returncode, p.stderr[-2000:]))


def run_shim(args, sym_file, providers_dir, out_lib, report):
    p = subprocess.run(['python3', '-I', str(SHIM_TOOL), '--symbols', str(sym_file), '--providers', str(providers_dir),
                        '--out', str(out_lib), '--arch', 'arm64', '--tbd', str(args.tbd), '--exports', str(args.exports15),
                        '--report', str(report)], shell=False, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit('build_shim15.py failed (%d):\n%s\n%s' % (p.returncode, p.stdout[-1000:], p.stderr[-2000:]))
    return p.stdout


def run_catalog(args, library):
    p = subprocess.run(['python3', '-I', str(CATALOG_TOOL), '--old', str(args.sdk16_tbds),
                        '--library', str(library), '--out', str(args.catalog_out)],
                       shell=False, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit('build_sdk_catalog.py failed (%d):\n%s' % (p.returncode, p.stderr[-1500:]))
    return p.stdout


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('version', help='upstream version to prepare, e.g. 0.4.12')
    parser.add_argument('--exports15', type=Path, required=True, help='exports folder of iOS 15.4.1')
    parser.add_argument('--exports16', type=Path, required=True, help='exports folder of iOS 16.6.1')
    parser.add_argument('--cache16', type=Path, required=True, help='iOS 16.6.1 dyld_shared_cache file (for provider dylibs)')
    parser.add_argument('--ipsw', default=os.environ.get('IPSW', 'ipsw'), help='ipsw binary path (or on PATH)')
    parser.add_argument('--arch', default='iphoneos-arm64', help='upstream package architecture (default: iphoneos-arm64)')
    parser.add_argument('--repo', help='upstream APT repository URL (default: repo.px86.dev as in fetch_upstream_deb.sh)')
    parser.add_argument('--cache', type=Path, default=ROOT / 'build/upstream-deb', help='folder where debs are unpacked')
    parser.add_argument('--work', type=Path, default=ROOT / 'build/prepare-ios15', help='staging and provider-cache folder')
    parser.add_argument('--providers', type=Path, help='existing folder of provider dylibs (use instead of extracting)')
    parser.add_argument('--tbd', type=Path, default=ROOT / 'build/sdk131/ios16_tbds', help='15.4.1 .tbd stub folder')
    parser.add_argument('--sdk16-tbds', type=Path, default=ROOT / 'build/sdk131/ios16_tbds')
    parser.add_argument('--catalog-out', type=Path, default=ROOT / 'build/sdk')
    parser.add_argument('--no-fetch', action='store_true', help='use an already unpacked package in --cache')
    parser.add_argument('--stage-only', action='store_true', help='prepare and verify in --work/stage, do not write build/')
    args = parser.parse_args()
    args.stage_dir = args.work / 'stage'
    args.cache = args.cache.resolve()

    if not args.no_fetch:
        fetch_package(args)

    unpacked = args.cache / args.version / args.arch / 'x'
    jb = unpacked / 'var/jb'
    if not jb.is_dir():
        raise SystemExit('unpacked package folder not found: %s' % jb)
    system = mi.System(args.exports15)

    stage = args.stage_dir
    if stage.exists():
        shutil.rmtree(stage)
    stage.mkdir(parents=True)
    inputs = {
        'EncoreApps16.dylib': jb / 'usr/lib/encore-lite/EncoreApps16.dylib',
        'libswiftSynchronization.dylib': jb / 'usr/lib/encore-lite/libswiftSynchronization.dylib',
        'ContactProvider': jb / 'usr/lib/encore-lite/ContactProvider',
    }
    for name, src in inputs.items():
        if not src.is_file():
            raise SystemExit('package lacks %s' % src)
        shutil.copyfile(src, stage / (name + '.orig'))

    print('adapting EncoreApps16.dylib ...')
    run_adapt(args, stage / 'EncoreApps16.dylib.orig', stage / 'EncoreApps16.dylib', stage / 'EncoreApps16.report.tsv')

    for name in ('libswiftSynchronization.dylib', 'ContactProvider'):
        raw = (stage / (name + '.orig')).read_bytes()
        out, moves, info = repoint_chained_missing(raw, system, ADAPTER)
        (stage / name).write_bytes(out)
        code_sign(stage / name)
        print('%s: re-pointed %d imports to %s (%s)' % (name, len(moves), ADAPTER, info.get('slot_old_name') or 'already loaded'))

    for pkg_rel, dest_rel, mode in COMPONENTS:
        if mode != 'plain':
            continue
        src = jb / pkg_rel
        strong, total = system_strong_missing(src, system)
        print('plain %s: %d imports, %d strong missing' % (src.name, total, len(strong)))
        if strong:
            raise SystemExit('%s has %d strong imports missing on the target system and is marked plain: %s' % (
                src.name, len(strong), strong[:10]))

    needed = set()
    for name in ('EncoreApps16.dylib', 'libswiftSynchronization.dylib', 'ContactProvider'):
        entries, _about = mi.imports(stage / name)
        bound = {e['name'] for e in entries if e['libpath'] == ADAPTER and not e['weak']}
        strong, _total = system_strong_missing(stage / name, system)
        unknown = [s for s in strong if s not in bound]
        if unknown:
            raise SystemExit('%s has %d strong missing symbols not bound to the adapter: %s' % (name, len(unknown), unknown[:10]))
        needed |= bound

    sym_file = stage / 'lib15_symbols.txt'
    sym_file.write_text('\n'.join(sorted(needed)) + '\n')
    print('%d distinct strong symbols needed from %s' % (len(needed), ADAPTER))

    providers_dir = args.providers if args.providers else (args.work / 'providers16')
    if not args.providers:
        ensure_providers(needed, args, providers_dir)
    out_lib = stage / 'libEncore15.dylib'
    print(run_shim(args, sym_file, providers_dir, out_lib, stage / 'lib15.report.tsv').strip())

    lib15_exports = build_shim15.nm_exports(out_lib)
    for name in ('EncoreApps16.dylib', 'libswiftSynchronization.dylib', 'ContactProvider', 'libEncore15.dylib'):
        entries, about = mi.imports(stage / name)
        unmet = []
        for e in entries:
            status = system.status(e, about)
            weak = bool(e['weak'] or (e.get('libweak') and status == 'no-library'))
            if status in ('missing', 'no-library') and not weak and e['name'] not in lib15_exports:
                unmet.append((e['libpath'], e['name']))
        if unmet:
            raise SystemExit('%s still has %d strong imports unsatisfied by 15.4.1 + libEncore15: %s' % (
                name, len(unmet), unmet[:10]))
        print('closure %s: 0 unsatisfied strong imports' % name)

    if args.stage_only:
        print('stage-only: everything is verified in %s (build/ untouched)' % stage)
        return

    for pkg_rel, dest_rel, mode in COMPONENTS:
        name = Path(pkg_rel).name
        src = (stage / name) if mode in ('adapt', 'repoint') else (jb / pkg_rel)
        atomic_copy(src, ROOT / 'build' / dest_rel)
    atomic_copy(out_lib, ROOT / 'build/lib15/libEncore15.dylib')
    print('installed %d component files + libEncore15.dylib into %s' % (len(COMPONENTS), ROOT / 'build'))

    catalog = run_catalog(args, ROOT / 'build/mobile/EncoreApps16.dylib')
    lines = catalog.strip().splitlines()
    print('catalog: ' + (lines[-1] if lines else ''))
    print('next: python3 -I tweak/build.py')


if __name__ == '__main__':
    main()
