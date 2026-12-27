#!/usr/bin/env python3
"""Imports that an iOS cannot satisfy, by the library that would have to provide them.

  missing_imports.py --exports DIR BINARY... [--tsv FILE] [--top N] [--fail]

DIR is an exports folder made by fetch_exports.sh: libraries.json names every library of that system, and the .symbols
file of a library lists the names a load of it provides, including those it passes on from other libraries. BINARY is a
thin arm64 Mach-O: an app's executable, a framework of it, or one of ours. An import is missing when the library it names
is not in that folder (the system has no such library) or does not provide the name. dyld leaves a weak import that is
missing null; a strong one stops the binary at launch.

Both kinds of binding are read: chained fixups, and the bind opcodes of LC_DYLD_INFO (which a library has when it was
last linked with ld64). An import bound through the flat namespace, or on the weak definitions of the images loaded, is
looked for in every library of the system. One bound on the binary itself (dyld's "this image") is looked for as dyld
does: in what the binary exports, then in the libraries it passes names on from (LC_REEXPORT_DYLIB). One bound on the
main executable needs nothing from the system.

An import is weak, and may be left null, when its opcode or entry carries the weak-import flag, which is what dyld goes
by; when it is one of the two lookups above that may find nothing; or when the library it names is loaded weakly
(LC_LOAD_WEAK_DYLIB) and is not there. A library that is loaded weakly and is there has to provide the name like any other.

Names are printed as they are, mangled. To read them:

  cut -f6 report.tsv | sort -u | xcrun swift-demangle --compact

--fail makes the exit status 1 when a strong import is missing, for a check that must stay green.
"""
import argparse
import json
import struct
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts'))
import macho  # noqa: E402

SYSTEM = ('/System/', '/usr/lib/')
SELF = 'itself'                 # an import the binary binds on itself: dyld's special ordinal for it, or its own ordinal
LC_DYLD_INFO, LC_DYLD_INFO_ONLY, LC_DYLD_EXPORTS_TRIE = 0x22, 0x80000022, 0x80000033
MH_MAGIC_64, CPU_TYPE_ARM64 = 0xFEEDFACF, 0x0100000C
SYMBOL_FLAGS_WEAK_IMPORT = 0x1
BIND_MAIN, BIND_SPECIAL_FLAT, BIND_SPECIAL_WEAK = -1, -2, -3      # the last two are looked for in every loaded image


def kind(name):
    """What an import is, by its name: an ObjC class or metaclass, Swift, or C."""
    if name.startswith('_OBJC_CLASS_$_'):
        return 'objc-class'
    if name.startswith('_OBJC_METACLASS_$_'):
        return 'objc-meta'
    return 'swift' if name.startswith('_$s') else 'c'


def is_arm64(path):
    """Whether a file is a thin arm64 Mach-O: not a fat one, not one of another architecture."""
    with open(path, 'rb') as f:
        head = f.read(8)
    return len(head) == 8 and struct.unpack('<2I', head) == (MH_MAGIC_64, CPU_TYPE_ARM64)


def entry(name, libpath, weak=0, libweak=0):
    """An import as the parsers list it; libweak says its library is loaded weakly (LC_LOAD_WEAK_DYLIB)."""
    return dict(name=name, libpath=libpath, weak=weak, libweak=libweak,
                leaf=macho.lib_leaf(libpath) if libpath and libpath != SELF else None)


def loads(data):
    """(command, install name) of every dylib load command, in the order the ordinals count them."""
    ncmds, = struct.unpack_from('<I', data, 16)
    off, found = 32, []
    for _ in range(ncmds):
        command, size = struct.unpack_from('<II', data, off)
        if command in macho.DYLIB_CMDS:
            found.append((command, cstring(data, off + struct.unpack_from('<I', data, off + 8)[0])))
        off += size
    return found


def uleb(data, p):
    value = shift = 0
    while True:
        byte = data[p]
        p += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, p
        shift += 7


def cstring(data, p):
    return bytes(data[p:data.index(b'\0', p)]).decode('utf-8', 'replace')


