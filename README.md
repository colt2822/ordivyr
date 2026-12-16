# ORDIVYR

**ORDIVYR Board** - open-source multi-agent orchestration: durable queue, BYO-key spending budgets, local-GPU management (Apache-2.0, Python >= 3.11).

* **Boards** of agents with **License trees** (what each agent may do, with department policy inheritance) and **Gambits** (deterministic IF -> THEN rules).
* **BYOK** providers (Anthropic, OpenAI-compatible, Gemini, Ollama, LM Studio, ...) with a bounded tool loop; paid runs are denied unless explicitly allowed *and* approved.
* **Local LLM / GPU management**: hardware detection (VRAM, compute capability), Ollama / OpenAI-compatible backends, read-only placement planning.
* **Specialised model roles** (router, planner, coder, reviewer, summariser, embedder, vision) assigned from the models you actually have.
* **Hardware-aware templates** that say whether *this machine* can run a team, and with which local models.
* **Scoped memory** (none / mock / local SQLite) enforced by namespace.
* **Plugins**: MCP, A2A, n8n, LangGraph, Hermes/OpenClaw/Claude-style skills, OpenCode configs, native extensions - with permissions, sandboxing and audit. See `ordivyr/docs/PLUGINS.md`.
* **Bridges**: DREX (bounded-decision model, off until you configure it) and JEV Fleet Command (task/approval register).

## Visual Board

The desktop opens your saved agent drawing. Choose **Tower** beside **Tidy**
to open the rooms and **Back to Board** to return to your drawing.
The Tower overlay requires the existing visual desktop runtime. To stage
the integration in a new output directory, run
`python scripts/build_visual_board.py PATH_TO_INSTALLED_CLOUD_ROOM OUTPUT`.
The builder checks the runtime version before preparing the overlay.
It does not modify the runtime or any saved rooms.

## Quickstart for the Board API

You need Python >= 3.11 on Linux and an OpenAI-compatible model server (llama.cpp, Ollama, LM Studio, ...).

```
pip install .
ordivyr-board init --home ~/my-board --model <model-name> --base-url http://127.0.0.1:11434/v1
ordivyr-board up --home ~/my-board
```

The API listens on loopback port 8870. Check readiness with
`curl http://127.0.0.1:8870/readyz`. Keep the key in `~/my-board/admin.token` private.
`ordivyr-board doctor --home ~/my-board` checks the install. A paid remote endpoint also needs
`--key-file`, `--authorize-daily-usd` and `--authorize-total-usd` on `init`; see `docs/board/OPERATIONS.md`.

## Command line (no server)

```
pip install .            # or the wheel from the GitHub Release; or run from a checkout: ./bin/ordivyr
ordivyr doctor
ordivyr hw
ordivyr templates        # which teams can this machine run?
ordivyr new local-dev-duo -o board.json
ordivyr run board.json --mission "add input validation to the signup form"
python -m pytest         # no network, no model, no spend
```

Status: **alpha**. See "Limitations" in `ordivyr/docs/PLUGINS.md` and `CHANGELOG.md`. Nothing in ORDIVYR phones home; every network or model call is something you configured.

## Docs
`INSTALL.md` (install and first run), `SECURITY.md` (threat model, reporting), `CHANGELOG.md`, `ordivyr/docs/PLUGINS.md`, `LICENSE` (Apache-2.0), `NOTICE` (Copyright 2026 ELYRAON).
