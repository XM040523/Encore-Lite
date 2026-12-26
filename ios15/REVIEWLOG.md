# iOS 15 Port — Double Review Log

Policy: every change to the port must be approved by two independent reviewers before it is accepted.

- **R1 — Correctness**: API/ABI correctness, edge cases, no fabricated data, no unsafe assumptions.
- **R2 — Reproducibility**: the stated commands actually run, tests/build pass, outputs match the claims.

An entry is complete only when both reviewers write `APPROVE` with the exact command/test evidence.
If either reviewer writes `REJECT`, the implementer fixes the issue and both reviewers re-review the new diff.

| Change ID | Scope / files | Implementer | R1 verdict | R2 verdict | Evidence (commands/tests) | Status |
|---|---|---|---|---|---|---|
| CHG-001 | `ios15/tools/gap_report.py`, `ios15/tests/test_gap_report.py` | agent | APPROVE | APPROVE | R1: diff semantics/edge cases/atomic writes OK; R2: 33 tests OK py3.15/3.9, CLI/error paths OK | accepted |
| CHG-002 | `ios15/tools/fetch_exports.sh`, manifests | pending | pending | pending | pending | pending |
| CHG-003 | `ios15/AUDIT.md` | pending | pending | pending | pending | pending |
| CHG-004 | `scripts/build_tbds.py`, `ios15/tests/test_build_tbds.py` | main | APPROVE | APPROVE | R1: parity byte-identical, 6/6 tests; R2: 6/6 tests, --help, py_compile; real-cache smoke NOT RUN | accepted |
| CHG-005 | `ios15/tools/sync_upstream.sh` | main | APPROVE (r3) | APPROVE (r3) | R1: all blocking fixed, remote-tip lease + foreign guard; R2: simulations/push/conflict/lease OK | accepted |