def exported(data, trie):
    """The names in an export trie, the binary's own and those it passes on."""
    blob = bytes(data[trie[0]:trie[0] + trie[1]])
    names, stack, seen = set(), [(0, '')], set()
    while stack:
        node, prefix = stack.pop()
        if node in seen or node >= len(blob):
            raise ValueError('export trie at %#x is not one' % trie[0])
        seen.add(node)
        terminal, p = uleb(blob, node)
        if terminal:
            names.add(prefix)
            p += terminal
        count = blob[p]
        p += 1
        for _ in range(count):
            end = blob.index(b'\0', p)
            stack.append((uleb(blob, end + 1)[0], prefix + blob[p:end].decode('utf-8', 'replace')))
            p = uleb(blob, end + 1)[1]
    return names


def image(data):
    """What a binary says about itself: the libraries it passes names on from (LC_REEXPORT_DYLIB), and the names it
    exports (None when it has no export trie)."""
    ncmds, = struct.unpack_from('<I', data, 16)
    off, reexports, trie = 32, [], None
    for _ in range(ncmds):
        command, size = struct.unpack_from('<II', data, off)
        if command == macho.LC_REEXPORT_DYLIB:
            reexports.append(cstring(data, off + struct.unpack_from('<I', data, off + 8)[0]))
        elif trie is None and command in (LC_DYLD_INFO_ONLY, LC_DYLD_INFO, LC_DYLD_EXPORTS_TRIE):
            found = struct.unpack_from('<2I', data, off + (40 if command in (LC_DYLD_INFO_ONLY, LC_DYLD_INFO) else 8))
            trie = found if found[1] else None
        off += size
    return dict(reexports=reexports, exported=exported(data, trie) if trie else None)


def classic_imports(data):
    """The imports a binary binds with the opcodes of LC_DYLD_INFO, as chained ones are listed by macho.parse_imports.

    The weak-import flag of the opcode is what dyld goes by, not the symbol table. One import may be bound to several
    places and is listed once; it is weak only when every one of those binds is weak, since dyld stops at any strong
    one that cannot be satisfied."""
    ncmds, = struct.unpack_from('<I', data, 16)
    off, streams = 32, []
    for _ in range(ncmds):
        command, size = struct.unpack_from('<II', data, off)
        if command in (LC_DYLD_INFO_ONLY, LC_DYLD_INFO):
            _rebase, _rebase_size, bind, bind_size, _weak, _weak_size, lazy, lazy_size, _export, _export_size = \
                struct.unpack_from('<10I', data, off + 8)
            streams += [(bind, bind_size), (lazy, lazy_size)]
        off += size
    commands = loads(data)
    libraries = [name for _command, name in commands]
    if not streams and libraries:
        raise ValueError('links libraries but has neither chained fixups nor LC_DYLD_INFO')
    weakly = {name for command, name in commands if command == macho.LC_LOAD_WEAK_DYLIB}
    found, seen = [], {}
    for start, size in streams:
        if not start or not size:
            continue
        p, end, ordinal, name, flagged = start, start + size, 0, None, 0
        while p < end:
            code = data[p]
            p += 1
            family = code & 0xF0
            if code == 0x00:                                    # done
                ordinal, name = 0, None
            elif family == 0x10:                                 # library ordinal
                ordinal = code & 0xF
            elif family == 0x20:
                ordinal, p = uleb(data, p)
            elif family == 0x30:                                 # special ordinal: a signed four-bit number
                ordinal = SELF if code & 0xF == 0 else (code & 0xF) - 16
            elif family == 0x40:                                 # symbol name, with flags
                flagged = code & 0xF
                name = cstring(data, p)
                p += len(data[p:data.index(b'\0', p)]) + 1
            elif family in (0x50, 0x90, 0xB0):                   # type; bind
                pass
            elif family == 0x60:                                 # signed addend, of any length
                while data[p] & 0x80:
                    p += 1
                p += 1
            elif family in (0x70, 0x80):                         # segment and offset; address
                p = uleb(data, p)[1]
            elif family == 0xA0:                                 # bind and advance
                p = uleb(data, p)[1]
            elif family == 0xC0:                                 # bind several times
                p = uleb(data, p)[1]
                p = uleb(data, p)[1]
            else:
                raise ValueError('bind opcode 0x%02x' % code)
            if family >= 0x90 and name:
                if ordinal == SELF:
                    library = SELF                               # the binary itself
                elif ordinal == BIND_MAIN:
                    library = None                               # the executable that loaded it
                elif ordinal in (BIND_SPECIAL_FLAT, BIND_SPECIAL_WEAK):
                    library = ''
                elif isinstance(ordinal, int) and 1 <= ordinal <= len(libraries):
                    library = libraries[ordinal - 1]
                else:
                    raise ValueError('%s is bound from ordinal %s' % (name, ordinal))
                flag = int(bool(flagged & SYMBOL_FLAGS_WEAK_IMPORT or ordinal == BIND_SPECIAL_WEAK))
                if (library, name) in seen:
                    before = seen[library, name]
                    found[before]['weak'] &= flag
                else:
                    seen[library, name] = len(found)
                    found.append(entry(name, library, flag, int(library in weakly)))
    return found


