# Flotilla VS Code Extension

VS Code Remote-SSH companion extension that connects directly to `flotilla serve`'s local Unix socket (`state/flotilla.sock`).

## Build and package

```bash
cd vscode-ext
npm run typecheck
npm run compile
python3 scripts/package_vsix.py
```

The `.vsix` package is written to `vscode-ext/dist/flotilla-vscode.vsix`.

## Install

In a VS Code Remote-SSH terminal:

```bash
code --install-extension vscode-ext/dist/flotilla-vscode.vsix
```

Or directly on the remote host:

```bash
~/.vscode-server/cli/servers/Stable-*/server/bin/code-server --install-extension vscode-ext/dist/flotilla-vscode.vsix
```

## Sessions and questions

Run the extension on the workspace host as the user running `flotilla serve`.
It needs access to the private Unix socket `state/flotilla.sock` under the
Flotilla home. Use a serve version with `waiting` and `answer_permission`.
The board URL is used for browser links.

Click the status bar or run **Flotilla: Show Session Menu**. The active file
and workspace folders determine the match. **Switch / Pin Session** overrides
it until you choose Auto-match workspace. Use **Open Session in Flotilla** for
the browser, **Open Session in New Window** for the session's working directory,
and **Refresh Status** to poll now.

**Answer Open Question** lists questions and permissions with the matched
session first. **Next Waiting** opens the oldest across all sessions, even
with notifications off or another session pinned. Choose a permission label
explicitly after reading the tool, question and guardrail reason. Cancel to
leave it open. Native forms, including secret fields, open on the board.
If a prompt changed, reopen the list before choosing again.

| Command | Windows / Linux | macOS |
|---|---|---|
| Send Selection to Session | Ctrl+Alt+F | Cmd+Alt+F |
| Add Selection to Review | Ctrl+Alt+R | Cmd+Alt+R |
| Next Waiting | Ctrl+Alt+J | Cmd+Alt+J |

## Branch Review

Open **Flotilla Branch Review** in Source Control. **Select Review Repository**
and **Pick Review Base Branch** set the comparison. **Diff Two Branches** selects
a repository, base and target. The default compares both current tips and
shows `base ↔ target (tips)`. Choose **Compare since split point** in the view
or diff editor title to use the merge base and show `base → target (since split)`.
Choose **Compare tips** to switch back. The workspace remembers the mode. Changing `flotilla.branchReview.diffMode`
in Settings applies that choice and clears the workspace override.

Choose **Working Tree** to use editable files on the right. A named base uses
the selected mode for the left pane. Choosing **HEAD** as the base shows only
uncommitted changes in either mode. Saves and Git status changes refresh
Working Tree after 300 ms of quiet. Saves and **Refresh Branch Review** also
work with the Git extension disabled. A committed target refreshes manually.
Choose Working Tree or switch repositories to clear the target. A deleted
target falls back to Working Tree.

Use **Toggle Folder Grouping** to switch between folders and a flat list.
Click a file for **Open Branch Diff** or choose **Open All Changes**. When a
matching Branch Review multi-diff tab is open, clicking a file reveals it inside
that tab instead of opening a separate editor; reloading or switching diff mode
replaces the existing multi-diff tab rather than creating a duplicate.
Committed branch and MR reviews omit working-tree Git file decorations so only
committed diff changes are shown.
Branch Review labels added and deleted files in the tree. The diff editor
marks them A and D and leaves the missing side empty and read-only. You can
still comment on the original lines of a deleted file.
**Reload Branch Diff** in the editor title or palette refreshes the tree and
reopens the active Flotilla diff with current revisions. A file that no longer
has changes is omitted. Workspace state remembers comparison settings, grouping and Viewed
checks. Viewed checks are separate for each mode and effective left revision.
Changes to a file's contents invalidate its check.

### GitLab Merge Requests

