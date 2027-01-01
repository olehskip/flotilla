#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

# Without these dependencies pytest skips the frontend npm checks.
if ! command -v node >/dev/null || [ ! -d frontend/node_modules/typescript ]; then
    echo "Install Node.js and run (cd frontend && npm ci) before verification." >&2
    exit 1
fi

# Pytest requires a cached Chromium build even when Playwright can launch elsewhere.
if ! node --input-type=module -e '
    import { readdirSync } from "node:fs";
    import { homedir } from "node:os";
    import { chromiumExecutable, loadPlaywright } from "./frontend/e2e/phone-shake.mjs";
    const { chromium } = await loadPlaywright();
    const builds = readdirSync(homedir() + "/.cache/ms-playwright");
    if (!builds.some(name => name.startsWith("chromium-"))) {
        throw new Error("Missing cached Chromium build");
    }
    const browser = await chromium.launch({ executablePath: chromiumExecutable() });
    await browser.close();
'; then
    echo "Browser tests require Playwright and Chromium. Run npx --yes playwright@1.65.2 install --with-deps chromium" >&2
    exit 1
fi

# Catch frontend failures before starting the longer integration suite.
(cd frontend && npm test)
exec uv run pytest --failed-first
