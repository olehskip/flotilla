# Panel UI

Brand colour: `#2f54eb`. The shared board UI lives in `src/ui/board` and uses Ant Design and
the board's theme variables.

Logo: a carrier (hull and island, the manager's gold mark) speaking over a dashed line to a
worker. `ui/Logo.tsx` draws the small carrier at 26 px left of the name in the top bar, in the
light or dark colours of the theme in use. `public/favicon.svg` (the small carrier, linked from
`index.html`) and `public/logo.svg` (the full carrier with FLOTILLA on the hull and lines to two
workers) switch to the dark colours under `prefers-color-scheme: dark`. These colours are the one
exception to "no new hex colours": light `#1f5f8b`, `#3f8fc4`, `#9cc9e6`, `#e0a43a`; dark
`#5aa9dd`, `#7cc0ea`, `#2f5f80`, `#f0b955`. The server serves files at the top of `dist` (these
two) as themselves.

## Theme

The board follows the system's colour scheme, or the viewer's choice from the top bar's theme
button (System, Light, Dark; spec DK1), kept in `localStorage` (`flotilla.theme`) and read before
the first paint. `app/theme.tsx` passes `PanelRoot` a theme that goes over the board defaults:

- Light (`LIGHT_THEME`): the status text tokens (`colorSuccessText`, `colorErrorText`) and the red
  of filled controls (`colorError`) changed so text keeps 4.5:1 (DK2), and focus outlines
  (`colorPrimaryBorder`) in the brand blue instead of antd's pale blue (1.6:1 on white).
- Dark (`DARK_THEME`): antd's `darkAlgorithm`, with dark values for the light neutrals the board sets (layout background, secondary border and text, placeholder, warning text, table
  header and row hover). The brand blue is too dark for text on dark surfaces, so links, the
  info text, the active tab and focus outlines take a lighter blue; buttons, switches, bars and
  graph nodes keep the brand. Danger buttons are a light red, with dark text on the filled ones,
  while the notification badge keeps a red that carries white text.
- The theme menu marks the current mode with a check rather than antd's selected style, whose
  primary-coloured text is too dark on the dark selection.

The page's own CSS uses only theme variables (`var(--ant-…)`); the body, outside antd's variable
scope, gets `colorBgLayout` and `color-scheme` from `ThemeDocument`. Typography bundles self-hosted
`Inter Variable` (`@fontsource-variable/inter`, normal and italic) for UI and prose and `JetBrains Mono Variable`
(`@fontsource-variable/jetbrains-mono`, normal and italic) for code, monospace labels and Markdown
tables (`tabular-nums`) so rendering is consistent across Windows, macOS and Linux with no external
font requests. Charts and the graph read
theme tokens. Every text on the main pages, overlays and states was measured in both themes at
1440 and 390 px: at least 4.5:1 (3:1 for large text).

## Control tooltips

Use `HoverTooltip` for tooltips on buttons, links, inputs and other controls. It shows
Ant Design's tooltip when the primary pointer supports fine hover. On touch it renders
the control directly so the first tap performs its action. Keep action names on the
controls themselves. Read-only status, cost and error indicators keep their usual
tooltips on all devices.

## Tabs

