"""Unit tests for scripts/build_sdk_catalog.py: where the names of a module come from on the old system.

Run: python3 -I -m unittest discover -s ios15/tests -p 'test_build_sdk_catalog.py' -v
"""
import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'scripts' / 'build_sdk_catalog.py'


def load_module():
    spec = importlib.util.spec_from_file_location('build_sdk_catalog', SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class OldSystemTests(unittest.TestCase):
    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.old = Path(self.temp.name)
        (self.old / 'Foundation.tbd').write_text('_$s10FoundationOld\n_$s10FoundationKept\n')
        (self.old / 'libswiftCore.dylib.tbd').write_text('_$sSwiftCore\n')
        self.note = io.StringIO()

    def system(self, module):
        with contextlib.redirect_stderr(self.note):
            return self.mod.old_system(self.old, module)

    def test_names_of_a_declaration(self):
        self.assertEqual(self.system('Foundation'), {'_$s10FoundationOld', '_$s10FoundationKept'})
        self.assertEqual(self.note.getvalue(), '')

    def test_a_module_the_old_system_lacks_declares_nothing_and_says_so(self):
        self.assertEqual(self.system('AppIntents'), set())
        self.assertEqual(self.note.getvalue(),
                         'AppIntents: the old system has no declaration, its names that the SDK declares are routed\n')

    def test_a_folder_that_is_not_a_declaration_folder_is_refused(self):
        (self.old / 'libswiftCore.dylib.tbd').unlink()
        with self.assertRaisesRegex(SystemExit, 'is not a folder of declarations of an old system'):
            self.system('AppIntents')

    def test_a_missing_declaration_of_an_image_the_folder_says_the_system_has_is_refused(self):
        (self.old / '_cache_images.txt').write_text('/System/Library/Frameworks/AppIntents.framework/AppIntents\n')
        with self.assertRaisesRegex(SystemExit, 'lists /System/Library/Frameworks/AppIntents.framework/AppIntents in _cache_images.txt'):
            self.system('AppIntents')
        # A module whose image the folder does not list still counts as one the system lacks.
        (self.old / '_cache_images.txt').write_text('/System/Library/Frameworks/Foundation.framework/Foundation\n')
        self.assertEqual(self.system('AppIntents'), set())


class ProviderMapTests(unittest.TestCase):
    """provider_map with the signature check, the library exports and the new SDK replaced."""

    def setUp(self):
        self.mod = load_module()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.old = Path(self.temp.name) / 'old'
        self.old.mkdir()
        self.sdk = Path(self.temp.name) / 'sdk'
        self.sdk.mkdir()
        self.library = self.sdk / 'EncoreApps16.dylib'
        self.library.write_bytes(b'not really a library')
        (self.old / 'Foundation.tbd').write_text('_$s10FoundationOld\n')
        (self.old / 'libswiftCore.dylib.tbd').write_text('_$sSwiftCore\n')
        # The library exports four names; the new SDK declares all of them in their module.
        self.exports = {'_$s10FoundationOld', '_$s10FoundationNew', '_$s10AppIntentsNew', '_$s10ChartsNew'}
        self.declared = {'Foundation': {'_$s10FoundationOld', '_$s10FoundationNew'}, 'AppIntents': {'_$s10AppIntentsNew'}}
        patches = {
            'run': mock.patch.object(self.mod.subprocess, 'run'),
            'check_output': mock.patch.object(self.mod.subprocess, 'check_output', return_value='\n'.join(sorted(self.exports)) + '\n'),
            'public_api': mock.patch.object(self.mod, 'public_api', lambda sdk, module: self.declared.get(module, set())),
        }
        for name, patcher in patches.items():
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_names_the_old_system_lacks_go_to_the_library(self):
        with contextlib.redirect_stderr(io.StringIO()):
            result = self.mod.provider_map(self.sdk, self.old, self.library)
        self.assertEqual(result, {
            ('/System/Library/Frameworks/Foundation.framework/Foundation', '_$s10FoundationNew'): '/usr/lib/EncoreApps16.dylib',
            ('/System/Library/Frameworks/AppIntents.framework/AppIntents', '_$s10AppIntentsNew'): '/usr/lib/EncoreApps16.dylib'})

    def test_a_framework_without_a_declaration_is_routed_whole_and_announced(self):
        note = io.StringIO()
        with contextlib.redirect_stderr(note):
            self.mod.provider_map(self.sdk, self.old, self.library)
        self.assertIn('AppIntents: the old system has no declaration', note.getvalue())
        self.assertNotIn('Foundation:', note.getvalue())


if __name__ == '__main__':
    unittest.main()
