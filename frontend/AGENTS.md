# flotilla board frontend

Vite, React, TypeScript and Ant Design 6 build into `dist/`, served by `flotilla serve` on
the same origin. Install the public dependencies with `npm ci`. Run `../scripts/verify.sh` for combined verification. It runs full pytest (including typecheck, lint, formatting and build) and Vitest.
For frontend-only verification, run `npm test`, `npm run typecheck`, `npm run lint`, `npm run format:check` and `npm run build`.

Development: `npm run dev` proxies `/api` to `FLOTILLA_BACKEND` (default `http://127.0.0.1:8005`);
`FLOTILLA_MOCK=1 npm run dev` answers `/api` from the fixtures in `dev/mock.ts` instead.

## UI

Before a UI change, read [panel UI](docs/panel-ui.md). Use Ant Design and the board's shared
components and hooks from `#board-ui` (`src/ui/board`). Reuse the board's layout utilities and
theme variables for spacing, truncation, status colors and scrolling.

## Abstraction-first

- Extend typed registries and dispatch tables such as `src/entities/notify/alertRegistry.tsx`. No feature-specific `if (kind === ...)` or `if (driver === ...)` ladders.
- Reuse libraries through shared components. Use `<ZoomPanViewport>` for `react-zoom-pan-pinch`, `ColumnChart` for column charts, `AlertCard` for notifications and `sessionCells.tsx` for session table cells. Keep request handling in shared API helpers and hooks.
- Read capabilities from the API and treat missing flags as false. Keep driver behavior in `flotilla/drivers/base.py` and shared UI behavior in one module per concern. Never copy capability, alert or policy sets into pages.
