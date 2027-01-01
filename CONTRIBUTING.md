# Contributing to Flotilla

Thanks for helping improve Flotilla! A bug report with steps to reproduce it, a clearer guide, or a focused pull request is a great way to start. For security issues, follow the [private reporting instructions](SECURITY.md).

## Set up a checkout

On Linux, install Git, Python 3.13+, [uv](https://docs.astral.sh/uv/), and Node.js 22+ with npm. From the repository root, install the dependencies and build the web board.

```bash
uv sync
(cd frontend && npm ci && npm run build)
uv run flotilla doctor
```

To explore the UI with sample data, run `(cd frontend && FLOTILLA_MOCK=1 npm run dev)`. For real sessions, follow [Getting started](docs/guides/getting-started.md). Keep machine-specific settings in the Git-ignored `local/flotilla.env` file and use synthetic data in examples and screenshots.

## Design your change

- **Start with behavior.** Describe user-visible changes in [behavior](docs/behaviour.md). Keep the [design notes](docs/design.md) current and record non-obvious trade-offs in [decisions](docs/decisions.md).
- **Keep features driver-agnostic.** Each driver extends [`Driver`](flotilla/drivers/base.py) and registers in [`DRIVERS`](flotilla/drivers/__init__.py). Put shared behavior on the base class. Outside `flotilla/drivers/`, use capabilities and hooks. Treat missing capabilities as disabled. See the [driver guide](docs/drivers.md).
- **Abstraction first.** Extend declarative registries such as [alert types](flotilla/coordination/alert_types.py), [guardrail rules](flotilla/safety/guardrails.py), and [watch checkers](flotilla/telemetry/watch_checks.py). Keep policy in one place and reuse [shared UI components](frontend/docs/panel-ui.md).
- **Preserve the event log.** Only `flotilla serve` writes `state/flotilla.db`. Add an event for new durable state, fold it in [`flotilla/log.py`](flotilla/log.py), and document it in the [API reference](docs/api.md).

## Check your work

Add a regression test for a bug or cover the new behavior. Python tests use isolated temporary homes and fake drivers. Start with the relevant test file, then run the full suite in parallel before opening a pull request.

Full verification requires Playwright and Chromium. Run this once as the user who runs pytest, using the default npm and Playwright caches (`~/.npm/_npx` and `~/.cache/ms-playwright`). Omit `--with-deps` if the Linux browser libraries are already installed.

```bash
npx --yes playwright@1.65.2 install --with-deps chromium
```

```bash
uv run pytest tests/test_docs_and_screenshots.py
scripts/verify.sh
uvx ruff format --check
```

GitHub Actions splits the Python suite across 12 jobs with four workers each. To list the modules for the first job, run `python3 scripts/ci_shards.py 1 12` from the repository root. `scripts/ci_weights.json` records rounded seconds per module across setup, call and teardown. New and short modules default to one second. Local pytest runs keep their usual selection.

The verification script runs Vitest before full pytest. Pytest already runs typecheck, lint, formatting and a private build. For frontend-only verification, run these checks from the repository root.

```bash
(cd frontend && npm test && npm run typecheck && npm run lint && npm run format:check && npm run build)
```

For VS Code extension changes, run `(cd vscode-ext && npm run typecheck && npm test)`. The extension can use TypeScript from the frontend installation.

## Open a pull request

Create a topic branch from `main` and keep each commit message to one line. Summarize what changed and how you tested it. Include a screenshot for visible UI changes.

Contributions are licensed under the same terms as Flotilla, the [GNU Affero General Public License v3.0 only](LICENSE) (`AGPL-3.0-only`).
