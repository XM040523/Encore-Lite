"""Unit tests for scripts/build_tbds.py using a fake dyld cache.

Run: python3 -I -m unittest discover -s ios15/tests -p 'test_build_tbds.py' -v
"""
import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts' / 'build_tbds.py'


def load_module():
    # build_tbds imports dsc at module level; inject a stub so the test needs no numpy/cache.
    fake_dsc = types.ModuleType('dsc')
    fake_dsc.Cache = object
    sys.modules.setdefault('dsc', fake_dsc)
    spec = importlib.util.spec_from_file_location('build_tbds', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeImage:
    def __init__(self, names, deps=()):
        self._names = names
        self.deps = deps

    def parse(self):
        return self

    def exports(self):
        return self._names


class FakeCache:
    def __init__(self, images):
        self.by_path = images


class WantedTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def test_frameworks_and_swift_overlays_are_wanted(self):
        self.assertTrue(self.mod.wanted('/System/Library/Frameworks/UIKit.framework/UIKit'))
        self.assertTrue(self.mod.wanted('/System/Library/PrivateFrameworks/Foo.framework/Foo'))
        self.assertTrue(self.mod.wanted('/usr/lib/swift/libswiftCore.dylib'))

    def test_dylibs_directly_in_usr_lib_are_wanted(self):
        self.assertTrue(self.mod.wanted('/usr/lib/libSystem.B.dylib'))
        self.assertTrue(self.mod.wanted('/usr/lib/libobjc.A.dylib'))
        self.assertTrue(self.mod.wanted('/usr/lib/libz.1.dylib'))

    def test_other_binaries_are_not_wanted(self):
        self.assertFalse(self.mod.wanted('/usr/lib/xpc/com.apple.xpcd'))
        self.assertFalse(self.mod.wanted('/usr/lib/libplistutil'))      # a program, not a dylib
        self.assertFalse(self.mod.wanted('/System/Library/Frameworks/UIKit.framework/PlugIns/X.appex/X'))


class ExportsTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def test_own_and_reexported_symbols(self):
        cache = FakeCache({
            'A': FakeImage({'a1'}, [('reexport', 'B')]),
            'B': FakeImage({'b1'}),
        })
        self.assertEqual(self.mod.exports(cache, 'A'), {'a1', 'b1'})

    def test_reexport_cycle_terminates(self):
        cache = FakeCache({
            'A': FakeImage({'a1'}, [('reexport', 'B')]),
            'B': FakeImage({'b1'}, [('reexport', 'A')]),
        })
        self.assertEqual(self.mod.exports(cache, 'A'), {'a1', 'b1'})

    def test_missing_library_returns_empty(self):
        self.assertEqual(self.mod.exports(FakeCache({}), 'nope'), set())


class WriteTbdsTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()

    def test_writes_tbd_and_skips_existing_unless_forced(self):
        cache = FakeCache({
            '/System/Library/Frameworks/UIKit.framework/UIKit': FakeImage({'UIThing'}),
            '/System/Library/Frameworks/UIKit.framework/PlugIns/X.appex/X': FakeImage({'x_thing'}),
        })
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            written, skipped = self.mod.write_tbds(cache, out)
            self.assertEqual((written, skipped), (1, 0))
            tbd = out / 'UIKit.tbd'
            text = tbd.read_text()
            self.assertIn("targets: [ arm64-ios ]", text)
            self.assertIn("install-name: '/System/Library/Frameworks/UIKit.framework/UIKit'", text)
            self.assertIn("'UIThing'", text)
            self.assertFalse((out / 'X.tbd').exists())

            written, skipped = self.mod.write_tbds(cache, out)
            self.assertEqual((written, skipped), (0, 1))

            written, skipped = self.mod.write_tbds(cache, out, force=True)
            self.assertEqual((written, skipped), (1, 0))


if __name__ == '__main__':
    unittest.main()
