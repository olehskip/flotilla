"""Exercise VS Code Remote-SSH links on the board without launching an editor."""

from pathlib import Path
from urllib.parse import unquote, urlsplit

from hypothesis import given
from hypothesis import strategies as st
from test_chat_quotes_mentions import (
    CHAT_TAB_SETUP_JS,
    _run_react,
    needs_node,
)

pytestmark = needs_node
HOST = "dev_host"
PREFIX = f"vscode://vscode-remote/ssh-remote+{HOST}"
NEW_WINDOW = "?windowId=_blank"
BOARD = (
    CHAT_TAB_SETUP_JS
    + """
const windowKey = "flotilla.vscode-new-window";
function makeBoardEnv(options) {
  if (ARGS.savedWindow != null) options.localStorage.setItem(windowKey, ARGS.savedWindow);
  const resource = path.join(FRONTEND, "src/ui/board/resource.ts");
  options.moduleOverrides[resource] = {
    usePolledResource: (_read, { intervalMs }) => ({
      resource: kit.useResource(),
      polling: kit.usePolling(),
      intervalMs,
    }),
  };
  const env = makeReactEnv(options);
  const kit = env.boardUiStub;
  kit.liveStatusOf = env.loadModule(path.join(FRONTEND, "src/ui/board/status.tsx")).liveStatusOf;
  return env;
}
const { page, settings, mrUrl } = ((makeReactEnv) => {
"""
    + Path(__file__).with_name("vscode_board.js").read_text()
    + """
  return { page, settings, mrUrl };
})(makeBoardEnv);
"""
)


def board(script, **args):
    """Run a board interaction in a fresh browser environment."""
    return _run_react(
        BOARD
        + "\nreturn (async()=>{"
        + script
        + "})().then(x=>console.log(JSON.stringify(x)));",
        args,
    )


def test_local_setting():
    """D1–D4. Save, change and clear a device-local alias with a session already mounted."""
    got = board("""
    const off = [null, "", "   "].map(host => settings(host, []));
    const on = settings(null, [" dev_host ", "dev-2", "", "dev_host", "   "]);
    const reloads = on.steps?.map(step => settings(step.stored, []));
    const denied = settings(false, ["dev_host"]);
    return {off,on,reloads,denied,other:settings(null,[])};
    """)
    for profile in [*got["off"], got["other"], got["denied"], got["on"]]:
        assert profile.get("initial") == "", profile
        assert profile["before"] == []
    on = got["on"]
    assert "device" in on["text"].lower()
    assert HOST not in on["requests"] and "dev-2" not in on["requests"]
    assert on["steps"][0]["notified"]
    expected = [HOST, "dev-2", "", HOST, ""]
    for step, reload, alias in zip(on["steps"], got["reloads"], expected, strict=True):
        assert step["stored"] == reload["initial"] == alias
        links = [f"vscode://vscode-remote/ssh-remote+{alias}/work/a{NEW_WINDOW}"] if alias else []
        assert step["hrefs"] == reload["before"] == links
    assert got["denied"]["steps"][0]["hrefs"] == [PREFIX + "/work/a" + NEW_WINDOW]


def test_rejected_targets_and_encoding():
    """D5–D6. Reject ambiguous locations and encode the original path exactly once."""
    got = board("""
    const e = page("dev_host");
    const invalid = [null, "", "   ", "bad/host?x#y", "bad/host", "bad?host", "bad#host"]
      .map(h => page(h).folderLinks("/work/a"));
    for (const p of [undefined,null,"","repo","~/src","https://example.org/a","/work/./a",
      "/work/../a","/../other/etc","/work/a:17","/work/a.code-workspace"]) {
      invalid.push(e.folderLinks(p));
    }
    return { rejected:invalid.every(x=>x.length===0), encoded:e.folderLinks("/work/a b/Δ#?%+%20") };
    """)
    assert got == {
        "rejected": True,
        "encoded": [PREFIX + "/work/a%20b/%CE%94%23%3F%25%2B%2520" + NEW_WINDOW],
    }


@given(
    st.lists(
        st.text(
            st.characters(exclude_categories=["C"], exclude_characters="/:"), min_size=1
        ).filter(lambda s: s not in {".", ".."} and not s.endswith(".code-workspace")),
        min_size=1,
        max_size=6,
    )
)
def test_round_trip(segments):
    """D6. Preserve Unicode path segments through one URI decode."""
    links = board(
        """
    const e = page("dev_host");
    return e.folderLinks(ARGS.path);
    """,
        path="/" + "/".join(segments),
    )
    assert len(links) == 1
    href = links[0]
    assert href.startswith(PREFIX + "/")
    assert "#" not in href and urlsplit(href).query == "windowId=_blank"
    assert [unquote(s) for s in urlsplit(href).path.split("/")[2:]] == segments


