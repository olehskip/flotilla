"""Node-backed tests for Doing and session visibility preferences."""

import json
import re

import pytest
from test_usage_refresh_time import HAS_NODE_TS, SRC, _run_node

PREFS_TS = SRC / "entities" / "sessions" / "doingPrefs.ts"
QUESTION_FORM_TSX = SRC / "entities" / "sessions" / "QuestionForm.tsx"
STYLES_CSS = SRC / "styles.css"
KEY = "flotilla.doing"
DEFAULT = {
    "hidden": False,
    "sideHidden": False,
    "phoneCollapseLevel": 0,
    "collapsed": dict.fromkeys(
        ("now", "runs", "watches", "jobs", "tasks", "subagents", "background", "automation", "mcp"),
        False,
    ),
}


pytestmark = pytest.mark.skipif(not HAS_NODE_TS, reason="node or frontend typescript missing")

STORAGE_HARNESS = r"""
const values = new Map(Object.entries(initial));
const writes = [];
const localStorage = {
  getItem(key) {
    if (failReads) throw new Error("storage read denied");
    return values.get(key) ?? null;
  },
  setItem(key, value) {
    if (failWrites) throw new Error("storage write denied");
    writes.push([key, JSON.parse(value)]);
    values.set(key, value);
  },
};

Object.defineProperty(globalThis, "localStorage", { configurable: true, value: localStorage });
globalThis.window = Object.assign(new EventTarget(), { localStorage });
globalThis.addEventListener = window.addEventListener.bind(window);

function receiveStorageChange(key, newValue) {
  const oldValue = values.get(key) ?? null;
  if (key === null) values.clear();
  else if (newValue === null) values.delete(key);
  else values.set(key, newValue);
  window.dispatchEvent(Object.assign(new Event("storage"), {
    key, oldValue, newValue, storageArea: localStorage,
  }));
}
require.extensions[".ts"] = (mod, filename) => {
  const { outputText } = ts.transpileModule(fs.readFileSync(filename, "utf8"), {
    fileName: filename,
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  mod._compile(outputText, filename);
};

function importPrefs() {
  delete require.cache[prefsFile];
  return require(prefsFile);
}

const prefs = importPrefs();
"""


def _prefs_result(body, initial=None, *, fail_reads=False, fail_writes=False):
    """Run a Doing preference scenario with isolated local storage."""
    assert PREFS_TS.is_file(), f"Doing preference module is missing: {PREFS_TS}"
    config = "\n".join(
        f"const {name} = {json.dumps(value)};"
        for name, value in {
            "prefsFile": str(PREFS_TS),
            "initial": initial or {},
            "failReads": fail_reads,
            "failWrites": fail_writes,
        }.items()
    )
    return _run_node(config + STORAGE_HARNESS + body)


@pytest.mark.parametrize("stored", [None, "{", "null", "[]"], ids=["missing", "malformed", "null", "array"])
def test_doing_defaults_when_storage_missing_or_malformed(stored):
    """D6. Default to visible with all six sections expanded."""
    initial = {} if stored is None else {KEY: stored}
    assert _prefs_result("console.log(JSON.stringify(prefs.getDoingPrefs()));", initial) == DEFAULT


def test_doing_reads_only_known_boolean_fields():
    """D6. Keep the valid Jobs flag and default the invalid Tasks flag."""
    stored = {"hidden": "true", "collapsed": {"jobs": True, "tasks": "true", "unknown": True}, "unknown": True}
    expected = {**DEFAULT, "collapsed": {**DEFAULT["collapsed"], "jobs": True}}
    assert _prefs_result("console.log(JSON.stringify(prefs.getDoingPrefs()));", {KEY: json.dumps(stored)}) == expected


