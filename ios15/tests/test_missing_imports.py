"""Unit tests for ios15/tools/missing_imports.py with a fake exports folder and handmade Mach-O files.

Run: python3 -I -m unittest discover -s ios15/tests -p 'test_missing_imports.py' -v
"""
import contextlib
import importlib.util
import io
import json
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'ios15' / 'tools' / 'missing_imports.py'

FOO = '/System/Library/Frameworks/Foo.framework/Foo'
BAR = '/usr/lib/swift/libswiftBar.dylib'
LC_LOAD_DYLIB, LC_ID_DYLIB, LC_SYMTAB, LC_DYLD_INFO_ONLY = 0xC, 0xD, 0x2, 0x80000022
LC_LOAD_WEAK_DYLIB, LC_REEXPORT_DYLIB, LC_DYLD_EXPORTS_TRIE = 0x80000018, 0x8000001F, 0x80000033


def load_module():
    spec = importlib.util.spec_from_file_location('missing_imports', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


QUX = '/System/Library/Frameworks/Qux.framework/Qux'      # not on the system


def entry(name, libpath, weak=0, libord=None, libweak=0, fmt=1):
    """An import as the parsers list it; libord is what chained fixups carry next to the library: its number, 0 for the
    binary itself, 0xFE for the flat namespace, 0xFF for the main executable."""
    if libord is None:
        libord = {None: 0xFF, '': 0xFE, 'itself': 0}.get(libpath, 1)
    return dict(name=name, libpath=libpath, weak=weak, leaf=None, libord=libord, libweak=libweak, fmt=fmt)


def exports_folder(parent):
    """Foo provides foo and passes bar on; libswiftBar provides bar only; a private library provides baz."""
    folder = parent / 'exports'
    folder.mkdir()
    (folder / 'foo.symbols').write_text('_foo\n_bar\n')
    (folder / 'bar.symbols').write_text('_bar\n')
    (folder / 'baz.symbols').write_text('_baz\n')
    private = '/System/Library/PrivateFrameworks/Baz.framework/Baz'
    libraries = {FOO: {'file': 'foo.symbols', 'own_file': 'foo.own.symbols', 'own_symbols': 1, 'reexports': [BAR], 'symbols': 2},
                BAR: {'file': 'bar.symbols', 'own_file': 'bar.own.symbols', 'own_symbols': 1, 'reexports': [], 'symbols': 1},
                private: {'file': 'baz.symbols', 'own_file': 'baz.own.symbols', 'own_symbols': 1, 'reexports': [], 'symbols': 1}}
    (folder / 'libraries.json').write_text(json.dumps(libraries))
    # What each library exports by itself, for lookups through the flat namespace.
    (folder / 'foo.own.symbols').write_text('_foo\n')
    (folder / 'bar.own.symbols').write_text('_bar\n')
    (folder / 'baz.own.symbols').write_text('_baz\n')
    return folder


def uleb(value):
    out = bytearray()
    while True:
        byte, value = value & 0x7F, value >> 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def uleb2(value):
    """The same in two bytes, so that a trie can be laid out in one pass."""
    return bytes([(value & 0x7F) | 0x80, (value >> 7) & 0x7F])


def trie(names):
    """An export trie that lists names: one node per character, each name ending in a node with flags and an address."""
    root = {}
    for name in names:
        node = root
        for character in name:
            node = node.setdefault(character, {})
        node[''] = True

    def write(node, start):
        """The node at `start` of the trie: its children follow it, and name their places from the start of the trie."""
        children = sorted((edge, child) for edge, child in node.items() if edge)
        head = uleb(2 if '' in node else 0) + (b'\x00\x00' if '' in node else b'') + bytes([len(children)])
        position = start + len(head) + sum(len(edge) + 3 for edge, _ in children)
        table, blobs = b'', []
        for edge, child in children:
            blob = write(child, position)
            table += edge.encode() + b'\0' + uleb2(position)
            position += len(blob)
            blobs.append(blob)
        return head + table + b''.join(blobs)
    return write(root, 0)


def bind(ordinal, name, weak=0):
    """Set the ordinal, name a symbol, bind it once. 'flat' looks the symbol up in every image, 'weak' does the same
    and takes nothing for an answer, 'self' binds it in the binary, 'main' takes it from the executable that loaded
    the binary. A special ordinal is a signed four-bit number."""
    if ordinal == 'flat':
        out = b'\x3e'
    elif ordinal == 'weak':
        out = b'\x3d'
    elif ordinal == 'self':
        out = b'\x30'
    elif ordinal == 'main':
        out = b'\x3f'
    elif 1 <= ordinal <= 15:
        out = bytes([0x10 | ordinal])
    else:
        out = b'\x21' + uleb(ordinal)
    return out + bytes([0x40 | weak]) + name.encode() + b'\0' + b'\x90'


def classic_macho(libraries=(), streams=(), symbols=(), exports=()):
    """A thin arm64 Mach-O whose imports are bound by LC_DYLD_INFO. libraries: (command, install name); streams: bind
    opcode bytes, the first bound at once and the second lazily; symbols: (name, weak) undefined symbols; exports: the
    names of its export trie."""
    table = b''.join(struct.pack('<IBBHQ', 0, 1, 0, 0x40 if weak else 0, 0) for _name, weak in symbols)
    strings = b''.join(name.encode() + b'\0' for name, _weak in symbols)
    streams = list(streams) + [b''] * (2 - min(2, len(streams)))
    # Offsets in the load commands count from the start of the file: header, then the commands, then this payload.
    trie_blob = trie(exports)
    payload = table + strings + b''.join(streams) + trie_blob
    base = 0
    for _ in range(2):                  # the second pass knows how long the commands are
        offset = base

        def keep(data):
            nonlocal offset
            start = offset
            offset += len(data)
            return start

        commands = b''
        for command, name in libraries:
            size = (24 + len(name) + 1 + 7) // 8 * 8
            commands += struct.pack('<6I', command, size, 24, 0, 0, 0) + name.encode() + b'\0' * (size - 24 - len(name))
        table_offset, strings_offset = keep(table), keep(strings)
        commands += struct.pack('<6I', LC_SYMTAB, 24, table_offset, len(symbols), strings_offset, len(strings))
        starts = [keep(data) for data in streams]
        trie_offset = keep(trie_blob)
        commands += struct.pack('<12I', LC_DYLD_INFO_ONLY, 48, 0, 0, starts[0], len(streams[0]), 0, 0, starts[1], len(streams[1]),
                                trie_offset, len(trie_blob))
        base = 32 + len(commands)
    header = struct.pack('<8I', 0xFEEDFACF, 0x0100000C, 0, 6, 2 + len(libraries), len(commands), 0, 0)
    return header + commands + payload


def chained_shell(libraries=(), exported=()):
    """A thin arm64 Mach-O with chained fixups and an export trie, for a parse_imports that is replaced. libraries:
    (command, install name); the trie comes first in the payload."""
    blob = trie(exported)
    commands = b''
    for command, name in libraries:
        size = (24 + len(name) + 1 + 7) // 8 * 8
        commands += struct.pack('<6I', command, size, 24, 0, 0, 0) + name.encode() + b'\0' * (size - 24 - len(name))
    count = len(commands)
    commands += struct.pack('<4I', 0x80000034, 16, 32 + count + 16 + 16, 4) + struct.pack('<4I', LC_DYLD_EXPORTS_TRIE, 16, 32 + count + 16 + 16 + 4, len(blob))
    header = struct.pack('<8I', 0xFEEDFACF, 0x0100000C, 0, 6, 2 + len(libraries), len(commands), 0, 0)
    return header + commands + b'\0' * 4 + blob


class KindTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def test_names_by_kind(self):
        k = self.mod.kind
        self.assertEqual(k('_OBJC_CLASS_$_NSIndexPath'), 'objc-class')
        self.assertEqual(k('_OBJC_METACLASS_$_NSIndexPath'), 'objc-meta')
        self.assertEqual(k('_$s10Foundation4UUIDV10foundationSayAEGvgZ'), 'swift')
        self.assertEqual(k('objc_msgSend'), 'c')


class ClassicImportTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def parse(self, data):
        return [(e['name'], e['libpath'], e['weak']) for e in self.mod.classic_imports(data)]

    def test_binds_by_ordinal_flag_flat_and_itself(self):
        stream = bind(1, '_foo') + bind(1, '_bar', weak=1) + bind('flat', '_flat') + bind('weak', '_weak') + b'\x30'
        stream += bind('self', '_own') + bind(1, '_foo') + b'\0'
        self.assertEqual(self.parse(classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[stream])), [
            ('_foo', FOO, 0), ('_bar', FOO, 1), ('_flat', '', 0), ('_weak', '', 1), ('_own', self.mod.SELF, 0)])

    def test_large_ordinal_is_a_uleb(self):
        data = classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)] * 16, streams=[bind(16, '_foo')])
        self.assertEqual(self.parse(data), [('_foo', FOO, 0)])

    def test_addresses_between_binds_are_skipped(self):
        stream = b'\x11' + b'\x71' + uleb(300) + bind(1, '_foo') + b'\x80' + uleb(7) + b'\x90'   # bound twice, listed once
        stream += b'\x40_foo2\0' + b'\xa0' + uleb(8) + bind(1, '_bar') + b'\xc0' + uleb(2) + uleb(4) + b'\0'
        stream += b'\x11' + b'\x51' + b'\x61\x7f' + bind(1, '_baz')                        # type and a signed addend
        self.assertEqual(self.parse(classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[stream])),
                         [('_foo', FOO, 0), ('_foo2', FOO, 0), ('_bar', FOO, 0), ('_baz', FOO, 0)])

    def test_a_symbol_of_the_main_executable_needs_no_library(self):
        data = classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[bind('main', '_apple'), bind(1, '_foo')])
        self.assertEqual(self.parse(data), [('_apple', None, 0), ('_foo', FOO, 0)])

    def test_a_bind_by_the_binary_s_own_ordinal_is_for_a_library_that_is_not_loaded(self):
        # LC_ID_DYLIB is not among the libraries an ordinal counts; dyld has a special ordinal for the binary itself.
        data = classic_macho(libraries=[(LC_ID_DYLIB, '/usr/lib/This.dylib'), (LC_LOAD_DYLIB, FOO)], streams=[bind('self', '_own'), bind(1, '_foo')])
        self.assertEqual(self.parse(data), [('_own', self.mod.SELF, 0), ('_foo', FOO, 0)])

    def test_a_library_that_is_loaded_weakly_is_noted_on_what_is_bound_on_it(self):
        data = classic_macho(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_WEAK_DYLIB, BAR)], streams=[bind(1, '_foo'), bind(2, '_bar')])
        self.assertEqual([(e['name'], e['libpath'], e['libweak']) for e in self.mod.classic_imports(data)],
                         [('_foo', FOO, 0), ('_bar', BAR, 1)])

    def test_a_special_ordinal_dyld_rejects_is_an_error(self):
        # 0x31 is minus fifteen as a signed four-bit number; linkers never write it.
        data = classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[b'\x31' + b'\x40_bad\0\x90'])
        with self.assertRaisesRegex(ValueError, '_bad is bound from ordinal -15'):
            self.parse(data)

    def test_a_signed_addend_of_several_bytes_is_skipped(self):
        data = classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[b'\x11\x61\xff\x7f' + bind(1, '_foo')])
        self.assertEqual(self.parse(data), [('_foo', FOO, 0)])

    def test_lc_dyld_info_with_and_without_only_is_read(self):
        data = bytearray(classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[bind(1, '_foo')]))
        pos = 32
        while True:
            command, size = struct.unpack_from('<II', data, pos)
            if command == LC_DYLD_INFO_ONLY:
                struct.pack_into('<I', data, pos, 0x22)       # LC_DYLD_INFO
                break
            pos += size
        self.assertEqual(self.parse(bytes(data)), [('_foo', FOO, 0)])

    def test_linking_libraries_without_chained_or_dyld_info_is_an_error(self):
        data = bytearray(classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[bind(1, '_foo')]))
        pos = 32
        while True:
            command, size = struct.unpack_from('<II', data, pos)
            if command == LC_DYLD_INFO_ONLY:
                struct.pack_into('<I', data, pos, 0x80000033)  # pretend the info command is something else
                break
            pos += size
        with self.assertRaisesRegex(ValueError, 'links libraries but has neither chained fixups nor LC_DYLD_INFO'):
            self.mod.imports(self.write_temp(data))

    def write_temp(self, data):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'no_info.dylib'
        path.write_bytes(data)
        return path

    def test_the_symbol_table_does_not_decide_what_is_weak(self):
        # dyld goes by the flag of the opcode, which is 0 here whatever the symbol table says.
        data = classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[bind(1, '_foo') + bind(1, '_gone')], symbols=[('_gone', True)])
        self.assertEqual(self.parse(data), [('_foo', FOO, 0), ('_gone', FOO, 0)])

    def test_a_name_bound_both_weakly_and_strongly_is_listed_once_and_strong(self):
        stream = b'\x11\x40_x\0\x91\x40_x\0\x90\x40_y\0\x90'       # _x bound weakly at 8 then strongly at 16
        data = classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[stream + b'\x40_x\0\x91'])
        self.assertEqual(self.parse(data), [('_x', FOO, 0), ('_y', FOO, 0)])
        stream = b'\x11\x40_x\0\x90\x40_x\0\x91'                     # strong first, weak second: still strong
        self.assertEqual(self.parse(classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[stream])), [('_x', FOO, 0)])

    def test_the_lazily_bound_stream_is_read_too(self):
        data = classic_macho(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_DYLIB, BAR)],
                             streams=[bind(1, '_foo') + b'\0', bind(2, '_bar') + b'\0'])
        self.assertEqual(self.parse(data), [('_foo', FOO, 0), ('_bar', BAR, 0)])

    def test_an_ordinal_without_a_library_is_an_error(self):
        with self.assertRaises(ValueError):
            self.parse(classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[bind(3, '_foo')]))


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def test_what_a_library_says_about_itself(self):
        data = classic_macho(libraries=[(LC_LOAD_DYLIB, FOO), (LC_REEXPORT_DYLIB, BAR)], exports=('_mine', '_mine2'))
        self.assertEqual(self.mod.image(data), dict(reexports=[BAR], exported={'_mine', '_mine2'}))

    def test_a_file_without_load_commands_neither_passes_names_on_nor_exports(self):
        self.assertEqual(self.mod.image(b'\xcf\xfa\xed\xfe' + b'\0' * 32), dict(reexports=[], exported=None))

    def test_chained_fixups_name_their_exports_by_their_own_load_command(self):
        data = chained_shell(exported=('_mine',))
        self.assertEqual(self.mod.image(data)['exported'], {'_mine'})

    def test_a_trie_that_loops_is_refused(self):
        looping = struct.pack('<8I', 0xFEEDFACF, 0x0100000C, 0, 6, 1, 16, 0, 0) + struct.pack('<4I', LC_DYLD_EXPORTS_TRIE, 16, 48, 5) + b'\x00\x01a\x00\x00'
        with self.assertRaisesRegex(ValueError, 'export trie at 0x30 is not one'):
            self.mod.image(looping)


class SystemTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = exports_folder(Path(self.temp.name))
        self.system = self.mod.System(self.folder)
        self.s = self.system.status

    def test_provides_includes_names_passed_on(self):
        self.assertEqual(self.system.provides(FOO), {'_foo', '_bar'})
        self.assertEqual(self.system.provides(BAR), {'_bar'})

    def test_library_the_system_lacks_provides_nothing(self):
        self.assertIsNone(self.system.provides('/System/Library/Frameworks/Qux.framework/Qux'))

    def test_status(self):
        self.assertEqual(self.s(entry('_foo', FOO)), 'ok')
        self.assertEqual(self.s(entry('_bar', FOO)), 'ok')            # passed on by Foo
        self.assertEqual(self.s(entry('_gone', FOO)), 'missing')
        self.assertEqual(self.s(entry('_anything', '/System/Library/Frameworks/Qux.framework/Qux')), 'no-library')
        self.assertEqual(self.s(entry('_x', None)), 'other')
        self.assertEqual(self.s(entry('_x', '@rpath/Embedded.framework/Embedded')), 'other')

    def test_a_flat_lookup_is_answered_by_every_library(self):
        self.assertEqual(self.s(entry('_baz', '')), 'ok')             # only the private library has it
        self.assertEqual(self.s(entry('_gone', '')), 'missing')

    def test_an_import_bound_on_the_binary_is_looked_for_as_dyld_does(self):
        mine = dict(reexports=[BAR], exported={'_mine'})
        self.assertEqual(self.system.resolve(entry('_mine', self.mod.SELF), mine), ('ok', self.mod.SELF))
        self.assertEqual(self.system.resolve(entry('_bar', self.mod.SELF), mine), ('ok', BAR))        # passed on by the binary
        self.assertEqual(self.system.resolve(entry('_gone', self.mod.SELF), mine), ('missing', self.mod.SELF))
        passing = dict(reexports=['/System/Library/Frameworks/Qux.framework/Qux'], exported=set())
        self.assertEqual(self.system.resolve(entry('_gone', self.mod.SELF), passing), ('no-library', self.mod.SELF))

    def test_provided_names_are_read_once(self):
        self.assertEqual(self.system.provides(FOO), {'_foo', '_bar'})
        (self.folder / 'foo.symbols').write_text('_changed\n')
        self.assertEqual(self.system.provides(FOO), {'_foo', '_bar'})


class RowsTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.system = self.mod.System(exports_folder(Path(self.temp.name)))

    def test_rows_carry_status_weak_kind_library_and_name(self):
        qux = '/System/Library/Frameworks/Qux.framework/Qux'
        found = self.mod.rows('App', [entry('_foo', FOO), entry('_gone', FOO), entry('_$sGone', BAR, weak=1),
                                      entry('_x', None), entry('_OBJC_CLASS_$_Nope', qux), entry('_flat', '')], self.system)
        self.assertEqual(found, [
            ('App', 'ok', 0, 'c', FOO, '_foo'),
            ('App', 'missing', 0, 'c', FOO, '_gone'),
            ('App', 'missing', 1, 'swift', BAR, '_$sGone'),
            ('App', 'other', 0, 'c', '', '_x'),
            ('App', 'no-library', 0, 'objc-class', qux, '_OBJC_CLASS_$_Nope'),
            ('App', 'missing', 0, 'c', '', '_flat'),
        ])

    def test_an_import_bound_on_the_binary_names_the_library_that_passes_it_on(self):
        about = dict(reexports=[BAR], exported={'_mine'})
        found = self.mod.rows('App', [entry('_mine', self.mod.SELF), entry('_bar', self.mod.SELF), entry('_gone', self.mod.SELF)],
                              self.system, about)
        self.assertEqual([(r[1], r[4], r[5]) for r in found], [
            ('ok', self.mod.SELF, '_mine'), ('ok', BAR, '_bar'), ('missing', self.mod.SELF, '_gone')])

    def test_what_is_bound_on_a_library_loaded_weakly_is_strong_once_it_is_there(self):
        found = self.mod.rows('App', [entry('_gone', BAR, libweak=1), entry('_qux', QUX, libweak=1), entry('_qux', QUX)], self.system)
        self.assertEqual([(r[1], r[2], r[5]) for r in found], [('missing', 0, '_gone'), ('no-library', 1, '_qux'), ('no-library', 0, '_qux')])


class ImportsTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.system = self.mod.System(exports_folder(self.root))

    def write(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_a_file_that_is_not_a_thin_arm64_macho_has_no_imports(self):
        self.assertEqual(self.mod.imports(self.write('text.bin', b'not a mach-o at all')), ([], {}))
        self.assertEqual(self.mod.imports(self.write('fat.bin', b'\xca\xfe\xba\xbe\x00\x00\x00\x00')), ([], {}))
        self.assertEqual(self.mod.imports(self.write('x86.bin', struct.pack('<2I', 0xFEEDFACF, 0x01000007) + b'\0' * 24)), ([], {}))

    def chained(self, libraries, entries):
        """The imports of a file with chained fixups that macho.parse_imports would list as entries."""
        path = self.write('chained.dylib', chained_shell(libraries=libraries, exported=('_mine',)))
        with mock.patch.object(self.mod.macho, 'parse_imports', lambda d: {'entries': entries}):
            return self.mod.imports(path)

    def test_chained_fixups_special_ordinals_are_what_dyld_names_them(self):
        found, about = self.chained([(LC_LOAD_DYLIB, FOO)], [
            entry('_foo', FOO), entry('_flat', None, libord=0xFE), entry('_coalesced', None, libord=0xFD),
            entry('_apple', None, libord=0xFF), entry('_mine', None, libord=0), entry('_gone', None, libord=0)])
        self.assertEqual([(e['name'], e['libpath'], e['weak']) for e in found], [
            ('_foo', FOO, 0), ('_flat', '', 0), ('_coalesced', '', 1), ('_apple', None, 0),
            ('_mine', self.mod.SELF, 0), ('_gone', self.mod.SELF, 0)])
        self.assertEqual([(r[1], r[2], r[5]) for r in self.mod.rows('App', found, self.system, about)], [
            ('ok', 0, '_foo'), ('missing', 0, '_flat'), ('missing', 1, '_coalesced'), ('other', 0, '_apple'),
            ('ok', 0, '_mine'), ('missing', 0, '_gone')])

    def test_the_same_ordinals_with_a_64_bit_addend_are_wider(self):
        found, _ = self.chained([(LC_LOAD_DYLIB, FOO)], [
            entry('_flat', None, libord=0xFFFE, fmt=3), entry('_coalesced', None, libord=0xFFFD, fmt=3),
            entry('_apple', None, libord=0xFFFF, fmt=3), entry('_mine', None, libord=0, fmt=3)])
        self.assertEqual([(e['name'], e['libpath'], e['weak']) for e in found], [
            ('_flat', '', 0), ('_coalesced', '', 1), ('_apple', None, 0), ('_mine', self.mod.SELF, 0)])

    def test_an_ordinal_dyld_has_no_name_for_cannot_be_read(self):
        with self.assertRaisesRegex(ValueError, 'chained.dylib: _x is bound from ordinal 252'):
            self.chained([(LC_LOAD_DYLIB, FOO)], [entry('_x', None, libord=0xFC)])

    def test_what_is_bound_on_a_library_loaded_weakly_is_weak_while_it_is_not_there(self):
        found, _ = self.chained([(LC_LOAD_DYLIB, FOO), (LC_LOAD_WEAK_DYLIB, QUX)], [entry('_foo', FOO), entry('_qux', QUX, libord=2)])
        self.assertEqual([(e['name'], e['weak'], e['libweak']) for e in found], [('_foo', 0, 0), ('_qux', 0, 1)])
        self.assertEqual([(r[1], r[2]) for r in self.mod.rows('App', found, self.system)], [('ok', 0), ('no-library', 1)])

    def test_chained_entries_naming_one_import_are_listed_once_and_strong_if_any_is_strong(self):
        found, _ = self.chained([(LC_LOAD_DYLIB, FOO)],
                                [entry('_x', FOO, weak=1), entry('_x', FOO, weak=0), entry('_x', FOO, weak=1), entry('_x', BAR, weak=1)])
        self.assertEqual([(e['name'], e['libpath'], e['weak']) for e in found], [('_x', FOO, 0), ('_x', BAR, 1)])

    def test_a_macho_that_says_nothing_about_imports_has_none(self):
        plain = struct.pack('<2I', 0xFEEDFACF, 0x0100000C) + b'\0' * 24
        self.assertEqual(self.mod.imports(self.write('plain', plain)), ([], dict(reexports=[], exported=None)))

    def test_a_macho_bound_by_dyld_info(self):
        data = classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[bind(1, '_foo')])
        self.assertEqual([e['name'] for e in self.mod.imports(self.write('classic.dylib', data))[0]], ['_foo'])

    def test_an_import_that_cannot_be_read_says_why(self):
        data = classic_macho(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[b'\xf0\x90'])   # an opcode that does not exist
        with self.assertRaisesRegex(ValueError, 'broken.dylib: bind opcode 0xf0'):
            self.mod.imports(self.write('broken.dylib', data))


class MainTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.exports = exports_folder(self.root)
        self.binary = self.root / 'App'
        self.binary.write_bytes(chained_shell())
        self.tsv = self.root / 'report.tsv'

    def run_main(self, *arguments, entries=None, unreadable=None):
        argv = sys.argv
        sys.argv = ['missing_imports.py', *arguments]
        out, err = io.StringIO(), io.StringIO()
        entries = [entry('_foo', FOO), entry('_gone', FOO), entry('_$sGone', BAR, weak=1), entry('_x', None)] if entries is None else entries

        def parse(data):
            if unreadable:
                raise ValueError('bind opcode 0xf0')
            return {'entries': entries}
        with mock.patch.object(self.mod.macho, 'parse_imports', parse):
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.mod.main()
                    code = 0
            except SystemExit as e:
                code = e.code
            finally:
                sys.argv = argv
        return code, out.getvalue(), err.getvalue()

    def test_report_and_exit_zero_without_fail(self):
        code, out, _ = self.run_main('--exports', str(self.exports), '--tsv', str(self.tsv), str(self.binary))
        self.assertEqual(code, 0)
        lines = [' '.join(line.split()) for line in out.splitlines()]
        self.assertEqual(lines[:3], ['App: 4 imports, 1 ok, 1 strong and 1 weak missing, 1 other', 'Foo STRONG c 1', 'libswiftBar.dylib weak swift 1'])
        self.assertEqual(self.tsv.read_text().splitlines()[-1], 'App\tother\t0\tc\t\t_x')

    def test_fail_exits_one_only_for_a_strong_import(self):
        arguments = ('--exports', str(self.exports), '--fail', str(self.binary))
        self.assertEqual(self.run_main(*arguments)[0], 1)
        weak_only = [entry('_foo', FOO), entry('_$sGone', BAR, weak=1)]
        self.assertEqual(self.run_main(*arguments, entries=weak_only)[0], 0)

    def test_tsv_parent_directories_are_created(self):
        nested = self.root / 'reports' / 'nested' / 'report.tsv'
        code, _out, _err = self.run_main('--exports', str(self.exports), '--tsv', str(nested), str(self.binary))
        self.assertEqual(code, 0)
        self.assertEqual(len(nested.read_text().splitlines()), 4)

    def test_a_folder_is_searched_and_other_files_are_skipped(self):
        (self.root / 'notes.txt').write_text('x')
        code, _, _ = self.run_main('--exports', str(self.exports), '--tsv', str(self.tsv), str(self.root))
        self.assertEqual(code, 0)
        self.assertEqual(self.tsv.read_text().count('App\t'), 4)

    def test_nothing_to_check_says_so_and_does_not_fail(self):
        code, out, err = self.run_main('--exports', str(self.exports), '--fail', str(self.root / 'exports'))
        self.assertEqual((code, out), (0, ''))
        self.assertIn('no thin arm64 Mach-O', err)

    def test_a_binary_that_cannot_be_read_is_reported_and_fails(self):
        code, _, err = self.run_main('--exports', str(self.exports), '--fail', str(self.binary), unreadable=True)
        self.assertEqual(code, 1)
        self.assertIn('imports not read: App: bind opcode 0xf0', err)


if __name__ == '__main__':
    unittest.main()