def chained_imports(data):
    """The imports of chained fixups: '' for a lookup among the images loaded, None for the main executable, SELF for
    the binary itself. The library ordinal there is 0 for the binary, 1 to the number of its libraries for a library of
    it, then 0xFD for a lookup among the weak definitions loaded, 0xFE for the flat namespace and 0xFF for the main
    executable (dyld_info: <weak-def-coalesce>, <flat-namespace>, <main-executable>); the format with a 64-bit addend
    has the same numbers, and 0xFF00 more."""
    entries = macho.parse_imports(data)['entries']
    high = 0xFF00 if entries and entries[0]['fmt'] == 3 else 0
    weakly = {name for command, name in loads(data) if command == macho.LC_LOAD_WEAK_DYLIB}
    found, seen = [], {}
    for e in entries:
        ordinal = e['libord']
        if ordinal == 0:
            library = SELF
        elif ordinal == high + 0xFF:
            library = None
        elif ordinal in (high + 0xFE, high + 0xFD):
            library = ''
        elif e['libpath']:
            library = e['libpath']
        else:
            raise ValueError('%s is bound from ordinal %d' % (e['name'], ordinal))
        flag = int(bool(e['weak']) or ordinal == high + 0xFD)
        if (library, e['name']) in seen:
            found[seen[library, e['name']]]['weak'] &= flag
        else:
            seen[library, e['name']] = len(found)
            found.append(entry(e['name'], library, flag, int(library in weakly)))
    return found


class System:
    """The libraries of one iOS and the names each provides."""

    def __init__(self, folder):
        self.folder = Path(folder)
        self.libraries = json.loads((self.folder / 'libraries.json').read_text())
        self.provided = {}
        self.everywhere = None

    def provides(self, path):
        """The names a load of this install name provides, or None when the system has no such library."""
        if path not in self.provided:
            info = self.libraries.get(path)
            self.provided[path] = set((self.folder / info['file']).read_text().split('\n')) - {''} if info else None
        return self.provided[path]

    def somewhere(self):
        """Every name any library of the system provides."""
        if self.everywhere is None:
            self.everywhere = set()
            for info in self.libraries.values():
                self.everywhere |= set((self.folder / info['own_file']).read_text().split('\n'))
            self.everywhere.discard('')
        return self.everywhere

    def resolve(self, entry, binary=None):
        """(status, library) for an import: 'other' when no library of the system is asked, else 'no-library',
        'missing' or 'ok'. The library is where dyld looks for the name: the one the import names, or the one passing
        it on when the import is bound on the binary itself."""
        path, name = entry['libpath'], entry['name']
        if path is None:
            return 'other', ''
        if path == '':
            return ('ok' if name in self.somewhere() else 'missing'), ''
        if path == SELF:
            return self.through(name, binary)
        if not path.startswith(SYSTEM):
            return 'other', path
        names = self.provides(path)
        if names is None:
            return 'no-library', path
        return ('ok' if name in names else 'missing'), path

    def status(self, entry, binary=None):
        return self.resolve(entry, binary)[0]

    def through(self, name, binary):
        """An import bound on the binary itself: dyld looks in what the binary exports, then in what it passes on."""
        binary = binary or {}
        if name in (binary.get('exported') or ()):
            return 'ok', SELF
        absent = False
        for path in binary.get('reexports', ()):
            names = self.provides(path)
            if names is None:
                absent = True
            elif name in names:
                return 'ok', path
        return ('no-library' if absent else 'missing'), SELF