@pytest.mark.parametrize(
    ("change", "initial_hidden", "desired"),
    [
        (
            "prefs.setDoingHidden(true);",
            False,
            {**DEFAULT, "hidden": True, "collapsed": {**DEFAULT["collapsed"], "jobs": True}},
        ),
        (
            "prefs.setDoingSectionCollapsed('runs', true);",
            True,
            {**DEFAULT, "hidden": True, "collapsed": {**DEFAULT["collapsed"], "runs": True, "jobs": True}},
        ),
    ],
    ids=["hide-panel", "collapse-section"],
)
def test_doing_setter_persists_only_its_field_and_restores_on_reimport(change, initial_hidden, desired):
    """D6. Persist only the Doing record and round-trip the updated field."""
    stored = {"hidden": initial_hidden, "collapsed": {**DEFAULT["collapsed"], "jobs": True}}
    got = _prefs_result(
        change + """
console.log(JSON.stringify({
  snapshot: prefs.getDoingPrefs(),
  writes,
  restored: importPrefs().getDoingPrefs(),
}));
""",
        {KEY: json.dumps(stored), "flotilla.unrelated": '"keep"'},
    )
    assert got == {"snapshot": desired, "writes": [[KEY, desired]], "restored": desired}


@pytest.mark.parametrize(("fail_reads", "fail_writes"), [(True, False), (False, True)], ids=["read", "write"])
def test_doing_setters_update_memory_when_storage_throws(fail_reads, fail_writes):
    """D6. Keep the choice for the current page after a storage exception."""
    got = _prefs_result(
        """
const initialSnapshot = structuredClone(prefs.getDoingPrefs());
prefs.setDoingSectionCollapsed("jobs", true);
prefs.setDoingHidden(true);
console.log(JSON.stringify({ initialSnapshot, snapshot: prefs.getDoingPrefs() }));
""",
        fail_reads=fail_reads,
        fail_writes=fail_writes,
    )
    expected = {**DEFAULT, "hidden": True, "collapsed": {**DEFAULT["collapsed"], "jobs": True}}
    assert got == {"initialSnapshot": DEFAULT, "snapshot": expected}


def test_doing_tab_edit_preserves_other_tabs_changes_before_storage_event():
    """D5/D6. Keep independent changes when both tabs start from the same snapshot."""
    got = _prefs_result(
        """
const secondTab = importPrefs();
prefs.setDoingSectionCollapsed("jobs", true);
secondTab.setDoingSectionCollapsed("tasks", true);
console.log(JSON.stringify({
  snapshot: secondTab.getDoingPrefs(),
  restored: importPrefs().getDoingPrefs(),
}));
"""
    )
    expected = {**DEFAULT, "collapsed": {**DEFAULT["collapsed"], "jobs": True, "tasks": True}}
    assert got == {"snapshot": expected, "restored": expected}


def test_doing_uses_storage_changes_from_other_tabs():
    """D5/D6. Refresh the device preference on external edits and deletion."""
    got = _prefs_result(
        """
receiveStorageChange("flotilla.doing", JSON.stringify({ hidden: true, collapsed: { jobs: true } }));
const updated = prefs.getDoingPrefs();
receiveStorageChange("flotilla.doing", null);
console.log(JSON.stringify({ updated, cleared: prefs.getDoingPrefs(), writes }));
"""
    )
    expected = {**DEFAULT, "hidden": True, "collapsed": {**DEFAULT["collapsed"], "jobs": True}}
    assert got == {"updated": expected, "cleared": DEFAULT, "writes": []}


@pytest.mark.parametrize("flag", [{}, {"sideHidden": "true"}, {"sideHidden": 1}], ids=["legacy", "string", "number"])
def test_doing_side_is_visible_when_saved_flag_is_missing_or_invalid(flag):
    """D6. Keep legacy Doing choices and default the pair to visible."""
    stored = {"hidden": True, "collapsed": {"jobs": True}, **flag}
    expected = {**DEFAULT, "hidden": True, "collapsed": {**DEFAULT["collapsed"], "jobs": True}}
    assert _prefs_result("console.log(JSON.stringify(prefs.getDoingPrefs()));", {KEY: json.dumps(stored)}) == expected


def test_doing_side_hidden_is_restored_on_reimport():
    """D6. Keep a saved true flag on a new module load."""
    stored = {**DEFAULT, "sideHidden": True}
    assert _prefs_result(
        "console.log(JSON.stringify(importPrefs().getDoingPrefs()));",
        {KEY: json.dumps(stored)},
    ) == stored


