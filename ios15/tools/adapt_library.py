#!/usr/bin/env python3
"""Make a ready-made library loadable on an earlier iOS by pointing its imports at the libraries that have them.

  adapt_library.py --exports DIR --library IN.dylib --out OUT.dylib [--adapter INSTALL_NAME] [--report FILE]

IN is a thin arm64 Mach-O bound by LC_DYLD_INFO (what upstream's compatibility library is). DIR is an exports folder of
the system to adapt to (fetch_exports.sh). Every import that the system cannot satisfy goes elsewhere:

  * a name bound on a system library that does not have it, where another library of the system does (the Swift overlay
    libswiftFoundation on iOS 15; newer systems keep those names in Foundation itself), goes to that library;
  * everything else (a framework the system lacks altogether, or a name nobody has) goes to the library named by
    --adapter, which the port builds: real code where it has it, stand-ins elsewhere.

The bind opcodes are written again with the new ordinals, in room made at the end of __LINKEDIT when they grew, and the
library is signed again. A library of the system that is not there at all gives up its load command: to one of the two
libraries above (each has to be loaded somewhere, and the header has no room for another command), or, when none is
wanted, to a weak load that dyld passes over. The report lists each changed import: from, name, to.
"""
import argparse
import struct
import subprocess
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import missing_imports as mi  # noqa: E402

macho = mi.macho
LC_ID_DYLIB, LC_SEGMENT_64, LC_CODE_SIGNATURE, LC_LOAD_DYLIB, LC_LOAD_WEAK_DYLIB = 0xD, 0x19, 0x1D, 0xC, 0x80000018
LC_SYMTAB = 0x2
BINDS = (0x90, 0xA0, 0xB0, 0xC0)


def uleb(value):
    out = bytearray()
    while True:
        byte, value = value & 0x7F, value >> 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def align(size, boundary=8):
    return (size + boundary - 1) // boundary * boundary


def commands(data):
    """Every load command at its offset, with what the ones named here say."""
    found = []
    ncmds, = struct.unpack_from('<I', data, 16)
    off = 32
    for index in range(ncmds):
        command, size = struct.unpack_from('<II', data, off)
        item = dict(index=index, offset=off, command=command, size=size)
        if command in macho.DYLIB_CMDS:
            start, = struct.unpack_from('<I', data, off + 8)
            end = data.index(b'\0', off + start)
            item.update(string=start, path=bytes(data[off + start:end]).decode('utf-8', 'replace'))
        elif command == mi.LC_DYLD_INFO_ONLY:
            item['fields'] = list(struct.unpack_from('<10I', data, off + 8))
        elif command == LC_SEGMENT_64 and bytes(data[off + 8:off + 24]).rstrip(b'\0') == b'__LINKEDIT':
            item['linkedit'] = list(struct.unpack_from('<QQQ', data, off + 32))     # vmsize, fileoff, filesize
        elif command == LC_CODE_SIGNATURE:
            item['signature'] = list(struct.unpack_from('<2I', data, off + 8))      # offset, size
        found.append(item)
        off += size
    return found


def tokens(data, start, size):
    """The opcodes of one bind stream: what each does and the bytes it takes."""
    p, end = start, start + size
    while p < end:
        at, code, family = p, data[p], data[p] & 0xF0
        p += 1
        item = dict(kind='other')
        if code == 0x00:
            item['kind'] = 'done'
        elif family == 0x10:
            item.update(kind='ordinal', ordinal=code & 0xF)
        elif family == 0x20:
            value, p = mi.uleb(data, p)
            item.update(kind='ordinal', ordinal=value)
        elif family == 0x30:
            low = code & 0xF
            item.update(kind='ordinal', ordinal=mi.SELF if low == 0 else low - 16)
        elif family == 0x40:
            stop = data.index(b'\0', p)
            item.update(kind='symbol', name=bytes(data[p:stop]).decode('utf-8', 'replace'))
            p = stop + 1
        elif family == 0x60:                        # a signed addend, whatever the low nibble, is an sleb
            while data[p] & 0x80:
                p += 1
            p += 1
        elif family in (0x70, 0x80, 0xA0):
            p = mi.uleb(data, p)[1]
        elif family == 0xC0:
            p = mi.uleb(data, mi.uleb(data, p)[1])[1]
        elif family != 0x50 and family not in BINDS:
            raise ValueError('bind opcode 0x%02x at %#x' % (code, at))
        if family in BINDS:
            item['kind'] = 'bind'
        item['raw'] = bytes(data[at:p])
        yield item


