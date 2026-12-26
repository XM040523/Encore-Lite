#!/usr/bin/env python3
"""Exports a newer iOS has that an older one lacks, library by library.

  gap_report.py --old DIR --new DIR [--json PATH] [--csv PATH] [--md PATH]
                 [--filter REGEX] [--no-removed] [--max-list N] [--top N]

Each directory holds one UTF-8 `LIBRARY.symbols` file per library with one
exported symbol per line in any order; blank lines and `#` lines are skipped.
An added symbol is one the new system exports and the old one does not, which
is what a port to the old system has to supply; a removed one went the other
way. The JSON lists are sorted and cut to --max-list while the *_total fields
stay exact. With --no-removed the removed lists and totals are empty. Without
--json, --csv and --md all three reports are written to the current directory
as gap_report.json, gap_report.csv and gap_report.md. The exit status is 2
when a directory is missing or holds no *.symbols files, when --filter is
invalid or matches no library, or when a report cannot be written.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

PROG = 'gap_report.py'
DEFAULT_STEM = 'gap_report'
DEFAULT_MAX_LIST = 200
DEFAULT_TOP = 30
CSV_COLUMNS = 'library old_count new_count added_total removed_total'.split()


class GapReportError(Exception):
    """Input the user has to fix; printed as one line instead of a traceback."""


@dataclass(frozen=True)
class Options:
    pattern: re.Pattern | None = None
    include_removed: bool = True
    max_list: int = DEFAULT_MAX_LIST
    top: int = DEFAULT_TOP


def read_symbols(path: Path) -> set[str]:
    try:
        text = path.read_text(encoding='utf-8-sig')
    except (OSError, UnicodeDecodeError) as error:
        raise GapReportError(f'cannot read {path}: {error}') from error
    symbols = set()
    for line in text.splitlines():
        line = line.strip()
        # Stripping first keeps a CRLF file from making every old symbol look new.
        if line and not line.startswith('#'):
            symbols.add(line)
    return symbols


def load_libraries(directory: Path) -> dict[str, set[str]]:
    paths = sorted(directory.glob('*.symbols'))
    if not paths:
        raise GapReportError(f'no *.symbols files in {directory}')
    return {path.stem: read_symbols(path) for path in paths}


def require_directory(path: Path) -> None:
    if not path.exists():
        raise GapReportError(f'directory does not exist: {path}')
    if not path.is_dir():
        raise GapReportError(f'not a directory: {path}')


def compare_library(name: str, old: set[str], new: set[str], options: Options) -> dict:
    added = sorted(new - old)
    removed = sorted(old - new) if options.include_removed else []
    return {
        'library': name,
        'old_count': len(old),
        'new_count': len(new),
        'added_total': len(added),
        'removed_total': len(removed),
        'added': added[:options.max_list],
        'removed': removed[:options.max_list],
    }


def build_report(old_dir: Path, new_dir: Path, options: Options = Options()) -> dict:
    require_directory(old_dir)
    require_directory(new_dir)
    old, new = load_libraries(old_dir), load_libraries(new_dir)
    names = sorted(old.keys() | new.keys())
    if options.pattern is not None:
        matched = [name for name in names if options.pattern.search(name)]
        # An empty match is almost always a typo, and would read as "no gap".
        if not matched:
            raise GapReportError(f'--filter {options.pattern.pattern!r} matches none of the {len(names)} libraries')
        names = matched
    libraries = [compare_library(name, old.get(name, set()), new.get(name, set()), options) for name in names]
    # Widest gap first; the name breaks ties so two runs list the same order.
    libraries.sort(key=lambda entry: (-entry['added_total'], entry['library']))
    return {
        'old': str(old_dir.resolve()),
        'new': str(new_dir.resolve()),
        'totals': {
            'libraries': len(names),
            'libraries_only_old': sum(1 for name in names if name not in new),
            'libraries_only_new': sum(1 for name in names if name not in old),
            'old_symbols': sum(entry['old_count'] for entry in libraries),
            'new_symbols': sum(entry['new_count'] for entry in libraries),
            'added': sum(entry['added_total'] for entry in libraries),
            'removed': sum(entry['removed_total'] for entry in libraries),
        },
        'libraries': libraries,
    }


def render_json(report: dict) -> str:
    return json.dumps(report, indent=2) + '\n'


def render_csv(report: dict) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator='\n')
    writer.writerow(CSV_COLUMNS)
    for entry in report['libraries']:
        writer.writerow([entry[column] for column in CSV_COLUMNS])
    return out.getvalue()


def markdown_table(headers: list[str], rows: list[list[object]]) -> list[str]:
    def cell(value: object) -> str:
        return str(value).replace('|', '\\|')

    lines = ['| ' + ' | '.join(headers) + ' |', '|---|' + '---:|' * (len(headers) - 1)]
    lines += ['| ' + ' | '.join(cell(value) for value in row) + ' |' for row in rows]
    return lines


def library_counts(entry: dict, include_removed: bool) -> list:
    counts = [entry['library'], entry['old_count'], entry['new_count'], entry['added_total']]
    return counts + [entry['removed_total']] if include_removed else counts


def render_markdown(report: dict, options: Options) -> str:
    totals = report['totals']
    lines = ['# Symbol gap report', '', f"- Old: `{report['old']}`", f"- New: `{report['new']}`"]
    if options.pattern is not None:
        lines.append(f"- Filter: `{options.pattern.pattern}`")
    lines += [
        '',
        '## Totals',
        '',
        f"- Libraries compared: {totals['libraries']}, of which {totals['libraries_only_old']} only in old"
        f" and {totals['libraries_only_new']} only in new.",
        f"- Symbols: {totals['old_symbols']} in old, {totals['new_symbols']} in new.",
        f"- Added, exported by new and missing from old: {totals['added']}.",
    ]
    if options.include_removed:
        lines.append(f"- Removed, exported by old and missing from new: {totals['removed']}.")
    ranked = [entry for entry in report['libraries'] if entry['added_total']]
    if not ranked:
        lines += ['', '## Libraries by added symbols', '', 'No library added a symbol.']
    elif options.top:
        shown = ranked[:options.top]
        heading = (f'## Top {len(shown)} of {len(ranked)} libraries by added symbols' if len(shown) < len(ranked)
                   else f'## Libraries by added symbols ({len(ranked)})')
        headers = ['Library', 'Old', 'New', 'Added'] + (['Removed'] if options.include_removed else [])
        rows = [library_counts(entry, options.include_removed) for entry in shown]
        lines += ['', heading, ''] + markdown_table(headers, rows)
        rest = len(report['libraries']) - len(shown)
        if rest:
            unit = 'library' if rest == 1 else 'libraries'
            lines += ['', f'{rest} more {unit} with no added symbols or below the cut; the CSV (`--csv`) lists every library.']
    lines.append('')
    return '\n'.join(lines)


def require_output_directory(path: Path) -> None:
    if not path.parent.is_dir():
        raise GapReportError(f'output directory does not exist: {path.parent}')


def write_text(text: str, path: Path) -> None:
    temporary = None
    try:
        # Replace rather than truncate, so an interrupted run never leaves half a report in place of a whole one.
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, prefix=path.name + '.',
                                         suffix='.tmp', delete=False) as out:
            temporary = Path(out.name)
            out.write(text)
        temporary.replace(path)
    except OSError as error:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
        raise GapReportError(f'cannot write {path}: {error}') from error


def non_negative(text: str) -> int:
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError(f'expected 0 or more, got {text!r}')
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=PROG, description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--old', type=Path, required=True, metavar='DIR', help='export lists of the system being ported to')
    parser.add_argument('--new', type=Path, required=True, metavar='DIR', help='export lists of the newer system')
    parser.add_argument('--json', type=Path, metavar='PATH', help='write the full report, symbol lists included, as JSON')
    parser.add_argument('--csv', type=Path, metavar='PATH', help='write per-library counts as CSV')
    parser.add_argument('--md', type=Path, metavar='PATH', help='write a summary as Markdown')
    parser.add_argument('--filter', metavar='REGEX', help='compare only the libraries whose name matches REGEX (re.search)')
    parser.add_argument('--include-removed', dest='include_removed', action='store_true', default=True,
                        help='also report symbols the old system exports and the new one does not (default)')
    parser.add_argument('--no-removed', dest='include_removed', action='store_false',
                        help='leave the removed lists and totals empty')
    parser.add_argument('--max-list', type=non_negative, default=DEFAULT_MAX_LIST, metavar='N',
                        help=f'longest added/removed list to keep per library (default {DEFAULT_MAX_LIST}); *_total stays exact')
    parser.add_argument('--top', type=non_negative, default=DEFAULT_TOP, metavar='N',
                        help=f'libraries to list in the Markdown summary (default {DEFAULT_TOP})')
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    given = {'json': args.json, 'csv': args.csv, 'md': args.md}
    outputs = {kind: path for kind, path in given.items() if path is not None}
    if not outputs:
        outputs = {kind: Path(f'{DEFAULT_STEM}.{kind}') for kind in given}
    try:
        pattern = None
        if args.filter is not None:
            try:
                pattern = re.compile(args.filter)
            except re.error as error:
                raise GapReportError(f'invalid --filter {args.filter!r}: {error}') from error
        options = Options(pattern, args.include_removed, args.max_list, args.top)
        # Checked before the comparison, which can take a while on a full system export list.
        for path in outputs.values():
            require_output_directory(path)
        report = build_report(args.old, args.new, options)
        texts = {'json': render_json(report), 'csv': render_csv(report), 'md': render_markdown(report, options)}
        for kind, path in outputs.items():
            write_text(texts[kind], path)
    except GapReportError as error:
        print(f'{PROG}: error: {error}', file=sys.stderr)
        return 2
    totals = report['totals']
    unit = 'library' if totals['libraries'] == 1 else 'libraries'
    if options.include_removed:
        summary = f"{totals['added']} added, {totals['removed']} removed symbols"
    else:
        summary = f"{totals['added']} added symbols; removed not counted"
    print(f"{totals['libraries']} {unit}: {summary}.")
    for kind, path in outputs.items():
        print(f'wrote {path} ({kind})')
    return 0


if __name__ == '__main__':
    sys.exit(main())