@pytest.mark.parametrize("side_hidden", [True, False], ids=["hide", "show"])
def test_doing_side_setter_writes_one_key_and_preserves_doing_choices(side_hidden):
    """D6. Persist only the shared Doing record and retain its other fields."""
    stored = {
        **DEFAULT,
        "sideHidden": not side_hidden,
        "hidden": True,
        "collapsed": {**DEFAULT["collapsed"], "jobs": True},
    }
    expected = {**stored, "sideHidden": side_hidden}
    got = _prefs_result(
        f"prefs.setDoingSideHidden?.({json.dumps(side_hidden)});" + """
console.log(JSON.stringify({
  snapshot: prefs.getDoingPrefs(),
  writes,
  restored: importPrefs().getDoingPrefs(),
}));
""",
        {KEY: json.dumps(stored), "flotilla.unrelated": '"keep"'},
    )
    assert got == {"snapshot": expected, "writes": [[KEY, expected]], "restored": expected}


def test_doing_side_survives_stale_tabs_edit_of_another_flag():
    """D6. Merge a section change with a pair visibility change already saved elsewhere."""
    got = _prefs_result(
        """
values.set("flotilla.doing", JSON.stringify({ sideHidden: true }));
prefs.setDoingSectionCollapsed("jobs", true);
console.log(JSON.stringify({ snapshot: prefs.getDoingPrefs(), restored: importPrefs().getDoingPrefs() }));
"""
    )
    expected = {**DEFAULT, "sideHidden": True, "collapsed": {**DEFAULT["collapsed"], "jobs": True}}
    assert got == {"snapshot": expected, "restored": expected}


def test_doing_side_uses_external_storage_update_and_clear():
    """D6. Follow the pair flag from another tab and restore defaults on clear."""
    got = _prefs_result(
        """
receiveStorageChange("flotilla.doing", JSON.stringify({ sideHidden: true }));
const updated = prefs.getDoingPrefs();
receiveStorageChange(null, null);
console.log(JSON.stringify({ updated, cleared: prefs.getDoingPrefs(), writes }));
"""
    )
    assert got == {"updated": {**DEFAULT, "sideHidden": True}, "cleared": DEFAULT, "writes": []}


@pytest.mark.parametrize(("fail_reads", "fail_writes"), [(True, False), (False, True)], ids=["read", "write"])
def test_doing_side_setter_remembers_both_choices_when_storage_throws(fail_reads, fail_writes):
    """D6. Hide and restore the pair in memory when local storage is blocked."""
    got = _prefs_result(
        """
prefs.setDoingSideHidden?.(true);
const hidden = prefs.getDoingPrefs().sideHidden;
prefs.setDoingSideHidden?.(false);
console.log(JSON.stringify({ hidden, shown: prefs.getDoingPrefs().sideHidden }));
""",
        fail_reads=fail_reads,
        fail_writes=fail_writes,
    )
    assert got == {"hidden": True, "shown": False}


@pytest.mark.parametrize(
    "field",
    [{}, {"phoneCollapseLevel": None}, {"phoneCollapseLevel": True},
     {"phoneCollapseLevel": "2"}, {"phoneCollapseLevel": -1},
     {"phoneCollapseLevel": 3}, {"phoneCollapseLevel": 1.5},
     {"phoneCollapseLevel": [2]}, {"phoneCollapseLevel": {"level": 1}}],
    ids=["legacy", "null", "boolean", "string", "negative", "too-high", "fraction", "array", "object"],
)
def test_phone_collapse_defaults_to_zero_for_missing_or_invalid_field(field):
    """D7. Accept only the three numeric levels and keep the legacy flags."""
    stored = {"hidden": True, "sideHidden": True, "collapsed": {"jobs": True}, **field}
    expected = {**DEFAULT, "hidden": True, "sideHidden": True, "collapsed": {**DEFAULT["collapsed"], "jobs": True}}
    assert _prefs_result("console.log(JSON.stringify(prefs.getDoingPrefs()));", {KEY: json.dumps(stored)}) == expected


@pytest.mark.parametrize("level", [0, 1, 2])
def test_phone_collapse_setter_round_trips_each_level(level):
    """D7. A level change writes the shared key and preserves the other settings."""
    stored = {
        **DEFAULT,
        "phoneCollapseLevel": (level + 1) % 3,
        "hidden": True,
        "sideHidden": True,
        "collapsed": {**DEFAULT["collapsed"], "jobs": True},
    }
    expected = {**stored, "phoneCollapseLevel": level}
    got = _prefs_result(
        f"prefs.setPhoneCollapseLevel?.({level});" + """
console.log(JSON.stringify({
  snapshot: prefs.getDoingPrefs(),
  writes,
  restored: importPrefs().getDoingPrefs(),
}));
""",
        {KEY: json.dumps(stored), "flotilla.unrelated": '"keep"'},
    )
    assert got == {"snapshot": expected, "writes": [[KEY, expected]], "restored": expected}


