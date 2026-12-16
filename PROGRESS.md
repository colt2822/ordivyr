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

Resolved (owner chose the built-in engine): `init` now configures the built-in `ordivyr` engine (gateway endpoint, project worker, `worker.token`); plain `up` runs that worker; `--engine lite` keeps the optional path. Remote endpoints stay refused until `--authorize-daily-usd/--authorize-total-usd`. `backup --include-personal` (opt-in) saves tokens + model config so a restored install runs at a new path; drill proves init -> up -> kill -9 -> recover -> backup -> restore -> new job, from a plain wheel with no ordivyr-lite.

Open blockers:
- Final security review of the finished tree and owner approval/license review outstanding.

## Real-model drill (owner-authorised local P40, 2026-11-20)
`scripts/real_model_drill.py` on the installed wheel against llama-p40 (:18435, alias p40-local = Qwen3-Coder-30B-A3B): plain `init` + `up`; job 1 created result.txt = `PINEAPPLE` via the agent's file tools and completed on attempt 1; job 2 (writing lease.md) was SIGKILLed mid-run, restarted, re-leased and completed on attempt 2 with the file written (1551 bytes). One model, one run each; not a quality benchmark. `/v1/spending` reported jobs=1 after both jobs: metering of the re-run attempt not examined.

## Security review of the final tree (2026-11-20)
Method: file-mode and secret-at-rest inspection of a real install, grep for dangerous primitives (no shell=True/eval/pickle/yaml.load in board/selfhost), auth/principal review, and live adversarial probes against the installed wheel (`scripts/security_probe.py`): missing/forged/SQL-ish tokens, ID traversal, cross-tenant read/cancel, role escalation, malformed/huge bodies, header flood, static traversal, brute force (429 throttle). Plus the existing 20+ adversarial/isolation tests.
Findings, fixed in this commit:
- API: non-numeric Content-Length -> HTTP 500; negative length read until EOF (thread hang). Now 400; connection closed.
- Lease API (durable_net, authenticated by header but body read FIRST): unauthenticated caller could make the server buffer an arbitrary Content-Length. Now capped at 16 MiB (413), junk/negative -> 400, rejected before reading.
- API handler had no socket timeout (stalled client pinned a thread): 60 s.
- `restore` into a new home left the directory 0755: now 0700.
Verified OK: model API key only in gateway/gateway-secrets.json (0600), absent from board.db/queue.db and logs; tokens/master.key/selfhost.json 0600, home 0700; bearer-only API (no cookies/CORS); tenant isolation held; default backups credential-free.
Not covered / residual: no external pen test; TLS not terminated by Board (documented: put a proxy in front for non-loopback); board.db and sidecars are 0644 (protected by the 0700 home, not by their own mode); gateway/*.json 0664 (same); sandbox escape testing limited to the existing suite (bwrap/seccomp); dependency CVE audit not run.

## Dependency audit (2026-11-20)
- Runtime dependency set (resolved in a clean venv): cryptography 50.0.2, cffi 2.1.1, pycparser 3.12. `pip-audit`: no known vulnerabilities. Optional/dev (`psycopg[binary]>=3`, `pytest>=8`): none.
- FINDING fixed: the floor `cryptography>=41` allowed versions with known advisories (41.0.0 alone: 6, the last fixed in 49.0.0/50.x; PyPI lists open advisories on 48.0.1 and 49.0.0). Floor is now `>=50.0.2`, the first release with none. cryptography supports Python >= 3.9, so Python 3.11 support is unaffected.
- The earlier full-suite runs used the system Python's cryptography 41.0.7 (vulnerable, now outdated). Re-run on 50.0.2: 568 passed, 34 skipped, 6 failed. All 6 are `test_repo_bench_preflight` (they shell out to `/usr/bin/python3`, which has no pytest in this environment): an environment artifact, not a library incompatibility. Auth, vault, backup and security tests all pass on 50.0.2.
- Python 3.11 itself is NOT installed here: only a syntax check (`ast.parse(feature_version=(3,11))`, 0 failures) was done; the suite has not been run on a real 3.11 interpreter. Needs CI or a 3.11 box.
- Not done: no license scan of transitive deps (cryptography is Apache-2.0/BSD, cffi/pycparser MIT/BSD: expected compatible, not machine-verified); no hash-pinned lockfile (a library should not pin; advise for deployments).

## Metering check (2026-11-20)
Question: `/v1/spending` showed jobs=1 after two real-model jobs (one recovered after kill -9).
- Cause: timing, not a bug. Metering runs in the 1 s reconcile loop; the second job finished and the server was stopped before the next tick. On restart it was metered (jobs_completed=1, exactly once; second pass adds nothing).
- Recovered-attempt accounting is correct: the recovered job's meter row (prompt 2653 / completion 641 tokens, wall 11.0 s) equals the SUM of both attempts in the gateway ledger (1120+1533 / 351+290). The killed attempt's model calls are counted because usage is carried in the checkpoint.
- Improvement: `stop_loop()` now runs a final reconcile, so graceful shutdown leaves nothing unmetered (regression test added). A hard kill still defers metering to the next start, by design (idempotent).
- Not examined: paid-endpoint cost_usd across a recovery (local endpoint costs $0); a call in flight at the instant of the crash is metered only if the gateway ledger/checkpoint recorded it.

## Preflight tests + latent 500s (2026-11-20)
- `test_repo_bench_preflight` (6 tests) failed whenever pytest lived under /tmp (e.g. a venv there): the grader sandbox bound the pytest directory at its host path, then mounted a tmpfs on /tmp over it. Now bound at a fixed `/pytest-site` (arena/sandbox.py). Passes with system Python and a /tmp venv.
- The type-confusion fuzz (`test_wrong_typed_fields...`) was intermittently red under load and exposed real 5xx bugs, now 4xx with regression tests: `PUT teams` (non-list members / non-string lead) and `PUT /v1/sso` (non-list domains, non-object jwks, non-string issuer/client_id). The fuzz is timing-sensitive (it passed 3 of 4 runs before the fix), so a green run does not prove absence of such bugs.
- Full suite on cryptography 50.0.2 in a clean venv: 589 passed, 34 skipped, 0 failed.

## Operations guide (2026-11-20)
`docs/board/OPERATIONS.md` rewritten: home layout and secrets, running/TLS/health/metrics, spend authorisation, backup/restore (incl. --include-personal and PostgreSQL), master.key (incl. rotation, which the old text wrongly said not to do), kill switch, retention, hosted-worker env, mail, upgrades, release drills, known limits. Statements checked against code; not exercised: PostgreSQL backup, SMTP, TLS flags, hosted workers. SECURITY.md still says 'alpha' / 'latest 0.x alpha' and should be reworded at release.

## Final acceptance pass (2026-11-20)
Python 3.11.16 now run for real: it exposed an import-time SyntaxError (backslash in an f-string, fixed in 6de6f9d with a guard test); full suite 590 passed on 3.11, 589 on 3.12. Stub and real-model drills pass on the installed 3.11 wheel. Owner handoff: RELEASE_HANDOFF.md. Release is NOT declared final; owner approval pending.

## Correction (2026-11-20)
Earlier suite results were produced on a working tree that included uncommitted cli.py/runner.py edits; committed HEAD alone failed 6 tests. Fixed in e46db8c; 591 passed on Python 3.11 from a clean worktree.
