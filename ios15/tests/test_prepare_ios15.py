"""Unit and integration tests for ios15/tools/prepare_ios15.py and the package integration.

Run: python3 -I -m unittest discover -s ios15/tests -p 'test_prepare_ios15.py' -v
"""
import importlib.util
import json
import re
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def write_tbd(folder, filename, install_name, symbols, target='arm64-ios'):
    p = Path(folder) / filename
    p.write_text("--- !tapi-tbd\ntbd-version: 4\ntargets: [ %s ]\ninstall-name: '%s'\n"
                 "exports:\n  - targets: [ %s ]\n    symbols: [ %s ]\n...\n" % (
                     target, install_name, target, ', '.join("'%s'" % s for s in symbols)))
    return p


def fake_exports(folder, mapping):
    """folder for mi.System: {install_path: [names]}"""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    libraries = {}
    for i, (path, names) in enumerate(sorted(mapping.items())):
        fname = 'lib%d.symbols' % i
        (folder / fname).write_text('\n'.join(names) + '\n')
        (folder / ('own%d.symbols' % i)).write_text('\n'.join(names) + '\n')
        libraries[path] = {'file': fname, 'own_file': 'own%d.symbols' % i}
    (folder / 'libraries.json').write_text(json.dumps(libraries))
    return folder


def stub_module(name, **attrs):
    m = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


class RepointTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module('prepare_ios15', ROOT / 'ios15/tools/prepare_ios15.py')
        cls.temp = tempfile.TemporaryDirectory()
        cls._tmp = Path(cls.temp.name)
        write_tbd(cls._tmp, 'libfoo.tbd', '/usr/lib/libFoo.dylib', ['_foo_used', '_foo_missing'])
        write_tbd(cls._tmp, 'libweak.tbd', '/usr/lib/libweak.dylib', ['_weak_fn'])
        write_tbd(cls._tmp, 'libunusedlongname.tbd', '/usr/lib/libunusedweaklongname.dylib', ['_unused'])
        src = cls._tmp / 'src.c'
        src.write_text('extern int foo_used(void);\nextern int foo_missing(void);\n'
                       '__attribute__((weak_import)) int weak_fn(void);\n'
                       'int caller(void) { return foo_used() + foo_missing() + (weak_fn ? weak_fn() : 0); }\n')
        cls.dylib = cls._tmp / 'orig.dylib'
        sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
        subprocess.run(['clang', '-target', 'arm64-apple-ios15.0', '-dynamiclib', '-isysroot', sdk,
                        '-Wno-incompatible-sysroot', str(src), str(cls._tmp / 'libfoo.tbd'),
                        '-L' + str(cls._tmp), '-weak-lweak', '-weak-lunusedlongname',
                        '-o', str(cls.dylib)], check=True, capture_output=True, text=True)
        exports = fake_exports(cls._tmp / 'exports', {'/usr/lib/libFoo.dylib': ['_foo_used']})
        cls.system = cls.mod.mi.System(exports)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_fixture_has_the_expected_shape(self):
        p = self.mod.macho.parse_imports(self.dylib.read_bytes())
        names = {e['name']: e for e in p['entries']}
        self.assertEqual(names['_foo_missing']['libpath'], '/usr/lib/libFoo.dylib')
        self.assertEqual(names['_foo_missing']['weak'], 0)
        self.assertEqual(names['_weak_fn']['weak'], 1)
        self.assertTrue(self.mod.macho.has_chained_fixups(self.dylib.read_bytes()))

    def test_strong_missing_is_repointed_to_the_unused_weak_slot_and_weak_is_left(self):
        data = self.dylib.read_bytes()
        out, moves, info = self.mod.repoint_chained_missing(data, self.system)
        self.assertEqual(moves, {'_foo_missing': '/usr/lib/libFoo.dylib'})
        self.assertEqual(info['slot_old_name'], '/usr/lib/libunusedweaklongname.dylib')
        slot_ord = info['slot_ordinal']
        items = self.mod.load_command_items(out)
        loads = [it for it in items if it['ordinal'] is not None]
        target_item = next(it for it in loads if it['path'] == '/usr/lib/libEncore15.dylib')
        self.assertEqual(target_item['command'], self.mod.LC_LOAD_DYLIB)
        self.assertEqual(target_item['ordinal'], slot_ord)
        self.assertNotIn('/usr/lib/libunusedweaklongname.dylib', [it['path'] for it in loads])
        entries = self.mod.mi.chained_imports(out)
        by_name = {e['name']: e for e in entries}
        self.assertEqual(by_name['_foo_missing']['libpath'], '/usr/lib/libEncore15.dylib')
        self.assertEqual(by_name['_foo_missing']['weak'], 0)
        self.assertEqual(by_name['_foo_used']['libpath'], '/usr/lib/libFoo.dylib')
        self.assertEqual(by_name['_weak_fn']['libpath'], '/usr/lib/libweak.dylib')
        self.assertEqual(by_name['_weak_fn']['weak'], 1)
        tmp_path = self._tmp / 'repointed.dylib'
        tmp_path.write_bytes(out)
        self.mod.code_sign(tmp_path)
        self.assertEqual(subprocess.run(['codesign', '--verify', '--strict', str(tmp_path)],
                                        capture_output=True).returncode, 0)
        p = subprocess.run(['nm', '-m', '-u', str(tmp_path)], capture_output=True, text=True, check=True)
        self.assertIn('from libEncore15', p.stdout)
        self.assertIn('from libFoo', p.stdout)
        # Idempotent: running again does not move anything more or change bytes.
        out2, moves2, info2 = self.mod.repoint_chained_missing(out, self.system)
        self.assertEqual(moves2, {})
        self.assertEqual(out2, out)

    def test_no_slot_refuses(self):
        with self.assertRaisesRegex(SystemExit, 'no unused weak load command has room for'):
            self.mod.repoint_chained_missing(self.dylib.read_bytes(), self.system, '/' + 'x' * 300 + '/libEncore15.dylib')