@pytest.mark.parametrize(
    ("edit", "other_fields"),
    [
        ('secondTab.setDoingSectionCollapsed("jobs", true);', {"collapsed": {**DEFAULT["collapsed"], "jobs": True}}),
        ("secondTab.setDoingSideHidden(true);", {"sideHidden": True}),
    ],
    ids=["section", "pair"],
)
def test_phone_collapse_survives_stale_tab_edit(edit, other_fields):
    """D7. A second tab preserves the latest collapse level before receiving a storage event."""
    stored = {**DEFAULT, "phoneCollapseLevel": 2}
    got = _prefs_result(
        """
const secondTab = importPrefs();
prefs.setPhoneCollapseLevel?.(2);
""" + edit + """
console.log(JSON.stringify({ snapshot: secondTab.getDoingPrefs(), restored: importPrefs().getDoingPrefs() }));
"""
    )
    expected = {**stored, **other_fields}
    assert got == {"snapshot": expected, "restored": expected}


def test_phone_collapse_uses_external_storage_update_and_clear():
    """D7. An external write applies the new level and clearing storage restores zero."""
    got = _prefs_result(
        """
receiveStorageChange("flotilla.doing", JSON.stringify({ phoneCollapseLevel: 2 }));
const changed = prefs.getDoingPrefs().phoneCollapseLevel;
receiveStorageChange(null, null);
console.log(JSON.stringify({ changed, cleared: prefs.getDoingPrefs().phoneCollapseLevel, writes }));
"""
    )
    assert got == {"changed": 2, "cleared": 0, "writes": []}


@pytest.mark.parametrize(("fail_reads", "fail_writes"), [(True, False), (False, True)], ids=["read", "write"])
def test_phone_collapse_changes_levels_in_memory_when_storage_throws(fail_reads, fail_writes):
    """D7. A storage exception leaves the current page able to change its level."""
    got = _prefs_result(
        """
const levels = [prefs.getDoingPrefs().phoneCollapseLevel];
for (const level of [1, 2, 0]) {
  prefs.setPhoneCollapseLevel?.(level);
  levels.push(prefs.getDoingPrefs().phoneCollapseLevel);
}
console.log(JSON.stringify(levels));
""",
        fail_reads=fail_reads,
        fail_writes=fail_writes,
    )
    assert got == [0, 1, 2, 0]


def test_phone_collapse_transition_steps_and_clamps_without_changing_prefs():
    """D7. Both directions compute one clamped step without writing preferences."""
    got = _prefs_result(
        """
const levels = [0, 1, 2];
const step = (direction) => levels.map((level) => prefs.nextPhoneCollapseLevel?.(level, direction));
console.log(JSON.stringify({ up: step("up"), down: step("down"), snapshot: prefs.getDoingPrefs(), writes }));
""",
        {KEY: json.dumps({**DEFAULT, "phoneCollapseLevel": 1})},
    )
    assert got == {"up": [1, 2, 2], "down": [0, 0, 1], "snapshot": {**DEFAULT, "phoneCollapseLevel": 1}, "writes": []}


def test_d13_focus_at_level_zero_shows_level_one_and_blur_returns_to_zero():
    """D13. Focusing the composer at level 0 shows level 1, and blurring it returns to level 0."""
    got = _prefs_result(
        f"""
prefs.focusPhoneComposer();
const focused = prefs.getShownPhoneCollapseLevel();
prefs.blurPhoneComposer();
console.log(JSON.stringify({{ focused, blurred: prefs.getShownPhoneCollapseLevel() }}));
""",
        {KEY: json.dumps(DEFAULT)},
    )
    assert got == {"focused": 1, "blurred": 0}


