# ORDIVYR Board 0.5.0rc1: owner handoff

Branch `claude/changes` (from `main` 141173d). **Nothing has been pushed, tagged or published.**
Status: **release candidate, awaiting owner approval.** Not declared final.

## What this is
The open-source Board (Apache-2.0): durable queue with fenced leases, multi-tenant Board service and dashboard, built-in agent engine, persistent memory, BYO-key spend controls, MCP/plugin ecosystem, backup/restore. Commercial pieces (billing, payments, entitlement) are stripped. The standalone Canvas was removed at your request. The commercial Cloud Room repository was not touched.

## Evidence (all on the committed tree; wheel built from a clean checkout)
| Check | Result |
|---|---|
| Full suite, Python 3.12, cryptography 50.0.2 | 589 passed, 34 skipped, 0 failed (run before the last fix below, on the working tree) |
| Full suite, **Python 3.11.16**, **clean checkout of the final commit** | 591 passed, 34 skipped, 0 failed |
| Wheel contents | 145 files; no tests, no Canvas, entry points `ordivyr` and `ordivyr-board` only; license Apache-2.0 with LICENSE and NOTICE |
| `scripts/release_drill.py` (installed wheel, stub model) on 3.12 and 3.11 | init, up, `kill -9` mid-job, restart, job completes on attempt 2; memory intact; backup, verify, restore to a new path; new job runs on the restored install |
| `scripts/real_model_drill.py` (installed 3.11 wheel, local P40, Qwen3-Coder-30B) | tool-using job created the requested file; second job survived `kill -9` and completed on attempt 2; `/v1/spending` counts both jobs |
| `scripts/security_probe.py` | auth, tenant isolation, traversal, role escalation, malformed/huge bodies, brute-force throttle all behaved |
| `pip-audit` | no known vulnerabilities (cryptography 50.0.2, cffi, pycparser; optional psycopg, pytest) |
| Secret/PII scan of tracked files | no real keys; only fake-shaped `sk-...` strings in tests; the repo URL in `pyproject.toml` contains your GitHub handle |

## Problems found and fixed during acceptance
- **Committed tree was inconsistent with its tests** (see decision 4): found only when you asked me to review the uncommitted files. The final results above are from a clean checkout.
- **Python 3.11 could not import the Board** (a 3.12-only f-string in `service.py`), although 3.11 is the declared minimum. Fixed, with a guard test. My first "3.11 syntax check" had missed it; only running on a real 3.11 caught it.
- `cryptography>=41` allowed releases with known advisories; floor raised to `>=50.0.2`.
- Unauthenticated body-size exposure on the lease API; non-numeric or negative `Content-Length` caused a 500 or a hang; no socket timeout on the API; restored homes were world-readable. All fixed with regression tests.
- Wrong-typed team and SSO fields returned 500; now 4xx.
- The personal quickstart depended on the unpublished `ordivyr-lite`; `init` now uses the built-in engine (per your decision).
- Finished jobs could stay unmetered across a graceful shutdown; a final metering pass now runs.
- Grader sandbox could not find pytest under `/tmp`; fixed.

## Decisions only you can make
1. **Publish at all, name and version.** The name `ordivyr` appeared unclaimed on PyPI when checked; reserving it is your action. Version is `0.5.0rc1`.
2. **License review.** Apache-2.0 is declared; I did not do a legal review or a machine scan of transitive licenses (expected compatible).
3. **Repository URL.** `pyproject.toml` points at `github.com/colt2822/ordivyr`; confirm that is the public home you want.
4. **Reviewed and committed your two uncommitted files** (`cli.py`, `runner.py`): they restore run-transcript persistence and failure logging from commits f06f5ac and 7cc9545, which the Board-core import had dropped. Without them the committed tree failed 6 tests, and every earlier test run of mine had silently included them. I also made transcripts owner-only (0600). Revert `e46db8c` if you disagree.
5. **Untracked folders** `build/` (stale build output, which contained test files, so do not build in place) and `research/`. Not committed.
6. **Legacy schema tables** (subscriptions, invoices, refunds) remain, empty, to keep migration checksums intact. Drop or keep before 1.0.
7. **Real-model scope.** Verified with one local model only. A paid remote endpoint, and cost across a crash recovery, were not exercised.

## Known limits (also in `docs/board/OPERATIONS.md` and `SECURITY.md`)
- No external penetration test; sandbox escape testing is limited to the existing suite; bubblewrap is not a hardened multi-tenant boundary.
- Board does not terminate TLS by default.
- Not exercised: PostgreSQL backup/restore, SMTP, TLS flags, hosted workers.
- Linux only is tested.
- The type-confusion fuzz test is timing-sensitive, so a green run does not prove there are no remaining 500s.

## If you approve
Everything below is yours to do; I have not done any of it.
1. Decide items 1 to 5 above, then commit or discard `cli.py` and `runner.py`.
2. Rebuild from a clean checkout (`python -m build` in a fresh worktree), install the wheel in a fresh venv, run the three scripts in `scripts/`.
3. Tag, push, and upload (TestPyPI first).
