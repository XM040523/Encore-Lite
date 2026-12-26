"""Tests for tools/gap_report.py.

  python3 -I -m unittest discover -s ios15/tests -v
"""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

TOOLS = Path(__file__).resolve().parent.parent / 'tools'
# Discovery under -I puts only the test directory on sys.path, so the tool is located from this file.
sys.path.insert(0, str(TOOLS))
import gap_report  # noqa: E402

TOOL = TOOLS / 'gap_report.py'


def export_dir(folder, libraries):
    """Fill `folder` with one NAME.symbols file per item; a str value is the file verbatim."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for name, symbols in libraries.items():
        text = symbols if isinstance(symbols, str) else ''.join(f'{symbol}\n' for symbol in symbols)
        (folder / f'{name}.symbols').write_text(text, encoding='utf-8')
    return folder


class Workspace(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def exports(self, name, libraries):
        return export_dir(self.root / name, libraries)

    def build(self, old, new, **options):
        return gap_report.build_report(old, new, gap_report.Options(**options))


class ReadSymbols(Workspace):
    def test_skips_comments_and_blanks_and_strips_lines(self):
        path = export_dir(self.root, {'UIKitCore': '# header\n\n  _kept  \r\n#indented comment\n_kept\n\n'})
        self.assertEqual(gap_report.read_symbols(path / 'UIKitCore.symbols'), {'_kept'})

    def test_byte_order_mark_is_not_part_of_the_first_symbol(self):
        path = export_dir(self.root, {'Core': ''}) / 'Core.symbols'
        path.write_bytes(b'\xef\xbb\xbf_first\n')
        self.assertEqual(gap_report.read_symbols(path), {'_first'})

    def test_undecodable_file_names_the_file(self):
        path = export_dir(self.root, {'Core': ''}) / 'Core.symbols'
        path.write_bytes(b'\xff\xfe\x00')
        with self.assertRaises(gap_report.GapReportError) as caught:
            gap_report.read_symbols(path)
        self.assertIn('cannot read', str(caught.exception))
        self.assertIn('Core.symbols', str(caught.exception))


class BuildReport(Workspace):
    def test_added_removed_and_unchanged_symbols(self):
        old = self.exports('old', {'Core': ['_same', '_gone', '_both']})
        new = self.exports('new', {'Core': ['_same', '_fresh2', '_both', '_fresh']})
        entry, = self.build(old, new)['libraries']
        self.assertEqual((entry['library'], entry['old_count'], entry['new_count']), ('Core', 3, 4))
        # _same and _both are in neither list; _fresh sorts before _fresh2 whatever the file order.
        self.assertEqual(entry['added'], ['_fresh', '_fresh2'])
        self.assertEqual(entry['removed'], ['_gone'])
        self.assertEqual((entry['added_total'], entry['removed_total']), (2, 1))

    def test_libraries_sort_by_added_count_then_name(self):
        old = self.exports('old', {'Alpha': ['_a'], 'Mid': ['_m', '_m2'], 'None': ['_n'], 'Zeta': ['_z', '_g1', '_g2']})
        new = self.exports('new', {'Alpha': ['_a', '_a1', '_a2'], 'Mid': ['_m', '_m2', '_m3', '_m4', '_m5'],
                                   'None': ['_n'], 'Zeta': ['_z', '_z1', '_z2']})
        # Alpha and Zeta add the same number, so only the name can put Alpha first; None adds nothing.
        self.assertEqual([entry['library'] for entry in self.build(old, new)['libraries']],
                         ['Mid', 'Alpha', 'Zeta', 'None'])

    def test_library_present_on_one_side_only(self):
        old = self.exports('old', {'Kept': ['_k'], 'Retired': ['_r1', '_r2']})
        new = self.exports('new', {'Kept': ['_k'], 'Born': ['_b']})
        report = self.build(old, new)
        entries = {entry['library']: entry for entry in report['libraries']}
        self.assertEqual([entry['library'] for entry in report['libraries']], ['Born', 'Kept', 'Retired'])
        self.assertEqual((entries['Born']['old_count'], entries['Born']['added'], entries['Born']['removed']),
                         (0, ['_b'], []))
        self.assertEqual((entries['Retired']['new_count'], entries['Retired']['added_total'],
                          entries['Retired']['removed']), (0, 0, ['_r1', '_r2']))
        self.assertEqual(report['totals'], {'libraries': 3, 'libraries_only_old': 1, 'libraries_only_new': 1,
                                            'old_symbols': 3, 'new_symbols': 2, 'added': 1, 'removed': 2})

    def test_filter_keeps_matching_libraries_only(self):
        old = self.exports('old', {'UIKitCore': ['_u'], 'UIKit': ['_k'], 'Foundation': ['_f'], 'CoreUI': ['_c']})
        new = self.exports('new', {'UIKitCore': ['_u', '_u1'], 'UIKit': ['_k'], 'Foundation': ['_f', '_f1'],
                                   'CoreUI': ['_c', '_c1']})
        # UIKitCore and CoreUI each add one symbol, so the name decides between them.
        anywhere = self.build(old, new, pattern=re.compile('UI'))
        self.assertEqual([entry['library'] for entry in anywhere['libraries']], ['CoreUI', 'UIKitCore', 'UIKit'])
        anchored = self.build(old, new, pattern=re.compile('^UI'))
        self.assertEqual([entry['library'] for entry in anchored['libraries']], ['UIKitCore', 'UIKit'])
        self.assertEqual(anchored['totals']['added'], 1)

    def test_filter_matching_no_library_is_an_error(self):
        old = self.exports('old', {'Foundation': ['_f']})
        new = self.exports('new', {'Foundation': ['_f']})
        with self.assertRaises(gap_report.GapReportError) as caught:
            self.build(old, new, pattern=re.compile('^Nope'))
        self.assertIn('--filter', str(caught.exception))

    def test_lists_are_capped_while_totals_stay_exact(self):
        old = self.exports('old', {'Lib': ['_a', '_g0', '_g1', '_g2', '_g3']})
        new = self.exports('new', {'Lib': ['_a'] + [f'_n{i}' for i in range(5)]})
        entry, = self.build(old, new, max_list=2)['libraries']
        self.assertEqual((entry['added'], entry['added_total']), (['_n0', '_n1'], 5))
        self.assertEqual((entry['removed'], entry['removed_total']), (['_g0', '_g1'], 4))

    def test_default_cap_is_200_and_zero_disables_lists(self):
        old = self.exports('old', {'Lib': ['_a']})
        new = self.exports('new', {'Lib': ['_a'] + [f'_n{i:03d}' for i in range(205)]})
        default, = self.build(old, new)['libraries']
        self.assertEqual((len(default['added']), default['added_total']), (200, 205))
        none, = self.build(old, new, max_list=0)['libraries']
        self.assertEqual((none['added'], none['added_total']), ([], 205))

    def test_no_removed_leaves_removed_lists_empty(self):
        old = self.exports('old', {'Lib': ['_a', '_gone']})
        new = self.exports('new', {'Lib': ['_a', '_fresh']})
        report = self.build(old, new, include_removed=False)
        entry, = report['libraries']
        self.assertEqual((entry['added'], entry['added_total']), (['_fresh'], 1))
        self.assertEqual((entry['removed'], entry['removed_total']), ([], 0))
        self.assertEqual(report['totals']['removed'], 0)

    def test_only_top_level_symbols_files_are_libraries(self):
        old = self.exports('old', {'Lib': ['_a']})
        (old / 'notes.txt').write_text('_not_a_library\n')
        export_dir(old / 'nested', {'Other': ['_o']})
        self.assertEqual([entry['library'] for entry in self.build(old, old)['libraries']], ['Lib'])

    def test_missing_directory_is_an_error(self):
        new = self.exports('new', {'Lib': ['_a']})
        with self.assertRaises(gap_report.GapReportError) as caught:
            gap_report.build_report(self.root / 'missing', new, gap_report.Options())
        self.assertIn('directory does not exist', str(caught.exception))
        with self.assertRaises(gap_report.GapReportError) as caught:
            gap_report.build_report(self.root / 'new' / 'Lib.symbols', new, gap_report.Options())
        self.assertIn('not a directory', str(caught.exception))

    def test_directory_without_symbol_files_is_an_error(self):
        old = self.exports('old', {'Lib': ['_a']})
        empty = self.root / 'empty'
        empty.mkdir()
        for older, newer in ((empty, old), (old, empty)):
            with self.subTest(empty='old' if older is empty else 'new'):
                with self.assertRaises(gap_report.GapReportError) as caught:
                    gap_report.build_report(older, newer, gap_report.Options())
                self.assertIn('no *.symbols files', str(caught.exception))


class Renderers(Workspace):
    def setUp(self):
        super().setUp()
        self.old = self.exports('old', {'Alpha': ['_a', '_g'], 'Beta': ['_b']})
        self.new = self.exports('new', {'Alpha': ['_a', '_n1', '_n2'], 'Gamma': ['_x']})
        self.report = self.build(self.old, self.new)

    def test_json_has_the_documented_shape(self):
        data = json.loads(gap_report.render_json(self.report))
        self.assertEqual(list(data), ['old', 'new', 'totals', 'libraries'])
        self.assertEqual(data['old'], str(self.old.resolve()))
        self.assertEqual(data['new'], str(self.new.resolve()))
        self.assertEqual(set(data['libraries'][0]),
                         {'library', 'old_count', 'new_count', 'added_total', 'removed_total', 'added', 'removed'})
        self.assertEqual(data['libraries'][0]['added'], ['_n1', '_n2'])
        self.assertEqual(data['totals']['added'], 3)

    def test_csv_has_a_header_and_one_row_per_library(self):
        self.assertEqual(gap_report.render_csv(self.report).splitlines(),
                         ['library,old_count,new_count,added_total,removed_total',
                          'Alpha,2,3,2,1', 'Gamma,0,1,1,0', 'Beta,1,0,0,1'])

    def test_markdown_summarizes_totals_and_ranks_libraries(self):
        text = gap_report.render_markdown(self.report, gap_report.Options())
        self.assertIn('# Symbol gap report', text)
        self.assertIn('- Added, exported by new and missing from old: 3.', text)
        self.assertIn('- Removed, exported by old and missing from new: 2.', text)
        self.assertIn('## Libraries by added symbols (2)', text)
        self.assertIn('| Library | Old | New | Added | Removed |', text)
        self.assertIn('| Alpha | 2 | 3 | 2 | 1 |', text)
        self.assertIn('| Gamma | 0 | 1 | 1 | 0 |', text)
        self.assertNotIn('| Beta |', text)
        self.assertIn('1 more library with no added symbols', text)

    def test_markdown_top_cuts_the_table(self):
        text = gap_report.render_markdown(self.report, gap_report.Options(top=1))
        self.assertIn('## Top 1 of 2 libraries by added symbols', text)
        self.assertIn('| Alpha | 2 | 3 | 2 | 1 |', text)
        self.assertNotIn('| Gamma |', text)
        self.assertIn('2 more libraries', text)

    def test_markdown_top_zero_drops_the_table(self):
        text = gap_report.render_markdown(self.report, gap_report.Options(top=0))
        self.assertNotIn('by added symbols', text)

    def test_markdown_without_removed(self):
        options = gap_report.Options(include_removed=False)
        text = gap_report.render_markdown(self.build(self.old, self.new, include_removed=False), options)
        self.assertIn('| Library | Old | New | Added |', text)
        self.assertIn('| Alpha | 2 | 3 | 2 |', text)
        self.assertNotIn('removed', text.lower())

    def test_markdown_states_the_filter(self):
        options = gap_report.Options(pattern=re.compile('^A'))
        text = gap_report.render_markdown(self.build(self.old, self.new, pattern=options.pattern), options)
        self.assertIn('- Filter: `^A`', text)
        self.assertIn('## Libraries by added symbols (1)', text)

    def test_markdown_without_additions(self):
        old = self.exports('before', {'Lib': ['_a']})
        new = self.exports('after', {'Lib': ['_a']})
        self.assertIn('No library added a symbol.',
                      gap_report.render_markdown(self.build(old, new), gap_report.Options()))

    def test_markdown_escapes_pipes_in_library_names(self):
        old = self.exports('before', {'A|B': ['_a']})
        new = self.exports('after', {'A|B': ['_a', '_x']})
        self.assertIn('| A\\|B | 1 | 2 | 1 | 0 |',
                      gap_report.render_markdown(self.build(old, new), gap_report.Options()))


class CommandLine(Workspace):
    def setUp(self):
        super().setUp()
        self.old = self.exports('old', {'UIKitCore': ['_u1', '_u2', '_gone'], 'Foundation': ['_f1']})
        self.new = self.exports('new', {'UIKitCore': ['_u1', '_u2', '_u3', '_u4'], 'Foundation': ['_f1'],
                                        'SwiftUI': ['_s1']})

    def run_tool(self, *args, cwd=None):
        return subprocess.run([sys.executable, '-I', str(TOOL), *args], capture_output=True, text=True,
                              cwd=None if cwd is None else str(cwd))

    def written(self, name):
        return json.loads((self.root / name).read_text())

    def test_writes_all_three_reports_by_default(self):
        out = self.root / 'out'
        out.mkdir()
        result = self.run_tool('--old', str(self.old), '--new', str(self.new), cwd=out)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(path.name for path in out.iterdir()),
                         ['gap_report.csv', 'gap_report.json', 'gap_report.md'])
        data = json.loads((out / 'gap_report.json').read_text())
        self.assertEqual([entry['library'] for entry in data['libraries']], ['UIKitCore', 'SwiftUI', 'Foundation'])
        self.assertEqual(data['old'], str(self.old.resolve()))
        self.assertEqual((out / 'gap_report.csv').read_text().splitlines()[0],
                         'library,old_count,new_count,added_total,removed_total')
        self.assertIn('| UIKitCore | 3 | 4 | 2 | 1 |', (out / 'gap_report.md').read_text())
        self.assertIn('3 libraries: 3 added, 1 removed symbols.', result.stdout)

    def test_writes_only_the_requested_formats(self):
        result = self.run_tool('--old', str(self.old), '--new', str(self.new), '--json', str(self.root / 'r.json'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([path.name for path in self.root.iterdir() if path.is_file()], ['r.json'])

    def test_filter_selects_libraries(self):
        result = self.run_tool('--old', str(self.old), '--new', str(self.new), '--filter', '^UI',
                               '--json', str(self.root / 'r.json'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([entry['library'] for entry in self.written('r.json')['libraries']], ['UIKitCore'])

    def test_no_removed_empties_removed(self):
        result = self.run_tool('--old', str(self.old), '--new', str(self.new), '--no-removed',
                               '--json', str(self.root / 'r.json'), '--md', str(self.root / 'r.md'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(all(entry['removed'] == [] and entry['removed_total'] == 0
                            for entry in self.written('r.json')['libraries']))
        self.assertNotIn('removed', (self.root / 'r.md').read_text().lower())

    def test_top_limits_the_markdown_table(self):
        result = self.run_tool('--old', str(self.old), '--new', str(self.new), '--top', '1',
                               '--md', str(self.root / 'r.md'))
        self.assertEqual(result.returncode, 0, result.stderr)
        text = (self.root / 'r.md').read_text()
        self.assertIn('| UIKitCore |', text)
        self.assertNotIn('| SwiftUI |', text)

    def test_max_list_cuts_json_lists(self):
        result = self.run_tool('--old', str(self.old), '--new', str(self.new), '--max-list', '1',
                               '--json', str(self.root / 'r.json'))
        self.assertEqual(result.returncode, 0, result.stderr)
        uikit, = [entry for entry in self.written('r.json')['libraries'] if entry['library'] == 'UIKitCore']
        self.assertEqual((uikit['added'], uikit['added_total']), (['_u3'], 2))

    def test_missing_directory_exits_nonzero(self):
        out = self.root / 'out'
        out.mkdir()
        missing = self.root / 'missing'
        result = self.run_tool('--old', str(missing), '--new', str(self.new), cwd=out)
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('directory does not exist', result.stderr)
        self.assertIn(str(missing), result.stderr)
        self.assertEqual(list(out.iterdir()), [])

    def test_directory_without_input_files_exits_nonzero(self):
        empty = self.root / 'empty'
        empty.mkdir()
        result = self.run_tool('--old', str(self.old), '--new', str(empty))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('no *.symbols files', result.stderr)

    def test_invalid_filter_exits_nonzero(self):
        result = self.run_tool('--old', str(self.old), '--new', str(self.new), '--filter', '[')
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('invalid --filter', result.stderr)

    def test_missing_output_directory_exits_nonzero(self):
        result = self.run_tool('--old', str(self.old), '--new', str(self.new),
                               '--json', str(self.root / 'nodir' / 'r.json'))
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn('output directory does not exist', result.stderr)
        self.assertFalse((self.root / 'nodir').exists())


if __name__ == '__main__':
    unittest.main()