class IntegrationParityTests(unittest.TestCase):
    def test_kprovided_embedded_paths_and_embed_test_provide_lists_agree(self):
        main_mm = (ROOT / 'tweak/patcher/main.mm').read_text()
        m = re.search(r'kProvided\[\]\s*=\s*\{(.*?)\};', main_mm, re.S)
        self.assertIsNotNone(m)
        kprovided = set(re.findall(r'"([^"]+)"', m.group(1)))
        self.assertIn('/usr/lib/libEncore15.dylib', kprovided)

        with mock.patch.dict(sys.modules, {
                'build_ios16_tbds': stub_module('build_ios16_tbds', CACHE=None, wanted=lambda p: False),
                'dsc': stub_module('dsc', Cache=None),
                'rewrite_app': stub_module('rewrite_app'),
                'apple_platform': stub_module('apple_platform', target_platform=lambda *a, **k: None),
        }):
            bmod = load_module('tweak_build', ROOT / 'tweak/build.py')
        emb = bmod.EMBEDDED_PATHS
        self.assertEqual(set(emb), kprovided)
        self.assertEqual(set(emb.values()), {'@loader_path/' + p.rsplit('/', 1)[-1] for p in kprovided})

        with mock.patch.dict(sys.modules, {
                'parity_macho': stub_module('parity_macho', APPS=[], COMPAT_LIB='', DATA='', TOOL='', findings=None),
                'rewrite_app': stub_module('rewrite_app'),
        }):
            emod = load_module('embed_macho', ROOT / 'tweak/tests/embed_macho.py')
        self.assertEqual(set(emod.PROVIDED.values()), kprovided)
        # libraries dict in components() carries libEncore15 (read build.py's source for the dict literal entry).
        self.assertIn("'usr/lib/libEncore15.dylib': build / 'lib15/libEncore15.dylib'", (ROOT / 'tweak/build.py').read_text())
        self.assertIn('lib15/libEncore15.dylib', (ROOT / 'tweak/tests/instructions.py').read_text())


