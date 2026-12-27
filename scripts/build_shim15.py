#!/usr/bin/env python3
"""Build libEncore15.dylib, the stand-in library that fills the imports iOS 15 cannot satisfy on its own.

  build_shim15.py --symbols LIST [LIST...] --providers DIR [DIR...] --out FILE [options]

LIST is a file with one symbol name per line, or a TSV whose FIRST column is the symbol name (surrounding whitespace is
trimmed from each name). Neither tool's TSV has the name in column 1: extract it first, e.g. `cut -f2 report.tsv` for
adapt_library.py's --report (from, name, to) or `cut -f6` for missing_imports.py's --tsv (binary, status, weak, kind, library, name).
The symbols are everything that still has to come from this library.

--providers DIR is a folder of Mach-O dylibs extracted from an iOS cache that does export those symbols (iOS 16.6.1):
the function/data nature of a symbol is read from its own dylib, not guessed from the name's mangling: the export trie
gives each symbol's address and the segment/section tables say whether it lands in executable code (__text) or in a data
section (type descriptors, protocol descriptors, witness tables, globals). Data symbols get a zero-filled block at
least as large as the one in that dylib (estimated from neighbouring symbol addresses in the same section).

Symbols implemented by the hand-written sources in --shims (objc.s, shims.c, cfurl.m, mapkit_stubs.m) are NOT stubbed: after
compiling the shim objects their exported symbols are read with `nm` and removed from the stub set. Everything left that
is a function becomes a stub that prints its name to stderr and abort()s (loud, symbol-name-bearing failure instead of
silent corruption); what is left that is data becomes a zeroed data object so dyld's bindings succeed and metadata that
is never used does no harm.

The library is linked ONLY against 15.4.1 .tbd stubs from --tbd (libSystem, libobjc, CoreFoundation, CoreGraphics,
Foundation, UIKit, libswift_Concurrency, with -dead_strip_dylibs so only referenced ones are loaded), minos 15.0, with
--install-name (default /usr/lib/libEncore15.dylib), signed ad hoc, and self-checked against --exports (15.4.1 exports
folder) for unsatisfied strong imports.
"""
import argparse
import contextlib
import re
import shlex
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ios15' / 'tools'))
import missing_imports as mi  # noqa: E402

SYMBOL_CHARS = re.compile(r'\A[A-Za-z0-9_$]+\Z')
LC_DYLD_EXPORTS_TRIE = 0x80000033
LC_DYLD_INFO_ONLY = 0x80000022
LC_SEGMENT_64 = 0x19
MIN_DATA_SIZE = 16
MAX_DATA_SIZE = 65536
TARGETS = {'arm64': 'arm64-apple-ios15.0', 'arm64e': 'arm64e-apple-ios15.0'}
MCPUS = {'arm64': '-mcpu=apple-a9', 'arm64e': '-mcpu=apple-a12'}
TBD_FILES = (
    'libSystem.B.dylib.tbd', 'libobjc.A.dylib.tbd', 'CoreFoundation.tbd', 'CoreGraphics.tbd',
    'Foundation.tbd', 'UIKit.tbd', 'libswift_Concurrency.dylib.tbd',
)


def read_symbols(paths):
    """Symbol names from one or more files (one per line, or TSV with the name in the first column). Surrounding
    whitespace on the name field is stripped; what remains must match [A-Za-z0-9_$] only."""
    found = set()
    for path in paths:
        for line in Path(path).read_text().splitlines():
            if not line.strip():
                continue
            name = line.split('\t', 1)[0].strip()
            if not SYMBOL_CHARS.match(name):
                raise ValueError('not a symbol name: %r' % name[:80])
            found.add(name)
    return sorted(found)


def load_commands(data):
    """Yield (command, offset, size) for each load command, checking every bound."""
    if len(data) < 32:
        raise ValueError('smaller than a mach_header_64')
    ncmds, sizeofcmds = struct.unpack_from('<II', data, 16)
    if ncmds > 4096 or 32 + sizeofcmds > len(data):
        raise ValueError('load command table does not fit in the file')
    off = 32
    for _ in range(ncmds):
        if off + 8 > 32 + sizeofcmds:
            raise ValueError('load command past sizeofcmds')
        command, size = struct.unpack_from('<II', data, off)
        if size < 8 or off + size > 32 + sizeofcmds:
            raise ValueError('bad load command size %d at %#x' % (size, off))
        yield command, off, size
        off += size


