# Keeping the iOS 15 port up to date with upstream Encore Lite

Upstream (https://github.com/px86-dev/Encore-Lite) distributes prebuilt libraries from `https://repo.px86.dev` and
source commits on GitHub. This port keeps two layers on top of that:

1. Source patches for iOS 15 (`ios15-port` branch: version gates, thresholds, minOS 15.0, iOS 15 `MobileInstaller` class
   locations, etc. — see `ios15/REVIEWLOG.md`).
2. A preparation step for upstream's prebuilt libraries. Some of their sources are not public, so upstream's binaries
   are adapted rather than rebuilt (`ios15/tools/prepare_ios15.py`):
   - `EncoreApps16.dylib` imports that iOS 15.4.1 cannot satisfy are re-pointed to libraries that do have them (e.g.
     `libswiftFoundation.dylib`) or to our stand-in library `/usr/lib/libEncore15.dylib` (`adapt_library.py`).
   - `libswiftSynchronization.dylib` and `ContactProvider` (chained fixups) have their strong unsatisfied imports
     re-pointed to `libEncore15.dylib` through an unused weak load command (`prepare_ios15.py`).
   - `libEncore15.dylib` is built by `scripts/build_shim15.py` from hand-written implementations in `ios15/shim15/`
     (libobjc register-specific entry points, CFURL helpers, four MapKit class stand-ins) plus generated stubs for the
     rest. **Its exported symbol list is recomputed on every run from what the current upstream libraries need**, so a
     new upstream version with new missing symbols gets them in `libEncore15` automatically. (Functions with no
     implementation yet become trap stubs that print their name and abort if called — visible in device logs and
     crash reports — and data symbols without an implementation become zeroed data blocks. Real implementations should
     be added to `ios15/shim15/` as needed.)
   - `build/sdk/SDK16.tsv` is rebuilt against the adapted `EncoreApps16.dylib` (`scripts/build_sdk_catalog.py`).

## Updating to a new upstream version

Run on a Mac with Xcode command line tools, `ldid`, Python 3 (numpy required for `tweak/build.py` through `dsc.py` — the
project venv works: `/Volumes/DATA/ZCode/cache/ipsw/venv/bin/python` on the build machine), and `ipsw`.

### 1. Sync upstream source

```bash
ios15/tools/sync_upstream.sh --help        # options: [--push] [--branch NAME] [--no-rebase]
ios15/tools/sync_upstream.sh               # fast-forwards main to upstream/main and rebases ios15-port onto main
```

`sync_upstream.sh` creates a timestamped backup branch first and stops with recovery instructions on rebase conflict;
`--push` pushes `main` normally and the rebased port branch with `--force-with-lease` after checking that origin has no
commits unreachable from any local branch. Resolve any conflicts on `ios15-port` and check `ios15/AUDIT.md` for version gates or iOS 16-only APIs newly
introduced by the upstream diff (`grep` the diff for `16`/`17`/`18` gates, `Availability`, new shims in `shims/`).

### 2. Prepare upstream's prebuilt components for iOS 15

Inputs (all cached on disk on the build machine under `/Volumes/DATA/ZCode/cache/ipsw/`):

- `--exports15`: exports of iOS 15.4.1 (`ios15/tools/fetch_exports.sh` — already at `.../exports/15.4.1`).
- `--exports16` and `--cache16`: exports and dyld shared cache of iOS 16.6.1 (used to classify each missing symbol as a
  function or a data object from its real section and to extract provider dylibs with `ipsw`).
- `--ipsw`: path to the `ipsw` binary.

```bash
python3 -I ios15/tools/prepare_ios15.py VERSION \
  --exports15 /path/to/exports/15.4.1 \
  --exports16 /path/to/exports/16.6.1 \
  --cache16 /path/to/dyld/16.6.1/.../dyld_shared_cache_arm64e \
  --ipsw /path/to/ipsw
```

The script fetches and SHA-256-verifies the upstream `.deb`, stages everything from the pristine unpacked package, checks
that all non-adapted upstream components have zero strong missing imports on iOS 15.4.1 (it fails loudly if a new upstream
version breaks that assumption), verifies that 15.4.1 plus `libEncore15.dylib` satisfy every strong import of the adapted
libraries, and only then installs into `build/` and regenerates `build/sdk/SDK16.tsv`. Re-running it for the same version
produces identical output files.

Use `--stage-only` to dry-run into `<--work>/stage/` without installing into the component destinations in `build/` or
touching `build/sdk`. (Intermediate staging, provider cache and, unless `--no-fetch`, the fetched/unpacked deb still go to
`--work` and `--cache`, whose defaults are under `build/prepare-ios15` and `build/upstream-deb`; pass scratch `--work` and
`--cache` paths to keep `build/` completely untouched.)

If `prepare_ios15.py` says a `plain` component now has strong missing imports on 15.4.1, move that component into the
adapted list (extend `repoint_chained_missing` / `adapt_library.py` scope) or implement the missing symbols.

### 3. Rebuild the packages

`tweak/package/control`'s `Version:` and `tweak/build.py` output names come from the source version: bump `Version:` in
`tweak/package/control` to the new upstream version when bumping upstream, then:

```bash
python3 scripts/build_uikit.py                                      # EncoreUIKit16.dylib for minOS 15.0 (runs Eligibility + Registration tests)
/Volumes/DATA/ZCode/cache/ipsw/venv/bin/python -I tweak/build.py    # or any python with numpy (build_uikit.py is not run by build.py)
```

Produces `build/tweak/dev.px86.encore-lite_<version>_<jailbreak-arch>.deb` for `iphoneos-arm` (rootful), `iphoneos-arm64`
(rootless, e.g. Dopamine on iOS 15.4.1) and `iphoneos-arm64e` (RootHide).

### 4. Tests, double review, device verification

```bash
for t in test_missing_imports test_adapt_library test_build_shim15 test_prepare_ios15 test_ipa_gaps \
         test_build_sdk_catalog test_build_tbds test_gap_report; do
  python3 -I -m unittest discover -s ios15/tests -p "$t.py" || exit 1
done
bash ios15/tests/fetch_upstream_deb_selftest.sh
```

Every change must be approved by two independent reviewers (R1 correctness, R2 reproducibility) before being committed
and pushed (`ios15/REVIEWLOG.md` policy). Then verify on the jailbroken iPhone running iOS 15.4.1 with the target apps.

## Target app gap analysis (IPAs, encrypted or decrypted)

App Store IPAs do not need to be decrypted for import analysis (FairPlay encrypts `__TEXT` only):

```bash
python3 -I ios15/tools/ipa_gaps.py \
  --exports15 /path/to/exports/15.4.1 \
  --encore build/mobile/EncoreApps16.dylib \
  --lib15 build/lib15/libEncore15.dylib \
  --tsv /path/to/out/app-gaps.tsv \
  app1.ipa app2.ipa
```

For each `.app` it prints how many imports are satisfied by iOS 15, bundled frameworks, our compatibility libraries, or
left NULL safely when weak (`weak-null`), and lists `unmet` strong symbols that still need backports or shims.
