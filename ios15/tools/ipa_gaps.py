#!/usr/bin/env python3
"""Report the imports of apps (.ipa files or unpacked .app bundles) that iOS 15 cannot satisfy, and how much of that
our compatibility libraries already cover.

  ipa_gaps.py --exports15 DIR --encore EncoreApps16.dylib [--lib15 libEncore15.dylib] [--tsv FILE] [--json FILE] INPUT...

INPUT is an .ipa archive, a folder containing .ipa archives, or an unpacked .app bundle folder.

Works on App Store IPAs that are still FairPlay-encrypted: FairPlay encrypts code pages (__TEXT), while load commands,
bind opcodes and chained-fixup import tables live in the Mach-O header and __LINKEDIT and are not encrypted. Nothing is
executed and binaries are sliced in memory (arm64 slice of a fat binary by default, or arm64e with --prefer arm64e).

Each import of each arm64 binary in a bundle is classified into exactly one category:
  * `system`      - satisfied by a library of the target iOS (exports folder), a flat lookup that finds a name, or a weak
                    import that is satisfied;
  * `bundled`     - bound on a library inside the same app bundle (@rpath / @loader_path / @executable_path / its LC_ID_DYLIB)
                    and exported by that library (or passed on by its re-exports);
  * `weak-null`   - unsatisfied, but weak: dyld leaves it NULL and launch proceeds (weak symbol flag, weak lookup, or
                    library loaded weakly that is absent). Some of these are names iOS 16 has that the app may check;
  * `encore`      - strong and unsatisfied on 15.4.1, but exported by --encore (our adapted EncoreApps16.dylib), which is
                    what the rewriter points missing imports at;
  * `lib15`       - strong and unsatisfied on 15.4.1 and not exported by EncoreApps16, but exported by --lib15;
  * `other`       - bound on the main executable (`<main-executable>`) or another non-system path we cannot resolve; count
                    only, never fails;
  * `unmet`       - strong and unsatisfied by iOS, the bundle's own libraries, EncoreApps16 and libEncore15: needs a
                    backport or shim before this binary's feature works (or, if weak-only were involved, would stop launch).

A Mach-O whose imports cannot be parsed is listed in the report as `unreadable` with the error and makes the exit status
1. Otherwise exit status is 0 unless `--fail` is given and there is at least one `unmet` strong import.
"""
import argparse
import json
import struct
import sys
import zipfile
from collections import Counter
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parents[1]
sys.path.insert(0, str(TOOLS))
sys.path.insert(0, str(ROOT / 'scripts'))
import macho  # noqa: E402
import missing_imports as mi  # noqa: E402

