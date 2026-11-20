# ORDIVYR open-source Board release — PROGRESS

Branch: claude/changes (from main 141173d, public v0.4.0a0). Nothing published.

## Baseline (2026-11-20)
- Canonical full Board source: separate git repo @ e5cd971 (separate git repo; fetched via path, no commercial history imported).
- Public repo is v0.4.0a0; source pyproject says ordivyr-board 0.1.0, >=3.11, depends on `cryptography`, no license field. Public README claims >=3.10 / stdlib only. Name/version/deps = OWNER decision.
- Source tests (first run, with -x): ordivyr/tests 223 passed, 11 skipped, 1 failed
  (test_boundary: ordivyr.board.lite_adapter / __main__ import ordivyr_lite.board_adapter unguarded).
  Full no -x baseline logs: /tmp/claude-1000/base_pkg.log, base_top.log (ordivyr/tests and tests/ must run separately: duplicate test basenames).

## Scope analysis (import closure, ast walk from entry points)
- `ordivyr` package closure (board __main__, cli) needs NO cloud_room and NO hosting.r2.
  Only commercial reachables: ordivyr.board.billing, ordivyr.board.payments.

## Plan
1. Strip: BillingMixin, /v1/billing* + admin refund/reconcile routes, payments.py/FakeProvider, billing mail templates, hosting/r2.py entitlement, cloud_room.commercial/hosted, EULA/Stripe docs/logs.
2. KEEP: spending reservations (SCHEMA_V6, job gateway budgets), `_gates` hook in service.py.
3. Leave migration entries byte-identical (checksums); decide after backup/restore test.
4. Make ordivyr_lite adapter a guarded optional import; keep test_boundary strict.
5. Secret/PII scan before first public-bound commit.
6. Benchmarks (SQLite write amplification), fresh-install wheel, docs, release notes.
Factory (Workstream B) not started: gated on verified Board RC.

## Milestones (branch claude/changes, nothing pushed/published)
- 20ed800 full Board core imported by allowlist (ordivyr/ only), billing/payments/r2 stripped; spending.py keeps BYO-key budget + reservations; boundary test fixed (ordivyr_lite optional lazy).
- d61ec6f 0.5.0rc1 packaging, Apache-2.0 license-files, Python>=3.11, cryptography dep. Clean-venv wheel build+install verified (doctor, board init/doctor, board healthz, 401 without owner credential).
- c01bbff durable perf: step records batched (14.0 -> 11.0 commits/task, 17.8 -> 21.1 tasks/s, 150 tasks x 4 workers x 3 steps, synchronous=FULL unchanged).

## Verified
- Source baseline (untouched worktree): ordivyr/tests 621 passed/34 skipped/1 failed (boundary); tests/ 547 passed/6 failed (desktop/pkg, commercial, not shipped).
- New tree: board suite 186 passed/11 skipped; durable/runner/perf subset 120 passed; boundary 2 passed. Full-suite result recorded in final report.
- Secret/PII scan of shipped files: no keys, no home paths; test usernames sanitised.
- PyPI: `pip index versions ordivyr` finds nothing -> name appears unclaimed (ownership/reservation = owner action).

## Not done / open
- Real-model Board execution not run this sprint (no authorised model endpoint touched).
- Schema keeps legacy subscriptions/invoices/refunds tables (migration checksums); unused. Decide drop-or-keep before 1.0.
- Further write-amplification candidates: per-task heartbeat commits, claim+begin fusion.

## Factory (Workstream B) - NOT STARTED, blocked
- ~/.config/factory is empty: no judge API keys (Opus 5.5 / Sol 6.1 / Argon 4) and no GitHub token; ~/.config/elyreon-factory gate dir absent. Real provider judging cannot be verified without owner-supplied credentials and a provider spend cap (STATE.md lists both as unverified).
- N1 and N4 reachable over ssh (up 1d9h, ~18-21 GB free each) but no llama-server running; 30-task local-worker run, failure-injection and continuation work not started.

## Release drill (installed wheel, stub model, 2026-11-20)
`scripts/release_drill.py <venv/bin> <workdir>` runs against an installed wheel: org/project/agent/memory via API, job submitted, board+worker SIGKILLed mid-job, restart, job re-leased and completed (attempt 2, ~5 s), memory intact, `backup` + `backup-verify` + `restore` into a new home, restored job and memory present. All passed. Model is a loopback stub, NOT a real model.

Open blockers found:
- `ordivyr-board init` creates a `lite`-engine agent and `up --lite-worker` needs `ordivyr-lite`, which is not published. A `pip install ordivyr` user cannot run the personal quickstart end to end; the built-in `ordivyr` engine needs `--local-worker` plus gateway-home endpoint setup, which `init` does not do. Owner decision: ship Lite as an extra, or make `init` configure the built-in engine.
- Backups exclude `master.key` by design; docs must say to store it separately.
- Real-model execution still unverified (no authorised endpoint used).
