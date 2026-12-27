"""Unit tests for ios15/tools/adapt_library.py on a handmade library.

Run: python3 -I -m unittest discover -s ios15/tests -p 'test_adapt_library.py' -v
"""
import contextlib
import importlib.util
import io
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from test_missing_imports import (BAR, FOO, LC_DYLD_INFO_ONLY, LC_LOAD_DYLIB, LC_LOAD_WEAK_DYLIB, LC_REEXPORT_DYLIB,
                                  bind, exports_folder, trie, uleb)

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'ios15' / 'tools' / 'adapt_library.py'
ADAPTER = '/usr/lib/libEncore15.dylib'
QUX = '/System/Library/Frameworks/Qux.framework/Qux'          # not on the system
NORF = '/System/Library/Frameworks/Norf.framework/Norf'       # not on the system
BAZ = '/System/Library/PrivateFrameworks/Baz.framework/Baz'   # on the system, passes nothing on
LC_SYMTAB = 0x2
SIGNATURE = b'SIGNATURE-BLOB' * 3


def load_module():
    spec = importlib.util.spec_from_file_location('adapt_library', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def library(libraries=(), streams=(), exported=(), signature=SIGNATURE, symtab=None):
    """A library as a linker leaves it: header and commands, then __LINKEDIT with (optional symbol table), the bind
    streams, an export trie, and the signature at the end. libraries: (command, install name). symtab: (name, lib ordinal, weak flag)."""
    streams = list(streams) + [b''] * (2 - min(2, len(streams)))
    trie_blob = trie(exported) if exported else b''
    commands = b''
    for command, name in libraries:
        size = (24 + len(name) + 1 + 7) // 8 * 8
        commands += struct.pack('<6I', command, size, 24, 0, 0, 0) + name.encode() + b'\0' * (size - 24 - len(name))
    extra = 24 if symtab is not None else 0
    ncmds = len(libraries) + 3 + (1 if symtab is not None else 0)
    payload_start = 32 + len(commands) + 72 + 48 + 16 + extra
    table, strings = b'', bytearray()
    if symtab is not None:
        rows = []
        for name, ordinal, weakref in symtab:
            rows.append((len(strings), ordinal, weakref))
            strings += name.encode() + b'\0'
        table = b''.join(struct.pack('<IBBHQ', off, 0, 0, (ordinal << 8) | weakref, 0) for off, ordinal, weakref in rows)
    sym_off = payload_start
    str_off = sym_off + len(table)
    bind_at = str_off + len(strings)
    lazy_at = bind_at + len(streams[0])
    trie_at = lazy_at + len(streams[1])
    signature_at = trie_at + len(trie_blob)
    end = signature_at + len(signature)
    commands += struct.pack('<II16sQQQQiiII', 0x19, 72, b'__LINKEDIT', 0x8000, (end - payload_start + 0x3FFF) // 0x4000 * 0x4000,
                            payload_start, end - payload_start, 1, 1, 0, 0)
    commands += struct.pack('<12I', LC_DYLD_INFO_ONLY, 48, 0, 0, bind_at, len(streams[0]), 0, 0, lazy_at, len(streams[1]),
                            trie_at, len(trie_blob))
    commands += struct.pack('<4I', 0x1D, 16, signature_at, len(signature))
    if symtab is not None:
        commands += struct.pack('<6I', LC_SYMTAB, 24, sym_off, len(symtab), str_off, len(strings))
    header = struct.pack('<8I', 0xFEEDFACF, 0x0100000C, 0, 6, ncmds, len(commands), 0, 0)
    return bytearray(header + commands + table + bytes(strings) + streams[0] + streams[1] + trie_blob + signature)


def imported(data, mod):
    """(name, library) of a library's imports, in order."""
    return [(e['name'], e['libpath']) for e in mod.mi.classic_imports(bytes(data))]


def layout(data, mod):
    """(first byte after __LINKEDIT, __LINKEDIT filesize and vmsize, where the signature is, the two streams)."""
    items = mod.commands(data)
    linkedit = next(c for c in items if 'linkedit' in c)
    vmsize, fileoff, filesize = linkedit['linkedit']
    fields = next(c for c in items if c['command'] == LC_DYLD_INFO_ONLY)['fields']
    signature = next(c for c in items if 'signature' in c)['signature']
    return fileoff, filesize, vmsize, signature, (fields[2], fields[3]), (fields[6], fields[7])


def descs(data, mod):
    """{symbol: n_desc} from LC_SYMTAB."""
    cmd = next(c for c in mod.commands(data) if c['command'] == LC_SYMTAB)
    symoff, nsyms, stroff, _ = struct.unpack_from('<4I', data, cmd['offset'] + 8)
    out = {}
    for i in range(nsyms):
        strx, _t, _s, desc, _v = struct.unpack_from('<IBBHQ', data, symoff + 16 * i)
        stop = data.index(b'\0', stroff + strx)
        out[bytes(data[stroff + strx:stop]).decode()] = desc
    return out


class AdaptTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.system = self.mod.mi.System(exports_folder(Path(self.temp.name)))
        self.SELF = self.mod.mi.SELF

    def test_an_import_nobody_has_goes_to_the_adapter_in_the_place_of_a_library_the_system_lacks(self):
        data = library(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_DYLIB, QUX)], streams=[bind(1, '_foo') + bind(2, '_qux')])
        out, changes, loading, weak, wrong = self.mod.adapt(data, self.system, ADAPTER)
        self.assertEqual(changes, {(QUX, '_qux'): ADAPTER})
        self.assertEqual((loading, weak, wrong), ([FOO, ADAPTER], set(), ([], [])))
        self.assertEqual(imported(out, self.mod), [('_foo', FOO), ('_qux', ADAPTER)])
        self.assertEqual([c['command'] for c in self.mod.commands(out) if c['command'] in self.mod.macho.DYLIB_CMDS],
                         [LC_LOAD_DYLIB, LC_LOAD_DYLIB])

    def test_a_name_another_library_of_the_system_has_goes_there(self):
        roomy = '/System/Library/PrivateFrameworks/Qux.framework/Qux'      # not on the system, and long enough for Baz
        data = library(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_DYLIB, roomy)], streams=[bind(1, '_foo') + bind(1, '_baz')])
        out, changes, loading, _weak, wrong = self.mod.adapt(data, self.system, ADAPTER)
        self.assertEqual(changes, {(FOO, '_baz'): BAZ})
        self.assertEqual(loading, [FOO, BAZ])
        self.assertEqual(imported(out, self.mod), [('_foo', FOO), ('_baz', BAZ)])
        self.assertEqual(wrong, ([], []))

    def test_an_import_bound_on_the_binary_is_left_when_a_library_it_passes_on_has_it(self):
        streams = [bind('self', '_bar') + bind('self', '_gone') + bind(1, '_foo')]
        data = library(libraries=[(LC_LOAD_DYLIB, FOO), (LC_REEXPORT_DYLIB, BAR), (LC_LOAD_DYLIB, QUX)], streams=streams)
        out, changes, loading, _weak, wrong = self.mod.adapt(data, self.system, ADAPTER)
        self.assertEqual(changes, {(self.SELF, '_gone'): ADAPTER})
        self.assertEqual(imported(out, self.mod), [('_bar', self.SELF), ('_gone', ADAPTER), ('_foo', FOO)])
        self.assertEqual(wrong, ([], []))

    def test_an_import_bound_on_the_binary_and_exported_by_it_is_left_alone(self):
        data = library(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[bind('self', '_mine')], exported=('_mine',))
        out, changes, _loading, _weak, wrong = self.mod.adapt(data, self.system, ADAPTER)
        self.assertEqual((changes, wrong), ({}, ([], [])))
        self.assertEqual(imported(out, self.mod), [('_mine', self.SELF)])

    def test_a_library_the_system_lacks_that_nothing_is_bound_on_is_loaded_weakly(self):
        data = library(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_DYLIB, QUX), (LC_LOAD_DYLIB, NORF)], streams=[bind(1, '_foo')])
        out, changes, loading, weak, wrong = self.mod.adapt(data, self.system, ADAPTER)
        self.assertEqual((changes, loading, weak, wrong), ({}, [FOO, QUX, NORF], {QUX, NORF}, ([], [])))
        self.assertEqual([c['command'] for c in self.mod.commands(out) if c['command'] in self.mod.macho.DYLIB_CMDS],
                         [LC_LOAD_DYLIB, LC_LOAD_WEAK_DYLIB, LC_LOAD_WEAK_DYLIB])
        self.assertEqual(len(out), len(data))

    def test_imports_of_an_absent_weakly_loaded_library_are_not_moved_or_reported(self):
        data = library(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_WEAK_DYLIB, QUX)], streams=[bind(1, '_foo') + bind(2, '_gone')])
        out, changes, loading, weak, wrong = self.mod.adapt(data, self.system, ADAPTER)
        self.assertEqual((changes, loading, weak, wrong), ({}, [FOO, QUX], {QUX}, ([], [])))
        self.assertEqual(imported(out, self.mod), [('_foo', FOO), ('_gone', QUX)])

    def test_without_room_for_a_wanted_library_it_says_so(self):
        short = '/System/Library/Q'          # 15 characters: no room for the adapter's name
        data = library(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_DYLIB, short)], streams=[bind(1, '_foo'), bind(2, '_gone')])
        with self.assertRaisesRegex(SystemExit, 'no load command of a library the system lacks has room for'):
            self.mod.adapt(data, self.system, ADAPTER)

    def test_a_flat_lookup_and_the_main_executable_are_left_alone(self):
        data = library(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[bind('flat', '_baz') + bind('main', '_apple') + bind(1, '_foo')])
        out, changes, _loading, _weak, wrong = self.mod.adapt(data, self.system, ADAPTER)
        self.assertEqual((changes, wrong), ({}, ([], [])))
        self.assertEqual(imported(out, self.mod), [('_baz', ''), ('_apple', None), ('_foo', FOO)])

    def test_grown_streams_go_before_the_signature_which_stays_at_the_end(self):
        data = library(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_DYLIB, QUX)],
                       streams=[bind(1, '_foo') + bind(1, '_gone') + bind(1, '_bar')])
        old = layout(data, self.mod)
        out, *_ = self.mod.adapt(data, self.system, ADAPTER)
        fileoff, filesize, vmsize, signature, (bind_off, bind_size), (lazy_off, _lazy_size) = layout(out, self.mod)
        self.assertEqual(fileoff + filesize, len(out))
        self.assertGreaterEqual(vmsize, filesize)
        self.assertEqual((signature[0], signature[1]), (len(out) - len(SIGNATURE), len(SIGNATURE)))
        self.assertEqual(bytes(out[-len(SIGNATURE):]), SIGNATURE)
        self.assertEqual(bind_off, (old[3][0] + 7) // 8 * 8)   # where the signature was, aligned
        self.assertEqual(bind_size, old[4][1] + 1)            # the ordinal set before the bind that moved
        self.assertGreaterEqual(lazy_off, bind_off + bind_size)
        self.assertEqual(imported(out, self.mod), [('_foo', FOO), ('_gone', ADAPTER), ('_bar', FOO)])

    def test_streams_that_fit_are_written_where_the_old_ones_were(self):
        data = library(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_DYLIB, QUX)], streams=[bind(1, '_foo') + bind(2, '_qux')])
        out, *_ = self.mod.adapt(data, self.system, ADAPTER)     # the adapter takes the place of the library: same ordinal
        self.assertEqual(len(out), len(data))
        self.assertEqual(layout(out, self.mod), layout(data, self.mod))

    def test_nothing_to_change_leaves_the_bytes_as_they_are(self):
        data = library(libraries=[(LC_LOAD_DYLIB, FOO)], streams=[bind(1, '_foo'), bind(1, '_bar')])
        out, changes, _loading, _weak, wrong = self.mod.adapt(data, self.system, ADAPTER)
        self.assertEqual((changes, wrong, out), ({}, ([], []), data))

    def test_verify_names_what_is_still_missing(self):
        data = library(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_DYLIB, QUX)], streams=[bind(1, '_foo') + bind(2, '_qux')])
        wrong, still = self.mod.verify(data, self.mod.mi.image(data), self.system, {(QUX, '_qux'): ADAPTER}, ADAPTER)
        self.assertEqual((wrong, still), ([(QUX, '_qux')], [(QUX, '_qux')]))

    def test_n_desc_of_moved_undefined_symbols_follows_them_and_keeps_flags(self):
        data = library(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_DYLIB, QUX)],
                       streams=[bind(1, '_foo') + bind(1, '_gone') + bind(2, '_qux')],
                       symtab=[('_foo', 1, 0), ('_gone', 1, 0x40), ('_qux', 2, 0), ('_defined_elsewhere', 3, 0)])
        out, changes, *_ = self.mod.adapt(data, self.system, ADAPTER)
        self.assertIn((FOO, '_gone'), changes)
        d = descs(out, self.mod)
        self.assertEqual((d['_foo'] >> 8) & 0xFF, 1)
        self.assertEqual(((d['_gone'] >> 8) & 0xFF, d['_gone'] & 0xFF), (2, 0x40))   # moved to ordinal 2, N_WEAK_REF kept
        self.assertEqual((d['_qux'] >> 8) & 0xFF, 2)
        self.assertEqual((d['_defined_elsewhere'] >> 8) & 0xFF, 3)                     # not moved: untouched

    def test_special_ordinal_bytes_of_set_ordinal(self):
        self.assertEqual(self.mod.set_ordinal(-1), b'\x3f')
        self.assertEqual(self.mod.set_ordinal(-2), b'\x3e')
        self.assertEqual(self.mod.set_ordinal(-3), b'\x3d')
        self.assertEqual(self.mod.set_ordinal(self.mod.mi.SELF), b'\x30')
        self.assertEqual(self.mod.set_ordinal(20), b'\x20\x14')
        for bad in (0, -5, 'x'):
            with self.assertRaises(ValueError):
                self.mod.set_ordinal(bad)


class WriteAgainTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def again(self, stream, targets):
        return self.mod.write_again(list(self.mod.tokens(stream, 0, len(stream))), targets)

    def test_the_library_is_set_before_a_bind_and_set_back_after_it(self):
        stream = bind(1, '_foo') + bind(1, '_gone') + bind(1, '_foo2')
        self.assertEqual(self.again(stream, {(1, '_gone'): 2}),
                         bind(1, '_foo') + b'\x11\x40_gone\0\x12\x90' + bind(1, '_foo2'))

    def test_binds_on_the_binary_are_set_on_an_ordinary_library_and_back(self):
        stream = bind('self', '_gone') + bind('self', '_mine')
        self.assertEqual(self.again(stream, {(self.mod.mi.SELF, '_gone'): 7}), b'\x30\x40_gone\0\x17\x90\x30\x40_mine\0\x90')

    def test_a_large_library_number_is_set_with_a_uleb(self):
        self.assertEqual(self.again(bind(1, '_gone'), {(1, '_gone'): 200}), b'\x11\x40_gone\0\x20\xc8\x01\x90')

    def test_binds_several_times_is_one_bind_to_move(self):
        stream = b'\x11' + b'\x40_gone\0' + b'\xc0' + uleb(3) + uleb(8)
        self.assertEqual(self.again(stream, {(1, '_gone'): 2}), b'\x11\x40_gone\0\x12\xc0' + uleb(3) + uleb(8))

    def test_done_forgets_the_library(self):
        stream = bind(1, '_gone') + b'\0' + bind(1, '_foo')
        self.assertEqual(self.again(stream, {(1, '_gone'): 2}), b'\x11\x40_gone\0\x12\x90\0\x11\x40_foo\0\x90')


class MainTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.exports = exports_folder(self.root)
        self.library = self.root / 'EncoreApps16.dylib'
        self.library.write_bytes(library(libraries=[(LC_LOAD_DYLIB, FOO), (LC_LOAD_DYLIB, QUX)], streams=[bind(1, '_foo') + bind(2, '_qux')]))
        self.out = self.root / 'out' / 'EncoreApps16.dylib'
        self.report = self.root / 'reports' / 'report.tsv'

    def run_main(self, *arguments):
        """(exit status or message of SystemExit, what was printed, how codesign was asked)"""
        argv, out = sys.argv, io.StringIO()
        sys.argv = ['adapt_library.py', *arguments]
        with mock.patch.object(self.mod.subprocess, 'run') as run:
            try:
                with contextlib.redirect_stdout(out):
                    self.mod.main()
                    code = 0
            except SystemExit as e:
                code = e.code
            finally:
                sys.argv = argv
        return code, out.getvalue(), run.call_args

    def test_writes_signs_reports_and_checks(self):
        code, out, signed = self.run_main('--exports', str(self.exports), '--library', str(self.library), '--out', str(self.out), '--report', str(self.report))
        self.assertEqual(code, 0)
        self.assertEqual(signed[0][0], ['codesign', '-f', '-s', '-', str(self.out)])
        self.assertEqual(imported(self.out.read_bytes(), self.mod), [('_foo', FOO), ('_qux', ADAPTER)])
        self.assertEqual(self.report.read_text(), '%s\t_qux\t%s\n' % (QUX, ADAPTER))
        self.assertIn('1 imports changed; 1 load commands renamed, 0 left loaded weakly: -', out)
        self.assertIn('checked: every changed import is bound where it was sent and found there', out)

    def test_a_library_bound_by_chained_fixups_is_refused(self):
        self.library.write_bytes(struct.pack('<8I', 0xFEEDFACF, 0x0100000C, 0, 6, 1, 16, 0, 0) + struct.pack('<4I', 0x80000034, 16, 48, 4) + b'\0' * 4)
        code, _out, signed = self.run_main('--exports', str(self.exports), '--library', str(self.library), '--out', str(self.out))
        self.assertEqual(code, 'EncoreApps16.dylib is not a thin arm64 Mach-O bound by LC_DYLD_INFO_ONLY')
        self.assertIsNone(signed)

    def test_a_library_without_lc_dyld_info_only_is_refused(self):
        self.library.write_bytes(struct.pack('<8I', 0xFEEDFACF, 0x0100000C, 0, 6, 1, 24, 0, 0) + struct.pack('<6I', 0xC, 24, 24, 0, 0, 0) + b'X.dylib\0')
        code, _out, signed = self.run_main('--exports', str(self.exports), '--library', str(self.library), '--out', str(self.out))
        self.assertEqual(code, 'EncoreApps16.dylib is not a thin arm64 Mach-O bound by LC_DYLD_INFO_ONLY')
        self.assertFalse(self.out.exists())

    def test_what_the_check_finds_is_reported_and_leaves_nothing_written(self):
        data = bytearray(self.library.read_bytes())
        unchecked = ([(FOO, '_gone')], [(QUX, '_qux')])
        arguments = ('--exports', str(self.exports), '--library', str(self.library), '--out', str(self.out), '--report', str(self.report))
        with mock.patch.object(self.mod, 'adapt', return_value=(data, {}, [FOO], set(), unchecked)):
            with contextlib.redirect_stderr(io.StringIO()) as err:
                code, _out, signed = self.run_main(*arguments)
        self.assertEqual(code, 1)
        self.assertIsNone(signed)
        self.assertFalse(self.out.exists())
        self.assertFalse(self.report.exists())
        self.assertEqual(err.getvalue(), 'NOT BINDED AS PLANNED  %s  _gone\nSTILL MISSING  %s  _qux\n' % (FOO, QUX))


if __name__ == '__main__':
    unittest.main()
