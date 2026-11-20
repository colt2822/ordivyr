# ORDIVYR open-source Board release — PROGRESS

Branch: claude/changes (from main 141173d, public v0.4.0a0). Nothing published.

## Baseline (2026-11-20)
- Canonical full Board source: ~/wt-board-canvas-execution, branch feat/board-canvas-execution-20261118 @ e5cd971 (separate git repo; fetched via path, no commercial history imported).
- Public repo is v0.4.0a0; source pyproject says ordivyr-board 0.1.0, >=3.11, depends on `cryptography`, no license field. Public README claims >=3.10 / stdlib only. Name/version/deps = OWNER decision.
- Source tests (first run, with -x): ordivyr/tests 223 passed, 11 skipped, 1 failed
  (test_boundary: ordivyr.board.lite_adapter / __main__ import ordivyr_lite.board_adapter unguarded).
  Full no -x baseline logs: /tmp/claude-1000/base_pkg.log, base_top.log (ordivyr/tests and tests/ must run separately: duplicate test basenames).

## Scope analysis (import closure, ast walk from entry points)
- `ordivyr` package closure (board __main__, cli, selfhost.canvas) needs NO cloud_room and NO hosting.r2.
  Only commercial reachables: ordivyr.board.billing, ordivyr.board.payments.
- Drawing UI entry `ordivyr-canvas` is cloud_room.server:canvas_main; its closure pulls cloud_room.commercial.{accounts,billing,reconcile} and cloud_room.hosted.* (Stripe/R2). Needs either a standalone-only server split or a ported canvas entry inside `ordivyr`.

## Plan
1. Strip: BillingMixin, /v1/billing* + admin refund/reconcile routes, payments.py/FakeProvider, billing mail templates, hosting/r2.py entitlement, cloud_room.commercial/hosted, EULA/Stripe docs/logs.
2. KEEP: spending reservations (SCHEMA_V6, job gateway budgets, canvas run budgets), `_gates` hook in service.py.
3. Leave migration entries byte-identical (checksums); decide after backup/restore test.
4. Make ordivyr_lite adapter a guarded optional import; keep test_boundary strict.
5. Secret/PII scan before first public-bound commit.
6. Benchmarks (SQLite write amplification), fresh-install wheel, docs, release notes.
Factory (Workstream B) not started: gated on verified Board RC.
