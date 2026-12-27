"""Unit tests for ios15/tools/ipa_gaps.py using synthetic IPAs, fat Mach-Os and internal frameworks.

Run: python3 -I -m unittest discover -s ios15/tests -p 'test_ipa_gaps.py' -v
"""
import contextlib
import importlib.util
import io
import json
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from test_missing_imports import FOO, LC_DYLD_INFO_ONLY, LC_LOAD_DYLIB, bind, classic_macho, exports_folder, trie

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'ios15/tools/ipa_gaps.py'
ENCORE_FAKE = '/usr/lib/EncoreApps16.dylib'
LC_REEXPORT_DYLIB = 0x8000001F
LC_RPATH = 0x8000001C


def load_module():
    spec = importlib.util.spec_from_file_location('ipa_gaps', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fat_macho(arch_slices):
    """arch_slices: [(cputype, subtype, bytes)] -> fat Mach-O header + arch records + 0x4000-aligned bodies."""
    chunks, header = [], bytearray(struct.pack('>II', 0xCAFEBABE, len(arch_slices)))
    pos = 8 + 20 * len(arch_slices)
    for cputype, subtype, data in arch_slices:
        pos = (pos + 0x3FFF) // 0x4000 * 0x4000
        header += struct.pack('>5I', cputype, subtype, pos, len(data), 14)
        chunks.append((pos, data))
        pos += len(data)
    total = bytearray(header)
    for start, data in chunks:
        while len(total) < start:
            total.append(0)
        total += data
    return bytes(total)


def lc_str_cmd(command, path):
    raw = path.encode() + b'\0'
    size = (24 + len(raw) + 7) // 8 * 8
    return struct.pack('<6I', command, size, 24, 0, 0, 0) + raw + b'\0' * (size - 24 - len(raw))


def build_macho(load_cmds, stream_bytes, exports=()):
    """Thin arm64 Mach-O with exact two-pass offsets. load_cmds: raw load-command bytes (dylib/rpath commands, NOT
    LC_DYLD_INFO_ONLY/LC_SYMTAB, which are added here). stream_bytes: classic bind opcodes. exports: names."""
    trie_blob = trie(exports) if exports else b''
    stream = stream_bytes + b'\0'
    fixed_cmds_size = 24 + 48
    commands_size = sum(len(c) for c in load_cmds) + fixed_cmds_size
    payload_start = 32 + commands_size
    symoff = payload_start
    strings = b'\0'
    stroff = symoff
    bind_off = stroff + len(strings)
    trie_off = bind_off + len(stream)
    commands = b''.join(load_cmds) + struct.pack('<6I', 0x2, 24, symoff, 0, stroff, len(strings))
    commands += struct.pack('<12I', LC_DYLD_INFO_ONLY, 48, 0, 0, bind_off, len(stream), 0, 0, 0, 0, trie_off, len(trie_blob))
    ncmds = len(load_cmds) + 2
    header = struct.pack('<8I', 0xFEEDFACF, 0x0100000C, 0, 6, ncmds, len(commands), 0, 0)
    return header + commands + strings + stream + trie_blob


def dylib_with_loads(load_paths, bind_list, exports=(), id_name='@rpath/Foo.framework/Foo'):
    cmds = [lc_str_cmd(0xD, id_name)] + [lc_str_cmd(LC_LOAD_DYLIB, p) for p in load_paths]
    stream = b''.join(bind(o, n) for o, n in bind_list)
    return build_macho(cmds, stream, exports)


def zip_app(app_dir, ipa_path):
    with zipfile.ZipFile(ipa_path, 'w') as z:
        for f in sorted(app_dir.rglob('*')):
            if f.is_file():
                z.write(f, 'Payload/' + app_dir.name + '/' + f.relative_to(app_dir).as_posix())


class ThinAndFatTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def test_thin_and_fat_slices(self):
        arm = dylib_with_loads(['/System/Library/Frameworks/Foo.framework/Foo'], [(1, '_foo')], id_name='@rpath/App')
        x86 = struct.pack('<8I', 0xFEEDFACF, 0x01000007, 0, 2, 0, 0, 0, 0)
        self.assertEqual(self.mod.thin_arm64(arm), arm)
        self.assertIsNone(self.mod.thin_arm64(x86))
        fat = fat_macho([(0x01000007, 3, x86), (0x0100000C, 0, arm)])
        self.assertEqual(self.mod.thin_arm64(fat), arm)
        arm64e = bytearray(dylib_with_loads([], [], id_name='@rpath/Other'))
        struct.pack_into('<I', arm64e, 8, 0x80000002)
        fat2 = fat_macho([(0x0100000C, 0, arm), (0x0100000C, 0x80000002, bytes(arm64e))])
        self.assertEqual(self.mod.thin_arm64(fat2, prefer='arm64'), arm)
        self.assertEqual(self.mod.thin_arm64(fat2, prefer='arm64e'), bytes(arm64e))


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.exports = exports_folder(self.root)
        load_paths = [FOO, '@rpath/MyKit.framework/MyKit', '/System/Library/Frameworks/Charts.framework/Charts']
        streams = b''.join([bind(1, '_foo'), bind(2, '_internal_sym'), bind(1, '_enc'), bind(1, '_gone'), bind('weak', '_weakflat')])
        cmds = [lc_str_cmd(0xD, '@rpath/Demo')] + [lc_str_cmd(LC_LOAD_DYLIB, p) for p in load_paths]
        self.app = self.root / 'Demo.app'
        (self.app / 'Frameworks' / 'MyKit.framework').mkdir(parents=True)
        (self.app / 'Demo').write_bytes(build_macho(cmds, streams))
        kit = build_macho([lc_str_cmd(0xD, '@rpath/MyKit.framework/MyKit')], b'', exports=('_internal_sym',))
        (self.app / 'Frameworks' / 'MyKit.framework' / 'MyKit').write_bytes(kit)
        self.encore = self.root / 'EncoreApps16.dylib'
        self.encore.write_bytes(dylib_with_loads([], [], exports=('_enc',), id_name=ENCORE_FAKE))

    def test_classify_and_scan_on_app_bundle(self):
        system = self.mod.mi.System(self.exports)
        encore_exports = self.mod.exports_of_library(self.encore)
        bundles, closables, skipped = self.mod.collect_inputs([self.app])
        self.assertEqual((closables, skipped), ([], []))
        self.assertEqual(len(bundles), 1)
        rows = self.mod.scan_bundle(bundles[0], system, encore_exports, set())
        main_rows = {r[6]: r[2] for r in rows if r[1] == 'Demo'}
        self.assertEqual(main_rows['_foo'], 'system')
        self.assertEqual(main_rows['_internal_sym'], 'bundled')
        self.assertEqual(main_rows['_enc'], 'encore')
        self.assertEqual(main_rows['_gone'], 'unmet')
        self.assertEqual(main_rows['_weakflat'], 'weak-null')

    def test_ipa_zip_end_to_end_and_fail_exit(self):
        ipa = self.root / 'Demo.ipa'
        zip_app(self.app, ipa)
        tsv = self.root / 'out' / 'gaps.tsv'
        js = self.root / 'out' / 'gaps.json'
        argv = sys.argv
        try:
            for fail_flag, expected_rc in ((False, 0), (True, 1)):
                sys.argv = ['ipa_gaps.py', '--exports15', str(self.exports), '--encore', str(self.encore),
                            '--tsv', str(tsv), '--json', str(js)] + (['--fail'] if fail_flag else []) + [str(ipa)]
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    try:
                        self.mod.main()
                        code = 0
                    except SystemExit as e:
                        code = e.code
                self.assertEqual(code, expected_rc)
                self.assertIn('unmet 1', out.getvalue())
            summary = json.loads(js.read_text())
            key = [k for k in summary if k.endswith('Demo.app')][0]
            self.assertEqual(summary[key]['bundled'], 1)
            self.assertEqual(summary[key]['unmet'], 1)
        finally:
            sys.argv = argv


class DirectoryVsIpaAndReexportsTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.exports = exports_folder(self.root)
        self.system = self.mod.mi.System(self.exports)
        self.encore = self.root / 'EncoreApps16.dylib'
        self.encore.write_bytes(dylib_with_loads([], [], exports=('_enc_unused',), id_name=ENCORE_FAKE))
        self.encore_exports = self.mod.exports_of_library(self.encore)

    def make_ambiguous_bundle(self, folder_name):
        """An app where LC_ID_DYLIB does NOT match load paths (so by_install cannot rescue), two same-leaf Kit
        frameworks (so leaf fallback is ambiguous), and resolution relies on @executable_path and @rpath+LC_RPATH."""
        app = self.root / folder_name
        for sub in ('Frameworks/A.framework', 'Frameworks/B.framework', 'Helpers'):
            (app / sub).mkdir(parents=True)
        load_paths = ['@executable_path/Frameworks/B.framework/Kit', '@rpath/B.framework/Kit',
                      '@executable_path/Helpers/HelperTool']
        cmds = ([lc_str_cmd(0xD, 'MainID')] + [lc_str_cmd(LC_LOAD_DYLIB, p) for p in load_paths]
                + [lc_str_cmd(LC_RPATH, '@executable_path/Frameworks')])
        streams = b''.join([bind(1, '_symB'), bind(2, '_symOnlyB'), bind(3, '_helperSym')])
        (app / 'Demo').write_bytes(build_macho(cmds, streams))
        (app / 'Frameworks/A.framework/Kit').write_bytes(
            build_macho([lc_str_cmd(0xD, 'KitCustomIDA')], b'', exports=('_symA',)))
        (app / 'Frameworks/B.framework/Kit').write_bytes(
            build_macho([lc_str_cmd(0xD, 'KitCustomIDB')], b'', exports=('_symB', '_symOnlyB')))
        (app / 'Helpers/HelperTool').write_bytes(
            build_macho([lc_str_cmd(0xD, 'HelperCustomID')], b'', exports=('_helperSym',)))
        return app

    def categories_for_main(self, input_path):
        bundles, closables, skipped = self.mod.collect_inputs([input_path])
        self.assertFalse(skipped)
        found = {}
        try:
            for b in bundles:
                for r in self.mod.scan_bundle(b, self.system, self.encore_exports, set()):
                    if r[1].endswith('/Demo') or r[1] == 'Demo':
                        found[r[6]] = r[2]
        finally:
            for z in closables:
                z.close()
        return found

    def test_directory_and_ipa_agree_on_executable_and_rpath_resolution(self):
        app = self.make_ambiguous_bundle('Resolve.app')
        ipa = self.root / 'Resolve.ipa'
        zip_app(app, ipa)
        expected = {'_symB': 'bundled', '_symOnlyB': 'bundled', '_helperSym': 'bundled'}
        self.assertEqual(self.categories_for_main(app), expected)
        self.assertEqual(self.categories_for_main(ipa), expected)
        # And main() --fail must exit 0 on the .app directory (no false unmet)
        argv = sys.argv
        try:
            sys.argv = ['ipa_gaps.py', '--exports15', str(self.exports), '--encore', str(self.encore), '--fail', str(app)]
            with contextlib.redirect_stdout(io.StringIO()):
                try:
                    self.mod.main()
                    code = 0
                except SystemExit as e:
                    code = e.code
        finally:
            sys.argv = argv
        self.assertEqual(code, 0)

    def test_root_of_values(self):
        self.assertEqual(self.mod.root_of('Demo'), '')
        self.assertEqual(self.mod.root_of('Frameworks/B.framework/Kit'), '')
        self.assertEqual(self.mod.root_of('Payload/Demo.app/Demo'), 'Payload/Demo.app')
        self.assertEqual(self.mod.root_of('Payload/Demo.app/PlugIns/E.appex/E'), 'Payload/Demo.app/PlugIns/E.appex')
        self.assertEqual(self.mod.root_of('PlugIns/E.appex/E'), 'PlugIns/E.appex')

    def test_reexport_cycle_complete_in_both_query_orders(self):
        member_objs = {}
        specs = [
            ('A.framework/A', ('_a',), ('@rpath/B.framework/B', '@rpath/C.framework/C')),
            ('B.framework/B', ('_b',), ('@rpath/A.framework/A',)),
            ('C.framework/C', ('_c',), ()),
        ]
        for path, exports, reexports in specs:
            cmds = [lc_str_cmd(0xD, '@rpath/' + path)] + [lc_str_cmd(LC_REEXPORT_DYLIB, r) for r in reexports]
            blob = build_macho(cmds, b'', exports)
            p = self.root / 'cycle' / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(blob)
            member_objs[path] = self.mod.Member(None, path, disk_path=p, label_name=path)
        for order in ((0, 1), (1, 0)):
            b = self.mod.Bundle('Cycle.app', [member_objs[k] for k in ('A.framework/A', 'B.framework/B', 'C.framework/C')])
            names = ['A.framework/A', 'B.framework/B']
            first = b.exported_names(names[order[0]])
            second = b.exported_names(names[order[1]])
            self.assertEqual(first, {'_a', '_b', '_c'})
            self.assertEqual(second, {'_a', '_b', '_c'})

    def test_nested_appex_is_scanned_once(self):
        app = self.root / 'WithExt.app'
        (app / 'PlugIns/E.appex').mkdir(parents=True)
        main_blob = dylib_with_loads([FOO], [(1, '_foo')], id_name='@rpath/Main')
        ext_blob = dylib_with_loads([FOO], [(1, '_bar')], id_name='@rpath/Ext')
        (app / 'Demo').write_bytes(main_blob)
        (app / 'PlugIns/E.appex/E').write_bytes(ext_blob)
        ipa = self.root / 'WithExt.ipa'
        with zipfile.ZipFile(ipa, 'w') as z:
            z.write(app / 'Demo', 'Payload/WithExt.app/Demo')
            z.write(app / 'PlugIns/E.appex/E', 'Payload/WithExt.app/PlugIns/E.appex/E')
        bundles, closables, _ = self.mod.collect_inputs([ipa])
        try:
            self.assertEqual(len(bundles), 1)
            rows = self.mod.scan_bundle(bundles[0], self.system, self.encore_exports, set())
            self.assertEqual(len(rows), 2)
            self.assertEqual(sorted(r[6] for r in rows), ['_bar', '_foo'])
        finally:
            for z in closables:
                z.close()


if __name__ == '__main__':
    unittest.main()