def set_ordinal(ordinal):
    """The opcode that makes the binds that follow come from this library."""
    if ordinal == mi.SELF:
        return b'\x30'
    if isinstance(ordinal, int) and ordinal < 0:
        table = {-1: 0xF, -2: 0xE, -3: 0xD}
        if ordinal not in table:
            raise ValueError('no special ordinal opcode for %d' % ordinal)
        return bytes([0x30 | table[ordinal]])
    if isinstance(ordinal, int) and ordinal >= 1:
        return bytes([0x10 | ordinal]) if ordinal <= 15 else b'\x20' + uleb(ordinal)
    raise ValueError('no library ordinal for %r' % (ordinal,))


def write_again(stream, targets):
    """The stream with the library of some binds changed: (ordinal before, name) -> ordinal after.

    Every opcode is kept as it was. Where a bind has to come from another library that library is set right before it,
    and set back right after for the binds that follow in the same group; setting a library takes one byte for ordinals
    up to 15, two bytes for ordinals 16 to 127 (0x20 plus a one-byte uleb) and more above that, or is left where it is."""
    out, before, written, name = bytearray(), None, None, None
    for item in stream:
        kind = item['kind']
        if kind == 'symbol':
            name = item['name']
        elif kind == 'ordinal':
            before = written = item['ordinal']
        elif kind == 'done':
            before = written = name = None
        elif kind == 'bind' and name is not None and before is not None:
            wanted = targets.get((before, name), before)
            if wanted != written:
                out += set_ordinal(wanted)
                written = wanted
        out += item['raw']
    return bytes(out)


def plan(data, about, system, adapter):
    """Where each import the system cannot satisfy goes: (library, name) -> library. One bound on the binary itself
    counts as satisfied when the binary exports it or a library it passes names on from has it.

    Imports dyld may leave null are left alone: weak lookups and lookups through the flat namespace (path ''), and
    imports from a library that is loaded weakly and is not there (dyld treats them as weak). Moving one to a library
    loaded strongly would make it a hard requirement on the adapter."""
    changes = {}
    for e in mi.classic_imports(bytes(data)):
        path = e['libpath']
        if path is None or not path.startswith(mi.SYSTEM) and path != mi.SELF:
            continue
        status = system.status(e, about)
        if status == 'ok' or e.get('libweak') and status == 'no-library':
            continue
        elsewhere = sorted(p for p in system.libraries if e['name'] in system.provides(p)) if status == 'missing' else []
        changes[path, e['name']] = min(elsewhere, key=lambda p: (len(p), p)) if elsewhere else adapter
    return changes


def new_loading(loads, system, changes):
    """The path of every load command after the change, in order, and the libraries that are left loaded weakly.

    A library the system lacks altogether and that nothing is bound on any more gives its place to a library that is
    wanted and not loaded yet; the header has no room for another command. What is left of them is loaded weakly, which
    dyld passes over."""
    loading = [c['path'] for c in loads]
    absent = [(i, c) for i, c in enumerate(loads) if c['command'] != LC_ID_DYLIB and c['path'].startswith(mi.SYSTEM)
              and system.provides(c['path']) is None]
    taken = set()
    for wanted in dict.fromkeys(changes.values()):
        if wanted in loading:
            continue
        room = [(i, c) for i, c in absent if i not in taken and c['size'] - c['string'] - 1 >= len(wanted.encode())]
        if not room:
            raise SystemExit('no load command of a library the system lacks has room for %s' % wanted)
        position, slot = max(room, key=lambda pair: (pair[1]['size'], -pair[0]))
        loading[position] = wanted
        taken.add(position)
    return loading, {c['path'] for i, c in absent if i not in taken}