def test_parent_and_child():
    """D1, D7–D8. Keep header, Folder and Git repo independent across session changes."""
    result = board(
        """
    const rows = [];
    for (const host of [null,"","   ",ARGS.host]) {
      const e = page(host);
      for (const name of ["session","child"]) {
        e.render(name);
        await Promise.all(e.pending);
        const t = e.render(name);
        const fields = e.findAll(t,n=>n.tag==="dl");
        rows.push({text:e.textOf(t),links:e.hrefs(t),fields:e.hrefs(fields)});
      }
    }
    return rows;
    """,
        host=HOST,
    )
    for i, row in enumerate(result):
        folder = "/work/b" if i % 2 else "/work/a"
        assert "Folder" + folder in row["text"]
        if i % 2:
            assert "no worktree" in row["text"]
        else:
            assert "Git repo/src/main" in row["text"]
            assert "Branchflotilla/a" in row["text"]
        folder_link = PREFIX + folder + NEW_WINDOW
        expected = [folder_link] + ([] if i % 2 else [PREFIX + "/src/main" + NEW_WINDOW])
        assert row["fields"] == (expected if i >= 6 else [])
        assert row["links"] == ([folder_link, *expected] if i >= 6 else [])


def test_workspace_and_shared_table():
    """D1, D7, D9. Open compact panes and Folder cells without activating rows or tabs."""
    rows = board(
        """
    const rows = [];
    for (const host of [null,"","   ", ARGS.host]) {
      for (const s of ["groups","workspace","members","table"]) {
        const e = page(host), tree = e.render(s);
        const cells = e.findAll(tree,n=>n.tag==="td" && n.props.id==="dir");
        const paneButtons = t => e.findAll(t,n=>n.props["aria-label"]?.startsWith("Collapse ")).map(n=>n.props["aria-label"]);
        for (const link of e.links(tree)) e.click(link);
        const after = e.render(s);
        rows.push({host,s,links:e.hrefs(tree),text:e.textOf(tree),cells:cells.map(c=>[e.textOf(c).trim(),e.hrefs(c)]),
          before:paneButtons(tree),after:paneButtons(after),navigation:e.navigations});
      }
    }
    return rows;
    """,
        host=HOST,
    )
    for row in rows:
        assert row["navigation"] == []
        assert row["before"] == row["after"]
        if row["s"] == "groups":
            assert "pair2" in row["text"]
            assert row["links"] == []
            continue
        paths = ["/work/a", "/work/b"]
        enabled = (row["host"] or "").strip()
        if row["s"] == "workspace":
            assert sorted(row["before"]) == ["Collapse a", "Collapse b"]
        else:
            assert sorted(row["cells"]) == [
                [p, [PREFIX + p + NEW_WINDOW] if enabled else []] for p in paths
            ]
        assert sorted(row["links"]) == (
            [PREFIX + p + NEW_WINDOW for p in paths] if enabled else []
        )


def test_git_views():
    """D1, D10–D11. Use explicit absolute Git repos only and preserve MR and commit details."""
    rows = board(
        """
    const rows = [];
    for (const s of ["git","narrow","card"]) {
      for (const [host,repo] of [[null,"/src/main"],["","/src/main"],["   ","/src/main"],[ARGS.host,"main"],[ARGS.host,"team/main"],[ARGS.host,"/src/main"]]) {
        const e = page(host,repo), t = e.render(s);
        rows.push({s,host,repo,links:e.hrefs(t),text:e.textOf(t),
          mr:e.findAll(t,n=>n.tag==="a" && n.props.href===mrUrl).map(e.textOf)});
      }
    }
    return rows;
    """,
        host=HOST,
    )
    for row in rows:
        assert row["mr"] == ["!42"]
        for label in [
            "abc12345",
            "topic",
            "upstream",
            "team/main",
            "Fix /src/main/a.ts",
        ]:
            assert label in row["text"]
        expected = (
            [PREFIX + "/src/main" + NEW_WINDOW] * 3
            if row["host"] == HOST and row["repo"] == "/src/main"
            else []
        )
        assert row["links"] == expected, row["s"]


def test_diff_location():
    """D12–D15. Use only the first hunk, preserving context and falling back to old lines or 1."""
    rows = board(
        """
    const context = {kind:"context",text:"context",old_line:16,new_line:17};
    const remove = {kind:"remove",text:"gone",old_line:9,new_line:null};
    const add = {kind:"add",text:"added",old_line:null,new_line:10};
    const later = {lines:[{...add,new_line:80}]};
    const cases = [
      [context,{...add,new_line:18}], [remove,add], [remove], [], null,
      [{kind:"add",text:"unknown"}, {...add,new_line:null}, {...remove,old_line:0,new_line:0}],
    ];
    const rows = [];
    for (const [i,lines] of cases.entries()) {
      ARGS.diff = {path:i===0?"/work/a/x #1.ts":"/a", hunks:lines?[{lines},later]:[],
        truncated:i>=2, added:lines?.filter(l=>l.kind==="add").length ?? 0,
        removed:lines?.filter(l=>l.kind==="remove").length ?? 0};
      const e = page(ARGS.host), t = e.render("tool");
      rows.push({links:e.hrefs(t),text:e.textOf(t)});
    }
    return rows;
    """,
        host=HOST,
    )
    for i, (row, line) in enumerate(zip(rows, [17, 10, 9, 1, 1, 1], strict=True)):
        path = "/work/a/x%20%231.ts" if i == 0 else "/a"
        assert unquote(path) in row["text"]
        assert row["links"] == [f"{PREFIX}{path}:{line}:1"]