def test_d13_automatic_step_is_not_stored_as_device_level():
    """D13. The level shown while the composer is focused is not written, and another tab still reads 0."""
    got = _prefs_result(
        f"""
const before = values.get("flotilla.doing");
prefs.focusPhoneComposer();
const focused = prefs.getShownPhoneCollapseLevel();
const focusedOtherTab = importPrefs().getDoingPrefs().phoneCollapseLevel;
prefs.blurPhoneComposer();
console.log(JSON.stringify({{
  focused,
  focusedOtherTab,
  unchanged: values.get("flotilla.doing") === before,
  writes,
}}));
""",
        {KEY: json.dumps(DEFAULT)},
    )
    assert got == {"focused": 1, "focusedOtherTab": 0, "unchanged": True, "writes": []}


@pytest.mark.parametrize(("start", "manual"), [(0, 2), (2, 1)], ids=["zero-to-two", "two-to-one"])
def test_d13_manual_change_while_focused_wins_on_blur(start, manual):
    """D13. A level the user sets by hand while the composer has focus stays after blur."""
    stored = {**DEFAULT, "phoneCollapseLevel": start}
    got = _prefs_result(
        f"""
prefs.focusPhoneComposer();
prefs.setPhoneCollapseLevel?.({manual});
prefs.blurPhoneComposer();
console.log(JSON.stringify({{ level: prefs.getShownPhoneCollapseLevel(), snapshot: prefs.getDoingPrefs() }}));
""",
        {KEY: json.dumps(stored)},
    )
    assert got == {"level": manual, "snapshot": {**stored, "phoneCollapseLevel": manual}}


@pytest.mark.parametrize("level", [1, 2], ids=["level-one", "level-two"])
def test_d13_focus_at_level_one_or_two_changes_nothing(level):
    """D13. Focusing the composer at level 1 or 2 keeps that level, blur keeps it, and nothing is written."""
    stored = {**DEFAULT, "phoneCollapseLevel": level}
    got = _prefs_result(
        f"""
prefs.focusPhoneComposer();
const focused = prefs.getShownPhoneCollapseLevel();
prefs.blurPhoneComposer();
console.log(JSON.stringify({{ focused, blurred: prefs.getShownPhoneCollapseLevel(), writes }}));
""",
        {KEY: json.dumps(stored)},
    )
    assert got == {"focused": level, "blurred": level, "writes": []}


def _split_top_level_commas(text: str) -> list[str]:
    """Split a CSS selector list on commas outside parentheses."""
    parts: list[str] = []
    depth = 0
    start = 0
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i])
            start = i + 1
    parts.append(text[start:])
    return parts


def _css_leaf_rules(css_text: str) -> list[tuple[str, dict[str, str]]]:
    """Return normalized (selector, declarations) pairs for leaf CSS rule blocks."""
    cleaned = re.sub(r"/\*.*?\*/", "", css_text, flags=re.S)
    parsed: list[tuple[str, dict[str, str]]] = []
    for raw_selectors, body in re.findall(r"([^{}@;]+)\{([^{}]*)\}", cleaned):
        decls: dict[str, str] = {}
        for item in body.split(";"):
            item = item.strip()
            if not item or ":" not in item:
                continue
            prop, val = item.split(":", 1)
            decls[prop.strip().lower()] = " ".join(val.split()).lower()
        for raw_sel in _split_top_level_commas(raw_selectors):
            sel = " ".join(raw_sel.split())
            if sel:
                parsed.append((sel, decls))
    return parsed


def test_question_composer_hide_rule_targets_only_focused_textarea():
    """QuestionForm click-shift regression: styles.css hides .flotilla-chat-composer only while a
    [data-question-fields] textarea:enabled:focus is focused, never for radio/checkbox inputs."""
    rules = _css_leaf_rules(STYLES_CSS.read_text(encoding="utf-8"))
    composer_hide_rules = [
        (sel, decls)
        for sel, decls in rules
        if "data-question-fields" in sel and ".flotilla-chat-composer" in sel
    ]
    assert composer_hide_rules, (
        "Expected a CSS rule tying [data-question-fields] focus to .flotilla-chat-composer in styles.css"
    )
    for sel, decls in composer_hide_rules:
        assert decls.get("display") == "none", f"Expected display: none on {sel!r}, got {decls}"
        assert "[data-question-fields] textarea:enabled:focus" in sel, (
            f"Expected composer hide rule to target '[data-question-fields] textarea:enabled:focus', got {sel!r}"
        )
        assert ":is(" not in sel and not re.search(r"\binput\b", sel), (
            f"Composer hide rule must not match input elements (radio/checkbox): {sel!r}"
        )

    input_hide_rules = [
        sel
        for sel, decls in rules
        if decls.get("display") == "none" and "data-question-fields" in sel and re.search(r"\binput\b", sel)
    ]
    assert input_hide_rules == [], f"Unexpected display: none rule matching question inputs: {input_hide_rules}"


