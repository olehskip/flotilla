"""Tests for specs/usage-refresh-time.md D1-D8: Top bar usage refresh time."""

import json
import os
import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta

import pytest
from acp_fake import acp_config, acp_usage_calls, install_acp_fake
from codex_fake import install_codex_fake, requests
from board_ui_loader import BOARD_UI_LOADER
from conftest import REPO, needs_screen, wait_for
from ctl_fixtures import cli, events_of, post, start
from flotilla.coordination.messages import epoch
from flotilla.sdk import take_rate_limit
from flotilla.usage.usage_left import usage_left
from hypothesis import given
from hypothesis import strategies as st
from node_runner import run_node_eval
from sdk_fixtures import emit, install_sdk_fake, rate_limit_event, sdk, sdk_new  # noqa: F401
from test_agy_usage_left import _usage_payload
from test_alert_fixes import make_server

FRONTEND = REPO / "frontend"
SRC = FRONTEND / "src"
MODEL_TS = SRC / "entities" / "usage" / "model.ts"
SHELL_TSX = SRC / "app" / "Shell.tsx"
TSC = FRONTEND / "node_modules" / ".bin" / "tsc"
TS_DIR = FRONTEND / "node_modules" / "typescript"

HAS_NODE_TS = shutil.which("node") is not None and TS_DIR.exists()
HAS_TSC = shutil.which("node") is not None and TSC.exists()


# ---- Frontend Node/TS/React SSR helpers

NODE_PREAMBLE = BOARD_UI_LOADER + r"""
const fs = require("fs");
const path = require("path");
const ts = require("typescript");
const vm = require("vm");
const React = require("react");
const ReactDOMServer = require("react-dom/server");

const fakeProxy = new Proxy(function () { return fakeProxy; }, {
  get(_t, p) {
    if (p === "__esModule") return true;
    if (p === Symbol.toPrimitive) return () => "";
    return fakeProxy;
  },
  apply() { return fakeProxy; },
});

function loadTs(filePath, extraFooter = "", mocks = {}, fixedNow = Date.parse("2026-11-21T10:35:00.000Z")) {
  const pk = loadBoardUi(fixedNow);
  const abs = path.resolve(filePath);
  const src = fs.readFileSync(abs, "utf8") + "\n" + extraFooter;
  const { outputText } = ts.transpileModule(src, {
    fileName: abs,
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      jsx: ts.JsxEmit.ReactJSX,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
    },
  });
  const mod = { exports: {} };
  const req = (id) => {
    if (Object.prototype.hasOwnProperty.call(mocks, id)) return mocks[id];
    if (id === "react" || id === "react/jsx-runtime") return require(id);
    if (id === "#board-ui") return pk;
    if (id.endsWith("/api/http")) return { getJSON: async () => ({}) };
    return fakeProxy;
  };
  vm.runInNewContext(outputText, {
    exports: mod.exports, module: mod, require: req, React, console, Date, Math, Intl,
    Set, Map, Array, Object, JSON, Number, String, Boolean, Error, TypeError, RangeError,
    Symbol, Proxy, Promise, URLSearchParams, AbortController, AbortSignal,
  });
  return { exports: mod.exports, boardUi: pk };
}
"""


def _run_node(script: str, tz: str | None = None):
    proc = run_node_eval(NODE_PREAMBLE + "\n" + script, FRONTEND, tz=tz)
    assert proc.returncode == 0, f"node failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


# ---- D1: Newest timestamp across checked and updated


@pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
@pytest.mark.parametrize("tz", ["Europe/Kyiv", "America/New_York", "UTC"])
def test_d1_latest_refresh_ms_and_refreshed_at_across_windows(tz):
    """D1: latestRefreshMs picks the newest timestamp across checked and updated of multiple windows and refreshedAt formats it as HH:MM in Europe/Kyiv regardless of process TZ."""
    script = f"""
const {{ exports: model }} = loadTs({json.dumps(str(MODEL_TS))});
if (typeof model.latestRefreshMs !== "function") {{
  throw new Error("latestRefreshMs is not exported from model.ts");
}}
if (typeof model.refreshedAt !== "function") {{
  throw new Error("refreshedAt is not exported from model.ts");
}}
const limits = [
  {{ checked: "2026-11-21T10:31:15.200Z", updated: "2026-11-21T09:10:00.000Z" }},
  {{ checked: "2026-11-21T10:15:00.000Z", updated: "2026-11-21T10:00:00.000Z" }},
];
const afternoon = [{{ checked: "2026-11-21T15:04:00.000Z", updated: null }}];
const midnight = [{{ checked: "2026-11-21T22:05:00.000Z", updated: null }}];
const summerDst = [{{ checked: "2026-07-15T10:31:15.200Z", updated: null }}];
console.log(JSON.stringify({{
  ms: model.latestRefreshMs(limits),
  expectedMs: Date.parse("2026-11-21T10:31:15.200Z"),
  at: model.refreshedAt(limits),
  afternoon: model.refreshedAt(afternoon),
  midnight: model.refreshedAt(midnight),
  summerDst: model.refreshedAt(summerDst),
}}));
"""
    got = _run_node(script, tz=tz)
    assert got["ms"] == got["expectedMs"]
    assert got["at"] == "12:31"
    assert got["afternoon"] == "17:04"
    assert got["midnight"] == "00:05"
    assert got["summerDst"] == "13:31"