def export_entries(data):
    """{name: (kind, value)} from the export trie; kind 0 regular, 2 absolute, others (reexports) skipped."""
    trie = None
    for command, off, size in load_commands(data):
        if command == LC_DYLD_EXPORTS_TRIE and size >= 16:
            at, size = struct.unpack_from('<2I', data, off + 8)
            trie = (at, size) if size else None
        elif trie is None and command == LC_DYLD_INFO_ONLY and size >= 48:
            fields = struct.unpack_from('<10I', data, off + 8)
            trie = (fields[8], fields[9]) if fields[9] else None
    if not trie:
        return {}
    blob = bytes(data[trie[0]:trie[0] + trie[1]])
    out = {}
    stack = [(0, '')]
    while stack:
        node, prefix = stack.pop()
        terminal, p = mi.uleb(blob, node)
        q = p
        if terminal:
            end = q + terminal
            flags, r = mi.uleb(blob, q)
            kind = flags & 0x3
            value = None
            if kind in (0, 2):
                value, r = mi.uleb(blob, r)
            out[prefix] = (kind, value)
            q = end
        count = blob[q]
        q += 1
        for _ in range(count):
            z = blob.index(b'\0', q)
            edge = blob[q:z].decode('utf-8', 'replace')
            child, next_q = mi.uleb(blob, z + 1)
            stack.append((child, prefix + edge))
            q = next_q
    return out


def sections(data):
    """(segments, sections): segments [(name, vmaddr, vmsize)], sections [(segname, sectname, addr, size, flags)]."""
    segs, secs = [], []
    for command, off, size in load_commands(data):
        if command == LC_SEGMENT_64 and size >= 72:
            segname = bytes(data[off + 8:off + 24]).rstrip(b'\0').decode()
            vmaddr, vmsize = struct.unpack_from('<QQ', data, off + 24)
            nsects, = struct.unpack_from('<I', data, off + 64)
            segs.append((segname, vmaddr, vmsize))
            for i in range(nsects):
                s = off + 72 + 80 * i
                sname = bytes(data[s:s + 16]).rstrip(b'\0').decode()
                snseg = bytes(data[s + 16:s + 32]).rstrip(b'\0').decode()
                saddr, ssize = struct.unpack_from('<QQ', data, s + 32)
                sflags, = struct.unpack_from('<I', data, s + 64)
                secs.append((snseg, sname, saddr, ssize, sflags))
        off += size
    return segs, secs


def classify_dylib(data):
    """{name: ('func'|'data', size, 'seg,sect')} for every regular symbol exported by a dylib's export trie.
    Only instruction sections (__text, __stubs, __auth_stubs, or S_ATTR_SOME_INSTRUCTIONS 0x400) count as functions;
    every other section (all __DATA* sections, and __TEXT constants/metadata such as __const, __swift5_*, __eh_frame,
    __unwind_info, __literal*) is data — never guess that an unknown __TEXT section is executable code."""
    segs, secs = sections(data)
    text_base = next((v for n, v, _ in segs if n == '__TEXT'), 0)
    located = []
    for name, (kind, value) in export_entries(data).items():
        if kind != 0 or value is None:
            continue
        hit = None
        for candidate in (text_base + value, value):
            for snseg, sname, saddr, ssize, sflags in secs:
                if saddr <= candidate < saddr + ssize:
                    addr, hit = candidate, (snseg, sname, sflags)
                    break
            if hit:
                break
        if hit:
            located.append((name, addr, hit))
    by_section = {}
    for name, addr, hit in located:
        by_section.setdefault((hit[0], hit[1]), []).append((addr, name))
    sizes = {}
    for members in by_section.values():
        members.sort()
        for i, (addr, name) in enumerate(members):
            end = members[i + 1][0] if i + 1 < len(members) else addr + 16
            sizes[name] = end - addr if 0 < end - addr <= 65536 else 16
    result = {}
    for name, _addr, (snseg, sname, sflags) in located:
        executable = sname in ('__text', '__stubs', '__auth_stubs') or bool(sflags & 0x00000400)   # S_ATTR_SOME_INSTRUCTIONS
        result[name] = ('func' if executable else 'data', sizes.get(name, 16), snseg + ',' + sname)
    return result