Run **Open GitLab MR in Branch Review** with `!24` or a GitLab MR URL to review
an MR directly in Branch Review. Credentials are read from `GITLAB_URL` and
`GITLAB_TOKEN`, or from the file pointed to by `FLOTILLA_GITLAB_ENV` (requests
are only sent to the configured origin with redirects disabled). Flotilla fetches missing MR
commits if needed, switches Branch Review to `since split` against the MR head,
shows the MR number and pipeline status in the view description, and pins a
unique matching Flotilla session. Use **Open in GitLab** to open the active MR
in the browser; refreshing Branch Review pulls updated MR metadata and commits.

### Incremental Review Rounds

Run **Finish Review Round** to save a per-comparison checkpoint at the current
reviewed commit without modifying Git refs or clearing unsent draft comments.
After the agent pushes more commits, run **Review New Changes** to diff only
changes since the saved checkpoint (handling rebases/force-pushes with a
warning and falling back to the full diff if the old commit was garbage
collected). Use **Show Full Branch Diff** to exit incremental mode.

### Ready for Review Inbox

Open **Flotilla Ready for Review** in Source Control to see sessions awaiting
review across repositories and branches (from open review `ask_user` prompts,
submitted threads with agent replies or verified fixes, and sessions flagged
`review` or `ready-for-review`). Clicking an item pins the session, opens its
MR or repository/branch comparison (activating incremental **Review New Changes**
when a prior round has new commits), unhides comments if needed, and opens the
multi-diff view. Dismissed items stay hidden until a newer signal arrives.

### Specs & Starred Session Files

Open **Flotilla Specs & Starred** in Source Control to browse the matched or
pinned session's `Specs`, `Starred`, and `Docs & Decision Log` files (fetched
via the read-only `artifacts` socket op with automatic disk discovery fallback
for older servers). Opening a Markdown spec enables gutter `+` commenting and
**Add Selection to Review** with `Spec: <relPath>` review context; pending
comment counts appear in the tree and **Add to Review** is available from the
item menu.

## Comments and sends

Use the editor context menu for selection commands and **Send Diagnostic to
Session**, also available as a Quick Fix. Sending a selection from a virtual
diff includes the original comparison. Review comments and selections from
Branch Review diffs keep the mode and commit IDs captured when the review
started. **Add to Review** accepts Explorer files and
folders, Branch Review files (including deleted files), and Specs & Starred
files. On the editable Working Tree side of a Branch Review diff, use
**Add Selection to Review** from the editor context menu or shortcut. It opens
an inline draft and records which comparison you reviewed. VS Code's native
gutter draft does not identify the editor where it opened. The gutter + remains
available in ordinary editors, Markdown specs, and virtual diff panes. The
comment menus offer **Add Review Comment**, **Edit Review Comment**, **Save
Review Comment**, **Cancel Edit**, **Delete Review Comment** and **Send This
Comment**.

Sending one draft or all drafts records each comment as a persistent review
thread (`[Sent]`) in workspace state on the `flotilla-review-threads`
controller. Polling reconciles replies from `flotilla chat` (`[Agent responded]`)
and verified fix commits (`[Ready for verification]`). Thread title actions and
**Manage Review Comments** expose **Show Fix**, **Jump**, **Mark Ready for
Verification**, **Resolve Review Thread**, **Reopen Review Thread**, and
**Dismiss Review Thread**.

**Manage Review Comments** in the view title, session menu or palette lists
every draft and submitted thread. Counts in the tree apply only to the current
comparison. Drafts, submitted threads, and visibility persist in the workspace.
Use **Hide / Show Review Comments** or the editor's **Show Review Comments**
to change visibility. **Send All Review Comments to Flotilla** sends one
batch to the review repository's session (or the spec's matched session for
spec-only drafts). A single send matches the draft's path. Pins take
precedence. **Clear Review Comments** discards all drafts.

## Settings

| Setting | Meaning |
|---|---|
| `flotilla.home` | Socket home, defaulting to `FLOTILLA_HOME` then `~/flotilla` |
| `flotilla.boardUrl` | Browser base URL for the board |
| `flotilla.pollIntervalMs` | Status polling interval, default 3000 ms, minimum 1000 ms |
| `flotilla.branchReview.diffMode` | Compare branch tips (`tips`, default) or changes since the merge base (`mergeBase`) |
| `flotilla.notifyQuestions` | One-time `ask_user` notifications for `matched` (default), `all` or `off` |