A session page (every address under `/sessions/<name>`), a workspace page and a grid open as tabs
in the strip under the top bar (`app/tabs.ts`, `app/TabStrip.tsx`). Every other address, the
top navigation's pages among them, is a page: `isTabRoute()` in `app/tabRoutes.ts` decides. The
board shows either the active tab or the page slot, the last page address opened, with no tab
highlighted (the store's `active` is null). Each page route visited stays mounted while hidden,
like a tab, and keeps its own address in memory per window, so the sessions list keeps its
filters (`sessionsListUrl()`). A tab address opens in the tab that already has its route (a
session or workspace whatever its inner tab, a grid by its sessions), else in the current tab,
or in a new tab when the current one is pinned or the page slot is shown (at the end of the
strip then). Ctrl, Cmd or a middle click on a link, a session row or card, a graph node, an
alert with a session, Open in grid or the quick switcher opens a tab address in a background
tab, and a page address (the view switch, the group switch over the groups in
`app/navGroups.ts`, the menu, the usage summary) in a new browser tab (`openOnClick` /
`segmentedBackgroundHandlers` in `app/router.tsx`; a control inside a row keeps its own click,
and the browser starts no autoscroll). The strip may be empty; "+" opens the quick switcher,
which then also lists workspaces and opens the choice in a new tab. A tab shows its title (the
session or workspace name, or the grid's sessions with the grid icon), a busy dot and an
attention dot for a session, and × unless pinned; the middle button closes it, dragging
reorders. Right-click or long-press to pin or unpin from the context menu. Pinned tabs stay
at the left. Tabs keep their
width (`flex: none`) inside a scrollbar-free horizontal scroll track (wheel, trackpad and
dragging), with `+` and a `"⌄"` menu at the end to jump to any open tab. Alt+1..9 show a tab,
Alt+W closes the active one, Alt+Shift+T reopens the last closed. Closing the last tab shows
the page slot. Restored tabs mount when first shown. Visited tabs and pages stay mounted, the hidden ones with `hidden`; their
polls stop through `usePageActive()` (the tab or page is shown and no popup covers it) and run
once when shown, and the window's scroll is kept per tab and page. Once its polls have
stopped, a hidden tab also does no render work (`Freeze` in `app/Shell.tsx`: after one render
as hidden it suspends on a promise that never settles, so React keeps its state and DOM but
skips it); the shared board poll still changes what it reads, and the tab renders once, with
the current data, in the same update that shows it. Tab switches must stay urgent updates:
inside a transition React would wait for the frozen tab instead of showing it. Each tab and
page keeps its own address: table queries go through `useTabQueryUrl()`, an adapter over that
address, so a hidden one keeps its filters. The open tabs (order, pins) and the last 10 closed
are shared on the server via `app/uiState.ts` (`/api/ui-state`); only tab addresses go there,
and page addresses saved by older versions are dropped when read. The shown view
(`localStorage` `flotilla.active-tab`: a tab id, or the page slot's address) stays per browser
and `scroll` (in memory) stays per window; the browser URL follows the shown view, an address
opened directly opens or focuses its tab or shows its page, and Back and Forward move between
pages and tabs in visit order. At most 15 tabs: one more closes the least recently used
unpinned tab. New sessions gives each session it started a tab beside the active one and shows
the first (`openTabs`); its dialog lives outside the tabs (`NewSessionsProvider`), as a hidden
tab would take it and the errors of a partial failure out of sight. The grid back link uses
the address its tab was opened from.

## Loading

Only the sessions list, the session page and its Chat tab are in the first load (spec L3). The
other pages, the session page's other tabs, the New sessions and Take over dialogs and the Markdown
renderer load when first used. Other loads its page modules with the query client so a resolved
import can start the page's polls immediately. Direct links show their page while shared tabs load.
Stats tables show 20 rows per page. The Messages page and tab read
`/api/messages?limit=200&after=` once and then `?after=<cursor>`, merging new or changed messages by row
key (spec L4). Typing in a composer re-renders only the composer: chat blocks are memoized by
content, Markdown by text, and the chat's scroller and blocks are laid out on their own (`contain: content` on the scroller, `contain: layout style` on its items); the pending sends keep their own clock (spec L6).
`MessagesTable` memoizes its filtered rows, columns and inner `<Table>` body, and enables client-side pagination (`50` / `100` / `200` per page) once more than 50 rows are loaded; `mergeMessages` preserves array identity on empty cursor polls. `GraphPage`, `StatsPage` and `TokensOverTime` pass poll results through `keepEqual`, stabilize session sets/lists and wrap `GraphView`, `DailyBars`, `TokensChart`, `TokensOverTime` and `StatsTable` in `React.memo`; `GraphPage` ticks `nowMs` only while an edge's `last` timestamp is within 6 minutes.

`index.html` starts the reads of `/api/board`, `/api/workspaces` and `/api/ui-state` while the code loads, and the
shared poll takes those first answers (`src/api/prefetch.ts`).

After a deploy an open page may ask for a code chunk the new build removed (the build empties
`dist` and names chunks by hash). `app/chunkReload.ts` (no UI framework imports) reloads the
page once then, at most once a minute, the time kept in sessionStorage: `ErrorBoundary` calls
`reloadOnce` for a missing-module error and renders nothing while the page reloads, without
logging it (spec chunk-reload). Vite's `vite:preloadError` is left alone: preventing it makes the
import resolve to `undefined`, a different error. `reloadOnce` reloads only after it wrote the time
and read it back, so a blocked sessionStorage shows the error instead of looping; so does a second
miss within the minute.

## Command palette

Ctrl+K and Ctrl+Shift+P (Cmd on Mac) open the same dialog as the top bar magnifier.
The window capture listener uses physical keys so the shortcuts also work on other
keyboard layouts and in text fields. Esc or the same shortcut closes the dialog.
`app/quickSwitch.ts` holds the matching, ranking and recent list.
`app/QuickSwitcher.tsx` owns the dialog, shortcut listener and recent session tracking.

- Start with `>` to list actions only. Result badges identify categories. Search for
  board pages, New session, Refresh board or Toggle light/dark theme. Open Resources
  respects the remembered resource page.
- Session commands follow the active session, including a selected child. The session
  menu and palette share driver and lifecycle restrictions. Stop, Reload, Interrupt,
  Resume and snapshot operations open the usual confirmation. Safe compact starts
  with handoff enabled. Safe clear starts with it disabled. Only sessions supporting
  handoff offer both choices. Switch driver / model opens the handoff dialog.
  Copy session ID uses the conversation ID from Overview.
- Matching: the query is split into words at whitespace and lower-cased; a session matches when
  each word is a substring of its lower-cased name or summary (the raw text, Markdown included),
  like the Sessions table's search box. No fuzzy matching. Workspace matches follow session results.
  The tab strip's "+" limits results to sessions and workspaces.
- Ranking, in tiers: the name holds every word and starts with the first; the name holds every
  word; the rest. An empty query is one tier. Within a tier: the recent sessions in recent
  order, then the others by lower-cased name, and the current session (the active tab's) last,
  so Enter on an empty box opens the session opened before it.
- Recent sessions: whenever the active tab's address is a session page, that name goes first in
  `uiState` (`recent_sessions`, at most 30 names); `renameSessionTabs` also renames
  it there.
- Each opening starts with an empty box and the first row active; typing filters the board data
  the shared poll already holds (the switcher sends no request). Up and Down move the active row,
  wrapping; Enter opens it in place, Ctrl+Enter or Cmd+Enter in a background tab, as does a Ctrl,
  Cmd or middle click (`openOnClick`); both close the dialog. From Ctrl+K, opening is
  `navigate(sessionPath(name), { background })`, as a click on a row of the Sessions table; from
  "+", Enter or a plain click is `openUrl(url, { fresh: true })`, a new tab unless that route
  already has one, which is shown, and a background open is `navigate(url, { background })`.
- A row: the name, the `StatusTag`, `stopped` when not running, the session's workspaces (muted),
  and one summary line (the first holding a query word, else the first non-blank one), muted and
  cut with an ellipsis. Matches are marked with `Typography.Text mark`. The list scrolls within
  the dialog, at most 60 % of the window's height. Empty states: "Loading sessions…", "No
  sessions on the board." and "No results for “<query>”.".
- Phone (below 600 px): the dialog spans the width less 12 px margins, 12 px from the top, so the
  keyboard leaves the list in view; rows are at least 40 px high.

## Peek drawer

Alt+click a recognized `@name` in chat, choose Peek beside a peer in a message or
Speaks with, or search for `Peek session: name` in the palette. The drawer shows
the peer's status, driver, model, context and recent chat where available. Quick
message sends to that peer and keeps its own draft separate from the page composer.
Use Peek on a delegate alert or in the Agents table to see that run's output.
Clicking the rest of the row still opens the full agent view.

The drawer floats over the current page. Esc closes it and leaves an underlying
dialog open. Open in tab focuses the full session or agent. Ordinary links and
Ctrl/Cmd or middle clicks keep their normal navigation.

## Notifications

One app-level poll (`entities/notify/NotifyProvider.tsx`) reads new messages
(`/api/messages?after=`, every 3 s), user alerts (`/api/user-alerts?after=`, every 3 s) and the
Telegram state (`/api/telegram`, every 5 s), whatever tab is open (spec O1, O5, TG2).

- Toasts in the top-right corner below the header (`Toasts.tsx`): a kind tag, "<from> → <to>", the first line, and `owes: <to> · <stuck_reason>` on open/overdue flotilla messages; at most 3 shown, newest on top, the rest wait ("N more waiting"). Urgent cards stay visible without a timer. Passing cards show the remaining seconds and indicate when paused or waiting for activity. They hide after 5 seconds of active display (see [Notifications](../../docs/behaviour.md#notifications)). An overdue toast also disappears when its message leaves `"overdue"`. Messages already there on the first read and the user's own sends do not toast.
- Clicking a message toast opens a drawer (`NotifyDrawer.tsx`) with the whole message as Markdown, its fields (including `Owes reply`, `Why stuck`, `Redelivered`, `Closed`), **Deliver again** & **Close** buttons on open/overdue messages, delivery, and its thread (the message it answers and its replies).
  Clicking a user alert marks it seen. Alerts with details open a drawer over the current page.
  Use the session link in the header to jump to the session. Alerts without a drawer open the
  session directly. Ctrl-click, Cmd-click and middle-click open the session in the background.
  Answering a question or acting on an alert also marks it seen.
- Resource alerts show pressure readings and the largest contributing job trees in the
  alert drawer. The board and Telegram alert switches include Resource, and Settings holds the
  warning and critical thresholds and the action to take during critical memory pressure.
- A provider incident opens in the alert drawer with its account scope, cause, affected sessions,
  any known reset, and current status. After checking the account, use **Resume queued work**
  and confirm the displayed hold. The drawer updates the same alert as work resumes in stages.
  The notification and Telegram settings include Provider incident.
- Unread new-message alerts (`new_message`, amber `NEW MESSAGE` tag) are opt-in in Settings
  (**Alert on new messages**, with delay in minutes `0..1440`, default `5`) and overridable per
  session from **Settings…** (`SessionSettingsDialog.tsx`). Clicking a `new_message` toast
  or bell item marks it seen and opens its session tab without opening the drawer. While an active,
  visible `ChatTab` follows the live bottom (`chatSeen.ts`), it debounces `POST /api/sessions/<name>/seen`
  by 500 ms for newly completed assistant replies or open `new_message` alerts and refreshes alerts
  when any resolve.
- The bell in the top bar (`Bell.tsx`) counts unseen alerts, Telegram requests and messages
  that came in while toasts were off, muted, or **Messages between sessions** was off (which
  defaults off on phones and on on desktop until chosen on the device; refusals and overdue messages still toast while only **Messages between sessions** is off). Its drawer lists alerts
  (unseen first) and the **Missed** list (with `owes: <to> · <stuck_reason>` on open/overdue ones),
  holds the device's own settings in `localStorage` (`flotilla.notify`: on/off, messages between
  sessions, mute 1 h, kinds, one workspace, alert kinds, usage thresholds, long-tool minutes; a long
  tool call toasts once it has been open that long), and the server's Telegram settings (which
  apply everywhere): the linked chat with Unlink, the kinds sent, mute 1 h or until 08:00.
- The top-level **Needs me** tab (`/needs-me`, lazy-loaded `NeedsMePage.tsx`, placed right after
  Overview with a live count badge via `viewLabelWithBadge` and `countNeedsMe`) lets the user
  answer questions, decide approvals, handle secret requests, accept/reject Telegram link requests,
  read agent and monitoring alerts, and inspect stalled runs and unread failures (polled every 3 s while active,
  with the shared `useRunLog` drawer) directly on the page using inline `AlertView` cards without
  opening the notification drawer. Filter pills (**All**, **Questions & Approvals**, **Agent
  alerts**, **Tracked runs**, **Alerts**) and the **Show handled** toggle sync to the URL query
  (`filter` and `handled=1`) through `useTabQueryUrl()`. **Mark all read** marks unread alerts seen
  without hiding unresolved interactive cards, and every unread alert card exposes a header
  **Mark read** button. Use **Peek** to inspect a session and **Dismiss all questions** to confirm the
  displayed open questions in one batch. Healthy runs stay on **Runs**.

## Deploy notice

`vite build` bakes `__FLOTILLA_VERSION__` (`{build, commit}`: a fresh id per build and the
checkout's commit, declared in `src/vite-env.d.ts`) into the page and writes the same as
`version.json` at the top of the out dir; `npm run dev` bakes `{build: null, commit: null}` and
writes none, so a dev page never shows the notice.

- One app-level poll (`entities/deploy/provider.tsx`, `DeployProvider` around `NotifyProvider`)
  reads `/api/version` every 30 s (`VERSION_POLL_MS`) and once when the browser tab shows again,
  whatever tab is open; a failed read changes nothing. The first answer's `serve_commit` is the
  serve baseline, kept in memory. `outdated` (`entities/deploy/model.ts`) compares; for each new
  key (`<live build>|<live serve commit>`) the provider reads `/api/version?since&until` once.
- The card (`DeployNotice.tsx`) is the first child of the toast corner (`Toasts.tsx`), above the
  toasts and outside their limit of 3 (1 on a phone), shown whatever the toast settings say; the
  corner renders while only the notice is there. One line: the text (ellipsis), "What changed"
  when more than one commit is counted (a list of subjects, newest first, and "and N older"),
  **Reload** (`location.reload()`) and ×, which hides that key in memory.
- Phone: the corner's full width at the top of the screen, as the toasts; "What changed" is an arrow
  button and the text truncates, so the line keeps its buttons.

## Native subagent spawning

Settings sets the board default (Allow, Ask or Off). Supported Claude and Antigravity sessions
can pin a mode or return to Board default in Session settings → Tools & Delegation. Details shows a
`Subagents: off` pill for an explicit Off, and likewise for Ask and Allow. Delegation has its
own switch. Older running sessions need a user-initiated Reload to acquire the hooks.

On full session pages at 600 px and wider, the Subagents selector beside model and effort
shows the effective mode and saves immediately. The model and effort controls
(`.flotilla-model-effort`) shrink to make room. If the controls still do not fit, the header
scrolls horizontally within the page. Desktop grid panes use Session settings.
Below 600 px, the selector moves to ⋯ → Details on both the full page and grid panes.

## Native agent settings

Settings → Lifecycle & Cost → Native agent settings groups chat retention and built-in auto-compaction by driver.
Claude offers retention in days, Default and Custom percentage compaction, and Off.
Antigravity offers Default and Custom percentage compaction. Codex offers Default and Custom
token compaction. Antigravity and Codex show Manual cleanup only. Each change has its own Save
button and error.

In Session settings → Lifecycle & Cache, supported runner sessions can inherit Board default or pin one
of their driver's modes. Details shows a Built-in compact pill for a pinned setting. The next
Reload or runner start applies the policy. Flotilla's Safe compact uses its own settings.

## Startup doctor banner & Settings subsections

`Shell.tsx` polls `GET /api/tools` via the shared `toolsStore.ts` store on mount and every 60 s
while visible, mounting `DoctorWarningBanner` between `.flotilla-head` and `<main>`. When
`startup_warnings` is non-empty and not dismissed in `sessionStorage` (`flotilla.doctor-warnings-dismissed`,
keyed by a sorted deduplicated `severity:id` fingerprint in `doctorWarnings.ts`), the banner shows
the headline summary, an **Inspect in Tools & Doctor** link to `/settings#tools`, a **Re-check**
button (`GET /api/tools?refresh=1`), and a dismiss control. Dismissing hides only the current
fingerprint for the browser session and reappears automatically if warnings change or escalate.

`/settings` (`SettingsPage.tsx`, backed by `settingsSections.ts`) organizes all 23 controls into
five URL-hash subsections: **General** (`#general`), **Lifecycle & Cost** (`#lifecycle`),
**Managers & Delegation** (`#managers`), **Safety & Resources** (`#safety`), and **Tools & Doctor**
(`#tools`). It also offers **All** (`#all`), defaults to `#general`, and has a cross-section search box
(`Filter settings`). The **Tools & Doctor** tab shows
a warning/error badge when `startup_warnings` is non-empty and always lists every active startup
warning alongside `ExternalToolsSection` regardless of banner dismissal. Saving `codebase_memory`
or `rtk_filter` immediately refreshes `/api/tools`. `SessionSettingsDialog.tsx` (backed by
`sessionSettingsSections.ts`) groups per-session overrides into **General & Safety**,
**Lifecycle & Cache**, **Tools & Delegation**, and **Managers & Routing** with a top segmented
switcher (`All` plus each non-empty subsection; omitted for non-SDK sessions), preserving unsaved
drafts across section switches and switching back to `All` on partial save failure if an error lies
outside the selected section.

## Dense headers (W9)

The workspace and grid pages have one header row (`.flotilla-page-head`): back link, name, the
tabs as a `Segmented`, then Columns, Thinking, the live tag and "⋯" (Refresh, Rename, Delete).
A session, on its page and in a grid pane, has one header row (`.flotilla-session-head`): name,
the driver tag (only when not `claude`), state, busy, the model, effort, Subagents and speaks-with switches (page only; on a phone in
Details), context and the summary's first line; "⋯" holds every action plus Flags,
Workspaces, Speaks with, Details, Doing and (in a pane) Show or Hide notes. On the page, Details unfolds
flags, workspaces, speaks with and the whole summary under the header (shared in `uiState`
`session_details`); in a pane they open in a dialog. A pane's tabs are a small
`Segmented`; its notes are hidden by default; Doing is the working line over the composer,
which opens the whole Doing panel in a drawer. Panes have 8 px padding and 12 px between them;
measured, the chat list is 73-81% of a pane's height at 1855×850 and 1440×900.

The Speaks with editor opens a 640 px dialog that fits narrow viewports. Its peer list scrolls within 55% of the viewport height, keeping Add and Search peers above it. Names can wrap and summaries use one line. Opening the Command palette closes the editor and its removal confirmation.

## Phone layout (MB)

Below 600 px (`ui/useNarrow.ts`) the board fills the visible viewport. Chat and panel contents scroll within their own areas. The page scroller saves each view's vertical position for navigation. Wide tables and code blocks can scroll sideways.

- Top bar: the logo, the nav item's section name, the bell and a menu button that opens every section and
  the theme switch in a drawer. Use the magnifier to switch sessions.
- Session page and grid panes: a header with the back link (or collapse arrow), the name (16 px, wraps within its space), the status tag (plus `stopped` when stopped; on a phone the driver tag and `"running"` stay hidden to keep one line), and small (`28 px`) plain icon buttons for search, `⋯` and maximise (with a `40 px` touch hit target on coarse pointers; Details and Refresh stay in `⋯`). Context, attention, flags, workspaces and the summary are in Details. Session sections are available from the header menu. A failed chat read still shows its alert. Search, jump and Thinking open as a bottom sheet (`ui/DragSheet.tsx`)
  at antd's 378 px, with a grabber bar at its top: dragging it up makes the sheet full screen,
  down from full screen returns to 378 px, down from there closes it (as its ×); a release goes to
  the nearest of these, and at least one step the way it was dragged once past 64 px. A tap on
  the grabber (or Enter on it) toggles the two heights; mouse and touch both drag, and the sheet
  opens at 378 px again. A drag or tap on the grabber first blurs the focused field, so the
  keyboard closes; heights are those of the layout viewport, which the keyboard does not shrink,
  and a change of the visual viewport mid-drag moves the drag's base instead of making the sheet
  jump. While dragged, the sheet's top stays in the visible part of the page and its grabber above
  its bottom (above a keyboard still open), and full height stops at the visible top while the
  visual viewport is scrolled down (a keyboard that stayed open). The grabber strip is 16 px with
  the title row right under it; its touch target is 32 px, over the top of the title row but
  clear of the ×. On a touch screen (`pointer: coarse`, the search row on a wider screen
  too) Search (the magnifier, Enter or the keyboard's search key) and Jump blur the focused field,
  so the on-screen keyboard closes. In the sheet the matches list fills the room under the
  fields at either height and scrolls inside itself. On the page,
  Doing is one slim line (an icon, the in-progress task or the activity, a chevron) that opens
  the whole Doing panel in a bottom sheet, 70 % of the screen; it never unfolds in place and
  has no polling tag. A pane has no Doing line: its working line opens the sheet. The chat fills
  the rest, its composer at the chat's edges and clear of the safe area; while a phone keyboard
  shrinks the viewport or shifts `offsetTop`, `Shell` positions and sizes `.flotilla-shell-phone` to `visualViewport`, a focused grid pane shrinks below its
  normal minimum height, and `ComposerBox` scrolls itself into view (when outside `.flotilla-shell-fill`) so the entire composer stays
  above the keyboard. After even a short upward swipe, the chat stays off the end until the user scrolls all the way back or taps Newest. The working line scrolls in a fixed-height area so new activity does not move the composer. Overview is a plain list of labels over values.
- On a phone session page, swipe up on the name row to hide the board bar,
  then swipe up again to hide inline Doing. Swipe down to show one level,
  or tap the session name to show all headers. The name row keeps the Sections launcher and
  the session Actions menu, which has one header toggle. The toggle reads Hide headers when all headers are visible and Show headers when any are collapsed.
  The device remembers the level (0, 1 or 2). The gesture stays on the name row.
  Focusing the Chat tab's main composer text (`[data-main-composer]`, not the Agents tab's) at
  level 0 shows level 1 until it blurs; this typing collapse lives in memory in `doingPrefs.ts`
  (`focusPhoneComposer`, `blurPhoneComposer`, `useShownPhoneCollapseLevel`) and a level set by
  hand replaces it. A blur caused by a tap on a header row (`useTypingCollapse` in
  `SessionView.tsx`) restores only after that tap's click, so the control under the finger
  stays put and gets the tap. Hidden rows stay mounted
  in `.flotilla-collapse` wrappers (`inert` while collapsed) whose grid track switches between `1fr` and `0fr`
  without multi-frame layout animation, so the chat scroller underneath never steps on every frame. The chat's
  existing resize observer and `LiveBubble` layout hook keep its end in view meanwhile.
- Composer (and the Agents tab's): one compact row on both phones and desktop, with smaller round buttons inside a rounded box. Attach sits on the left, a growing text field in the middle, and Interrupt (while the session is busy or waits for the user, with the `interrupt` capability) and Send sit on the right. The working line's text stays above the box. The placeholder is "Type to <name>" on a phone or a touch screen, and names Enter and Shift+Enter elsewhere. In the chat's composer, Up on the text's first visual row and Down on its last (measured in a hidden copy of the text area, so wrapped rows count) step through the session's earlier messages (its send queue without `[image: …]` lines, a repeated text once); on a touch screen (coarse pointer) a history button ("Earlier messages", a clock) follows attach while the box is empty and the history is not, and opens a popover listbox of the newest 20, each cut to two lines, where a tap puts the full text into the box, focused, with the cursor at the end.
- Sessions page: the summary tiles become one row of chips; the filters (but the search) open
  in a bottom drawer behind "Filters (n)"; the table becomes cards (`SessionCards.tsx`): a tap
  opens the session, a long press selects it for Open in grid.
- Toasts: one at a time, full width below the board and session headers (following `visualViewport` offset when
  a virtual keyboard shifts the viewport, staying clear of the composer and keyboard), in a one-line
  form; when more than one toast is waiting, `"N more waiting"` and **Close all** sit inside that
  single toast card and **Close all** closes every toast (alert toasts among them are marked seen; desktop
  keeps up to 3 toasts with `.flotilla-toast-more` below), and only the toasts themselves take
  clicks. A displaced card keeps its remaining time when it returns to the front.

## Routes

The page has its own small router (`src/app/router.tsx`: `history.pushState`, `popstate`, and a
`Link` that navigates in place on a plain click). The server returns `index.html` for every path
outside `/api` and `/assets`, so a reload or a shared link opens the same page.

Other appears last in desktop navigation and in the phone’s Sections drawer. It opens
Messages on the first visit and then remembers the last viewed Other page on this device. The switch
above each page title offers Messages, Graph, Stats and Retro in that order. The desktop selection and
phone header show Other on all four pages.

| Path                              | Page                                                                                                                                                                                                                                                                                                                                                                  |
| --------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `/`                               | replaced by `/sessions`                                                                                                                                                                                                                                                                                                                                               |
| `/sessions`                       | Sessions (the board); filters and sort in the query                                                                                                                                                                                                                                                                                                                   |
| `/sessions/<name>[/<tab>]`        | the session page; tab `chat` (default), `agents`, `overview`, `usage`, `messages`, `memory`, `notes` (narrow)                                                                                                                                                                                                                                                         |
| `/sessions/<name>/agents/<id>`    | the session page on one subagent's chat (round 4 D7)                                                                                                                                                                                                                                                                                                                  |
| `/overview`                       | Overview (sessions monitor cards, reorderable, live feed; `/starred` redirects here)                                                                                                                                                                                                                                                                                  |
| `/needs-me`                       | Needs me: inline interactive triage for open questions, approvals, secret requests, Telegram requests, agent alerts, tracked runs, and alerts (`filter` and `handled=1` in the query)                                                                                                                                                                                 |
| `/workspaces`, `/workspaces/<id>` | Workspaces (in Sessions), and one workspace; tab `chats` (default), `sessions`, `notes`, `messages`                                                                                                                                                                                                                                                                   |
| `/runs`                           | Tracked detached runs across sessions (in Resources)                                                                                                                                                                                                                                                                                                                  |
| `/processes`                      | Host load, session process trees and containers (in Resources)                                                                                                                                                                                                                                                                                                        |
| `/files`                          | Large local files by session, likely attribution evidence, and volume space (in Resources)                                                                                                                                                                                                                                                                            |
| `/messages`, `/graph`, `/stats`   | Messages, Graph, Stats (in Other)                                                                                                                                                                                                                                                                                                                                     |
| `/retro`                          | Daily retro reports and manual runs (in Other)                                                                                                                                                                                                                                                                                                                        |
| `/cards`                          | Cards                                                                                                                                                                                                                                                                                                                                                                 |
| `/harness`                        | Harness                                                                                                                                                                                                                                                                                                                                                               |
| `/usage-left`                     | Usage (round 4 D15)                                                                                                                                                                                                                                                                                                                                                   |
| `/settings`                       | Settings: navigable URL-hash subsections (`#general`, `#lifecycle`, `#managers`, `#safety`, `#tools`, `#all`) with cross-section search, each control saved on change (`useAction`, inline error), including `Cold-Cache Guard`, worker question/approval redirect switches, startup doctor warnings summary, and external tools diagnostics                          |
| `/worktrees`                      | Worktrees: managed and discovered Git checkouts with a clickable Stale worktree triage summary bar (`Safe to prune`, `Dirty`, `Unmerged`, `Orphan`), repo/triage/`Conflicts only` filters (enabling `Conflicts only` enables conflict inspection automatically), `Merged` / `Merged (squash)` base tags, `Triage` column, and exact conflicting file paths and owners |

Session names in the sessions table, messages, cards, graph nodes and stats link to the session
page. A new path closes any open card popup. Each history entry keeps the path and query it was
opened from (the tab store's `from` in `app/tabs.ts`; moves between one session's tabs and the
replace after a rename keep it). The session header back link steps from a subagent chat to
its Agents list, from a section to that session’s Chat, and from child Chat to parent Chat.
Parent Chat returns to the originating non-session page with its query, or to
`sessionsListPath()` if opened directly or from a session. The link’s accessible name and
tooltip identify the destination on desktop and phone.

## Entity kinds

| Kind   | Tabs            | Data                                                                                                                |
| ------ | --------------- | ------------------------------------------------------------------------------------------------------------------- |
| `card` | General, Thread | `/api/cards` (snapshot); Thread: the card's flotilla messages out of the newest 1000 of `/api/messages` (snapshot). |

A session is a page, not a popup.

## Pages

One poll (`/api/board` and `/api/workspaces` together, every 3 s, paused under popups) is shared
by every page and sets the page title to the number of sessions with attention, e.g.
`(2) flotilla`. A second app poll, `/api/usage-left` every 15 s (paused under popups), puts `⚠ `
before the title while a limit window that has not reset is `allowed_warning`, and `⛔ ` while one
is `rejected` (round 4 D15; `app/title.ts` writes the title).

Drivers (sdk-only DR4): every session runs on its runner through a driver. The board's `driver`
shows as a small tag beside the name (sessions table, session heading, pane header) only when it
is not `claude`, and Overview shows the driver and what it can do. A feature shows only when the
session's `capabilities` flag is set (a missing flag counts as false): `streaming` the live
writing bubble, `questions` the answer form, `subagents` the Agents tab and Doing's agent links,
`interrupt` Interrupt (actions and the working line), `background_tool` To background (the
working line and the Doing panel's Now row, while the board's or Doing's `movable_tools` is not
empty; `BackgroundButton.tsx`), `usage_left` the sessions Usage counts
as reporting, `thinking` the chat's Thinking switch, `compaction` the compaction dividers, `images`
the composer's image attach (the button, paste and drop). The page has no model switch yet
(serve has `POST /api/sessions/<name>/model`), so `set_model` gates nothing. Reload replaces the runner and screen and resumes the conversation. Reloading a busy session
requires confirmation to interrupt its turn. During Reload, text can still join the queue. A stale flotilla or pending reload tag (`FlotillaCodeTag`, `trigger={['hover', 'focus']}`) shows
`stale flotilla` (when runner code differs from serve) or `reload pending` (when only launch-time
config drifted), with a compact countdown suffix while waiting on idle, and a tooltip listing
commits (when stale), `change_details`, and the auto-reload countdown or blocker/disabled reasons
on the session header, Sessions table, phone cards, Overview tab and Overview cards.
Stop and Interrupt say what the runner does. Board MCP, Remote Control, adopted screen sessions
and the attach command are gone (sdk-only DR5).

Usage (`/usage-left`, round 4 D15; named Usage left before 2026-11-17) reads the shared poll: Limits, one bar per window with
its %, the status colour (primary, warning, error; a window past its reset says so) and a
countdown to `resets_at` ticking each second, with when and by which session it was reported;
Used over time (24 hours or 7 days), a step line per window from 0 to 100 % in local time with
its resets as dashed lines in its colour and rejections as red points (the legend switches
windows); and the last rejection. The top bar's usage summary (also in the phone menu drawer)
shows one line per provider (`Claude`, `Codex`, `Agy`) ending with `· HH:MM` (the latest
`checked` or `updated` across its windows in Kyiv time, with the full timestamp on hover). Without a running session that can report them (`usage_left`)
it says so and
shows the last rejection and the table of rejections of the last 7 days instead of the bars and
the chart. The reply is read leniently: `rate_limit_type` and `resetsAt` count as `type` and
`resets_at`, a utilization above 1 as a percentage, and a point with neither utilization nor
status as a rejection.

Sessions (the board) and a workspace page show the same sessions table (`SessionsTable`): every
column in the spec sorts (`sort=<column>` or `sort=-<column>`; sessions without a value stay last
in both directions), State, Status, Harness, Model and Effort have column filters, and the
filter row has Attention, Show only and Hide (flags; hide wins), Workspace (the list only) and
Stale harness. All of it is kept in the URL query (`useTableQuery`, `url: true`, `sort` ignored by
Clear filters). Without a `sort` in the URL the table takes the saved choice from `uiState`
(`sessions_sort`) when a header is clicked in either table, else
`-activity` (`resolveSort`); a `sort` from the URL alone is not saved. A header click toggles
between the column's two directions with no unsorted state, first descending on Activity and
Created. `-activity` is working (phase `model`, `tool`, `subagents`; by name), `waiting_input`,
idle with background tasks or live runs (or live runs alone), then the rest, the last three
newest `since` first; `activity` is the reverse, working still by name. Created (`created`, from
`started`) shows the `formatTimestamp` time to the minute, to the second on hover, and stands
with Folder (cut, the full path on hover) right after Activity. Messages (`/api/messages`, polled
every 3 s), Graph (`/api/graph`, polled every 3 s; an edge loads the messages of its pair once, with
Reload), Cards (`/api/cards`, polled every 3 s), Stats (`/api/stats?days=<n>`, polled every 60 s),
Harness (`/api/harness`, polled every 10 s). The live Sessions list shows provider hold or recovery on affected entries, and the live send queue shows the provider account scope while a send is held.

The chat grid (a workspace's Chats tab and `/grid`): one pane per session, each the session page
itself (`SessionView`, the component the session page uses) in a compact layout (spec W7): a
header with the name linking to the session page, the driver tag, state, status, attention, context bar,
the summary's first line (muted), flags, workspaces, an actions menu (send, interrupt, stop,
resume, reload, rename, forget; a blocked one is off with its reason) and Maximise; the tabs Chat, Overview, Usage, Messages and Memory; and in Chat the
Doing and Notes strips, each folding to its title line, over the chat without its search row,
with its working line, composer and queue. The other tabs scroll inside the pane (their tables
stick to it through `TableScrollProvider`), and a pane's Messages search stays in the pane, not
the URL. Each pane's header starts with a collapse arrow (`▾`/`▸`) that folds the pane to its header line (and pauses its polling), kept with its tab and strips in `uiState` (`panes`, `{<session>: {tab, strips: {doing, notes}, collapsed}}`); by default expanded on Chat, with Doing and Notes folded. On a workspace page, the Sessions, Notes and Messages blocks also have the collapse arrow in their header, shared in `uiState` (`workspace_blocks`).
Columns are automatic (1 below 1000 px, 2 up to 1600 px, 3 above, never more than the panes) or 1
to 4 from the Columns switch (`cols` in the URL). A single-row pane fills the room left in the
window down to 360 px; when panes stack in multiple rows, each is `max(560 px, room left in the
window / rows)` high, and its strips shrink and scroll before the chat goes below 120 px; Maximise fills
the room with one pane in the session page's full layout (heading, search row, Doing and Notes
beside the chat on a wide screen), and Esc returns unless it is pressed in a text box, menu or
dialog. Beside Columns, the Thinking switch of the chat (below). Each pane polls only while it is
on screen (`IntersectionObserver`), its chat and queue every 3 s. The sessions list has row
checkboxes and "Open in grid".

The session page: a heading with the name, the driver tag, state, status, attention, context bar,
prompt-cache warmth (`CacheWarmthBadge` with tooltip details and `Flush held (N)` when wakeups are
held, also in narrow Details), estimated weekly-limit share (`WeeklyShareBadge`, also in narrow Details),
flags, workspaces, the summary, the board's polling dot, Refresh and the session actions; then a
Turn error banner when the session's last turn ended in error (until the next turn), and the tabs.
Doing → Automation and Session settings → Autopilot render `ColdCacheStatusSummary` (status tag,
reason, held wakeup previews, and **Deliver now** when `held_count > 0`) alongside Auto-reload and
Auto-hibernate; Details displays a `Cold-cache guard: on` or `Cold-cache guard: off` pill for
per-session overrides.
The header actions use a consistent gap. On wide Chat views the separate conversation polling
dot aligns with the board polling dot, and the panel toggle reaches the right edge of the
header actions. The new-session rows choose a Driver (`claude`, `antigravity` or `codex`), with
model suggestions per driver, an Effort selector for Claude and Codex whose placeholder
(`defaultEffortPlaceholder`) shows what `default` means for the chosen driver and model, and a
`Git repo for a worktree` field accepting a local folder, GitLab path or `git@` / `https://` URL.
Confirmation modals for Interrupt, Reload, non-hibernated Stop and effort switches include
`subagentCancelWarning` for affected runner-reported work only. Turn controls exclude delegates.
Batch reloads count only eligible sessions without running delegates. Resume and Wake cancel no work.
The New sessions dialog and session header use the board's latest reported model catalog, showing
names, IDs and the default marker. The built-in suggestions cover drivers that have not reported
a catalog. Both boxes accept a typed model ID. The Sessions tab lists the refusals the user has not marked
seen (read from `/api/messages` only while a session's attention says `refused`), each with
Seen. Messages show how a flotilla message went: delivered to the peer or not yet (old log entries
may still say channel, typed or file). Summary alerts, and Claude's notices (background task
notifications, compaction summaries), show in the chat as small centred system lines.
The summary is Markdown cut to three lines with "more"; Edit opens a text box with Save summary
and Cancel under it (Ctrl+Enter saves, Esc cancels). The sessions table shows the summary's
first line as plain text (full text on hover), and its search box matches the name, the summary,
Claude's name, the folder and the branch (`q` in the URL). Grid pane headers show the first line,
muted.

The main Chat shows board alert cards and incoming and outgoing peer messages alongside the
transcript. Presentation rows have stable event keys. Quotes, images and citations retain their
raw indices. A timeline poll replaces presentation data for the retained window and hides any
correlated transcript copy. Alert and peer metadata wrap with long text on narrow panes.

- Chat: `/api/sessions/<name>/chat` and `/api/sessions/<name>/queue`, each polled every 2 s while
  the tab shows (each chat read returns the items from the cursor on, which replace the tab's
  items from the reply's `from`, so a tool's late result shows). The page fills the window's
  height; the list scrolls on its own, follows new items while it is at its end, and otherwise
  shows "N new". Prompts are tinted bubbles on the right, the assistant's text is Markdown
  (`react-markdown`, `remark-gfm`, raw HTML shown as text), consecutive tool calls are one
  collapsed line (`groupSummary`, using normalized `server:tool` names via `toolDisplayName`) that
  opens to one row per call (MCP calls show separate `geekblue` server and tool tags, summarized
  `Arguments` for `call_mcp_tool`, and each call's start `<Time />` beside duration and outcome)
  and then to separate input and result sections. Empty object arguments are hidden.
  Flotilla peers appear in order with the driver, state, status, summary and open counts.
  Other JSON objects and arrays use indentation. Use Raw in Result to see the original text.
  In narrow panes the summary gets its own line.
  Copy and Quote stay visible without hover. Queued sends are dashed bubbles under the chat; a sent one goes
  once the chat shows its prompt, or 10 s after it was sent (a prompt Claude takes mid-turn may
  never show as its own item). On a wide screen (antd `lg`) a side column holds Doing and
  Notes; on a narrow one Doing is a collapsed line above the chat (on a phone, a line that opens a
  sheet) and Notes is a tab. Doing's visibility and section choices are stored per device in
  `localStorage` (`flotilla.doing`, `{hidden, sideHidden, phoneCollapseLevel, collapsed: {now, runs, jobs, tasks, subagents, background, automation, mcp}}`; missing keys default to `false`/expanded).
  The wide Chat tab can hide or show Doing and Notes together. On narrow layouts and in grid panes,
  the session Actions menu toggles the same setting, which hides the inline entries. While hidden,
  Notes opens from the menu as a tab or as a drawer in compact panes. Opening either panel on
  request leaves the device setting as it is.
  Above the list, a search box (Enter reads `?q=`, the matches list with time and snippet) and a
  date-time "Jump"; a match loads `?around=<index>`, a jump `?since=<time>`. While such a page
  shows, the live poll pauses, the target is highlighted and "Back to latest" returns to the
  live end.
  Quoting and chat citations (`entities/sessions/quotes.ts`, `ChatItems.tsx`, `ThinkingBlock.tsx`, `ChatTab.tsx`, `AgentsTab.tsx`):
  quotable items (assistant replies, non-image-only user prompts, visible thinking blocks, non-ack peer messages, and expanded tool results) carry `data-chat-index`, `data-chat-ts`, and `data-chat-source` and show a hover/focus **Quote** button in their non-selectable meta row (subtly visible on touch screens; hidden when the composer is blocked). Selecting text inside a quotable item displays a floating **Quote** button inside `.flotilla-chat-frame` (outside `.flotilla-chat-scroll`'s `contain: content` clip), positioned above on fine pointers and below on coarse pointers when space permits, and hidden on scroll. Clicking inserts `> [HH:MM · source #N]` Markdown at the composer's last cursor position via a ref-backed handle so typing never re-renders chat blocks. `CitationBody` parses these blockquotes in user, pending, subagent-send, and assistant text into left-bordered `.flotilla-citation` cards clamped to 4 lines with a sibling **Show more** / **Show less** toggle; clicking jumps in place (expanding collapsed `ToolGroup`s during render and pausing follow-bottom via `unfollow()`, highlighting for 2.5 s) or loads `?around=<index>` when out of page (`AgentChat` limits jumps to loaded in-page items).
  A known session’s `@name` in user messages and assistant replies links to its Chat page. Use Ctrl, Cmd or middle-click to open it in a background board tab. Code, URLs, email addresses and existing links retain their rendering.
  `@mentions` autocomplete (`entities/sessions/mentions.ts`, `MentionMenu.tsx`, `ChatTab.tsx`): typing `@` in the main Chat composer opens a floating `role="listbox"` above `.flotilla-chat-composer` (at most 12 rows, `max-height: min(320px, 40dvh)`) merging board sessions with `GET /api/sessions/<name>/subagents` fetched once per open when `subagents` or `delegates` is supported. ArrowUp/ArrowDown navigate ahead of message-history recall, Enter/Tab or click/tap insert `@token`, Escape dismisses, and a pointer-in-menu blur guard keeps mobile touch taps and scrolling working without stealing focus. Sending still posts plain text to the current session.
  A compaction is a divider ("Compacted (auto) · 517K tokens · 1 min 24 s") with Show summary,
  which expands the kept summary as Markdown.
  Images (spec IM3): a prompt's pasted images show as thumbnails under its bubble, a tool call's
  under its result in the expanded view, and a collapsed tool line (the group's and the call's)
  has an image icon. `ChatImagesProvider` (used by `ChatTab` and `AgentsTab`) also provides
  `MarkdownImageContext` so `MarkdownRenderer` classifies Markdown images with
  `classifyChatImageSrc` (`ui/markdownImage.ts`): local paths and `file://` URLs render through
  `ImageButton` via `/api/sessions/<name>/image?path=` and open in the lightbox (falling back to
  `.flotilla-chat-image-unavailable` on load errors), `http(s)` URLs stay standard `<img>` tags,
  blocked schemes render the unavailable fallback without an `<img>`, and `plain={true}` prompts
  keep raw Markdown syntax literal. Thumbnails are at most 220 px tall; each loads its bytes
  (`/api/sessions/<name>/chat/<index>/images/<k>`, or under `/subagents/<id>/` for a subagent's
  chat; `chatImageUrl`) only once it is on screen (`IntersectionObserver`), and shows its size
  until then. A click opens the lightbox: the image fit to the window or at 100 % (scrolling),
  Previous and Next (or the arrow keys) through the images of the chat shown, Esc to close. The
  same works in grid panes.
  Sending images (spec IM4): the composer takes images by paste, by dropping them on it (a
  dashed outline while dragging) or by its attach button; each is a chip with its name, size and
  ×, above the text. PNG, JPEG, GIF and WebP up to 20 MB; another file is refused with the
  reason under the box. Send uploads each (`POST /api/sessions/<name>/uploads`, base64), then
  sends the text with one `[image: <path>]` line per image; a failed upload or send puts the
  text and the images back. A prompt's `[image: <path>]` lines are not shown as text: the
  pending bubble and the chat's prompt show the images instead, from the browser's copy kept for
  each uploaded path (no route reads an upload back), until a Read result of the chat shows that
  file. A path without a copy (sent from elsewhere, or before a reload) shows by its file name.
  Thinking blocks are muted italic text with a line at the left. The Thinking switch at the end
  of the search row (and of the grid's toolbar) has Off (hidden), Short (the default: the first
  3 lines, then "more", which opens that block) and Full (every block whole); Alt+T cycles it on
  any page. The choice is shared in `uiState` (`thinking`), and every
  chat follows it unless Session settings overrides Thinking. Settings and Session settings also control Delegates and Tools independently. A search match or jump target that is a
  thinking block shows whole, even when Off.
  Live writing (round 4 D14): while the chat of a running session that can stream shows (the
  page's tab active, a pane on screen), it opens `GET /api/sessions/<name>/live` with
  `EventSource` and gathers the `delta` events (`block` `text` or `thinking`, `index`, `text`,
  optional `replace` and `truncated`)
  into a dashed "writing…" bubble under the chat, rendered at most every 100 ms (the first delta
  after a quiet 100 ms at once). Opening mid-stream or reconnecting receives buffered active
  `live_blocks` (up to 8 blocks, tail-capped at 65,536 chars each) as `delta` events with
  `replace: true`: on an active message a `replace: true` delta replaces the matching `(block, index)`
  text and `truncated` flag instead of appending, and after an SSE disconnect (`onerror`) or
  `status(busy: false)` (without `block_end`) the first `replace: true` delta revives the ended
  `replaceable` tail message in place with a fresh block list and cancels its 8 s removal timer
  (messages ended by `block_end` are not replaceable). A truncated `text` block shows
  `… earlier text truncated` above `MarkdownText` (truncated `thinking` blocks keep nothing
  outside `ThinkingBlock`). While the text grows, the wait after a render is also at least
  twice that render's time, so a long reply on a slow phone updates less often; an ended message
  renders again 100 ms after the last render. The text is Markdown with the chat's own
  `MarkdownText`, as far as it has come: an open code fence is a code block of the lines so far,
  a half-typed list item is an item. It is `MarkdownText` with `growing`: the text is parsed in parts, cut at blank lines
  outside a code fence and before a line that is not a list item (`markdownBlocks`), into the
  same `.flotilla-md`, so as it grows only its last part is parsed again; the final chat item is
  parsed whole. Thinking follows the Thinking switch. `block_end` (or `status` with `busy`
  false, or a lost stream) marks the message written; an active or ended block hides once any of
  the newest 40 chat items of the matching kind has the exact trimmed text, and an ended block
  also hides when truncated and the chat item ends with it or when non-truncated with at least
  24 trimmed characters and the chat item starts or ends with it; a written message drops at most
  8 s later. A lost stream opens again after 2 s; the chat poll goes on all the while. The bubble
  is its own component, so a delta re-renders only it.
  Questions (round 4 D16): an `AskUserQuestion` tool item with `questions` is a card of its own,
  not part of a tool group: each question with its header, its options (radio, or checkboxes for
  multi-select, each with its description) and Other with a text box, and Submit, which posts
  `{"answers": {<question>: <label, labels joined by ", ", or the Other text>}}` to
  `/api/sessions/<name>/questions/<tool_use id>/answer`. Only a running session with the
  `questions` capability can be answered; otherwise the question shows read-only. An answered one
  shows its result. The question alert's drawer shows the same form for an open question of an
  session that can take answers. Several questions are numbered, and while some have no answer
  the line by Submit names them ("Answer every question to submit: 1, 2 open."). The choices live
  in a store keyed `<name>:<id>` (`answerDrafts.ts`), mirrored to `sessionStorage`, not in the
  form: switching tabs, a remount or a reload (a phone browser dropping the page) keeps them, and
  every form of the same question shows the same choices. A successful Submit clears them.
  An `ask_user` tool item whose `user_question` has an id (linked by the server) is a card of its
  own too (`ChatItems.tsx`, `UserQuestionBlock`, which renders `UserQuestionCard.tsx`, the card
  the Questions tab reuses); one without stays in its tool group. Open, it is
  the same form with one question, always answerable, posting `{"answer": ...}` to
  `/api/user-questions/<id>/answer` with drafts under `<name>:<id>`, shared with the drawer.
  Answered, it lists the options with the picked ones marked by a check icon and bold, the others
  muted, and the rest of the answer under "Answer"; `answerMarks` (`userQuestions.ts`) works out
  the picked options and that rest, matching a multi answer whole first and then split at ", ".
  Each read applies the reply's `user_question_updates` (`applyUserQuestionUpdates`). The bottom
  card under the chat shows only open questions whose call is not among the items the tab holds
  (`unplacedQuestions`).
  The Questions tab (`QuestionsTab.tsx`, lazy) polls `/api/user-questions?session=<name>` and `/api/driver-approvals?session=<name>` every
  5 s while shown, with a meta line (id, tool for approvals, routing/escalation/answer provenance, and times) above each card; its label's count
  (`QuestionsTabLabel.tsx`) comes from the session's unresolved question alerts, so it polls nothing.
  When worker question redirection (`redirect_questions_to_manager`, default Off in Settings and overridable per non-manager SDK session in Session settings with a `Question redirect: on|off` pill) routes an `ask_user` question to a manager, `QuestionForm` and `UserQuestionCard` show `routed to <mgr>` with direct-override helper text while open, `waiting for you` + `escalated from <mgr>` (with `escalated_reason`) when escalated, `answered` + `by manager (<mgr>)` when answered by a manager, and `answered` + `by you` (plus `escalated from <mgr>` or `routed to <mgr>`) when answered directly by the user; non-routed answered questions keep `answered` only.
  When worker approval redirection (`redirect_approvals_to_manager`, default Off in Settings and overridable per non-manager SDK session in Session settings with an `Approval redirect: on|off` pill) routes a driver permission prompt (`kind == "permission"`) to a manager, `QuestionForm` (both `singleChoice` permission buttons and multi-option mode), `ChatTab`, `QuestionsTab`, `NotifyDrawer`, and `Bell` display provenance via `permissionOutcomeLabel`: `routed to <mgr>` while open (with direct Allow/Deny override still available), `Escalated from <mgr>` (with `escalated_reason`) once escalated, and `Allowed by <mgr>` / `Denied by <mgr>` / `Answered by <mgr>: <answer>` / `Allowed by you` / `Denied by you` / `cancelled` once resolved.
  While a chat card's answer text box (`textarea`) has focus, the main composer stays mounted and out
  of view (picking radio or checkbox options leaves it visible, and Submit/Dismiss prevent blur on
  mousedown so the card never shifts under the pointer). Leaving the text box or pressing Escape
  restores it with its draft intact.
- Doing: `/api/sessions/<name>/doing`, polled every 3 s while the Chat tab shows, including
  **Automation** (auto-reload and auto-hibernate state, pending changes, countdown or blocker
  reasons) and **MCP** (attached server badges with counts and up to 5 recent MCP calls with
  status, duration, and time).
- Overview: the board record, with Claude's name, model, effort, Auto-reload status,
  Auto-hibernate status, and MCP servers + recent calls. Session settings also displays live
  `auto_reload_status`, `auto_reload_last.reasons`, and `auto_hibernate_status` under their
  respective controls. Stats adds a **Recent MCP calls** table alongside **MCP usage, all time**
  when recent calls are present. Its snapshot list has
  Restore per version, and Handoff for a version whose Compact stored one: a `Modal` that reads
  `/api/sessions/<name>/snapshots/<version>/handoff` once and shows the text as Markdown in a
  scrollable body, with Copy.
- Usage: `/api/sessions/<name>/usage` (snapshot, read when the tab first shows; Reload),
  Tokens over time for the session, and its compactions (`/api/sessions/<name>/compactions`,
  snapshot with Reload).
- Agents (sessions with the `subagents` capability; round 4 D7): `/api/sessions/<name>/subagents`, polled every 3 s while
  the tab shows: type, description, state, activity (running ones), last write, tokens and cost.
  A row opens the agent's chat (`.../subagents/<id>/chat`, read and shown as the session chat,
  polled every 2 s or the pane's interval), which fills the room like the Chat tab, with a header
  (back to the list, type, description, state, activity, tokens, cost, Stop agent) and a composer
  that posts to `.../subagents/<id>/send`. The user's sends to the agent show under its chat (state and
  "to the agent" or "through <session>") until 10 minutes after they are sent; the box's hint says a
  finished agent is resumed through the session (subagent-direct D8). Doing's subagent lines open the same chat. On the page
  the agent is in the path; a pane keeps it itself.
- Memory: `/api/sessions/<name>/memory` (snapshot, read when the tab shows, after each change,
  and by Reload): the project's `MEMORY.md`, then each memory file as a card (name, type, time,
  description, text as Markdown), newest first, with a filter box. New, Edit index and Undo sit
  by Reload; each card has Edit and Delete. Edit and New open the fields in place (File for a new
  one, Name, Type with Claude's four types offered, Description, the text as Markdown) with Save
  and Cancel under them; Edit sends only the fields that changed.
- Messages: `/api/messages?session=<name>` (polled every 3 s while the tab shows), with the same
  search, day range and Overdue toggle as the Messages page.

A workspace's Messages tab (spec W8) is the same table over `/api/messages?workspace=<id>` (polled
every 3 s while the tab shows), with the workspace's sessions in bold in From and To.

Messages (the page, the session tab and the workspace tab) filter the loaded messages by a search over text,
summary, from, to and kind, by a Kyiv day range and by an **Overdue** checkbox (`q`, `from`, `to`,
`overdue=1` in the URL query; in a grid pane in the view only). They load the newest 200 with Load
more, up to the API's limit of 1000, which they load at once while a filter is set. The count on
Overdue and, while it is on, the table's rows come from `/api/messages?state=overdue` of the same
scope, so an overdue message of any age is there; the count ignores the other filters, and with
none the table says "No overdue messages".

New FYIs and answers show **No reply required** in the message table and notification drawer.
They have no **Deliver again** or **Close** action. The existing peer delivery indicator shows
`not yet` until the recipient's runner accepts the message and `delivered` after it does. In
Replay, the indicator follows the chosen time. Questions and explicit confirmation requests
keep their existing open and overdue controls, and older messages keep their recorded reply state.

The overdue banner (`OverdueMessages.tsx`) reads `/api/messages?state=overdue` while a session's
attention says `overdue`. On Sessions its list is open. On a session page, and in a grid pane, it
is one line ("N overdue messages") that a tap opens to the list, collapsed at first. The list
scrolls within a third of the viewport's height (`.flotilla-overdue-list`), so a phone keeps its
chat. This read polls with `after` like the table, and since `after` cannot name a message that
left, another cursor makes it read the whole overdue list again.

Tokens over time (Stats, and a session's Usage tab): `/api/stats/hourly`, polled every 60 s,
for Today and 7 days (hourly), 30 days (summed per local day in the browser) or a custom day
range (hourly up to 7 days, else daily; at most 62 days), in the browser's local time, with a
session picker on Stats. Stacked bars of input, output, cache write and cache read, prompts as a
line on a right-hand axis; the legend switches series on and off.

Chart hover (Usage's Used over time, Tokens over time, and Stats' cost and busy time per
day; `ui/useChartHover.tsx`): the mouse anywhere over the plot (and a few px past its edges, so a
mark on an edge is a whole target) snaps to the nearest bar, or the nearest report point on
Usage, where a reset line that no report names as its next reset is a mark too, by X
alone. Dashed guides run from it down to the X axis and across to the Y axis (Tokens over time
also to the prompts axis, from the prompts point), and both values are labelled on the axes in
dark tags. A tooltip shows the X value (the time in the browser's zone; the UTC day on the
per-day charts) and a row per series formatted like its axis: on Tokens over time all four token
kinds, rounded with the exact count beside them, prompts and the cost, a series switched off in
the legend greyed (`.flotilla-chart-tip-row-off`); each shown window's value at that time on
Usage, with a rejection then and the window's next reset. It sits above the guides while it
stays below the sticky page head, else below them, and is never wider than the chart: a long
row wraps. It stays on its mark (by key) when a poll adds or drops other marks, and hides when
its mark is gone. Leaving the plot hides it. On touch a tap shows it (a drag that scrolls the
page does not) and a tap anywhere else hides it; keyboard focus on a bar shows it too, and a
tap in the plot then shows the tapped mark. The marks no longer carry native `<title>` tips;
bars keep their `aria-label`.

## Write controls

| Control                                          | Class                                           | Key                                      | Confirmation                                                                                                                                                                                                                                                                                                                                                                                    |
| ------------------------------------------------ | ----------------------------------------------- | ---------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Take over (Take over dialog, row)                | Disruptive                                      | `take-over:<screen>`                     | `useConfirmAction`, `background`: names the screen and the session; a claude screen is awaited until idle (10 min) and gets /exit as the last thing typed there, an agy CLI is signalled at once; the screen closes and the runner resumes the conversation in `flotilla_<name>`; background tasks and subagents end; `flotilla resume <name>` after a late failure (sdk-only DR5, round 4 D12) |
| Take over (session actions)                      | Disruptive                                      | `convert:<name>`                         | `useConfirmAction`, `background`: for a board session still running as a plain screen; waits for idle, ends Claude there and starts the session on its runner, resuming the same conversation; background tasks and subagents in that screen end                                                                                                                                                |
| Take over all (Take over dialog)                 | Disruptive                                      | `take-over-all`                          | `useConfirmAction`, `background`: names every screen and its session, says the current session goes last and background tasks and subagents end; `POST /api/take-over-all`; the per-screen results (`screen`, `name`, `ok`, `message`) are kept for the page load under the dialog's list, with Dismiss                                                                                         |
| Send (row, session header)                       | Routine write                                   | `send:<name>`                            | The send dialog is the explicit submit; `useAction` with `inlineError`, the text is kept on failure; the text joins the session's queue                                                                                                                                                                                                                                                         |
| Send (chat box)                                  | Routine write                                   | `send:<name>:<n>`                        | Enter is the submit (Shift+Enter a new line; on a touch keyboard, `pointer: coarse`, Enter is a new line and only Send submits); each send has its own key, so the box clears at once and the next send never waits; a refused text comes back into an empty box                                                                                                                                |
| Cancel (pending bubble)                          | Routine write                                   | `queue:<name>:<id>`                      | `useAction`; a refusal shows as a message                                                                                                                                                                                                                                                                                                                                                       |
| Interrupt (row, session header, chat box)        | Disruptive                                      | `interrupt:<name>`                       | `useConfirmAction`: the runner interrupts the current turn, the session keeps running; only with the `interrupt` capability                                                                                                                                                                                                                                                                     |
| Stop (row, session header)                       | Destructive                                     | `stop:<name>`                            | `useConfirmAction` with `danger`: the runner disconnects and exits and its screen ends; the turn and background tasks end; Resume or `flotilla resume <name>` starts it again                                                                                                                                                                                                                   |
| Resume (row, session header)                     | Disruptive                                      | `resume:<name>`                          | `useConfirmAction`, `background`: starts a stopped SDK session's runner again and resumes its conversation with its current prompt and settings                                                                                                                                                                                                                                                 |
| Reload (row, session header)                     | Disruptive                                      | `reload:<name>`                          | `useConfirmAction`, `background`: starts a fresh runner with the rebuilt prompt and resumes the same conversation. A busy turn is interrupted with confirmation. Background tasks end and attached screen views detach                                                                                                                                                                          |
| Model (session header)                           | Routine write                                   | `model:<name>`                           | A suggestion box (reported models or built-in suggestions, plus the current model; Enter takes a typed ID), `useAction`; only with the `set_model` capability while the session runs                                                                                                                                                                                                            |
| Effort (session header)                          | Disruptive                                      | `effort:<name>`                          | A select of the five efforts, then `useConfirmAction`, `background`: if the driver reconnects, its background tasks and native subagents end; a busy turn is interrupted first (`interrupt: true`); only with the `set_effort` capability while the session runs                                                                                                                                |
| Rename (row, session header)                     | Routine write                                   | `rename:<name>`                          | Controlled `Modal` with the new name, `useAction` with `inlineError`; says what moves to the new name and when Claude's name follows; for a screen that isn't `flotilla_*` an unchecked box also renames the screen (`rename_screen: true`); the session page moves to the new path                                                                                                             |
| Forget (row, session header)                     | Destructive                                     | `forget:<name>`                          | `useConfirmAction` with `danger`: only for a session whose screen is gone; log, messages and worktree stay                                                                                                                                                                                                                                                                                      |
| Seen (refusals on the Sessions tab)              | Routine write                                   | `seen:<id>`                              | The button marks the refusal seen; `useAction`                                                                                                                                                                                                                                                                                                                                                  |
| Deliver again (Messages, drawer, overdue banner) | Routine write                                   | `deliver:<id>`                           | Redelivers an open/overdue flotilla message to its receiver without duplicating it (disabled with tooltip when receiver stopped/removed/non-SDK); `useAction`                                                                                                                                                                                                                                   |
| Close (Messages, drawer, overdue banner)         | Routine write                                   | `close:<id>`                             | Closes an open/overdue flotilla message (`message_closed`); `useAction`                                                                                                                                                                                                                                                                                                                         |
| Summary (session header)                         | Routine write                                   | `summary:<name>`                         | The Edit text box with Save summary and Cancel; `useAction` with `inlineError`, the text is kept on failure                                                                                                                                                                                                                                                                                     |
| Dismiss handoff warning (session view)           | Routine write                                   | `dismiss-handoff:<name>`                 | `useAction`; hides the warning and the table's tag on every device until the next Safe compact                                                                                                                                                                                                                                                                                                  |
| Telegram Accept (toast, bell)                    | Routine write; Disruptive when a chat is linked | `telegram:approve:<chat_id>`             | `useAction`; replacing a linked chat asks with `useConfirmAction`                                                                                                                                                                                                                                                                                                                               |
| Telegram Reject (toast, bell)                    | Routine write                                   | `telegram:reject:<chat_id>`              | `useAction`                                                                                                                                                                                                                                                                                                                                                                                     |
| Telegram Unlink (bell)                           | Destructive                                     | `telegram:unlink`                        | `useConfirmAction` with `danger`: the chat stops receiving alerts                                                                                                                                                                                                                                                                                                                               |
| Telegram kinds and mute (bell)                   | Routine write                                   | `telegram:settings`                      | Each switch or mute button saves at once; `useAction` with `inlineError`                                                                                                                                                                                                                                                                                                                        |
| Block a Telegram intruder (bell, drawer)         | Routine write                                   | `telegram:block:<user_id>`               | `useAction`: no more alerts from that user                                                                                                                                                                                                                                                                                                                                                      |
| Mark a user alert seen (toast, bell)             | Routine write                                   | `alert-seen:<id>`                        | Opening the alert marks it seen; `useAction`                                                                                                                                                                                                                                                                                                                                                    |
| Flags (row, session header)                      | Routine write                                   | `flags:<name>`                           | A `Popover` with a tags `Select` (the board's flags, or a new one); each pick or removal saves at once and a refusal puts the saved flags back; `useAction` with `inlineError`                                                                                                                                                                                                                  |
| Workspaces of a session (session header)         | Routine write                                   | `session-workspaces:<name>`              | A `Popover` with a `Select` of the workspaces (searched by name); each pick or removal saves at once (one update per workspace that changes) and a refusal puts the list back; `useAction` with `inlineError`                                                                                                                                                                                   |
| New, Rename workspace (Workspaces, workspace)    | Routine write                                   | `new-workspace`, `rename-workspace:<id>` | Controlled `Modal` with the name, `useAction` with `inlineError`                                                                                                                                                                                                                                                                                                                                |
| Delete workspace (Workspaces, workspace)         | Destructive                                     | `delete-workspace:<id>`                  | `useConfirmAction` with `danger`: its notes go, its sessions stay                                                                                                                                                                                                                                                                                                                               |
| Add, Remove sessions (workspace page)            | Routine write                                   | `workspace-sessions:<id>`                | `useAction`; picking a session in "Add a session" adds it at once, Remove per row                                                                                                                                                                                                                                                                                                               |
| Add note, edit, tick, move (Notes panel)         | Routine write                                   | `add-note:<owner>`, `note:<id>`          | Enter adds or saves (Shift+Enter a new line, Escape cancels an edit); `useAction`, with `inlineError` for text; a tick or a drop sends at once                                                                                                                                                                                                                                                  |
| Delete note (Notes panel)                        | Destructive                                     | `delete-note:<id>`                       | `useConfirmAction` with `danger`, naming the note's first line                                                                                                                                                                                                                                                                                                                                  |
| Edit memory (Memory tab card)                    | Routine write                                   | `memory:<name>:<file>`                   | Edit opens the fields with Save memory and Cancel (Ctrl+Enter saves, Esc cancels); `useAction` with `inlineError`, the fields are kept on failure                                                                                                                                                                                                                                               |
| New memory (Memory tab)                          | Routine write                                   | `new-memory:<name>`                      | New opens the fields with File (checked against `[A-Za-z0-9_.-]+.md`, not `MEMORY.md`) and Add memory and Cancel; `useAction` with `inlineError`, the fields are kept on failure                                                                                                                                                                                                                |
| Edit index (Memory tab)                          | Routine write                                   | `memory-index:<name>`                    | Edit index opens `MEMORY.md` in a text box with Save index and Cancel; `useAction` with `inlineError`, the text is kept on failure                                                                                                                                                                                                                                                              |
| Delete memory (Memory tab card)                  | Destructive                                     | `delete-memory:<name>:<file>`            | `useConfirmAction` with `danger`: names the file, says the project's sessions share the folder, the index line goes too, and Undo puts it back                                                                                                                                                                                                                                                  |
| Undo (Memory tab)                                | Disruptive                                      | `undo-memory:<name>`                     | `useConfirmAction`: puts back the file of the folder's last change or delete, whoever made it                                                                                                                                                                                                                                                                                                   |
| Send to a subagent (Agents tab composer)         | Routine write                                   | `agent-send:<name>:<id>:<n>`             | Enter is the submit, as the chat box; a running agent gets it itself, a finished one through the main session's SendMessage; a refused text comes back into an empty box (round 4 D7, subagent-direct D8)                                                                                                                                                                                       |
| Stop agent (Agents tab)                          | Destructive                                     | `stop-agent:<name>:<id>`                 | `useConfirmAction` with `danger`: the runner's `stop_task`; only for a running agent of an SDK session on its runner                                                                                                                                                                                                                                                                            |
| Answer a question (chat, pane, question alert)   | Routine write                                   | `answer:<name>:<id>`                     | The form's Submit, on once every question has an answer (an option, several for multi-select, or Other with text); `useAction` with `inlineError`; then "Sent" until the chat shows the result (round 4 D16)                                                                                                                                                                                    |
| Start (New sessions dialog)                      | Disruptive                                      | `new-sessions`                           | Controlled `Modal` with the rows; its text says agents start with permissions skipped and use credits; one result per row, started rows leave the dialog                                                                                                                                                                                                                                        |
| Add card (Cards)                                 | Routine write                                   | `add-card`                               | Controlled `Modal` with title and spec, `useAction` with `inlineError`                                                                                                                                                                                                                                                                                                                          |
| Reload all stale (Harness)                       | Disruptive                                      | `reload-stale`                           | `useConfirmAction`, `background`: names the sessions it reloads; the per-session results are kept for the page load, also across tab switches                                                                                                                                                                                                                                                   |
| Pick idle (Sessions)                             | Local, no request                               | none                                     | Checks the rows the table shows now (filters and search) that are running, idle, not a screen session and not reloading, replacing earlier picks; disabled with the tooltip "No idle sessions" when there are none                                                                                                                                                                              |
| Reload picked (Sessions)                         | Disruptive                                      | `reload-picked`                          | `useConfirmAction`, `background`: names the checked sessions sorted by name, says busy, stopped and screen sessions are skipped; `POST /api/reload-sessions`; success "Reloaded K of N sessions", with "; skipped: name (why), ..." when some were skipped; the picks stay checked                                                                                                              |

The chat box is disabled, with the reason, only when the session is not running; while it is busy or waits for the user, a line over it says what it does, with the time
the phase has lasted ticking each second (spec V2): "thinking · 12 s", "running
Bash: npm test · 34 s", "waiting for 2 agents: test-writer, implementer", "waiting for you (a
question or permission)", or "waiting for you: permission for Bash" while a tool waits to be
allowed; `working…` for an agent without an activity. Interrupt is then a round pause button in
the box's button row, left of Send (spec MB). Where the line is too narrow, the words
are cut with an ellipsis and the time stays in view. The sessions table's Activity column, the
Overview tab and Doing (Now, and the collapsed line) use the same text, and "idle since 15 h ago"
when idle.

## Tables outside the table shell

- The screens table in the Take over dialog is in a `TableSection` but does not spread
  `useTableProps()`: it is a short list inside an antd `Modal`, where sticky headers have nothing to
  stick to. It sets `size="small"` itself.

## Layout choices

- The Usage tab puts its snapshot `LiveStatus` and Reload in a `PageHeading` at the top of the tab:
  its data loads apart from the board, and several tables share it.
- The session page's Chat tab shows the chat's polling tag at the end of the tab bar, the place of
  a popup's `tabBarExtra`.
- Each note shows its creation time, small and muted, in the browser's zone (`14:05` today,
  `Nov 14 14:05` otherwise), with created, edited and done times on hover.
- The Take over dialog lists the screens running `claude` or `agy` outside flotilla; its Take over is off, with a hint,
  while the row's name field is empty.
- The Take over dialog is up to 95vw wide (at most 1280 px); its table scrolls inside it with
  Action pinned right, and the Name input is 260 px. A search box filters the list in place
  (`useTableQuery` without URL) over the Claude name, the screen and the folder; a
  Claude name not set with `/rename` shows muted, with a hover hint.
- Take over progress (`TakeOverProgress.tsx`): while a take-over the dialog started is pending
  or unfinished, the dialog polls `/api/take-overs` every second and shows the step in an expanded
  line under its row (`queued`, `waiting until idle · m:ss`, `ending the CLI`, `starting the
runner`, then the reply, or the failure in the error colour). A screen gone from the list since
  keeps its row, without the name field and Take over, until the dialog closes. An entry of a
  screen being started that was already there belongs to an older take-over and is not shown;
  other screens' entries stay. The session page's Take over (convert) shows the unfinished step
  beside the actions while it is pending, under the screen it started from, also after the
  session has turned SDK on its new screen.

## Local classes

- `.flotilla-head`, `.flotilla-top-bar`, `.flotilla-brand`, `.flotilla-nav`, `.flotilla-group-switch`, `.flotilla-page`: the
  page shell (the brand is the logo and the name in a row), the group switch above `PageHeading`'s title (the sticky head, top bar and tab strip, at `z-index` 100, 94 px, passed as
  `PanelRoot stickyOffset`; the view switch scrolls sideways on a narrow screen).
- `.flotilla-tab-strip`, `.flotilla-tab-item`, `.flotilla-tab-active`, `.flotilla-tab-title`,
  `.flotilla-tab-pin`, `.flotilla-tab-dot`, `.flotilla-tab-busy`, `.flotilla-tab-attention`,
  `.flotilla-tab-close`, `.flotilla-tab`: the tab strip (scrolls sideways), its tabs, dots and
  close button, and each tab's page (`hidden` when not active).
- `.flotilla-shell-fill`, `.flotilla-page-fill`, `.flotilla-session`, `.flotilla-session-chat`,
  `.flotilla-session-chat-main`, `.flotilla-side`, `.flotilla-side-head`: the session page at the
  window's height on the Chat tab, with the chat beside the Doing / Git / Notes right column
  (`.flotilla-side` scrolls vertically on its own only when its content overflows).
- `.flotilla-git-narrow`, `.flotilla-git-section-head`, `.flotilla-git-row`, `.flotilla-git-meta`,
  `.flotilla-git-subject`, `.flotilla-git-time`: compact stacked Git activity rows inside the
  narrow right panel (wrapping without horizontal overflow and tabular timestamps).
- `.flotilla-override-strip`, `.flotilla-override-pill`: clickable session override pills inside
  `Details` that open the unified `SessionSettingsDialog`.
- `.flotilla-diff`, `.flotilla-diff-add`, `.flotilla-diff-remove`, `.flotilla-diff-context`,
  `.flotilla-diff-ln`, `.flotilla-diff-stat`, `.flotilla-diff-stat-add`,
  `.flotilla-diff-stat-remove`: inline red/green edit/write diffs with optional tabular
  line-number gutters and collapsed `+N -M` summary stats.
- `.flotilla-live-dot`, `.flotilla-live-dot--ok`, `.flotilla-live-dot--idle`: compact polling
  status dot with hover/focus tooltip (`LiveDot.tsx`), falling back to `<LiveStatus>` on warning
  or error.
- `.flotilla-row-link`: pointer cursor on session rows, which open the session page.
- `.flotilla-message-text`: keeps the line breaks of a message's full text (`white-space: pre-wrap`).
- `.flotilla-graph`, `.flotilla-graph-clickable`, `.flotilla-graph-pulse`, `.flotilla-graph-dragging`: size of the graph SVG, pointer cursor and focus ring on its nodes and edges, opacity pulse for edges active within 5 minutes (disabled under reduced motion), and touch/selection guard while dragging a new pair.
- `.flotilla-chat`, `.flotilla-chat-frame`, `.flotilla-chat-scroll`, `.flotilla-chat-column`,
  `.flotilla-chat-jump`, `.flotilla-chat-composer`: the chat's own scroller, its centred column
  (at most 960 px), the "N new" button over it and the text box under it.
- `.flotilla-composer-box`, `.flotilla-composer-box-off`: the composer's rounded box around the
  borderless text area and its buttons (antd has no input with buttons inside), its border in
  the focus colour while the text has focus, and its disabled fill.
- `.flotilla-doing-line`: the phone's one-line Doing, which opens the sheet.
- `.flotilla-sheet`, `.flotilla-sheet-handle`: the search sheet's panel with its grabber above
  antd's drawer section (antd has no drag between heights), and the grabber's full-width 16 px
  strip, which takes the drag instead of the page's scroll (`touch-action: none`); the drawer's
  header loses its top padding so the title sits under the grabber.
- `.flotilla-finder-sheet`: the search in the sheet, whose matches list takes the sheet's free
  height instead of the 220 px cap.
- `.flotilla-chat-user`, `.flotilla-chat-pending`, `.flotilla-chat-note`, `.flotilla-chat-code`,
  `.flotilla-chat-tools`: prompt bubbles (at most 75 % wide), pending sends, messages from other
  sessions, a tool's input and result, and tool-group collapse rows whose title truncates before
  the non-shrinking outcome tag and duration.
- `.flotilla-tool-duration`: keeps a tool call's duration on one right-aligned tabular-numeral
  line (`min-width: 7ch`, `white-space: nowrap`).
- `.flotilla-md`, `.flotilla-md-table`: Markdown of the chat and of notes (spacing, code blocks
  that scroll sideways, bordered tables).
- `.flotilla-mermaid`, `.flotilla-mermaid-bar`, `.flotilla-mermaid-lang`,
  `.flotilla-mermaid-actions`, `.flotilla-mermaid-svg`, `.flotilla-mermaid-body`,
  `.flotilla-mermaid-source`, `.flotilla-mermaid-fallback`, `.flotilla-mermaid-error`,
  `.flotilla-mermaid-modal-backdrop`, `.flotilla-mermaid-modal`,
  `.flotilla-mermaid-modal-stage`, `.flotilla-mermaid-modal-source`: rendered Mermaid diagram
  blocks and their fullscreen portal viewer (header bar with `Zoom out`, `Reset zoom`, `Zoom in`,
  `Full screen`, `Source`/`Diagram` and `Copy` buttons; horizontally scrolling SVG body with
  pan and zoom through `ui/ZoomPanViewport.tsx`, native one-finger scrolling, and
  reset text wrapping / `<foreignObject>` paragraph margins; near-viewport fullscreen modal at
  `z-index: 1020` with `Fit`, zoom controls, `Source`/`Diagram`, `Copy` and `Close`; monospace
  raw-source views; and syntax-error fallback with a compact muted note).
- `.flotilla-switcher-list`, `.flotilla-switcher-row`, `.flotilla-switcher-active`: the quick
  switcher's scrolling list, its rows (at least 40 px high, pointer cursor) and the active row's
  tint (antd's `controlItemBgActive`); the rows are a listbox driven from the search box, which no
  antd list component does.
- `.flotilla-chat-matches`, `.flotilla-chat-match`, `.flotilla-chat-hit`: the chat's search
  results (a short scrolling list of full-width rows) and the highlighted target of a match or a
  jump.
- `.flotilla-section`, `.flotilla-menu`: the phone's section name in the top bar and its menu.
- `.flotilla-scroll-x`: a row (tabs, chips) that scrolls sideways inside itself.
- `.flotilla-chips`, `.flotilla-chip`, `.flotilla-chip-button`, `.flotilla-cards`, `.flotilla-card`,
  `.flotilla-card-selected`, `.flotilla-card-name`, `.flotilla-card-check`,
  `.flotilla-filters-sheet`: the Sessions page on a phone.
- `.flotilla-fields`, `.flotilla-field`, `.flotilla-field-value`: the Overview on a phone.
- `.flotilla-page-head`, `.flotilla-session-head`, `.flotilla-session-line`, `.flotilla-back`,
  `.flotilla-pane-head`, `.flotilla-pane-tabs`, `.flotilla-session-details`, `.flotilla-link-button`:
  the one-row headers (W9) and the working line's button.
- `.flotilla-top-tools`, `.flotilla-bell-quiet`, `.flotilla-bell-item`: the bell at the end of
  the top bar (dimmed while toasts are off or muted) and the items of its lists.
- `.flotilla-toasts`, `.flotilla-toast`, `.flotilla-toast-body`, `.flotilla-toast-open`,
  `.flotilla-toast-more`, `.flotilla-toast-close-all`: the corner stack at `z-index` 990 (under
  drawers and popups), its cards, and the phone's Close all in the "N more waiting" pill.
- `.flotilla-deploy-notice`, `.flotilla-deploy-notice-text`, `.flotilla-deploy-notice-list`: the
  deploy notice's card in that corner (a `.flotilla-toast` with tighter padding), its line that
  takes the free width, and its "What changed" list (scrolls past 240 px).
- `.flotilla-thread-line`, `.flotilla-thread-current`, `.flotilla-alert-options`: a message's
  thread and a question's options in the notification drawer.
- `.flotilla-needs-me`, `.flotilla-needs-me-actions`, `.flotilla-needs-me-filters`,
  `.flotilla-needs-me-pill`, `.flotilla-needs-me-pill--active`, `.flotilla-needs-me-section`,
  `.flotilla-needs-me-section-title`, `.flotilla-needs-me-list`, `.flotilla-needs-me-card`,
  `.flotilla-needs-me-card--handled`, `.flotilla-needs-me-run-name`: the `/needs-me` triage page
  container, header actions, wrapping filter pill toolbar, active pill highlight, section layout,
  inline interactive cards (including muted handled state), and clickable run name button, styled
  with Ant Design theme CSS variables.
- `.flotilla-chat-system`: a system line in the chat (a summary alert).
- `.flotilla-chat-live`: the dashed "writing…" bubble of a session's streamed message.
- `.flotilla-summary`, `.flotilla-summary-clamp`: the session summary's width in the heading, and
  the three-line cut of the summary and of a thinking block in Short.
- `.flotilla-run-spin`: calmer amber/yellow warning spinner for a running tracked run in
  `WorkingLine` and `DoingPanel` (overrides AntD's primary color and slows dot rotation/pulse).
- `.ant-tag.ant-tag-filled:not(.ant-tag-disabled).ant-tag-<colour>`: antd colours a tag's text
  with the status colour or the hue's step 7, 1.8:1 to 4.4:1 on the tag's fill in one theme or
  the other; these rules (antd's own selector, winning by order) take the status `color*Text`
  tokens and step 8 of the hue (9 for gold and lime), at least 4.5:1 in both themes (DK2).
- `.pk-json-view__copy.ant-btn`: the background of `JsonView`'s copy button uses theme tokens.
- `.flotilla-thinking`: a thinking block in the chat (italic, a line at the left).
- `.flotilla-attachment`, `.flotilla-composer-drop`, `.flotilla-chat-image-name`: a composer
  image chip (40 px thumbnail, name, size, ×), the composer's outline while images are dragged
  over it, and a sent image known only by its file name.
- `.flotilla-history`, `.flotilla-history-option`, `.flotilla-history-text`: the phone's list of
  earlier messages (its width and scroll), its rows (full-width text buttons, left-aligned and as
  tall as their text) and each row's two-line cut (antd's `Typography` ellipsis is a block, which
  a button can't hold).
- `.flotilla-chat-image`, `.flotilla-chat-image-wait`, `.flotilla-chat-image-unavailable`,
  `.flotilla-lightbox`, `.flotilla-lightbox-fit`: a chat image's thumbnail button (at most 220 px
  tall, framed, its focus ring), its placeholder until it is on screen, the inline fallback for
  blocked or unreadable Markdown image links, and the lightbox's scroller and fit mode.
- `.flotilla-cache-warmth`: compact prompt-cache warmth tag (`warm Xm` / `cold`) beside
  `ContextBar`.
- `.flotilla-weekly-share`: compact tag beside `ContextBar` for a session's estimated 7-day limit
  share.
- `.flotilla-task-active`: the in-progress task in Doing.
- `.flotilla-note`, `.flotilla-note-handle`, `.flotilla-note-text`, `.flotilla-note-done`,
  `.flotilla-note-drop-before`, `.flotilla-note-drop-after`: a note row, its drag handle, done
  notes struck through, and the drop marker while dragging.
- `.flotilla-grid`, `.flotilla-pane`, `.flotilla-pane-tools`, `.flotilla-strip`,
  `.flotilla-session-scroll`: the chat grid, its framed panes, the compact header's
  right-hand buttons, a Doing or Notes strip over a pane's chat (at most 35 % of it, shrinking
  and scrolling first), and the scroller of a pane's other tabs. A pane's chat list keeps at
  least 120 px (`.flotilla-pane .flotilla-chat-frame`).
- `.flotilla-chart`, `.flotilla-chart-ticks`, `.flotilla-chart-bar`: size of the Stats bar charts, tabular
  figures on their axes and the focus ring of a bar.
- `.flotilla-chart-frame`, `.flotilla-chart-tip`, `.flotilla-chart-tip-title`,
  `.flotilla-chart-tip-row-off`: the box a chart's hover tooltip is placed in, the tooltip (antd
  has no tooltip that follows a moving SVG point) and its greyed row of a series switched off.
- `.flotilla-question-dead`: a muted/greyed unanswered `AskUserQuestion` card whose session moved on
  or restarted before an answer arrived (antd `Card` tokens for a muted surface while keeping
  secondary-text contrast).
- `.flotilla-starred-page`, `.flotilla-starred-page--compact`, `.flotilla-starred-fullscreen`,
  `.flotilla-starred-num`, `.flotilla-starred-workspace`,
  `.flotilla-starred-workspace--feed-collapsed`, `.flotilla-starred-grid`,
  `.flotilla-starred-grid--compact`, `.flotilla-starred-rows`: the `/overview` layout
  (compact grid packs 15 to 20 cards onto one 1920×1080 screen via tighter heading/stat variables and
  `230px` columns; fullscreen monitor container; tabular counters; collapsible feed split).
- `.flotilla-starred-card`, `.flotilla-starred-card--compact`, `.flotilla-starred-card--attention`,
  `.flotilla-starred-card--error`, `.flotilla-starred-card--row`, `.flotilla-starred-row-col-*`,
  `.flotilla-starred-card-head`, `.flotilla-starred-card-name`, `.flotilla-starred-model`,
  `.flotilla-starred-callouts`, `.flotilla-starred-callout`, `.flotilla-starred-callout--compact`,
  `.flotilla-starred-callout--warning`, `.flotilla-starred-callout--error`,
  `.flotilla-starred-callout-icon`, `.flotilla-starred-callout-body`: session monitor cards and wide
  rows (attention/error accents and truncated single-line callouts in compact cards).
- `.flotilla-starred-ticker`, `.flotilla-starred-ticker--compact`, `.flotilla-starred-ticker--single`,
  `.flotilla-starred-ticker--frozen`, `.flotilla-starred-ticker-viewport`,
  `.flotilla-starred-ticker-mask`, `.flotilla-starred-ticker-track`,
  `.flotilla-starred-ticker-track--animating`, `.flotilla-starred-ticker-row`,
  `.flotilla-starred-ticker-row--newest`, `.flotilla-starred-ticker-row--mid`,
  `.flotilla-starred-ticker-row--old`, `.flotilla-starred-ticker-row--frozen`,
  `.flotilla-starred-ticker-text`, `.flotilla-starred-ticker-time`,
  `.flotilla-starred-ticker-empty`, `.flotilla-starred-ticker-status`: the 3-row FIFO activity
  ticker with slide-up mask and frozen state (or single truncated line in compact cards).
- `.flotilla-starred-reply`, `.flotilla-starred-reply-text`,
  `.flotilla-starred-reply-text--compact`, `.flotilla-starred-progress`, `.flotilla-starred-run`,
  `.flotilla-starred-runs-compact`, `.flotilla-starred-run-compact`, `.flotilla-starred-subagents`,
  `.flotilla-starred-peers`, `.flotilla-starred-peer-msg`, `.flotilla-starred-peer-msg--overdue`,
  `.flotilla-starred-peer-dir`, `.flotilla-starred-health`: card sections for last reply, runs
  (single-line `%` summary in compact cards), subagents, peer traffic and context/cost health.
- `.flotilla-starred-hide`, `.flotilla-starred-hidden`, `.flotilla-starred-hidden-list`,
  `.flotilla-starred-hidden-item`, `.flotilla-starred-hidden-session`,
  `.flotilla-starred-hidden-button--attention`: Overview's Hide (an icon button with a larger touch
  target, which neither drags nor opens its card) and the hidden sessions' list, shown in the
  Hidden (N) popover and in the empty Overview when all are hidden. The button takes the warning
  colours when a hidden session needs the user. Undo is an antd message of the page's own holder,
  so it also shows in fullscreen.
- `.flotilla-starred-feed`, `.flotilla-starred-feed--collapsed`, `.flotilla-starred-feed-head`,
  `.flotilla-starred-feed-list`, `.flotilla-starred-feed-item`, `.flotilla-starred-feed-text`: the
  sticky chronological live-event feed beside the cards.
- `.flotilla-driver-icon`, `.flotilla-driver-icon--claude`, `.flotilla-driver-icon--agy`,
  `.flotilla-driver-icon--codex`, `.flotilla-driver-icon--fallback`: compact 14×14 driver glyphs
  themed via status/border tokens.

## Charts and shared views

- `entities/usage/UtilizationChart.tsx`: a dependency-free step-line chart (0 to 100 %, one line
  per series, event marks as dashed lines and points), drawn at the container's width with a
  legend that toggles series.

- `entities/stats/DailyBars.tsx`: a small dependency-free column chart (one series, one colour,
  labelled axes).
- `ui/MarkdownText.tsx`: Markdown with tables and code blocks, links in a new tab and no raw HTML.
  Fenced blocks scroll sideways and offer **Copy** on hover, focus and touch. Copy keeps source
  whitespace and line endings, including on the HTTP board. Closed fences with a registered
  language load the syntax highlighter lazily. Closed, non-empty `mermaid` fences load Mermaid
  lazily (`ui/renderMermaid.ts`, `securityLevel: 'strict'`, `suppressErrorRendering: true`) once
  streaming completes, follow the board's light/dark theme in place, offer inline zoom
  (`25%` to `400%`), drag/pinch pan, **Full screen**, **Source** / **Diagram** and **Copy** controls
  (with `HoverTooltip` hints and gestures handled by `react-zoom-pan-pinch`), and fall back to the
  raw code block with a muted note on render failure. Opening **Full screen** mounts a
  single-SVG-instance portal dialog under `.ant-app` with auto-fit, **Fit**, zoom, pan,
  double-click zoom toggle, **Source** / **Diagram**, **Copy** and **Close**, returning focus to
  the inline **Full screen** button on close.
  Open, streaming, empty and unregistered fences stay in plain monospace.
- `ui/ErrorBoundary.tsx`: a render-error boundary that shows the error in place (an error `Alert` with Copy details, and Reload page at the app level) and reports it.
- `entities/stats/TokensChart.tsx`: stacked columns with a line on its own axis, drawn at the
  container's width, a legend that toggles series.
- `ui/useChartHover.tsx`: the hover of these three charts (snap to the nearest mark, dashed
  guides, values tagged on the axes, a tooltip per series; tap to show on touch).

The graph (`entities/graph/GraphView.tsx`) is screen-specific layout drawn as plain SVG.

Selects whose option values differ from their labels (workspace ids) search by label
(`showSearch={{ optionFilterProp: 'label' }}`). Pickers save on each change instead of having a
Save button, since an open dropdown can cover a button under it.

## Specs

Desktop session tabs and the phone Sections menu open Specs. The picker puts starred files
first when present, followed by specs, the decision log and other docs. Choosing a file, following a local file link in
Chat or Agents, or submitting **Absolute file path** with **Open** adds a history entry. Chat
links accept relative paths within the session directory, explicit local file URLs, and plain
absolute paths within the advertised roots. Ctrl, Cmd or middle-click opens a separate Specs
tab while keeping the chat in its tab. The server's canonical path replaces the lookup in place. Eligible project
Markdown uses `?path=`. Other files use `?abs=`. Every open file displays its resolved full path
below the path field (`.flotilla-review-path-bar`) with a **Copy path** button and, when a VS Code
SSH host is configured, an **Open in VS Code** link.
The viewer rechecks the open file every five seconds while active.

Use the star beside the picker to save the open file to the session. The compact **Starred**
list and the picker's **Starred** group reopen saved files, including absolute text files.
The list's filled star removes the entry. A missing file stays in the list and can still be
removed. The board saves stars by session, and each device reads the saved list when it revisits
or refreshes Specs.

Absolute reads include the session directory and, by default, the serve user's home.
`FLOTILLA_ARTIFACT_ROOTS` replaces the extra roots, with an empty value disabling expansion.
The server checks the request and target for protected state, native configuration, hidden
descendants and secret names. Refusals appear in the viewer.

A lowercase `.md` opens as rendered Markdown by default, including links with `line` and optional
`end` query parameters: matching top-level `.flotilla-review-block` nodes receive
`data-review-highlighted` (staying highlighted even when **Hide Comments** is active) and the first
highlighted block scrolls once into view when the tab is active. A `Markdown view` `Segmented`
control (`Rendered` / `Source`) in `.flotilla-review-toolbar` switches a readable `.md` file
between rendered blocks and raw numbered source without changing the URL, clearing any active
selection while keeping saved drafts, and resets to `Rendered` when navigating to another file.
Non-Markdown text and Markdown `Source` mode render in `.flotilla-review-text` (`ReviewText`),
which grows with the page (`max-height: none`), renders one CSS Grid row per line
(`.flotilla-review-line`, nonselectable `.flotilla-review-line-num`, and `.flotilla-review-line-text`),
and scrolls once to `[data-line="<start>"]` when highlighted. Whenever `ReviewText` is shown, the
toolbar offers a **Wrap** toggle persisted in `localStorage` (`flotilla.review-wrap`, default
`false`) that sets `data-wrap` on `.flotilla-review-text` for wrapped lines with 1-to-1 gutter
alignment; `extractLiteralSelection` excludes hidden line numbers from selection quotes and
offsets. Select across lines and choose **Comment** to save the exact quote with its original line
range. Comments appear below the source in document order. Only a unique match of the complete
original lines keeps a comment placed after edits.

The `flotilla-review-artifacts` reading column (`max-width: 1440px`) groups the picker and actions
in `flotilla-review-toolbar`, including **Comment on file** whenever the session has an ID,
comments are visible, and a readable file is open. Source blocks use `flotilla-review-block`
(with each direct `<li>` of a top-level list acting as its own review block so comments and
highlights attach to individual bullets),
preserve full-document Markdown spacing and references, and cap Markdown prose elements (`p`, `ul`,
`ol`, `blockquote`, `h1` through `h6`) at `120ch` while letting tables, code fences, and Mermaid diagrams
use the container width and scroll horizontally when wider. The comment icon
appears on block hover or keyboard focus, or on the last tapped block on touch screens. Selecting
text within a block or across multiple Rendered Markdown blocks (`extractMarkdownSelection` and
`joinReviewBlocks` in `useReviewSelection.ts`) offers a **Comment** action that opens the inline
editor under the last non-empty intersected block, skipping comment cards, editors, action buttons,
code copy buttons, Mermaid controls/SVGs, and hidden elements while preserving `<pre>` text,
separating table cells with tabs and intra-block rows/breaks with newlines, joining non-empty
blocks with `\n\n`, and clamping placement to `.flotilla-md`. With a fine hover
pointer it floats by the selection. On touch it docks at the opposite edge of the visual viewport,
shows a short quote preview, and keeps the selected quote available through the tap. Selected text
is kept verbatim in the displayed draft and quoted in the queued message, including line
breaks. **Comment on file** clears any active selection and opens an editor inside
`flotilla-review-file-comments` (`File comments` above the document body) backed by a
`kind: 'file'` anchor (`fileReviewAnchor` in `reviewDrafts.ts`). File comments stay placed across
`Rendered`/`Source` switches, disk edits, and missing-file reloads, render without a quote block or
heading middot, format as `### File comment` in `reviewMessage`, and are sent before placed and
unplaced comments in batch sends. The inline UI uses
`flotilla-review-editor` and `flotilla-review-comment`, with `flotilla-review-comment-text`
preserving entered line breaks. `flotilla-review-unplaced` keeps anchored drafts whose source changed
or whose file can no longer be read.
The `flotilla-review-footer` sticks to the bottom of the viewport while scrolling the document.
Phone toasts clear it when it is docked. Markdown files with at least two H1 through H4 headings render a
collapsible **Outline** (`flotilla-review-outline`, remembered in `localStorage` under
`flotilla.review-outline`, sticky on the right at `>= 1100px` and collapsible above the body on
narrow screens) that jumps straight to the heading in Rendered or Source view. Documents taller
than one screen show a floating **Top** button (`flotilla-review-top`) once scrolled down.

Saved drafts live in this browser under the board session ID and canonical file path. The Specs
badge counts every saved draft in that session. Send uses the chat queue with the expected
stable session ID and preserves the main composer draft. Only the submitted revisions are
cleared after a queued receipt. Clear removes the selected file’s saved drafts and keeps a new
comment editor open.