def apply_loads(data, loads, loading, weak):
    """Write the new paths into the load commands that changed, and make what is left of the absent libraries weak."""
    for position, c in enumerate(loads):
        path = loading[position]
        if path == c['path']:
            if path in weak:
                struct.pack_into('<I', data, c['offset'], LC_LOAD_WEAK_DYLIB)
            continue
        encoded = path.encode() + b'\0'
        room = c['size'] - c['string']
        start = c['offset'] + c['string']
        data[start:start + room] = encoded + b'\0' * (room - len(encoded))
        struct.pack_into('<I', data, c['offset'], LC_LOAD_DYLIB)


def write_streams(data, items, bind, lazy):
    """Put the written-again streams where the old ones were, or at the end of __LINKEDIT when they grew."""
    info = next(c for c in items if c['command'] == mi.LC_DYLD_INFO_ONLY)
    linkedit = next(c for c in items if 'linkedit' in c)
    signature = next(c for c in items if 'signature' in c)
    fields = info['fields']
    bind_off, bind_size, lazy_off, lazy_size = fields[2], fields[3], fields[6], fields[7]
    if len(bind) <= bind_size and len(lazy) <= lazy_size:
        data[bind_off:bind_off + bind_size] = bind + b'\0' * (bind_size - len(bind))
        data[lazy_off:lazy_off + lazy_size] = lazy + b'\0' * (lazy_size - len(lazy))
        placed = (bind_off, len(bind), lazy_off, len(lazy))
    else:
        # The signature stays at the end, stale, and codesign puts the new one in its place: asked to make one where
        # there is none, it refuses this library.
        vmsize, fileoff, filesize = linkedit['linkedit']
        signature_offset, signature_size = signature['signature']
        signed = bytes(data[signature_offset:signature_offset + signature_size])
        content_end = fileoff + filesize - signature_size
        first = align(content_end)
        second = first + align(len(bind))
        end = second + align(len(lazy))
        data[content_end:] = (b'\0' * (first - content_end) + bind + b'\0' * (second - first - len(bind))
                              + lazy + b'\0' * (end - second - len(lazy)) + signed)
        filesize = end + signature_size - fileoff
        struct.pack_into('<QQQ', data, linkedit['offset'] + 32, max(vmsize, align(filesize, 0x4000)), fileoff, filesize)
        struct.pack_into('<2I', data, signature['offset'] + 8, end, signature_size)
        placed = (first, len(bind), second, len(lazy))
    fields[2], fields[3], fields[6], fields[7] = placed
    struct.pack_into('<10I', data, info['offset'] + 8, *fields)


def update_symtab_ordinals(data, targets):
    """In LC_SYMTAB, point n_desc's library ordinal of moved undefined symbols at the library their binds now use.

    dyld binds from the bind opcodes; inspection tools (dyld_info, nm, otool) read n_desc (nlist.h: low byte flags such
    as N_WEAK_REF, high byte 0 self / 1..N library). Leaving it stale makes them name the old library."""
    symtab = next((c for c in commands(data) if c['command'] == LC_SYMTAB), None)
    if symtab is None:
        return 0
    symoff, nsyms, stroff, _strsize = struct.unpack_from('<4I', data, symtab['offset'] + 8)
    changed = 0
    for i in range(nsyms):
        entry = symoff + 16 * i
        if entry + 16 > len(data):
            raise ValueError('LC_SYMTAB extends past the end of the file')
        strx, ntype, _nsect, desc, _value = struct.unpack_from('<IBBHQ', data, entry)
        if ntype & 0xE != 0:            # N_UNDF = 0 (nlist.h: N_TYPE mask is 0xE)
            continue
        stop = data.find(b'\0', stroff + strx)
        if stop < 0:
            raise ValueError('string table entry without a terminator')
        name = bytes(data[stroff + strx:stop]).decode('utf-8', 'replace')
        ordinal = (desc >> 8) & 0xFF
        wanted = targets.get((mi.SELF if ordinal == 0 else ordinal, name))
        if wanted is not None and 1 <= wanted <= 0xFD and wanted != ordinal:
            struct.pack_into('<H', data, entry + 6, (desc & 0x00FF) | (wanted << 8))
            changed += 1
    return changed