MH_MAGIC_64 = 0xFEEDFACF
MACHO_MAGICS = (b'\xcf\xfa\xed\xfe', b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca')
CPU_TYPE_ARM64 = 0x0100000C
LC_RPATH = 0x8000001C
LC_ID_DYLIB = 0xD
SKIP_SUFFIXES = ('.png', '.jpg', '.jpeg', '.heic', '.webp', '.car', '.nib', '.json', '.plist', '.strings', '.stringsdict',
                 '.wav', '.m4a', '.caf', '.mp3', '.ttf', '.otf', '.woff', '.woff2', '.lproj', '.momd', '.mlmodelc', '.svg',
                 '.gif', '.pdf', '.css', '.js', '.html', '.txt', '.md', '.pem', '.cer', '.mobileprovision', '.pak', '.mp4')


class Member:
    """One file inside a zip archive or on disk. `zip_name` is the path inside the zip, or for disk files the path
    relative to the bundle root (used for naming); `disk_path` is the full path."""

    def __init__(self, zf, zip_name, disk_path=None, label_name=None):
        self.zf = zf
        self.zip_name = zip_name
        self.disk_path = Path(disk_path) if disk_path is not None else None
        self.name = label_name if label_name is not None else zip_name

    def head(self, n=4):
        if self.zf is not None:
            with self.zf.open(self.zip_name) as f:
                return f.read(n)
        with open(self.disk_path, 'rb') as f:
            return f.read(n)

    def read(self):
        if self.zf is not None:
            return self.zf.read(self.zip_name)
        return self.disk_path.read_bytes()


def thin_arm64(data, prefer='arm64'):
    """Thin arm64 Mach-O bytes from a thin or fat Mach-O (in memory), or None if there is no arm64 slice."""
    if len(data) < 8:
        return None
    if data[:4] == struct.pack('<I', MH_MAGIC_64):
        return bytes(data) if struct.unpack_from('<I', data, 4)[0] == CPU_TYPE_ARM64 else None
    if data[:4] in (b'\xca\xfe\xba\xbe', b'\xbe\xba\xfe\xca'):
        endian = '>' if data[:4] == b'\xca\xfe\xba\xbe' else '<'
        nfat, = struct.unpack_from(endian + 'I', data, 4)
        if nfat > 32:
            return None
        arches = []
        for i in range(nfat):
            at = 8 + 20 * i
            if at + 20 > len(data):
                return None
            cputype, subtype, offset, size, _align = struct.unpack_from(endian + '5I', data, at)
            if cputype == CPU_TYPE_ARM64 and offset + size <= len(data) and size >= 32:
                arches.append((subtype & 0xFF, offset, size))
        if not arches:
            return None
        want = 2 if prefer == 'arm64e' else 0
        chosen = next((a for a in arches if a[0] == want), next((a for a in arches if a[0] == 0), arches[0]))
        slice_ = bytes(data[chosen[1]:chosen[1] + chosen[2]])
        if slice_[:4] == struct.pack('<I', MH_MAGIC_64) and struct.unpack_from('<I', slice_, 4)[0] == CPU_TYPE_ARM64:
            return slice_
    return None


def parse_bytes(data):
    """(entries, image) from a thin arm64 Mach-O's bytes."""
    if macho.has_chained_fixups(data):
        return mi.chained_imports(data), mi.image(data)
    return mi.classic_imports(data), mi.image(data)


def meta_of(data):
    """(install_name_or_None, [rpaths]) of a thin Mach-O's load commands."""
    ncmds, _sz = struct.unpack_from('<II', data, 16)
    off, install_name, rpaths = 32, None, []
    for _ in range(ncmds):
        command, size = struct.unpack_from('<II', data, off)
        if command == LC_ID_DYLIB and install_name is None:
            s, = struct.unpack_from('<I', data, off + 8)
            install_name = mi.cstring(data, off + s)
        elif command == LC_RPATH:
            s, = struct.unpack_from('<I', data, off + 8)
            rpaths.append(mi.cstring(data, off + s))
        off += size
    return install_name, rpaths


def norm_rel(path):
    parts = []
    for part in path.split('/'):
        if part in ('', '.'):
            continue
        if part == '..':
            if parts:
                parts.pop()
        else:
            parts.append(part)
    return '/'.join(parts)


def root_of(member_name):
    """Directory of the innermost .app/.appex bundle containing member_name: 'Payload/X.app' for 'Payload/X.app/Demo',
    'Payload/X.app/PlugIns/E.appex' for an extension's binary, or '' when member_name has no .app/.appex component (the
    case for member names relative to an unpacked .app folder root, such as 'Demo' or 'Frameworks/B.framework/B')."""
    parts = member_name.split('/')
    root = ''
    for i, p in enumerate(parts):
        if p.endswith('.app') or p.endswith('.appex'):
            root = '/'.join(parts[:i + 1])
    return root


def resolve_in_bundle(dep_path, from_name, from_rpaths, by_install, macho_names, bundle_root):
    """Internal member name for a dependency path (`@...`) bound by `from_name`, or None."""
    if dep_path in by_install:
        return by_install[dep_path]
    base_dir = norm_rel(from_name.rsplit('/', 1)[0])
    main_dir = norm_rel(bundle_root)
    candidates = []
    if dep_path.startswith('@loader_path/'):
        candidates.append(norm_rel(base_dir + '/' + dep_path[len('@loader_path/'):]))
    elif dep_path.startswith('@executable_path/'):
        candidates.append(norm_rel(main_dir + '/' + dep_path[len('@executable_path/'):]))
    elif dep_path.startswith('@rpath/'):
        sub = dep_path[len('@rpath/'):]
        for r in from_rpaths:
            if r.startswith('@loader_path/'):
                base = norm_rel(base_dir + '/' + r[len('@loader_path/'):])
            elif r.startswith('@executable_path/'):
                base = norm_rel(main_dir + '/' + r[len('@executable_path/'):])
            else:
                base = norm_rel(r)
            candidates.append(norm_rel(base + '/' + sub))
        # A plain install-name match ignoring differing @rpath prefixes: leaf and parent match
    for c in candidates:
        if c in macho_names:
            return c
    return None


class Bundle:
    """The Mach-O binaries of one .app (or .appex collection treated per bundle root)."""

    def __init__(self, label, members, prefer='arm64'):
        self.label = label
        self.machos = {}          # member name -> thin arm64 bytes
        self.meta = {}            # member name -> (install_name, rpaths)
        self.by_install = {}      # LC_ID_DYLIB -> member name
        self.names = set()
        self._exports = {}        # member name -> exported names including internal reexports
        for m in members:
            base = m.name.rsplit('/', 1)[-1]
            if m.name.lower().endswith(SKIP_SUFFIXES):
                continue
            head = m.head(4)
            if head[:4] not in MACHO_MAGICS:
                continue
            t = thin_arm64(m.read(), prefer)
            if t is None:
                continue
            self.machos[m.name] = t
            self.names.add(m.name)
            install_name, rpaths = meta_of(t)
            self.meta[m.name] = (install_name, rpaths)
            if install_name:
                self.by_install.setdefault(install_name, m.name)

    def exported_names(self, member_name):
        """Exported names of an internal library: its own export trie plus internal libraries it re-exports. Only
        complete results of a top-level query are memoized, so cyclic re-export chains never cache partial sets."""
        if member_name not in self._exports:
            self._exports[member_name] = self._collect_exports(member_name, {member_name})
        return self._exports[member_name]

    def _collect_exports(self, member_name, visiting):
        data = self.machos[member_name]
        img = mi.image(data)
        result = set(img['exported'] or ())
        from_r = self.meta[member_name][1]
        root = root_of(member_name)
        for rpath in img['reexports']:
            if not rpath or not rpath.startswith('@'):
                continue
            target = resolve_in_bundle(rpath, member_name, from_r, self.by_install, self.machos, root)
            if target is not None and target not in visiting:
                result |= self._collect_exports(target, visiting | {target})
        return result

    def find_internal(self, dep_path, from_name):
        if not dep_path or not dep_path.startswith('@'):
            return None
        root = root_of(from_name)
        target = resolve_in_bundle(dep_path, from_name, self.meta[from_name][1], self.by_install, self.machos, root)
        if target is not None:
            return target
        # Fallback by leaf name (e.g. @rpath/X.framework/X): only if unambiguous within this bundle / shared Frameworks.
        leaf = dep_path.rsplit('/', 1)[-1]
        matches = []
        for n in self.machos:
            if n.rsplit('/', 1)[-1] != leaf:
                continue
            if not root or n.startswith(root + '/') or '/Frameworks/' in n:
                matches.append(n)
        return sorted(matches)[0] if len(matches) == 1 else None


def exports_of_library(path):
    """Set of exported symbol names of a (thin or fat) dylib file, read from its export trie."""
    data = Path(path).read_bytes()
    t = thin_arm64(data)
    if t is None:
        raise SystemExit('%s has no thin arm64 slice' % path)
    img = mi.image(t)
    if img['exported'] is None:
        raise SystemExit('%s has no export trie' % path)
    return set(img['exported'])


def scan_bundle(bundle, system, encore_exports, lib15_exports):
    """Rows: (bundle_label, member_name, category, weak, kind, library, symbol)."""
    rows = []
    for name in sorted(bundle.machos):
        data = bundle.machos[name]
        try:
            entries, about = parse_bytes(data)
        except (ValueError, IndexError, struct.error) as e:
            rows.append((bundle.label, name, 'unreadable', 0, '', '', str(e)))
            continue
        for e in entries:
            lib, sym = e['libpath'], e['name']
            is_weak = bool(e['weak'])
            category = classify(e, name, bundle, system, encore_exports, lib15_exports, about)
            rows.append((bundle.label, name, category, int(is_weak), mi.kind(sym), lib or '', sym))
    return rows


def classify(e, from_name, bundle, system, encore_exports, lib15_exports, about):
    lib, name = e['libpath'], e['name']
    # 1. Imports resolved inside the app bundle
    if lib and lib.startswith('@'):
        target = bundle.find_internal(lib, from_name)
        if target is not None:
            if name in bundle.exported_names(target):
                return 'bundled'
        elif e['weak']:
            return 'weak-null'
        elif lib and lib.startswith('@rpath/'):
            # @rpath library not found in the bundle (e.g. provided by our compatibility layer at patch time):
            # fall through to the compatibility/system checks rather than guessing 'other'.
            pass
        else:
            return 'other'
    status = system.status(e, about)
    weak = bool(e['weak'] or (e.get('libweak') and status == 'no-library'))
    if status == 'ok':
        return 'system'
    if lib == mi.SELF and about:
        # Also look in re-exports that are bundled frameworks inside the app (dyld finds them through its re-export chain).
        for r in about.get('reexports', ()):
            if r and r.startswith('@'):
                target = bundle.find_internal(r, from_name)
                if target is not None and name in bundle.exported_names(target):
                    return 'bundled'
    if status == 'other' and lib is None:
        return 'other'              # main executable import
    if weak:
        return 'weak-null'
    # 2. Strong imports that iOS (or the bundle) did not satisfy: our compatibility libraries
    if name in encore_exports:
        return 'encore'
    if name in lib15_exports:
        return 'lib15'
    return 'unmet'


def collect_inputs(inputs):
    """Returns (bundles, closables, skipped): list of Bundle objects, zip files to close later, unreadable-input notes."""
    bundles, closables, skipped = [], [], []
    for inp in inputs:
        p = Path(inp)
        if p.is_dir() and p.suffix == '.app':
            members = []
            for f in sorted(p.rglob('*')):
                if f.is_file():
                    rel = f.relative_to(p).as_posix()
                    members.append(Member(None, rel, disk_path=f, label_name=rel))
            bundles.append(Bundle(p.name, members))
        elif p.is_dir():
            ipas = sorted(p.glob('*.ipa'))
            if ipas:
                for ipa in ipas:
                    b_list, zf = open_ipa(ipa)
                    closables.append(zf)
                    bundles.extend(b_list)
            else:
                skipped.append('%s: directory is not an .app and contains no .ipa' % p)
        elif p.is_file() and p.suffix == '.ipa':
            b_list, zf = open_ipa(p)
            closables.append(zf)
            bundles.extend(b_list)
        else:
            skipped.append('%s: not an .ipa or .app' % p)
    return bundles, closables, skipped


def open_ipa(path):
    """One Bundle per outermost .app/.appex root under Payload/ of the .ipa; nested .appex binaries belong to their
    enclosing .app's Bundle and are scanned once."""
    zf = zipfile.ZipFile(str(path))
    infos = [i for i in zf.infolist() if not i.is_dir()]
    roots = {}
    for info in infos:
        name = info.filename
        parts = name.split('/')
        root = None
        for i, part in enumerate(parts):
            if part.endswith('.app') or part.endswith('.appex'):
                root = '/'.join(parts[:i + 1])
                break
        if root is None or not name.startswith('Payload/'):
            continue
        roots.setdefault(root, []).append(Member(zf, name, label_name=name))
    label_base = path.stem
    bundles = [Bundle('%s:%s' % (label_base, root), roots[root]) for root in sorted(roots)]
    if not bundles:
        zf.close()
        raise ValueError('%s contains no Payload/*.app bundle' % path)
    return bundles, zf


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--exports15', type=Path, required=True, help='exports folder of iOS 15.4.1 (fetch_exports.sh)')
    parser.add_argument('--encore', type=Path, required=True, help='adapted EncoreApps16.dylib (export trie is read)')
    parser.add_argument('--lib15', type=Path, help='libEncore15.dylib (export trie is read)')
    parser.add_argument('--prefer', choices=('arm64', 'arm64e'), default='arm64', help='preferred slice in fat binaries')
    parser.add_argument('--tsv', type=Path, help='write every import row: bundle, binary, category, weak, kind, library, symbol')
    parser.add_argument('--json', type=Path, help='write summary JSON')
    parser.add_argument('--top', type=int, default=20, help='top missing symbols/libraries to print per bundle')
    parser.add_argument('--fail', action='store_true', help='exit 1 when there are unmet strong imports')
    parser.add_argument('input', type=Path, nargs='+', help='.ipa file(s), folder of .ipa files, or .app folder')
    args = parser.parse_args()

    system = mi.System(args.exports15)
    encore_exports = exports_of_library(args.encore)
    lib15_exports = exports_of_library(args.lib15) if args.lib15 else set()

    bundles, closables, skipped = collect_inputs(args.input)
    for s in skipped:
        print('skipped: %s' % s, file=sys.stderr)
    try:
        all_rows, summary, failed = [], {}, False
        for b in bundles:
            rows = scan_bundle(b, system, encore_exports, lib15_exports)
            all_rows += rows
            cats = Counter(r[2] for r in rows)
            if cats['unreadable'] or cats['unmet']:
                failed = failed or bool(cats['unreadable']) or bool(cats['unmet'] and args.fail)
            label = b.label
            summary[label] = dict(cats)
            print('%s: %d imports | %s' % (label, sum(cats.values()), ', '.join(
                '%s %d' % (k, cats[k]) for k in ('system', 'bundled', 'encore', 'lib15', 'weak-null', 'other', 'unmet', 'unreadable') if cats[k])))
            unmet = [r for r in rows if r[2] in ('unmet', 'unreadable')]
            by_lib = Counter(r[5].rsplit('/', 1)[-1] if r[5] else '(flat/none)' for r in unmet if r[2] == 'unmet')
            for lib, cnt in by_lib.most_common(args.top):
                print('   unmet %-36s %4d' % (lib, cnt))
            for r in [r for r in unmet if r[2] == 'unreadable'][:5]:
                print('   unreadable %s: %s' % (r[1], r[6]))
            for r in [r for r in unmet if r[2] == 'unmet'][:args.top]:
                print('     e.g. %s  (%s)' % (r[6], r[5] or 'flat'))
        if args.tsv:
            args.tsv.parent.mkdir(parents=True, exist_ok=True)
            args.tsv.write_text(''.join('%s\t%s\t%s\t%d\t%s\t%s\t%s\n' % r for r in all_rows))
        if args.json:
            args.json.parent.mkdir(parents=True, exist_ok=True)
            args.json.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + '\n')
    finally:
        for z in closables:
            z.close()
    if not bundles:
        print('no .app bundles found to analyze', file=sys.stderr)
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