def test_diff_controls():
    """D1, D12, D14–D15. Keep raw input and plain results free of editor actions."""
    got = board(
        """
    const diff = {path:"/work/a/x #1.ts", added:1, removed:0, truncated:true,
      hunks:[{lines:[{kind:"context",text:"keep",old_line:17,new_line:17},
                     {kind:"add",text:"insert",old_line:null,new_line:18}]}]};
    const rows = [];
    for (const [host,value] of [[null,diff],[ARGS.host,null],[ARGS.host,{...diff,path:null}],[ARGS.host,diff]]) {
      ARGS.diff = value;
      const e = page(host);
      const render = () => e.render("tool");
      const t = render();
      rows.push({links:e.hrefs(t),text:e.textOf(t)});
      if (host && value?.path) {
        const toggle = tree => e.findAll(tree,n=>n.tag==="button" && ["Raw","Diff"].includes(e.textOf(n)))[0].props.onClick();
        toggle(t);
        const raw = render();
        rows.push({links:e.hrefs(raw),text:e.textOf(raw)});
        toggle(raw);
        const restored = render();
        rows.push({links:e.hrefs(restored),text:e.textOf(restored)});
      }
    }
    return rows;
    """,
        host=HOST,
    )
    for row in got:
        assert "saved /a" in row["text"]
    for i in [0, 3, 5]:
        for label in [
            "+1 -0",
            "Truncated",
            "/work/a/x #1.ts",
            "keep",
            "insert",
            "Raw",
            "Result",
        ]:
            assert label in got[i]["text"]
    assert "raw input" in got[4]["text"] and "insert" not in got[4]["text"]
    link = [PREFIX + "/work/a/x%20%231.ts:17:1"]
    assert [row["links"] for row in got] == [[], [], [], link, [], link]


def test_subagent_diff():
    """D1, D14. Expand a truncated subagent tool diff with no numbered lines."""
    rows = board(
        """
    ARGS.diff = {path:"/a", added:1, removed:0, truncated:true,
      hunks:[{lines:[{kind:"add",text:"extra",old_line:null,new_line:null}]}]};
    return [null,ARGS.host].map(host => {
      const e = page(host);
      let t = e.render("agent");
      const closed = e.hrefs(t);
      for (let i=0;i<2;i++) {
        const headers = e.findAll(t,n=>e.hasClass(n,"ant-collapse-header"));
        headers.at(-1).props.onClick();
        t = e.render("agent");
      }
      return {closed, links:e.hrefs(t),text:e.textOf(t)};
    });
    """,
        host=HOST,
    )
    for row in rows:
        assert row["closed"] == []
        assert "Truncated" in row["text"] and "extra" in row["text"]
    assert [row["links"] for row in rows] == [[], [PREFIX + "/a:1:1"]]


def test_new_window_preference():
    """Update mounted folders immediately and retain the choice across reloads when possible."""
    got = board("""
    function open(host) {
      const e = page(host);
      const links = e.loadModule(path.join(FRONTEND, "src/app/vscodeLinks.ts"));
      if (host === false) links.setVSCodeHost("dev_host");
      function snapshot() {
        const tree = e.renderTree(e.h("main", {}, e.view("settings"), e.view("header")));
        const toggle = e.findAll(tree, n => n.props["aria-label"] === "Open folders in a new window")[0];
        return {checked:toggle.props.checked, hrefs:e.hrefs(tree), change:toggle.props.onChange};
      }
      return {e, snapshot, plain:links.vscodeHref("dev_host", "/work/a"),
              file:links.vscodeHref("dev_host", "/a", 9, {newWindow:false})};
    }
    const {e, snapshot, plain} = open("dev_host");
    const initial = snapshot();
    const before = e.requests.length;
    initial.change(false);
    const off = snapshot();
    ARGS.savedWindow = e.storage.getItem(windowKey);
    const reload = open("dev_host");
    const restored = reload.snapshot();
    restored.change(true);
    const saved = reload.e.storage.getItem(windowKey);
    delete ARGS.savedWindow;
    const denied = open(false);
    const fallback = denied.snapshot();
    fallback.change(false);
    return {plain, file:reload.file, initial, off, restored, enabled:reload.snapshot(), saved, fallback,
            deniedOff:denied.snapshot(), stored:e.storage.getItem(windowKey),
            notified:e.notified(), requests:e.requests.slice(before)};
    """)
    plain = PREFIX + "/work/a"
    enabled = {"checked": True, "hrefs": [plain + NEW_WINDOW]}
    disabled = {"checked": False, "hrefs": [plain]}
    assert got["plain"] == plain
    assert got["file"] == PREFIX + "/a:9:1"
    assert got["initial"] == got["enabled"] == got["fallback"] == enabled
    assert got["off"] == got["restored"] == got["deniedOff"] == disabled
    assert got["stored"] == "false" and got["saved"] == "true"
    assert got["notified"] and got["requests"] == []
