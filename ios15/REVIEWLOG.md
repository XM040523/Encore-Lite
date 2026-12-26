# iOS 15 Port — Double Review Log

Policy: every change to the port must be approved by two independent reviewers before it is accepted.

- **R1 — Correctness**: API/ABI correctness, edge cases, no fabricated data, no unsafe assumptions.
- **R2 — Reproducibility**: the stated commands actually run, tests/build pass, outputs match the claims.

An entry is complete only when both reviewers write `APPROVE` with the exact command/test evidence.
If either reviewer writes `REJECT`, the implementer fixes the issue and both reviewers re-review the new diff.

| Change ID | Scope / files | Implementer | R1 verdict | R2 verdict | Evidence (commands/tests) | Status |
|---|---|---|---|---|---|---|
| CHG-001 | `ios15/tools/gap_report.py`, `ios15/tests/test_gap_report.py` | agent | APPROVE | APPROVE | R1: diff semantics/edge cases/atomic writes OK; R2: 33 tests OK py3.15/3.9, CLI/error paths OK | accepted |
| CHG-002 | `ios15/tools/fetch_exports.sh`, `ios15/tools/dsc_exports.py`, `ios15/data/manifests/*.json` | agent | APPROVE (r2) | APPROVE (r2) | path traversal fixed; hashes/size/extract cleanup/atomic writes verified | accepted |
| CHG-006 | `ios15/reports/15.4.1-to-16.6.1.md` | main | APPROVE (r2) | APPROVE (r2) | report wording fixed; numbers/dedup/TipKit verified | accepted |
| CHG-007 | version gates + package metadata (EncoreInstaller/Store/Launch/Lite, control, preinst, Info.plist) | main | APPROVE (r2) | APPROVE (r2) | description/comment fixed; 7-file diff, clang/plutil/sh OK | accepted |
| CHG-008 | thresholds 17→16 in patcher main.mm, Waiting.h, tests/waiting.py | main | APPROVE | APPROVE | waiting.py 22 cases OK; threshold semantics verified | accepted |
| CHG-009 | minOS 16.0→15.0 in apple_platform.py, tweak/build.py, build_app.sh, build_observation.py, build_decrypt_helper.sh | main | APPROVE | APPROVE | control app minos 15.0; helper/patcher compile; test client stays 17.0 | accepted |
| CHG-010 | `tweak/installer/EncoreInstaller.m` iOS 15 class location + MIPluginKitPluginBundle fallback | main | APPROVE (r2) | APPROVE (r2) | r1: R1 REJECT (unconditional MobileInstallation `dlopen` duplicates `MIBundleMetadata`/`MIFileManager`/`MIGlobalConfiguration` in the helper service), R2 APPROVE. r2 after removing the `dlopen` and correcting the comment: clang -Wall -Werror ios15.4/16.0 exit 0; helper `nm -U` defines MIBundle/MIExecutableBundle/MIPluginKitPluginBundle/MIBundleMetadata/MIFileManager/MIGlobalConfiguration itself and links no MobileInstallation (14 load commands); `ipsw class-dump` of the framework lists exactly those three overlapping classes; `_isMinimumOSVersion:applicableToOSVersion:requiredOS:error:` absent on 15.4.1 (hook no-op). Follow-up (non-blocking, R1): name the classes exactly in the comment (iOS 16's InstalledContentLibrary has MIBundle/MIExecutableBundle/MIExtensionKitBundle) next time this file changes | accepted |
| CHG-003 | `ios15/AUDIT.md`, `ios15/TARGETS.md` | agent | APPROVE (r2) | APPROVE (r2) | exports.cpp layout + Eligibility gate fixed; 449 specs valid, 0 invalid | accepted |
| CHG-004 | `scripts/build_tbds.py`, `ios15/tests/test_build_tbds.py` | main | APPROVE | APPROVE | R1: parity byte-identical, 6/6 tests; R2: 6/6 tests, --help, py_compile; real-cache smoke NOT RUN | accepted |
| CHG-005 | `ios15/tools/sync_upstream.sh` | main | APPROVE (r3) | APPROVE (r3) | R1: all blocking fixed, remote-tip lease + foreign guard; R2: simulations/push/conflict/lease OK | accepted |
