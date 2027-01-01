# Working on flotilla

Start with `README.md`. Its docs table tells you which file to read for your task. This file covers how to work here: layout, rules, tests, deploy.

## Layout

| Path | What |
|---|---|
| `flotilla/` | the Python package (code map in `docs/design.md`) |
| `frontend/` | the page; read `frontend/AGENTS.md` before a UI change |
| `prompts/` | the speaking contract (`contract-mcp.md`, with `{name}` and `{speaks_to}` filled in by `graph.py`) and the role prompts |
| `tests/` | pytest; fakes `sdk_fake.py` (Claude SDK CLI) and `acp_fake.py` (`agy acp`); fixtures in `conftest.py` and `*_fixtures.py` |
| `bin/` | `flotilla`, the CLI; `docker`, a shim that labels the session's containers; and `ssh`, a shim that tags the session's commands on other hosts; put first on sessions' `PATH` |
| `state/` | **live data, git-ignored**: `flotilla.db` (the event log, the only state), sockets, `passwd`, `prompts/`, `run/` (`<id>.sock`, `<id>.pid`, `<id>.log`), `uploads/`, `antigravity/`, `serve.pid`, `serve.log`, `access.log` (one line per request, not the routine API polls; rotated at 5 MB), `client-errors.log` (the page's render and uncaught errors, one JSON line each; `flotilla client-errors` prints them; rotated at 5 MB), `telegram.json` |
| `graph.json` | who may message whom; **live, git-ignored, edited by the user** |
| `sessions/`, `trial/` | folders of live and throwaway sessions; git-ignored |
| `.env` | `FLOTILLA_TELEGRAM_TOKEN` and optional `FLOTILLA_TELEGRAM_CHAT_ID`; mode 600, git-ignored; never print it |
| `local/` | optional machine-local overlay (`local/flotilla.env` copied from `flotilla.env.example`); git-ignored |

These stay local and are never committed:
- `specs/` and `decision_log.md`, the working notes; add them to `.git/info/exclude`;
- anything under `state/`.

The docs in `docs/` must carry everything a newcomer needs.

## Rules

- **SDK-only.** Agents run only through drivers (Claude Agent SDK, ACP, Codex app-server). Don't add code that depends on GNU `screen`, types into a terminal, or scrapes one.
- **`flotilla serve` is the only writer of `state/flotilla.db`.** Never write it yourself, and never `sqlite3` it for writing. To read it, use `flotilla export` or open it read-only.
- **New state is a new event type,** folded in `log.py` so serve can rebuild the board on restart. Add it to `docs/api.md`.
- **Driver abstraction.** Every agent driver must inherit from `Driver` in `flotilla/drivers/base.py`. Above `flotilla/drivers/`, no feature may target a single driver or branch on a driver name. Declare metadata, capabilities and hooks on `Driver` and use the `DRIVERS` registry. See `docs/drivers.md`.
- **Abstraction-first.** Keep shared driver behavior in `drivers/base.py` and cross-feature logic in shared modules. Never duplicate capability, alert or policy sets.
  - Extend registries and dispatch tables. No feature-specific `if kind == ...` or `if driver == ...` ladders. Follow `alert_types.py`, event dispatch in `log.py`, `GuardrailRule` in `guardrails.py` and the checkers in `watch_checks.py`.
  - Reuse `lifecycle_policy.py`, `host_telemetry.py` and `interactive_requests.py` for policy, sampling and request handling. In React, use `alertRegistry.tsx`, `AlertCard`, `ColumnChart` and `<ZoomPanViewport>` (backed by `react-zoom-pan-pinch`) before building page-specific widgets.
- **The page shows only what the driver can do,** and a missing capability counts as false.
- **Behaviour changes start in `docs/behaviour.md`,** and the design notes in `docs/design.md` follow the code. A non-obvious choice goes into `docs/decisions.md`.
- **The live sessions belong to the user.** Never stop, reload, rename, or terminate a session or runner you didn't start for your task, and never kill by name pattern; kill exact verified PIDs only. Throwaway test sessions go in `trial/` with names you pick, and you stop them when done.
- **Never modify configured protected or harness directories.** When `FLOTILLA_HARNESS` is configured, flotilla reads it for the harness check only; directories listed in `FLOTILLA_PROTECTED_DIRS` are read-only for edit delegates.

## Process

1. For non-trivial changes (new subsystems/protocols, backend/driver/event-log changes, ambiguous requirements, or >30 min tasks), write a local spec, `specs/<name>.md`.
2. Tests: on tasks with a spec, only `test-writer` writes or changes tests from the spec while `implementer` writes the code (`writing-tests`). For small, well-defined changes (single-area UI tweaks, small fixes, polish, renames, or step-by-step changes), edit code and tests directly.
3. Run the targeted test files while working, and the whole suite before review.
4. Review with a reviewer subagent before reporting done or pushing.
5. Deploy to the live board (below) so the user can check it.
6. Commits are one line, with no attribution lines. Commit on your own local branch; many small commits are fine there.
7. `main` gets **one commit per fix or feature**. Squash the work branch into it (`git merge --squash`). Pushing a branch or tag needs the user's approval unless your deployment workflow explicitly authorizes pushing `main` after verifying the deploy. Never rewrite commits already pushed.

## Tests

```
scripts/verify.sh                          # full parallel pytest and frontend Vitest
uv run pytest                              # pytest alone, parallel (-n auto --dist loadgroup)
uv run pytest tests/test_r4_runner.py      # one file, still parallel
uv run pytest -n 0 tests/test_x.py::test_y -x   # serial, for debugging one test
```

- **Isolation.** Each test gets its own temp home, port and fast timing variables (`conftest.py`). Tests start detached `setsid` runners and a real `flotilla serve` with fake agents, without GNU `screen`. They never touch `~/.claude` or live sessions.
- **The `serial` marker** puts tests that assert an upper bound on a duration into one xdist group.
- **Don't run the whole suite serially;** it takes about 40 minutes. Run only the files your change touches, and the whole suite in parallel once, at the end.
- **Run long jobs in the background,** with a watcher, so the conversation stays responsive.
- **`tests/test_driver_contract.py`** runs the same scenarios against every driver's fake. A new driver must pass it.

Run `npm ci` in `frontend/` before combined verification. Full pytest runs typecheck, lint, formatting and a private build in `tests/test_codebase_memory.py`. `scripts/verify.sh` runs `npm test` first and stops on failure. Run the individual frontend checks only for targeted work. Deployment still needs its own build in the live checkout.

## The live board

The live serve runs **from this checkout** (`~/flotilla`), on whatever branch is checked out, bound to `FLOTILLA_BIND:FLOTILLA_PORT` (default `127.0.0.1:8005`; configure machine-specific defaults in git-ignored `local/flotilla.env`), started with `flotilla up` (tracked by `state/serve.pid`, logged to `state/serve.log`). The sessions' runners are separate detached `setsid` processes (`state/run/<id>.pid`, `state/run/<id>.log`) and keep running across serve restarts.

To deploy:

1. Run the whole suite and the review, on the branch you will deploy.
2. `cp graph.json state/graph.json.bak`. It is git-ignored, and switching to a branch that still tracks it can overwrite or delete it.
3. `git checkout <branch>`, `uv sync`, and `(cd frontend && npm run build)`. A frontend-only change is live after the build and a page reload, with no restart.
4. Restart serve:
   1. `uv run flotilla down`;
   2. `uv run flotilla up` (loads `local/flotilla.env` automatically, or pass `FLOTILLA_BIND=<host>` explicitly). Alternatively, run `uv run flotilla deploy`.
5. Check:
   - `curl -s -o /dev/null -w '%{http_code}' http://<FLOTILLA_BIND>:<FLOTILLA_PORT>/` gives 401 without auth;
   - `tail state/serve.log`;
   - the board lists every session as before.
6. Push `main` to `origin` (`git push origin main`) once the live deploy is verified.
7. Changes to prompts, `CLAUDE.md`, runner, driver and board tool code reach a session on its next Reload. Reload replaces its detached runner while resuming the conversation. Only the user decides when their sessions are reloaded or restarted.

Before testing a change with a real agent, run a scratch serve with its own `FLOTILLA_HOME` (a temp dir) and `FLOTILLA_PORT`. Unset `FLOTILLA_BIND` first, so it listens on 127.0.0.1 only and doesn't touch the live state.

## Where things are on this machine

- Claude transcripts: `~/.claude/projects/<folder slug>/<session id>.jsonl`, plus `<session id>/subagents/`. flotilla reads them; never write them.
- Antigravity: `state/antigravity/<id>.jsonl` (the normalized transcript) and `<id>.json` (the ACP session id).
- Board sessions: `manager` coordinates; `implementer` builds flotilla and receives flotilla bug reports. `flotilla board` prints the current state.