def verify(data, about, system, changes, adapter):
    """What is wrong after the change: changed imports that are not bound where they were sent, and strong imports the
    system cannot satisfy that were not moved. Both lists have to be empty."""
    entries = mi.classic_imports(data)
    after = {(e['libpath'], e['name']) for e in entries}
    sent = {(target, name) for (path, name), target in changes.items()}
    wrong = [(path, name) for (path, name), target in changes.items()
             if (target, name) not in after or (target != adapter and system.status(dict(libpath=target, name=name)) != 'ok')]
    still = sorted({(e['libpath'], e['name']) for e in entries
                    if e['libpath'] and e['libpath'] != adapter and (e['libpath'] == mi.SELF or e['libpath'].startswith(mi.SYSTEM))
                    and (e['libpath'], e['name']) not in sent
                    and not (e.get('libweak') and system.provides(e['libpath']) is None)
                    and system.status(e, about) != 'ok'})
    return wrong, still


def adapt(data, system, adapter):
    """The library's bytes with its imports sent where the system has them, what changed, and what is wrong after."""
    items = commands(data)
    info = next((c for c in items if c['command'] == mi.LC_DYLD_INFO_ONLY), None)
    if info is None:
        raise ValueError('library is not bound by LC_DYLD_INFO_ONLY')
    loads = [c for c in items if c['command'] in macho.DYLIB_CMDS]
    paths = [c['path'] for c in loads]
    about = mi.image(data)
    changes = plan(data, about, system, adapter)
    loading, weak = new_loading(loads, system, changes)
    targets = {(ordinal, name): loading.index(target) + 1
               for (path, name), target in changes.items()
               for ordinal in ([mi.SELF] if path == mi.SELF else [o for o, p in enumerate(paths, 1) if p == path])}
    bind, lazy = list(tokens(data, info['fields'][2], info['fields'][3])), list(tokens(data, info['fields'][6], info['fields'][7]))
    data = bytearray(data)
    apply_loads(data, loads, loading, weak)
    write_streams(data, items, write_again(bind, targets), write_again(lazy, targets))
    update_symtab_ordinals(data, targets)
    return data, changes, loading, weak, verify(data, about, system, changes, adapter)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--exports', type=Path, required=True, help='exports folder of the system to adapt to')
    parser.add_argument('--library', type=Path, required=True)
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--adapter', default='/usr/lib/libEncore15.dylib', help="install name of the port's stand-in library")
    parser.add_argument('--report', type=Path, help='write each changed import there: from, name, to')
    args = parser.parse_args()
    data = args.library.read_bytes()
    has_info = any(c['command'] == mi.LC_DYLD_INFO_ONLY for c in commands(data)) if mi.is_arm64(args.library) else False
    if not has_info or macho.has_chained_fixups(data):
        raise SystemExit('%s is not a thin arm64 Mach-O bound by LC_DYLD_INFO_ONLY' % args.library.name)
    system = mi.System(args.exports)
    original = [c['path'] for c in commands(data) if c['command'] in macho.DYLIB_CMDS]
    data, changes, loading, weak, (wrong, still) = adapt(bytearray(data), system, args.adapter)
    if wrong or still:              # checked before writing anything, so a failed run never leaves a signed bad file
        for path, name in wrong:
            print('NOT BINDED AS PLANNED  %s  %s' % (path, name), file=sys.stderr)
        for path, name in still:
            print('STILL MISSING  %s  %s' % (path, name), file=sys.stderr)
        sys.exit(1)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_bytes(data)
    subprocess.run(['codesign', '-f', '-s', '-', str(args.out)], check=True, capture_output=True)
    for path, count in sorted(Counter(changes.values()).items(), key=lambda pair: -pair[1]):
        print('%6d  %s' % (count, path))
    print('%d imports changed; %d load commands renamed, %d left loaded weakly: %s' % (
        len(changes), sum(1 for a, b in zip(original, loading) if a != b), len(weak), ', '.join(sorted(weak)) or '-'))
    print('checked: every changed import is bound where it was sent and found there')
    if args.report:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        args.report.write_text(''.join('%s\t%s\t%s\n' % (path, name, target) for (path, name), target in sorted(changes.items())))
        print('%d lines in %s' % (len(changes), args.report))


if __name__ == '__main__':
    main()