class SideBySideTests(unittest.TestCase):
    def test_side_by_side_rewrites_both_compat_and_adapter_to_loader_path(self):
        with mock.patch.dict(sys.modules, {
                'build_ios16_tbds': stub_module('build_ios16_tbds', CACHE=None, wanted=lambda p: False),
                'dsc': stub_module('dsc', Cache=None),
                'rewrite_app': stub_module('rewrite_app'),
                'apple_platform': stub_module('apple_platform', target_platform=lambda *a, **k: None),
        }):
            bmod = load_module('tweak_build_side', ROOT / 'tweak/build.py')
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        write_tbd(root, 'compat.tbd', '/usr/lib/EncoreApps16.dylib', ['_ea_sym'])
        write_tbd(root, 'adapter.tbd', '/usr/lib/libEncore15.dylib', ['_ad_sym'])
        src = root / 's.c'
        src.write_text('extern int ea_sym(void);\nextern int ad_sym(void);\nint mix(void) { return ea_sym() + ad_sym(); }\n')
        lib = root / 'SomeLib.dylib'
        sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
        subprocess.run(['clang', '-target', 'arm64-apple-ios15.0', '-dynamiclib', '-isysroot', sdk,
                        '-Wno-incompatible-sysroot', str(src), str(root / 'compat.tbd'), str(root / 'adapter.tbd'),
                        '-o', str(lib)], check=True, capture_output=True, text=True)
        # rewrite_loads: all-or-nothing when one new path has no room; nothing written on failure.
        raw = lib.read_bytes()
        with self.assertRaises(ValueError):
            bmod.rewrite_loads(raw, {'/usr/lib/EncoreApps16.dylib': '@loader_path/EncoreApps16.dylib',
                                     '/usr/lib/libEncore15.dylib': '/' + 'x' * 400})
        out_bytes, count = bmod.rewrite_loads(raw, {'/usr/lib/EncoreApps16.dylib': '@loader_path/EncoreApps16.dylib'})
        self.assertEqual(count, 1)
        self.assertEqual(len(out_bytes), len(raw))
        self.assertEqual(bmod.rewrite_loads(out_bytes, {'/nonexistent': '@loader_path/x.dylib'}), (out_bytes, 0))
        with mock.patch.object(bmod, 'OUT', root / 'tweak-out'):
            out = bmod.side_by_side(lib)
        listed = subprocess.check_output(['otool', '-L', str(out)], text=True)
        self.assertIn('@loader_path/EncoreApps16.dylib', listed)
        self.assertIn('@loader_path/libEncore15.dylib', listed)
        self.assertNotIn('/usr/lib/libEncore15.dylib (', listed)
        self.assertNotIn('/usr/lib/EncoreApps16.dylib (', listed)
        self.assertEqual(subprocess.run(['codesign', '--verify', '--strict', str(out)], capture_output=True).returncode, 0)


def chained_macho(import_fmt, import_specs, loads):
    """A thin arm64 Mach-O with LC_DYLD_CHAINED_FIXUPS in `import_fmt` (1, 2 or 3).
    import_specs: [(libord, weak, name, offset_hint, addend)]; symbol strings start at offset 0x1010 so name_offset bits
    above bit 8 are set (catches a 16-bit mask wiping name_offset in format 2). loads: [(command, path)]."""
    lc_chained = 0x80000034
    entries = []
    strings = bytearray(b'\0' * 0x1010)
    for libord, weak, name, _hint, addend in import_specs:
        no = len(strings)
        strings += name.encode() + b'\0'
        if import_fmt in (1, 2):
            rec = struct.pack('<I', (no << 9) | ((1 if weak else 0) << 8) | (libord & 0xFF))
            if import_fmt == 2:
                rec += struct.pack('<i', addend)
            entries.append(rec)
        else:
            hdr = struct.pack('<Q', (no << 32) | ((1 if weak else 0) << 16) | (libord & 0xFFFF))
            entries.append(hdr + struct.pack('<q', addend))
    imp_bytes = b''.join(entries)
    imp_rel = 64
    sym_rel = imp_rel + len(imp_bytes)
    fixups = bytearray(struct.pack('<7I', 0, 0, imp_rel, sym_rel, len(import_specs), import_fmt, 0))
    fixups += b'\0' * (imp_rel - len(fixups)) + imp_bytes + strings
    commands = b''
    for cmd, path in loads:
        size = (24 + len(path) + 1 + 7) // 8 * 8
        commands += struct.pack('<6I', cmd, size, 24, 0, 0, 0) + path.encode() + b'\0' * (size - 24 - len(path))
    ncmds = len(loads) + 1
    fix_off = 32 + len(commands) + 16
    commands += struct.pack('<4I', lc_chained, 16, fix_off, len(fixups))
    header = struct.pack('<8I', 0xFEEDFACF, 0x0100000C, 0, 6, ncmds, len(commands), 0, 0)
    out = bytearray(header + commands)
    out += b'\0' * (fix_off - len(out)) + fixups
    return bytes(out), imp_rel, fix_off


class ChainedFormatTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_module('prepare_ios15_fmt', ROOT / 'ios15/tools/prepare_ios15.py')
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        exports = fake_exports(cls.root / 'exports', {'/usr/lib/libFoo.dylib': ['_foo_kept']})
        cls.system = cls.mod.mi.System(exports)

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def run_format(self, fmt):
        specs = [(1, 0, '_foo_missing', 0, 0x11223344), (3, 1, '_foo_weak', 0, -7), (1, 0, '_foo_kept', 0, 0x55)]
        loads = [(0xD, '/usr/lib/Synth.dylib'), (0xC, '/usr/lib/libFoo.dylib'),
                 (0x80000018, '/usr/lib/libUnusedWeakLongName.dylib'), (0x80000018, '/usr/lib/libWeakUsedLongName.dylib')]
        raw, imp_rel, fix_off = chained_macho(fmt, specs, loads)
        self.assertEqual(fmt, self.mod.macho.parse_imports(raw)['entries'][0]['fmt'])
        out, moves, info = self.mod.repoint_chained_missing(raw, self.system)
        self.assertEqual(set(moves), {'_foo_missing'}, 'format %d moves' % fmt)
        self.assertEqual(info['slot_old_name'], '/usr/lib/libUnusedWeakLongName.dylib')
        after = self.mod.macho.parse_imports(out)['entries']
        self.assertEqual([e['name'] for e in after], ['_foo_missing', '_foo_weak', '_foo_kept'])
        by_name = {e['name']: e for e in after}
        self.assertEqual(by_name['_foo_missing']['libpath'], '/usr/lib/libEncore15.dylib')
        self.assertEqual(by_name['_foo_missing']['weak'], 0)
        self.assertEqual(by_name['_foo_weak']['libpath'], '/usr/lib/libWeakUsedLongName.dylib')
        self.assertEqual(by_name['_foo_weak']['weak'], 1)
        self.assertEqual(by_name['_foo_kept']['libpath'], '/usr/lib/libFoo.dylib')
        sz = (4 if fmt == 1 else (8 if fmt == 2 else 16))
        for i in range(3):
            off_b = fix_off + imp_rel + i * sz
            wsz = 4 if fmt in (1, 2) else 8
            v0 = int.from_bytes(raw[off_b:off_b + wsz], 'little')
            v1 = int.from_bytes(out[off_b:off_b + wsz], 'little')
            if fmt in (1, 2):
                self.assertEqual(v1 >> 9, v0 >> 9, 'name_offset fmt %d' % fmt)
            else:
                self.assertEqual(v1 >> 32, v0 >> 32, 'name_offset fmt %d' % fmt)
            self.assertEqual(raw[off_b + 4:off_b + sz], out[off_b + 4:off_b + sz], 'addend changed in fmt %d' % fmt)

    def test_format_1_preserves_names(self):
        self.run_format(1)

    def test_format_2_preserves_names_and_addends(self):
        self.run_format(2)

    def test_format_3_preserves_names_and_addends(self):
        self.run_format(3)

    def test_real_fmt2_dylib_from_clang_keeps_symbol_name(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        d = Path(temp.name)
        write_tbd(d, 'libfoo.tbd', '/usr/lib/libFoo.dylib', ['_ext_arr', '_foo_missing'])
        write_tbd(d, 'libw.tbd', '/usr/lib/libunusedweaklongname.dylib', ['_unused'])
        src = d / 's.c'
        src.write_text('extern int ext_arr[1000];\nextern int foo_missing(void);\n'
                       'int *ptr_addend = &ext_arr[400];\nint call_it(void) { return foo_missing() + ptr_addend[0]; }\n')
        lib = d / 'fmt2.dylib'
        sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
        src_s, tbd_s, lib_s = str(src), str(d / 'libfoo.tbd'), str(lib)
        d_s, sysroot_s = str(d), str(sdk)
        subprocess.run(['clang', '-target', 'arm64-apple-ios15.0', '-dynamiclib', '-isysroot', sysroot_s,
                        '-Wno-incompatible-sysroot', src_s, tbd_s, '-L', d_s, '-weak-lw', '-o', lib_s],
                       shell=False, capture_output=True, text=True)
        parsed = self.mod.macho.parse_imports(lib.read_bytes())
        if parsed['entries'][0]['fmt'] != 2:
            self.skipTest('linker produced imports_format %d, not 2' % parsed['entries'][0]['fmt'])
        out, moves, info = self.mod.repoint_chained_missing(lib.read_bytes(), self.system)
        names_before = [e['name'] for e in parsed['entries']]
        names_after = [e['name'] for e in self.mod.macho.parse_imports(out)['entries']]
        self.assertEqual(names_before, names_after)
        self.assertIn('_foo_missing', moves)


class HostEmbedClosureTests(unittest.TestCase):
    """End-to-end: real host encore-patch `rewrite --embed` copies libEncore15 alongside embedded EncoreApps16."""
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.temp.name)
        tool = cls.root / 'encore-patch'
        s1 = str(ROOT / 'tweak/patcher/metallib.cpp')
        s2 = str(ROOT / 'tweak/patcher/fixups.cpp')
        s3 = str(ROOT / 'tweak/patcher/rewrite.cpp')
        s4 = str(ROOT / 'tweak/patcher/exports.cpp')
        s5 = str(ROOT / 'tweak/patcher/main.mm')
        tool_s = str(tool)
        p = subprocess.run(['clang++', '-std=c++17', '-fobjc-arc', '-O0', s1, s2, s3, s4, s5, '-framework', 'Foundation',
                            '-o', tool_s], shell=False, capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError('compiling host encore-patch failed: ' + p.stderr[-600:])
        cls.tool = tool
        cls.embedded_src = cls.root / 'embedded_src'
        cls.embedded_src.mkdir()
        for f in (ROOT / 'build/tweak/device/embedded').iterdir():
            if f.is_file():
                (cls.embedded_src / f.name).write_bytes(f.read_bytes())

    @classmethod
    def tearDownClass(cls):
        cls.temp.cleanup()

    def test_rewrite_embed_brings_lib15_alongside_encoreapps(self):
        d = self.root / 'case'
        app = d / 'Fake.app'
        app.mkdir(parents=True)
        write_tbd(d, 'ea.tbd', '/usr/lib/EncoreApps16.dylib', ['_fake_ea_sym'])
        src = d / 'main.c'
        src.write_text('extern int fake_ea_sym(void);\nint main(void) { return fake_ea_sym(); }\n')
        exe = app / 'Fake'
        obj = d / 'main.o'
        sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
        sdk_s, src_s, obj_s = str(sdk), str(src), str(obj)
        p = subprocess.run(['clang', '-target', 'arm64-apple-ios15.0', '-isysroot', sdk_s, '-Wno-incompatible-sysroot',
                            '-c', src_s, '-o', obj_s], shell=False, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr[-300:])
        tbd_s, exe_s = str(d / 'ea.tbd'), str(exe)
        sys_tbd = str(ROOT / 'build/sdk131/ios16_tbds/libSystem.B.dylib.tbd')
        p = subprocess.run(['xcrun', 'ld', '-arch', 'arm64', '-platform_version', 'ios', '15.0', '15.0',
                            '-o', exe_s, obj_s, tbd_s, sys_tbd], shell=False, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr[-300:])
        out = d / 'moved'
        tool_s = str(self.tool)
        app_s, out_s = str(app), str(out)
        data_s = str(ROOT / 'build/tweak/data')
        compat_s = str(ROOT / 'build/mobile/EncoreApps16.dylib')
        tbds_s = str(ROOT / 'build/sdk131/ios16_tbds')
        emb_s = str(self.embedded_src)
        p = subprocess.run(['/usr/bin/env', tool_s, 'rewrite', app_s, out_s, data_s, compat_s, '--tbds', tbds_s, '--embed', emb_s],
                           shell=False, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr[-500:])
        enc = out / 'Frameworks/encore-lite/EncoreApps16.dylib'
        lib15 = out / 'Frameworks/encore-lite/libEncore15.dylib'
        self.assertTrue(enc.is_file(), 'embedded EncoreApps16 missing')
        self.assertTrue(lib15.is_file(), 'libEncore15.dylib was NOT embedded beside EncoreApps16.dylib')
        for f in (out / 'Frameworks/encore-lite').iterdir():
            if not f.is_file():
                continue
            data_b = f.read_bytes()
            if data_b[:4] != b'\xcf\xfa\xed\xfe':
                continue
            ncmds, _ = struct.unpack_from('<II', data_b, 16)
            off = 32
            for _ in range(ncmds):
                cmd, size = struct.unpack_from('<II', data_b, off)
                if cmd in (0xC, 0x8000001F):
                    s, = struct.unpack_from('<I', data_b, off + 8)
                    path = data_b[off + s:data_b.index(b'\0', off + s)].decode()
                    if path.startswith('@loader_path/'):
                        target = (f.parent / path[len('@loader_path/'):]).resolve()
                        self.assertTrue(target.is_file(), '%s in %s not found' % (path, f.name))
                off += size


if __name__ == '__main__':
    unittest.main()