@pytest.mark.skipif(not HAS_TSC, reason="node or frontend tsc missing")
def test_d1_model_exports_typescript_signatures(tmp_path):
    """D1 (Interface): model.ts exports latestRefreshMs and refreshedAt accepting readonly Pick<RateLimit, 'checked' | 'updated'>[]."""
    probe = tmp_path / "usage_refresh_probe.ts"
    probe.write_text(
        f"import type {{ RateLimit }} from {json.dumps(str(MODEL_TS))};\n"
        f"import {{ latestRefreshMs, refreshedAt }} from {json.dumps(str(MODEL_TS))};\n"
        "const items: readonly Pick<RateLimit, 'checked' | 'updated'>[] = [\n"
        "  { checked: '2026-11-21T10:31:15.200Z', updated: '2026-11-21T09:10:00.000Z' },\n"
        "  { checked: null, updated: '2026-11-21T08:05:00.000Z' },\n"
        "];\n"
        "export const ms: number | null = latestRefreshMs(items);\n"
        "export const at: string | null = refreshedAt(items);\n"
    )
    proc = subprocess.run(
        [
            str(TSC),
            "--ignoreConfig",
            "--jsx",
            "react-jsx",
            "--noEmit",
            "--strict",
            "--target",
            "ES2022",
            "--lib",
            "ES2023,DOM",
            "--module",
            "ESNext",
            "--moduleResolution",
            "bundler",
            "--allowImportingTsExtensions",
            "--skipLibCheck",
            str(probe),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr


# ---- D2: checked null/blank fallback and updated newer than checked


@pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
def test_d2_checked_null_fallback_and_newer_updated():
    """D2: checked: null/empty/invalid falls back to updated, and a newer updated wins over an older checked."""
    script = f"""
const {{ exports: model }} = loadTs({json.dumps(str(MODEL_TS))});
if (typeof model.latestRefreshMs !== "function" || typeof model.refreshedAt !== "function") {{
  throw new Error("latestRefreshMs/refreshedAt missing from model.ts");
}}
const afterRestart = [{{ checked: null, updated: "2026-11-21T08:05:00.000Z" }}];
const newerUpdated = [{{ checked: "2026-11-21T10:00:00.000Z", updated: "2026-11-21T10:20:00.000Z" }}];
const emptyChecked = [{{ checked: "", updated: "2026-11-21T10:20:00.000Z" }}];
const badChecked = [{{ checked: "not-a-date", updated: "2026-11-21T10:20:00.000Z" }}];
const badUpdated = [{{ checked: "2026-11-21T10:20:00.000Z", updated: "not-a-date" }}];
console.log(JSON.stringify({{
  restartMs: model.latestRefreshMs(afterRestart),
  restartExpected: Date.parse("2026-11-21T08:05:00.000Z"),
  restartAt: model.refreshedAt(afterRestart),
  newerMs: model.latestRefreshMs(newerUpdated),
  newerExpected: Date.parse("2026-11-21T10:20:00.000Z"),
  newerAt: model.refreshedAt(newerUpdated),
  emptyCheckedAt: model.refreshedAt(emptyChecked),
  badCheckedAt: model.refreshedAt(badChecked),
  badUpdatedAt: model.refreshedAt(badUpdated),
}}));
"""
    got = _run_node(script)
    assert got["restartMs"] == got["restartExpected"]
    assert got["restartAt"] == "10:05"
    assert got["newerMs"] == got["newerExpected"]
    assert got["newerAt"] == "12:20"
    assert got["emptyCheckedAt"] == "12:20"
    assert got["badCheckedAt"] == "12:20"
    assert got["badUpdatedAt"] == "12:20"


# ---- D3: Empty/unparseable inputs and expired windows


@pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
def test_d3_empty_and_unparseable_inputs_return_null_and_render_nothing():
    """D3: empty or all-unparseable limits return null from latestRefreshMs/refreshedAt and <Refreshed> renders null."""
    script = f"""
const {{ exports: model }} = loadTs({json.dumps(str(MODEL_TS))});
const {{ exports: shell }} = loadTs(
  {json.dumps(str(SHELL_TSX))},
  "\\nexports.__Refreshed = Refreshed;\\n",
  {{ "../entities/usage/model": model }}
);
if (typeof model.latestRefreshMs !== "function" || typeof model.refreshedAt !== "function") {{
  throw new Error("latestRefreshMs/refreshedAt missing from model.ts");
}}
const cases = [
  [],
  [{{ checked: null, updated: null }}],
  [{{ checked: "", updated: "not-a-date" }}],
  [{{ checked: "   ", updated: "NaN" }}],
];
console.log(JSON.stringify(cases.map((limits) => ({{
  ms: model.latestRefreshMs(limits),
  at: model.refreshedAt(limits),
  html: ReactDOMServer.renderToStaticMarkup(React.createElement(shell.__Refreshed, {{ limits }})),
}}))));
"""
    results = _run_node(script)
    for item in results:
        assert item["ms"] is None, item
        assert item["at"] is None, item
        assert item["html"] == "", item


@pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
def test_d3_effective_limit_preserves_checked_and_updated_when_expired():
    """D3: effectiveLimit keeps checked and updated unchanged when resets_at has passed so refresh time remains visible."""
    script = f"""
const {{ exports: model }} = loadTs({json.dumps(str(MODEL_TS))});
if (typeof model.latestRefreshMs !== "function" || typeof model.refreshedAt !== "function") {{
  throw new Error("latestRefreshMs/refreshedAt missing from model.ts");
}}
const now = Date.parse("2026-11-21T12:00:00.000Z");
const expiredWithChecked = {{
  type: "agy_gemini_5h",
  utilization: 0.9,
  status: "rejected",
  resets_at: Math.floor(Date.parse("2026-11-21T11:00:00.000Z") / 1000),
  updated: "2026-11-21T10:15:00.000Z",
  checked: "2026-11-21T10:31:15.200Z",
  source_session: "s1",
}};
const expiredNullChecked = {{
  ...expiredWithChecked,
  checked: null,
}};
const eff1 = model.effectiveLimit(expiredWithChecked, now);
const eff2 = model.effectiveLimit(expiredNullChecked, now);
console.log(JSON.stringify({{
  eff1,
  eff2,
  at1: model.refreshedAt([eff1]),
  at2: model.refreshedAt([eff2]),
  ms1: model.latestRefreshMs([eff1]),
  expectedMs1: Date.parse("2026-11-21T10:31:15.200Z"),
}}));
"""
    got = _run_node(script)
    assert got["eff1"]["utilization"] == 0 and got["eff1"]["status"] == "allowed"
    assert got["eff1"]["checked"] == "2026-11-21T10:31:15.200Z"
    assert got["eff1"]["updated"] == "2026-11-21T10:15:00.000Z"
    assert got["eff2"]["checked"] is None
    assert got["eff2"]["updated"] == "2026-11-21T10:15:00.000Z"
    assert got["ms1"] == got["expectedMs1"]
    assert got["at1"] == "12:31"
    assert got["at2"] == "12:15"


# ---- D4: Property on latestRefreshMs and refreshedAt


def _iso_z(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{dt.microsecond // 1000:03d}Z"


def _iso_offset(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S+00:00")


_TS_STRATEGY = st.one_of(
    st.none(),
    st.just(""),
    st.just("   "),
    st.just("not-a-date"),
    st.just("2026-99-99T00:00:00Z"),
    st.datetimes(min_value=datetime(1970, 1, 2), max_value=datetime(2100, 1, 1), timezones=st.just(UTC)).map(_iso_z),
    st.datetimes(min_value=datetime(1970, 1, 2), max_value=datetime(2100, 1, 1), timezones=st.just(UTC)).map(
        _iso_offset
    ),
)

_LIMIT_STRATEGY = st.fixed_dictionaries({
    "type": st.sampled_from(["five_hour", "seven_day", "codex_five_hour", "agy_gemini_5h"]),
    "utilization": st.floats(min_value=0.0, max_value=1.0, allow_nan=False, allow_infinity=False),
    "status": st.sampled_from(["allowed", "allowed_warning", "rejected"]),
    "resets_at": st.one_of(st.none(), st.integers(min_value=1_700_000_000, max_value=2_000_000_000)),
    "checked": _TS_STRATEGY,
    "updated": _TS_STRATEGY,
    "source_session": st.just("s1"),
})


@pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
@given(data=st.data())
def test_d4_property_latest_refresh_ms_and_refreshed_at(data):
    """D4: latestRefreshMs equals max finite Date.parse across checked/updated, is permutation-invariant, and refreshedAt matches formatTimestamp(ms).slice(11, 16) iff non-null."""
    limits = data.draw(st.lists(_LIMIT_STRATEGY, min_size=0, max_size=8))
    permuted = data.draw(st.permutations(limits)) if limits else []
    script = f"""
const {{ exports: model, boardUi }} = loadTs({json.dumps(str(MODEL_TS))});
if (typeof model.latestRefreshMs !== "function" || typeof model.refreshedAt !== "function") {{
  throw new Error("latestRefreshMs/refreshedAt missing from model.ts");
}}
const limits = {json.dumps(limits)};
const permuted = {json.dumps(permuted)};
const parsed = [];
for (const item of limits) {{
  for (const field of [item.checked, item.updated]) {{
    if (typeof field === "string") {{
      const ms = Date.parse(field);
      if (Number.isFinite(ms)) parsed.push(ms);
    }}
  }}
}}
const expectedMs = parsed.length > 0 ? Math.max(...parsed) : null;
const expectedAt = expectedMs === null ? null : (boardUi.formatTimestamp(expectedMs)?.slice(11, 16) ?? null);
console.log(JSON.stringify({{
  expectedMs,
  expectedAt,
  gotMs: model.latestRefreshMs(limits),
  permMs: model.latestRefreshMs(permuted),
  gotAt: model.refreshedAt(limits),
  permAt: model.refreshedAt(permuted),
}}));
"""
    got = _run_node(script)
    assert got["gotMs"] == got["expectedMs"]
    assert got["permMs"] == got["expectedMs"]
    assert got["gotAt"] == got["expectedAt"]
    assert got["permAt"] == got["expectedAt"]
    if got["expectedMs"] is None:
        assert got["gotAt"] is None
    else:
        assert isinstance(got["gotAt"], str) and len(got["gotAt"]) == 5 and got["gotAt"][2] == ":"


# ---- D5: Top bar placement, line independence, and tooltip in Shell.tsx


@pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
@pytest.mark.parametrize("tz", ["Europe/Kyiv", "America/New_York"])
def test_d5_shell_refreshed_renders_tooltip_format_and_per_line_independence(tz):
    """D5: <Refreshed> renders pk-text-secondary with title 'Last refreshed: <formatTimestamp(ms)>' and ' · HH:MM', independent per provider line."""
    script = f"""
const {{ exports: model }} = loadTs({json.dumps(str(MODEL_TS))});
const {{ exports: shell }} = loadTs(
  {json.dumps(str(SHELL_TSX))},
  "\\nexports.__Refreshed = Refreshed;\\n",
  {{ "../entities/usage/model": model }}
);
const claude = [
  {{ type: "five_hour", checked: "2026-11-21T10:31:15.200Z", updated: "2026-11-21T09:10:00.000Z" }},
  {{ type: "seven_day", checked: "2026-11-21T10:15:00.000Z", updated: "2026-11-21T10:00:00.000Z" }},
];
const codex = [
  {{ type: "codex_five_hour", checked: "2026-11-21T08:00:00.000Z", updated: "2026-11-21T08:05:00.000Z" }},
];
const agyBefore = [
  {{ type: "agy_gemini_5h", checked: "2026-11-21T07:00:00.000Z", updated: "2026-11-21T07:00:00.000Z" }},
];
const agyAfter = [
  {{ type: "agy_gemini_5h", checked: "2026-11-21T11:45:09.000Z", updated: "2026-11-21T07:00:00.000Z" }},
];
const render = (limits) => ReactDOMServer.renderToStaticMarkup(
  React.createElement(shell.__Refreshed, {{ limits }})
);
console.log(JSON.stringify({{
  claudeBefore: render(claude),
  codexBefore: render(codex),
  agyBefore: render(agyBefore),
  claudeAfter: render(claude),
  codexAfter: render(codex),
  agyAfter: render(agyAfter),
}}));
"""
    got = _run_node(script, tz=tz)
    assert got["claudeBefore"] == '<span class="pk-text-secondary" title="Last refreshed: 2026-11-21 12:31:15"> · 12:31</span>'
    assert got["codexBefore"] == '<span class="pk-text-secondary" title="Last refreshed: 2026-11-21 10:05:00"> · 10:05</span>'
    assert got["agyBefore"] == '<span class="pk-text-secondary" title="Last refreshed: 2026-11-21 09:00:00"> · 09:00</span>'
    assert got["claudeAfter"] == got["claudeBefore"]
    assert got["codexAfter"] == got["codexBefore"]
    assert got["agyAfter"] == '<span class="pk-text-secondary" title="Last refreshed: 2026-11-21 13:45:09"> · 13:45</span>'


@pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")
def test_d5_shell_top_bar_usage_shows_each_providers_refresh_time():
    """Render the top bar and check the refresh timestamp on each provider line."""
    script = f"""
const {{ exports: model }} = loadTs({json.dumps(str(MODEL_TS))});
const limits = ["five_hour", "codex_five_hour", "agy_gemini_5h"].map((type, i) => ({{
  type, checked: "2026-11-21T10:0" + i + ":00Z", utilization: 0.3, status: "allowed",
}}));
const {{ exports: shell }} = loadTs(
  {json.dumps(str(SHELL_TSX))}, "exports.TopBarUsage = TopBarUsage;",
  {{
    "../entities/usage/model": model,
    "../entities/usage/provider": {{ useUsageLeft: () => ({{ usage: {{ data: {{ limits }} }} }}) }},
    "antd": {{ Popover: (p) => p.children }},
    "#board-ui": {{ ...loadBoardUi(Date.now()), useNow: () => Date.now() }},
  }}
);
const html = ReactDOMServer.renderToStaticMarkup(React.createElement(shell.TopBarUsage));
console.log(JSON.stringify(html.split('class="flotilla-top-usage-line"').slice(1)));
"""
    lines = _run_node(script)
    assert len(lines) == 3
    for index, (line, provider) in enumerate(zip(lines, ("Claude", "Codex", "Agy"), strict=True)):
        assert f"<strong>{provider}</strong>" in line
        assert f'Last refreshed: 2026-11-21 12:0{index}:00' in line


# ---- D6: Claude report updates checked even when utilization is unchanged


def test_d6_claude_sub_point_and_unchanged_updates_rate_limit_checked_without_logging(tmp_path):
    """D6: take_rate_limit updates server.rate_limit_checked[limit] and GET /api/usage-left checked without logging a rate_limit event when utilization changes < 1 point or is identical."""
    server, sid = make_server(tmp_path)
    base = {"type": "rate_limit", "rate_limit_type": "five_hour", "status": "allowed", "resets_at": 1795500000}

    take_rate_limit(server, {**base, "utilization": 0.28}, sid)
    logged = [e for e in server.log.events if e["type"] == "rate_limit" and e.get("rate_limit_type") == "five_hour"]
    assert len(logged) == 1
    first_updated = logged[0]["ts"]
    assert server.rate_limit_checked["five_hour"] == first_updated

    time.sleep(0.05)
    t0 = time.time()
    take_rate_limit(server, {**base, "utilization": 0.282}, sid)
    t1 = time.time()

    logged_after_sub = [
        e for e in server.log.events if e["type"] == "rate_limit" and e.get("rate_limit_type") == "five_hour"
    ]
    assert len(logged_after_sub) == 1
    checked_sub = server.rate_limit_checked["five_hour"]
    assert t0 - 0.005 <= epoch(checked_sub) <= t1 + 0.005
    assert epoch(checked_sub) > epoch(first_updated)

    row = {i["type"]: i for i in usage_left(server)["limits"]}["five_hour"]
    assert row["updated"] == first_updated
    assert row["checked"] == checked_sub

    time.sleep(0.05)
    take_rate_limit(server, {**base, "utilization": 0.282}, sid)
    logged_after_same = [
        e for e in server.log.events if e["type"] == "rate_limit" and e.get("rate_limit_type") == "five_hour"
    ]
    assert len(logged_after_same) == 1
    row_same = {i["type"]: i for i in usage_left(server)["limits"]}["five_hour"]
    assert row_same["updated"] == first_updated
    assert epoch(row_same["checked"]) > epoch(checked_sub)
    assert server.rate_limit_checked["five_hour"] == row_same["checked"]


@needs_screen
def test_d6_claude_live_rate_limit_event_updates_checked_via_http(sdk):
    """D6: a live Claude RateLimitEvent moving 0.28 -> 0.282 logs no new rate_limit event and immediately updates GET /api/usage-left checked with updated unchanged."""
    start(sdk)
    _, sid = sdk_new(sdk)

    def info(util):
        return {
            "status": "allowed",
            "rateLimitType": "five_hour",
            "utilization": None,
            "resetsAt": 1795500000,
            "unifiedWindows": {"five_hour": {"status": "allowed", "utilization": util, "resetsAt": 1795500000}},
        }

    def five_hour():
        return {i["type"]: i for i in sdk.get_json("/api/usage-left").get("limits", [])}.get("five_hour")

    def five_events():
        return [e for e in events_of(sdk, "rate_limit") if e.get("rate_limit_type") == "five_hour"]

    emit(sdk, sid, rate_limit_event(sid, info(0.28)))
    first = wait_for(five_hour, 10, 0.2)
    assert first, sdk.get_json("/api/usage-left")
    assert len(five_events()) == 1

    time.sleep(0.2)
    t0 = time.time()
    emit(sdk, sid, rate_limit_event(sid, info(0.282)))
    second = wait_for(lambda: (s := five_hour()) and s["checked"] != first["checked"] and s, 10, 0.2)
    t1 = time.time()
    assert second, five_hour()
    assert len(five_events()) == 1
    assert second["updated"] == first["updated"]
    assert t0 - 0.05 <= epoch(second["checked"]) <= t1 + 0.05
    assert epoch(second["checked"]) > epoch(second["updated"])


# ---- D7: Antigravity /usage check updates checked across start, post-turn, and idle poll


@needs_screen
def test_d7_agy_unchanged_usage_updates_checked_across_start_turn_and_idle_poll(ctl, monkeypatch):
    """D7: Antigravity agy -p /usage with unchanged values updates checked for every emitted bucket across start, post-turn, and idle poll without logging new rate_limit events."""
    install_sdk_fake(ctl)
    install_acp_fake(ctl)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)

    t_reset = (datetime.now(UTC).replace(microsecond=0) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    payload = _usage_payload([
        {"id": "gemini-5h", "remaining_fraction": 0.6, "reset_time": t_reset},
        {"id": "3p-weekly", "remaining_fraction": 0.25, "reset_time": t_reset},
    ])
    acp_config(ctl, usage_response=payload)
    start(ctl, FLOTILLA_AGY_USAGE_INTERVAL="0.6")
    n, _ = sdk_new(ctl, "--driver", "antigravity")

    def agy_limits():
        return {
            i["type"]: i
            for i in ctl.get_json("/api/usage-left").get("limits", [])
            if i["type"].startswith("agy_")
        }

    # 1. Startup probe
    at_start = wait_for(lambda: (g := agy_limits()) and {"agy_gemini_5h", "agy_3p_weekly"} <= set(g) and g, 15, 0.1)
    assert at_start, ctl.get_json("/api/usage-left")
    assert len(events_of(ctl, "rate_limit")) == 2
    start_checked = {k: at_start[k]["checked"] for k in ("agy_gemini_5h", "agy_3p_weekly")}
    start_updated = {k: at_start[k]["updated"] for k in ("agy_gemini_5h", "agy_3p_weekly")}

    # 2. Post-turn probe with identical buckets
    time.sleep(0.1)
    assert post(ctl, f"/api/sessions/{n}/send", {"text": "refresh after turn"})[0] == 200
    after_turn = wait_for(
        lambda: (
            (g := agy_limits())
            and all(epoch(g[k]["checked"]) > epoch(start_checked[k]) for k in start_checked)
            and g
        ),
        15,
        0.1,
    )
    assert after_turn, agy_limits()
    assert {k: after_turn[k]["updated"] for k in start_updated} == start_updated
    assert len(events_of(ctl, "rate_limit")) == 2
    turn_checked = {k: after_turn[k]["checked"] for k in ("agy_gemini_5h", "agy_3p_weekly")}

    # 3. Idle poll probe with identical buckets (no turn sent)
    after_idle = wait_for(
        lambda: (
            (g := agy_limits())
            and all(epoch(g[k]["checked"]) > epoch(turn_checked[k]) for k in turn_checked)
            and g
        ),
        15,
        0.1,
    )
    assert after_idle, agy_limits()
    assert {k: after_idle[k]["updated"] for k in start_updated} == start_updated
    assert len(events_of(ctl, "rate_limit")) == 2


@needs_screen
@pytest.mark.parametrize(
    ("case", "bad_cfg"),
    [
        ("nonzero", {"usage_error": 2}),
        ("timeout", {"usage_delay": 2.0}),
        ("invalid_json", {"usage_response": "{not valid json"}),
        ("empty", {"usage_response": _usage_payload([])}),
    ],
)
def test_d7_agy_failed_or_empty_usage_leaves_checked_unchanged(ctl, monkeypatch, case, bad_cfg):
    """D7: when agy -p /usage exits non-zero, times out, returns invalid JSON, or yields [], checked is unchanged."""
    install_sdk_fake(ctl)
    install_acp_fake(ctl)
    for k in [k for k in list(os.environ) if k.startswith(("ANTHROPIC_", "CLAUDE_CODE_"))]:
        monkeypatch.delenv(k)
    ctl.state.mkdir(mode=0o700, exist_ok=True)
    ctl.state.chmod(0o700)

    t_reset = (datetime.now(UTC).replace(microsecond=0) + timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
    acp_config(ctl, usage_response=_usage_payload([{"id": "gemini-5h", "remaining_fraction": 0.6, "reset_time": t_reset}]))
    start(ctl, FLOTILLA_AGY_USAGE_TIMEOUT="0.4")
    n, _ = sdk_new(ctl, "--driver", "antigravity")

    def gem():
        return {i["type"]: i for i in ctl.get_json("/api/usage-left").get("limits", [])}.get("agy_gemini_5h")

    initial = wait_for(gem, 15, 0.1)
    assert initial, ctl.get_json("/api/usage-left")
    assert wait_for(lambda: len(acp_usage_calls(ctl)) >= 1, 10, 0.05)

    acp_config(ctl, **bad_cfg)
    time.sleep(0.1)
    assert post(ctl, f"/api/sessions/{n}/send", {"text": f"trigger-{case}"})[0] == 200
    assert wait_for(lambda: len(acp_usage_calls(ctl)) >= 2, 10, 0.05), acp_usage_calls(ctl)
    time.sleep(0.8 if case == "timeout" else 0.4)

    after = gem()
    assert after is not None
    assert after["checked"] == initial["checked"], (case, initial, after)
    assert after["updated"] == initial["updated"], (case, initial, after)
    assert len(events_of(ctl, "rate_limit")) == 1


# ---- D8: Codex rate-limit report updates checked and renders on the Codex line


@needs_screen
def test_d8_codex_rate_limits_read_unchanged_updates_checked(flotilla, monkeypatch):
    """D8: Codex account/rateLimits/read with unchanged values updates checked in GET /api/usage-left without logging duplicate rate_limit events."""
    monkeypatch.setenv("CODEX_HOME", str(flotilla.user_home / ".codex"))
    install_codex_fake(flotilla)
    start(flotilla)

    name, _ = sdk_new(flotilla, "--driver", "codex")

    def codex_limits():
        return {
            i["type"]: i
            for i in flotilla.get_json("/api/usage-left").get("limits", [])
            if i["type"].startswith("codex_")
        }

    first = wait_for(lambda: (g := codex_limits()) and {"codex_five_hour", "codex_seven_day"} <= set(g) and g, 12, 0.1)
    assert first, flotilla.get_json("/api/usage-left")
    assert len(events_of(flotilla, "rate_limit")) == 2
    first_updated = {k: first[k]["updated"] for k in ("codex_five_hour", "codex_seven_day")}
    first_checked = {k: first[k]["checked"] for k in ("codex_five_hour", "codex_seven_day")}

    time.sleep(0.1)
    status, body = post(flotilla, f"/api/sessions/{name}/stop", {}, timeout=60)
    assert status == 200, body
    assert flotilla.wait_session(name, {"running": False}, timeout=20)["running"] is False

    resumed = cli(flotilla, "resume", name, timeout=60)
    assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)
    assert wait_for(lambda: len(requests(flotilla, "account/rateLimits/read")) >= 2, 12, 0.1)

    second = wait_for(
        lambda: (
            (g := codex_limits())
            and all(epoch(g[k]["checked"]) > epoch(first_checked[k]) for k in first_checked)
            and g
        ),
        12,
        0.1,
    )
    assert second, codex_limits()
    assert {k: second[k]["updated"] for k in first_updated} == first_updated
    assert len(events_of(flotilla, "rate_limit")) == 2


@needs_screen
def test_d8_codex_rate_limits_updated_unchanged_updates_checked(flotilla, monkeypatch):
    """D8: Codex account/rateLimits/updated with unchanged values updates checked in GET /api/usage-left without logging duplicate rate_limit events."""
    monkeypatch.setenv("CODEX_HOME", str(flotilla.user_home / ".codex"))
    install_codex_fake(flotilla)
    codex_bin = flotilla.bin / "codex"
    wrapper_addition = """
class TriggerAppServer(AppServer):
    def run(self):
        import queue
        pending = queue.Queue()
        def read():
            for line in sys.stdin:
                pending.put(json.loads(line))
            pending.put(None)
        threading.Thread(target=read, daemon=True).start()
        while True:
            try:
                message = pending.get(timeout=0.02)
            except queue.Empty:
                pass
            else:
                if message is None:
                    return
                self.handle(message)
            if self.mcp_pending and not (self.out / "hold-mcp").exists():
                self.mcp_pending = False
                notification(
                    "mcpServer/startupStatus/updated",
                    threadId=self.thread_id, name="flotilla", status="ready",
                    error=None, failureReason=None,
                )
            push = self.out / "push-rate-limits"
            if push.exists():
                push.unlink(missing_ok=True)
                notification("account/rateLimits/updated", rateLimits=dict(LIMITS))
            if self.turn is not None:
                release = self.out / f"{self.thread_id}.release"
                if " [hold]" not in self.turn_text or release.exists():
                    release.unlink(missing_ok=True)
                    self.finish_turn("completed")

AppServer = TriggerAppServer
"""
    original = codex_bin.read_text()
    marker = 'if __name__ == "__main__":'
    assert marker in original
    codex_bin.write_text(original.replace(marker, wrapper_addition + "\n" + marker))
    codex_bin.chmod(0o755)

    start(flotilla)
    sdk_new(flotilla, "--driver", "codex")

    def codex_limits():
        return {
            i["type"]: i
            for i in flotilla.get_json("/api/usage-left").get("limits", [])
            if i["type"].startswith("codex_")
        }

    first = wait_for(lambda: (g := codex_limits()) and {"codex_five_hour", "codex_seven_day"} <= set(g) and g, 12, 0.1)
    assert first, flotilla.get_json("/api/usage-left")
    assert len(events_of(flotilla, "rate_limit")) == 2
    first_updated = {k: first[k]["updated"] for k in ("codex_five_hour", "codex_seven_day")}
    first_checked = {k: first[k]["checked"] for k in ("codex_five_hour", "codex_seven_day")}

    time.sleep(0.1)
    (flotilla.out / "codex" / "push-rate-limits").touch()

    second = wait_for(
        lambda: (
            (g := codex_limits())
            and all(epoch(g[k]["checked"]) > epoch(first_checked[k]) for k in first_checked)
            and g
        ),
        12,
        0.1,
    )
    assert second, codex_limits()
    assert {k: second[k]["updated"] for k in first_updated} == first_updated
    assert len(events_of(flotilla, "rate_limit")) == 2