def data_block_size(size):
    """How many bytes a generated data stand-in reserves: never smaller than the real object, at least 16, 8-aligned."""
    n = min(max(MIN_DATA_SIZE, int(size)), MAX_DATA_SIZE)
    return (n + 7) // 8 * 8


def write_stubs(path, stubs):
    """Write the assembly for the not-hand-written symbols. stubs: sorted [(name, kind, size)]; kinds 'func'|'data'."""
    for name, kind, _size in stubs:
        if kind not in ('func', 'data'):
            raise ValueError('unknown stub kind %r for %s' % (kind, name))
        if not SYMBOL_CHARS.match(name):
            raise ValueError('unsafe symbol name for assembly: %r' % name)
    lines = ['// Generated by scripts/build_shim15.py. Do not edit by hand.']
    funcs = [(i, name) for i, (name, kind, _s) in enumerate(stubs) if kind == 'func']
    if funcs:
        lines.append('.section __TEXT,__text,regular,pure_instructions')
        for i, name in funcs:
            lines += ['.p2align 2', '.globl ' + name, name + ':',
                      '    adrp x0, Lenc15_name_%d@PAGE' % i,
                      '    add x0, x0, Lenc15_name_%d@PAGEOFF' % i,
                      '    b _encore15_trap_named']
        lines.append('.section __TEXT,__cstring,cstring_literals')
        for i, name in funcs:
            lines += ['Lenc15_name_%d:' % i, '    .asciz "' + name + '"']
    datas = [(name, size) for name, kind, size in stubs if kind == 'data']
    if datas:
        lines.append('.section __DATA,__data')
        for name, size in datas:
            lines += ['.p2align 3', '.globl ' + name, name + ':', '    .space %d' % data_block_size(size)]
    Path(path).write_text('\n'.join(lines) + '\n')


