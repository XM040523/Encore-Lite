"""Unit and integration tests for scripts/build_shim15.py.

Run: python3 -I -m unittest discover -s ios15/tests -p 'test_build_shim15.py' -v
"""
import contextlib
import importlib.util
import io
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts' / 'build_shim15.py'
STUBS_TBD = ROOT / 'build/sdk131/ios16_tbds'
LC_DYLD_INFO_ONLY = 0x80000022


def load_module():
    spec = importlib.util.spec_from_file_location('build_shim15', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def uleb(value):
    out = bytearray()
    while True:
        byte, value = value & 0x7F, value >> 7
        out.append(byte | (0x80 if value else 0))
        if not value:
            return bytes(out)


def export_trie(pairs):
    """Flat export trie: root points straight to one leaf per name; leaf has flags=0 and `value` uleb.
    pairs: [(name, value)]."""
    pairs = sorted(pairs)

    def leaf_size(value):
        payload = uleb(0) + uleb(value)
        return len(uleb(len(payload))) + len(payload) + 1      # + child count byte (0 for a leaf)

    offsets = [0] * len(pairs)
    for _ in range(50):
        head = uleb(0) + bytes([len(pairs)])
        cur = len(head) + sum(len(n.encode()) + 1 + len(uleb(o)) for (n, _), o in zip(pairs, offsets))
        new_offsets = []
        for _n, v in pairs:
            new_offsets.append(cur)
            cur += leaf_size(v)
        if new_offsets == offsets:
            break
        offsets = new_offsets
    head = uleb(0) + bytes([len(pairs)])
    table = b''.join(n.encode() + b'\0' + uleb(o) for (n, _), o in zip(pairs, offsets))
    leaves = b''.join((lambda p: uleb(len(p)) + p + b'\0')(uleb(0) + uleb(v)) for _n, v in pairs)
    return head + table + leaves


def synthetic_macho(exports):
    """Thin arm64 Mach-O exporting `exports` = {name: (section_kind, offset_in_section)} where section_kind is
    'text' (inside __TEXT,__text), 'const' (inside __TEXT,__const) or 'data' (inside __DATA,__data)."""
    text_vm = 0x1000
    base_of = {'text': 0x1000, 'const': 0x1200, 'data': 0x8000, 'eh_frame': 0x1400}
    trie = export_trie([(name, base_of[k] + off) for name, (k, off) in exports.items()])
    cmds = b''
    # __TEXT segment (with two sections)
    for name, vm, vsz, foff, fsz, sections in (
            ('__TEXT', 0x1000, 0x1000, 0, 0x400, [("__text", 0x1000, 0x200, 0x80000400), ("__const", 0x1200, 0x200, 0),
                                                ("__eh_frame", 0x1400, 0x100, 0)]),
            ('__DATA', 0x8000, 0x1000, 0x400, 0x200, [("__data", 0x8000, 0x200, 0)])):
        cmd_size = 72 + 80 * len(sections)
        cmd = struct.pack('<II16sQQQQiiII', 0x19, cmd_size, name.encode(), vm, vsz, foff, fsz, 7, 5, len(sections), 0)
        for sname, saddr, ssize, sflags in sections:
            cmd += struct.pack('<16s16sQQIIIIIIII', sname.encode(), name.encode(), saddr, ssize, 0, 2, 0, 0, sflags, 0, 0, 0)
        cmds += cmd
    trie_off = (32 + len(cmds) + 48 + 15) // 16 * 16
    cmds += struct.pack('<12I', LC_DYLD_INFO_ONLY, 48, 0, 0, 0, 0, 0, 0, 0, 0, trie_off, len(trie))
    header = struct.pack('<8I', 0xFEEDFACF, 0x0100000C, 0, 6, 3, len(cmds), 0, 0)
    out = header + cmds
    out += b'\0' * (trie_off - len(out)) + trie
    return out


class UnitTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_read_symbols_plain_tsv_dedup_and_validation(self):
        a = self.root / 'a.txt'
        a.write_text('_a\n\n_b\textra\tcols\n')
        b = self.root / 'b.txt'
        b.write_text('_b\n_$sFooV1pCyF\n')
        self.assertEqual(self.mod.read_symbols([a, b]), ['_$sFooV1pCyF', '_a', '_b'])
        bad = self.root / 'bad.txt'
        bad.write_text('_ok\n_inject; id\n')
        with self.assertRaises(ValueError):
            self.mod.read_symbols([bad])
        bad.write_text('a name with spaces\n')
        with self.assertRaises(ValueError):
            self.mod.read_symbols([bad])
        bad.write_text('has"quote\n')
        with self.assertRaises(ValueError):
            self.mod.read_symbols([bad])

    def test_data_block_size(self):
        self.assertEqual(self.mod.data_block_size(4), 16)
        self.assertEqual(self.mod.data_block_size(24), 24)
        self.assertEqual(self.mod.data_block_size(25), 32)
        self.assertEqual(self.mod.data_block_size(10 ** 9), self.mod.MAX_DATA_SIZE)

    def test_classify_dylib_reads_sections_and_sizes(self):
        data = synthetic_macho({'_fn1': ('text', 0x10), '_fn2': ('text', 0x30), '_g': ('const', 0x20),
                                '_arr': ('data', 0), '_arr2': ('data', 32), '_eh': ('eh_frame', 0x10)})
        got = self.mod.classify_dylib(data)
        self.assertEqual(got['_eh'][0], 'data')
        self.assertEqual(got['_eh'][2], '__TEXT,__eh_frame')
        self.assertEqual(got['_fn1'][0], 'func')
        self.assertEqual(got['_fn2'][0], 'func')
        self.assertEqual(got['_fn1'][1], 0x20)                     # distance to next symbol in __text
        self.assertEqual(got['_g'][0], 'data')
        self.assertEqual(got['_g'][2], '__TEXT,__const')
        self.assertEqual(got['_arr'][0], 'data')
        self.assertEqual(got['_arr'][1], 32)

    def test_load_commands_refuses_bad_tables_and_collect_info_skips_garbage(self):
        bad = bytearray(synthetic_macho({'_fn': ('text', 0)}))
        struct.pack_into('<I', bad, 20, 0xFFFFFFF0)          # sizeofcmds past end of file
        with self.assertRaises(ValueError):
            list(self.mod.load_commands(bad))
        (self.root / 'prov').mkdir()
        (self.root / 'prov' / 'garbage.dylib').write_bytes(b'\xcf\xfa\xed\xfe' + b'\xff' * 100)
        (self.root / 'prov' / 'text.txt').write_text('hello')
        (self.root / 'prov' / 'good.dylib').write_bytes(synthetic_macho({'_ok': ('text', 0)}))
        info = self.mod.collect_info([self.root / 'prov'])
        self.assertEqual(list(info), ['_ok'])

    def test_write_stubs_emits_trap_functions_and_data_blocks(self):
        asm = self.root / 'stubs.s'
        self.mod.write_stubs(asm, [('_data_x', 'data', 20), ('_$sFn', 'func', 16)])
        text = asm.read_text()
        self.assertIn('.globl _$sFn\n_$sFn:\n    adrp x0, Lenc15_name_1@PAGE', text)
        self.assertIn('b _encore15_trap_named', text)
        self.assertIn('.asciz "_$sFn"', text)
        self.assertIn('.globl _data_x\n_data_x:\n    .space 24', text)
        with self.assertRaises(ValueError):
            self.mod.write_stubs(asm, [('_bad\n', 'func', 16)])
        with self.assertRaises(ValueError):
            self.mod.write_stubs(asm, [('_ok', 'maybe', 16)])

    def test_strong_missing_refuses_non_thin_inputs(self):
        fat = self.root / 'fat.bin'
        fat.write_bytes(b'\xca\xfe\xba\xbe' + b'\0' * 64)
        with self.assertRaisesRegex(ValueError, 'is not a thin arm64 Mach-O'):
            self.mod.strong_missing(fat, self.root)

    def test_nm_exports_takes_last_column(self):
        with mock.patch.object(self.mod.subprocess, 'run') as run:
            run.return_value = mock.Mock(returncode=0, stdout='0000000000000050 T _foo\n0000000000000060 D __bar\n', stderr='')
            self.assertEqual(self.mod.nm_exports('/tmp/x.o'), {'_foo', '__bar'})


@unittest.skipIf(not (STUBS_TBD / 'libSystem.B.dylib.tbd').is_file(), '15.4.1 .tbd stub folder not built')
class IntegrationTests(unittest.TestCase):
    """Build a small real shim dylib with clang and ld and check what comes out."""

    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.shims = self.root / 'shims'
        self.shims.mkdir()
        (self.shims / 'shim.c').write_text(
            '#include <stdlib.h>\n'
            '__attribute__((visibility("default"))) int shim_real(void) __asm__("__real_sym");\n'
            '__attribute__((visibility("default"))) int shim_real(void) { return 42; }\n'
            '__attribute__((visibility("hidden"), noreturn)) void encore15_trap_named(const char *n);\n'
            'void encore15_trap_named(const char *n) { (void)n; abort(); }\n')
        # A provider dylib exporting two functions and two globals, compiled for real.
        self.providers = self.root / 'providers'
        self.providers.mkdir()
        prov_c = self.root / 'prov.c'
        prov_c.write_text('int fn_a(void) { return 1; }\nint fn_b(void) { return 2; }\n'
                          '__attribute__((visibility("default"))) int data_a[4] = {1, 2, 3, 4};\n'
                          '__attribute__((visibility("default"))) int data_b[2] = {5, 6};\n')
        prov_dylib = self.providers / 'libprov.dylib'
        subprocess.run(['clang', '-dynamiclib', '-arch', 'arm64', '-target', 'arm64-apple-ios15.0', '-isysroot',
                        self.sdk(), str(prov_c), '-o', str(prov_dylib), '-Wno-incompatible-sysroot'],
                       check=True, capture_output=True, text=True)
        self.symbols = self.root / 'symbols.txt'
        self.symbols.write_text('__real_sym\n_fn_a\n_fn_b\n_data_a\n_data_b\n')
        self.out = self.root / 'out' / 'libEncore15.dylib'
        self.report = self.root / 'report.tsv'

    def sdk(self):
        return subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()

    def build(self, *extra):
        argv = sys.argv
        sys.argv = ['build_shim15.py', '--symbols', str(self.symbols), '--providers', str(self.providers),
                    '--out', str(self.out), '--shims', str(self.shims), '--tbd', str(STUBS_TBD),
                    '--report', str(self.report), *extra]
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                self.mod.main()
        finally:
            sys.argv = argv
        return out.getvalue()

    def test_builds_a_signed_loadable_library_with_shims_and_stubs(self):
        text = self.build('--arch', 'arm64')
        self.assertIn('5 symbols: 1 implemented by hand-written shims, 2 trap stubs, 2 zero data blocks', text)
        self.assertTrue(self.out.is_file())
        self.assertTrue(self.mod.codesign_verify(self.out))
        self.assertEqual(self.mod.nm_exports(self.out) >= {'__real_sym', '_fn_a', '_fn_b', '_data_a', '_data_b'}, True)
        loads = subprocess.check_output(['otool', '-L', str(self.out)], text=True)
        self.assertIn('/usr/lib/libEncore15.dylib (compatibility version 1.0.0', loads)
        self.mod.check_minos(self.out)
        rows = dict(line.split('\t')[:2] for line in self.report.read_text().splitlines())
        self.assertEqual(rows, {'__real_sym': 'shim', '_fn_a': 'stub-func', '_fn_b': 'stub-func',
                                '_data_a': 'stub-data', '_data_b': 'stub-data'})

    def test_link_check_runs_per_slice_and_catches_missing_symbols(self):
        import json
        self.build('--arch', 'arm64')                  # first build without --exports to get a real slice
        entries = self.mod.mi.imports(self.out)[0]
        libs = sorted({e['libpath'] for e in entries if e['libpath'] and e['libpath'].startswith('/usr/lib')})
        self.assertIn('/usr/lib/libSystem.B.dylib', libs)
        fake = self.root / 'fake_exports'
        fake.mkdir()
        mapping = {}
        for i, lib in enumerate(libs):
            fname = 'lib%d.symbols' % i
            names = sorted({e['name'] for e in entries if e['libpath'] == lib})
            (fake / fname).write_text('\n'.join(names) + '\n')
            mapping[lib] = {'file': fname, 'own_file': fname}
        (fake / 'libraries.json').write_text(json.dumps(mapping))
        text = self.build('--arch', 'arm64', '--exports', str(fake))
        self.assertIn('arm64: all %d imports satisfied on the target system' % len(entries), text)
        # Remove one imported symbol from the system stubs: strong_missing must name it.
        first = libs[0]
        names = (fake / mapping[first]['file']).read_text().splitlines()
        (fake / mapping[first]['file']).write_text('\n'.join(names[1:]) + '\n')
        strong, total = self.mod.strong_missing(self.out, fake)
        self.assertEqual(strong, [names[0]])
        self.assertEqual(total, len(entries))

    def test_refuses_symbols_neither_in_shims_nor_in_providers(self):
        self.symbols.write_text('__real_sym\n_nobody_has_this\n')
        with self.assertRaisesRegex(SystemExit, 'neither implemented by shims nor found in --providers'):
            self.build('--arch', 'arm64')
        self.assertFalse(self.out.exists())


class HostShimsBehaviorTests(unittest.TestCase):
    """Run the hand-written CFURL and MapKit shims natively on the Mac (Catalyst) and check their semantics."""
    def test_cfurl_unescape_and_mapkit_forwarding(self):
        sdk = subprocess.check_output(['xcrun', '--show-sdk-path'], text=True).strip()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        main_src = root / 'main.m'
        main_src.write_text(HOST_MAIN_SRC)
        exe = root / 'shim_test'
        sdk_s, src_s, exe_s = str(sdk), str(main_src), str(exe)
        iframework = sdk + '/System/iOSSupport/System/Library/Frameworks'
        isystem = sdk + '/System/iOSSupport/usr/include'
        p = subprocess.run(['clang', '-target', 'arm64-apple-ios15.0-macabi', '-isysroot', sdk_s,
                            '-Wno-incompatible-sysroot', '-fobjc-arc', '-O1', '-Wall', '-Werror',
                            str(ROOT / 'ios15/shim15/cfurl.m'), str(ROOT / 'ios15/shim15/mapkit_stubs.m'), src_s,
                            '-iframework', iframework, '-isystem', isystem, '-framework', 'UIKit', '-framework',
                            'Foundation', '-o', exe_s], shell=False, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr[-1000:])
        r = subprocess.run(['/usr/bin/env', exe_s], shell=False, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('ALL SHIM HOST CHECKS PASSED', r.stdout)


HOST_MAIN_SRC = r'''#import <Foundation/Foundation.h>
#import <UIKit/UIKit.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <objc/message.h>

extern CFStringRef sh_cf_copy_user_name(CFURLRef url, Boolean unescape) __asm__("__CFURLCopyUserName");
extern CFStringRef sh_cf_copy_password(CFURLRef url, Boolean unescape) __asm__("__CFURLCopyPassword");
extern CFStringRef sh_cf_copy_query_string(CFURLRef url, Boolean unescape) __asm__("__CFURLCopyQueryString");
extern CFStringRef sh_cf_copy_fragment(CFURLRef url, Boolean unescape) __asm__("__CFURLCopyFragment");

static void must_eq(CFStringRef got, const char *want, const char *what) {
    char buf[512] = {0};
    if (got) CFStringGetCString(got, buf, sizeof(buf), kCFStringEncodingUTF8);
    const char *have = got ? buf : "<NULL>";
    if (strcmp(have, want) != 0) { printf("FAIL %s: got '%s', wanted '%s'\n", what, have, want); exit(1); }
    if (got) CFRelease(got);
}

int main(void) {
    CFStringRef s = CFStringCreateWithCString(NULL, "https://u%40ser:pa%20ss@example.com/a?x=1%202&y=a%2Bb#f%23g", kCFStringEncodingUTF8);
    CFURLRef url = CFURLCreateWithString(NULL, s, NULL);
    must_eq(sh_cf_copy_user_name(url, 1), "u@ser", "user unescape=1");
    must_eq(sh_cf_copy_user_name(url, 0), "u%40ser", "user unescape=0");
    must_eq(sh_cf_copy_password(url, 1), "pa ss", "pass unescape=1");
    must_eq(sh_cf_copy_password(url, 0), "pa%20ss", "pass unescape=0");
    must_eq(sh_cf_copy_query_string(url, 1), "x=1 2&y=a+b", "query unescape=1");
    must_eq(sh_cf_copy_query_string(url, 0), "x=1%202&y=a%2Bb", "query unescape=0");
    must_eq(sh_cf_copy_fragment(url, 1), "f#g", "frag unescape=1");
    must_eq(sh_cf_copy_fragment(url, 0), "f%23g", "frag unescape=0");
    CFURLRef plain = CFURLCreateWithString(NULL, CFSTR("https://example.com/"), NULL);
    if (sh_cf_copy_user_name(plain, 0) || sh_cf_copy_password(plain, 0)) { printf("FAIL expected NULL user/pass\n"); return 1; }
    Class c1 = NSClassFromString(@"MKStandardMapConfiguration");
    Class c2 = NSClassFromString(@"MKLookAroundViewController");
    if (!c1 || !c2) { printf("FAIL MapKit classes not registered\n"); return 1; }
    id inst = [[c1 alloc] init];
    SEL bogus = NSSelectorFromString(@"someMapConfigSelectorThatDoesNotExist:");
    if (((id (*)(id, SEL, id))objc_msgSend)(inst, bogus, @42) != nil) { printf("FAIL instance fwd\n"); return 1; }
    if (((id (*)(id, SEL, id))objc_msgSend)((id)c1, bogus, @42) != nil) { printf("FAIL class fwd\n"); return 1; }
    printf("ALL SHIM HOST CHECKS PASSED\n");
    return 0;
}
'''


if __name__ == '__main__':
    unittest.main()