def test_question_form_submit_and_dismiss_prevent_default_on_mousedown():
    """QuestionForm click-shift regression: Submit and Dismiss buttons call preventDefault() on
    onMouseDown so clicking them from the free-text Other textarea does not blur before click fires."""
    assert QUESTION_FORM_TSX.is_file(), f"QuestionForm module is missing: {QUESTION_FORM_TSX}"
    script = f"""
const questionFormFile = {json.dumps(str(QUESTION_FORM_TSX))};
const capturedButtons = [];
const makeEl = (tag) => (props = {{}}) => React.createElement(tag, null, props.children);
const antdStub = {{
  Button: (props = {{}}) => {{
    capturedButtons.push({{
      label: typeof props.children === "string" ? props.children : String(props.children ?? ""),
      onMouseDown: props.onMouseDown,
    }});
    return React.createElement("button", {{ type: "button" }}, props.children);
  }},
  Card: makeEl("div"),
  Checkbox: Object.assign(makeEl("label"), {{ Group: makeEl("div") }}),
  Flex: makeEl("div"),
  Input: Object.assign(makeEl("input"), {{ TextArea: makeEl("textarea") }}),
  Radio: Object.assign(makeEl("label"), {{ Group: makeEl("div") }}),
  Tag: makeEl("span"),
  Typography: {{ Text: makeEl("span"), Paragraph: makeEl("p"), Title: makeEl("span"), Link: makeEl("a") }},
}};
const iconStub = new Proxy({{}}, {{
  get: (_t, prop) => prop === "__esModule" ? true : (() => React.createElement("span")),
}});
const boardUiStub = {{
  formatTimestamp: () => "",
  useAction: () => ({{
    pending: () => false,
    error: () => null,
    clearError: () => {{}},
    run: async () => ({{ ok: true }}),
  }}),
}};
const mocks = {{
  antd: antdStub,
  "@ant-design/icons": iconStub,
  "#board-ui": boardUiStub,
  "./answerDrafts": {{
    clearAnswerDrafts: () => {{}},
    draftKey: (n, id) => `${{n}}:${{id}}`,
    setAnswerDraft: () => {{}},
    useAnswerDrafts: () => undefined,
  }},
  "../notify/model": {{ dismissUserQuestion: async () => ({{}}) }},
  "./model": {{ answerQuestion: async () => ({{}}) }},
}};
const {{ exports: qfMod }} = loadTs(questionFormFile, "", mocks);
const {{ QuestionForm }} = qfMod;

function inspectButtons(questions) {{
  capturedButtons.length = 0;
  ReactDOMServer.renderToStaticMarkup(
    React.createElement(QuestionForm, {{
      name: "sess1",
      id: "q1",
      questions,
      answerable: true,
      answer: null,
      dismissible: true,
    }})
  );
  const out = {{}};
  for (const label of ["Submit", "Dismiss"]) {{
    const btn = capturedButtons.find((b) => b.label === label);
    let prevented = false;
    const hasHandler = Boolean(btn && typeof btn.onMouseDown === "function");
    if (hasHandler) {{
      btn.onMouseDown({{ preventDefault() {{ prevented = true; }} }});
    }}
    out[label] = {{ rendered: Boolean(btn), hasHandler, prevented }};
  }}
  return out;
}}

console.log(JSON.stringify({{
  withOptions: inspectButtons([{{
    question: "Which option?",
    header: "Choice",
    multiSelect: false,
    options: [{{ label: "A" }}, {{ label: "B" }}],
  }}]),
  textOnly: inspectButtons([{{
    question: "Any note?",
    header: "Note",
    multiSelect: false,
    options: [],
  }}]),
}}));
"""
    got = _run_node(script)
    expected = {
        "Submit": {"rendered": True, "hasHandler": True, "prevented": True},
        "Dismiss": {"rendered": True, "hasHandler": True, "prevented": True},
    }
    assert got == {"withOptions": expected, "textOnly": expected}