def rows(binary, entries, system, about=None):
    """One tuple per import: binary, status, weak, kind, library, name. What is bound on a library that is loaded
    weakly is weak only while that library is not there."""
    found = []
    for e in entries:
        status, library = system.resolve(e, about)
        found.append((str(binary), status, int(bool(e['weak'] or status == 'no-library' and e.get('libweak'))),
                      kind(e['name']), library or '', e['name']))
    return found


def imports(path):
    """The imports of a thin arm64 Mach-O and what it says about itself, by chained fixups or by LC_DYLD_INFO. A file
    that is not one has none; one whose imports cannot be read raises ValueError with the reason."""
    if not is_arm64(path):
        return [], {}
    data = Path(path).read_bytes()
    try:
        return (chained_imports(data) if macho.has_chained_fixups(data) else classic_imports(data)), image(data)
    except (ValueError, IndexError, struct.error) as e:
        raise ValueError('%s: %s' % (path.name, e))


def leaf(path):
    return path.rsplit('/', 1)[-1] if path else ('(every library)' if path == '' else '-')


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--exports', type=Path, required=True, help='exports folder of the system to check against')
    parser.add_argument('--tsv', type=Path, help='write every import there: binary, status, weak, kind, library, name')
    parser.add_argument('--top', type=int, default=30, help='libraries to list per binary')
    parser.add_argument('--fail', action='store_true', help='exit 1 when a strong import is missing, or a binary could not be read')
    parser.add_argument('binary', type=Path, nargs='+', help='thin arm64 Mach-O files, or folders to search')
    args = parser.parse_args()
    files = sorted({p for b in args.binary for p in ([b] if b.is_file() else b.rglob('*'))
                    if p.is_file() and is_arm64(p)})
    system = System(args.exports)
    everything, failed = [], False
    for path in files:
        try:
            entries, about = imports(path)
            found = rows(path.name, entries, system, about)
        except ValueError as e:
            print('imports not read: %s' % e, file=sys.stderr)
            failed = True
            continue
        if not found:
            continue
        everything += found
        counts = Counter((r[1], r[2]) for r in found)
        strong = counts['missing', 0] + counts['no-library', 0]
        weak = counts['missing', 1] + counts['no-library', 1]
        failed |= strong > 0
        print('%s: %d imports, %d ok, %d strong and %d weak missing, %d other' % (
            path.name, len(found), counts['ok', 0] + counts['ok', 1], strong, weak, counts['other', 0] + counts['other', 1]))
        by_library = Counter((leaf(r[4]), r[2], r[3]) for r in found if r[1] in ('missing', 'no-library'))
        for (library, is_weak, name_kind), count in by_library.most_common(args.top):
            print('  %-28s %-6s %-10s %5d' % (library, 'weak' if is_weak else 'STRONG', name_kind, count))
    if args.tsv:
        args.tsv.parent.mkdir(parents=True, exist_ok=True)
        args.tsv.write_text(''.join('%s\t%s\t%d\t%s\t%s\t%s\n' % r for r in everything))
        print('%d imports in %s' % (len(everything), args.tsv))
    if not files:
        print('no thin arm64 Mach-O among the arguments', file=sys.stderr)
    sys.exit(1 if args.fail and failed else 0)


if __name__ == '__main__':
    main()