def clang_compile(arch, sdk, src, obj):
    """Compile one .s/.c/.m file into `obj` for `arch` targeting iOS 15.0."""
    if src.suffix == '.s':
        p = subprocess.run(['clang', '-target', TARGETS[arch], MCPUS[arch], '-isysroot', str(sdk),
                            '-c', str(src), '-o', str(obj)], shell=False, capture_output=True, text=True)
    else:
        p = subprocess.run(['clang', '-target', TARGETS[arch], MCPUS[arch], '-isysroot', str(sdk),
                            '-O2', '-fobjc-arc', '-Wall', '-Werror', '-Wno-deprecated-declarations',
                            '-c', str(src), '-o', str(obj)], shell=False, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit('compiling %s failed (%d):\n%s' % (src, p.returncode, p.stderr[-2000:]))


def compile_shim_sources(sources, arch, sdk, dest_dir):
    dest_dir.mkdir(parents=True, exist_ok=True)
    objs = []
    for src in sources:
        obj = dest_dir / (src.name + '.o')
        clang_compile(arch, sdk, src, obj)
        objs.append(obj)
    return objs


def link_slice(arch, objs, tbd_dir, install_name, sdk, out_path, response_path):
    """Link one thin dylib against the target system's .tbd stubs. Long object/library lists go via an @response file."""
    lines = [shlex.quote(str(o)) for o in objs]
    for t in TBD_FILES:
        p = Path(tbd_dir) / t
        if p.is_file():
            lines.append(shlex.quote(str(p)))
    Path(response_path).write_text('\n'.join(lines) + '\n')
    p = subprocess.run(['xcrun', 'ld', '-dylib', '-arch', arch, '-platform_version', 'ios', '15.0', '15.0',
                        '-install_name', install_name, '-compatibility_version', '1.0', '-current_version', '1.0',
                        '-dead_strip_dylibs', '-syslibroot', str(sdk), '-o', str(out_path), '@' + str(response_path)],
                       shell=False, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit('linking %s failed (%d):\n%s' % (out_path, p.returncode, p.stderr[-2000:]))
    return out_path


def nm_exports(path):
    p = subprocess.run(['nm', '-gU', str(path)], shell=False, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit('nm failed on %s: %s' % (path, p.stderr[-500:]))
    # nm prints "<address> T <name>" (or "<addr> <type> <name>"); -U excludes undefined symbols.
    return {line.split()[-1] for line in p.stdout.splitlines() if line.split()}


def exported_names(files):
    out = set()
    for f in files:
        out |= nm_exports(f)
    return out


def otool_load_commands(path):
    p = subprocess.run(['otool', '-l', str(path)], shell=False, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit('otool failed on %s: %s' % (path, p.stderr[-500:]))
    return p.stdout


def check_minos(path, expected_minos='15.0'):
    """Refuse a slice built for a newer iOS than expected_minos."""
    for block in otool_load_commands(path).split('Load command ')[1:]:
        if 'cmd LC_BUILD_VERSION' in block:
            minos = next((l.strip().split()[1] for l in block.splitlines() if l.strip().startswith('minos ')), None)
            if minos and minos != expected_minos and not minos.startswith(expected_minos + '.'):
                raise SystemExit('%s has minos %s, expected %s' % (path, minos, expected_minos))
        if 'cmd LC_VERSION_MIN_IPHONEOS' in block and 'version ' + expected_minos not in block:
            raise SystemExit('%s LC_VERSION_MIN_IPHONEOS is not %s' % (path, expected_minos))


def sign_adhoc(path):
    p = subprocess.run(['codesign', '-f', '-s', '-', str(path)], shell=False, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit('codesign failed on %s: %s' % (path, p.stderr[-500:]))


def codesign_verify(path):
    p = subprocess.run(['codesign', '--verify', '--strict', str(path)], shell=False, capture_output=True, text=True)
    return p.returncode == 0


def lipo_create(one, two, out):
    p = subprocess.run(['lipo', '-create', str(one), str(two), '-output', str(out)], shell=False, capture_output=True, text=True)
    if p.returncode != 0:
        raise SystemExit('lipo failed: %s' % p.stderr[-500:])


def strong_missing(path, exports_folder):
    """Names of strong imports of a THIN arm64 `path` that iOS (the exports folder) cannot satisfy, and its import
    count. Refuses non-thin files: mi.imports returns [] for a fat file, which would pass as 'all satisfied'."""
    if not mi.is_arm64(path):
        raise ValueError('%s is not a thin arm64 Mach-O' % path)
    entries, about = mi.imports(path)
    system = mi.System(exports_folder)
    result = []
    for e in entries:
        status = system.status(e, about)
        if status in ('missing', 'no-library') and not e['weak'] and not e.get('libweak'):
            result.append(e['name'])
    return result, len(entries)


def collect_info(providers):
    """Union of symbol -> (kind, size, section) from every Mach-O dylib in the provider folders."""
    info = {}
    for folder in providers:
        files = [f for f in sorted(Path(folder).glob('*')) + sorted(Path(folder).glob('*/*'))
                 if f.is_file() and not f.name.startswith('.')]
        for f in files:
            data = f.read_bytes()
            if len(data) < 4 or struct.unpack('<I', data[:4])[0] != 0xFEEDFACF:
                continue
            try:
                entries = classify_dylib(data)
            except (ValueError, IndexError, struct.error):
                continue
            for name, entry in entries.items():
                info.setdefault(name, entry)
    return info


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--symbols', type=Path, nargs='+', required=True, help='files listing the symbols to provide')
    parser.add_argument('--providers', type=Path, nargs='+', required=True,
                        help='folders with Mach-O dylibs from an iOS that has these symbols (for func/data classification)')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--work', type=Path, help='intermediate build folder (default: temporary, removed afterwards)')
    parser.add_argument('--shims', type=Path, default=ROOT / 'ios15/shim15')
    parser.add_argument('--tbd', type=Path, default=ROOT / 'build/sdk131/ios16_tbds', help='15.4.1 .tbd stub folder')
    parser.add_argument('--install-name', default='/usr/lib/libEncore15.dylib')
    parser.add_argument('--arch', action='append', choices=('arm64', 'arm64e'), help='architecture (default: arm64)')
    parser.add_argument('--exports', type=Path, help='15.4.1 exports folder to check our own imports against')
    parser.add_argument('--report', type=Path, help='TSV: symbol, disposition (shim/stub-func/stub-data), detail')
    args = parser.parse_args()

    symbols = read_symbols(args.symbols)
    shim_sources = sorted(p for p in args.shims.iterdir() if p.suffix in ('.c', '.m', '.s'))
    if not shim_sources:
        raise SystemExit('no shim sources in %s' % args.shims)
    missing_tbd = [t for t in TBD_FILES if not (args.tbd / t).is_file()]
    if missing_tbd:
        raise SystemExit('stub .tbd files missing in %s: %s' % (args.tbd, ', '.join(missing_tbd)))
    p = subprocess.run(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], shell=False, capture_output=True, text=True, check=True)
    sdk = p.stdout.strip()
    arches = args.arch or ['arm64']
    info = collect_info(args.providers)

    with contextlib.ExitStack() as stack:
        work = Path(args.work) if args.work else Path(stack.enter_context(tempfile.TemporaryDirectory(prefix='build-shim15-')))
        work.mkdir(parents=True, exist_ok=True)
        parts = []
        shim_exports = None
        stubs_per_arch = None
        for arch in arches:
            shim_objs = compile_shim_sources(shim_sources, arch, sdk, work / ('shims_' + arch))
            present = exported_names(shim_objs)
            if shim_exports is None:
                shim_exports = present
            rest = sorted(s for s in symbols if s not in present)
            unlocated = [s for s in rest if s not in info]
            if unlocated:
                raise SystemExit('neither implemented by shims nor found in --providers: %s' % ', '.join(unlocated[:20]))
            stubs = sorted([(s, info[s][0], info[s][1]) for s in rest])
            if stubs_per_arch is not None and (stubs_per_arch != stubs or present != shim_exports):
                raise SystemExit('shim sources export different symbols across architectures')
            stubs_per_arch = stubs
            stub_asm = work / ('stubs_' + arch + '.s')
            write_stubs(stub_asm, stubs)
            stub_obj = work / ('stubs_' + arch + '.o')
            clang_compile(arch, sdk, stub_asm, stub_obj)
            part = link_slice(arch, shim_objs + [stub_obj], args.tbd, args.install_name, sdk,
                              work / ('libEncore15_' + arch + '.dylib'), work / ('ld_' + arch + '.rsp'))
            check_minos(part)
            if args.exports:
                strong, total = strong_missing(part, args.exports)
                if strong:
                    raise SystemExit('%s still has %d unsatisfied strong imports on the target system: %s' % (
                        part, len(strong), strong[:10]))
                print('%s: all %d imports satisfied on the target system' % (arch, total))
            parts.append(part)

        args.out.parent.mkdir(parents=True, exist_ok=True)
        if len(parts) == 1:
            args.out.write_bytes(parts[0].read_bytes())
        elif len(parts) == 2:
            lipo_create(parts[0], parts[1], args.out)
        else:
            raise SystemExit('at most two architectures supported (arm64, arm64e)')
        sign_adhoc(args.out)
        if not codesign_verify(args.out):
            raise SystemExit('signature check failed for %s' % args.out)
        check_minos(args.out)

        have = exported_names([args.out])
        missing_out = sorted(set(symbols) - have)
        if missing_out:
            raise SystemExit('built library does not export %d requested symbols: %s' % (len(missing_out), missing_out[:10]))

        if args.exports:
            strong, total = strong_missing(parts[0], args.exports)
            if strong:
                raise SystemExit('built library still has %d unsatisfied strong imports on the target system: %s' % (
                    len(strong), strong[:10]))

    dispositions = {}
    for s in symbols:
        if s in (shim_exports or ()):
            dispositions[s] = ('shim', info.get(s, ('-', 0, '-'))[2])
        else:
            kind, _size, sec = info[s]
            dispositions[s] = ('stub-func' if kind == 'func' else 'stub-data', sec)
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(''.join('%s\t%s\t%s\n' % (s, dispositions[s][0], dispositions[s][1]) for s in symbols))

    counts = {'shim': 0, 'stub-func': 0, 'stub-data': 0}
    for d, _detail in dispositions.values():
        counts[d] += 1
    print('built %s (%s, install name %s)' % (args.out, '+'.join(arches), args.install_name))
    print('%d symbols: %d implemented by hand-written shims, %d trap stubs, %d zero data blocks' % (
        len(symbols), counts['shim'], counts['stub-func'], counts['stub-data']))


if __name__ == '__main__':
    main()
