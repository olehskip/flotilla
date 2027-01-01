import * as assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as http from "node:http";
import * as net from "node:net";
import * as nodeModule from "node:module";
import * as os from "node:os";
import * as path from "node:path";
import { afterEach, describe, it } from "node:test";

import {
  MULTI_DIFF_URI_SCHEME,
  buildBaseUriComponents,
  buildMultiDiffSourceUriComponents,
  fingerprintContent,
  formatFileDescription,
  formatReviewScope,
  loadBranchReview,
  parseBaseUriQuery,
} from "../branchReview.js";
import type { BranchReviewSnapshot, ChangedFile } from "../branchReview.js";
import type {
  ReviewInboxEntry,
  ReviewRoundCheckpoint,
  SubmittedReviewThread,
} from "../reviewWorkflow.js";
import type { BoardSession } from "../socket.js";
import { comparisonPath, dependencyPath, divergentReviewFixture } from "./diffModeFixture.js";

const MOCK_VSCODE_ID = "__flotilla_test_mock_vscode__";

interface DisposableLike {
  dispose(): void;
}

class MockPosition {
  readonly line: number;
  readonly character: number;
  constructor(line: number, character: number) {
    this.line = line;
    this.character = character;
  }
}

class MockRange {
  readonly start: MockPosition;
  readonly end: MockPosition;
  constructor(
    startOrLine: MockPosition | number,
    endOrChar: MockPosition | number,
    endLine?: number,
    endChar?: number,
  ) {
    if (typeof startOrLine === "number") {
      this.start = new MockPosition(startOrLine, Number(endOrChar));
      this.end = new MockPosition(endLine ?? startOrLine, endChar ?? 0);
    } else {
      this.start = startOrLine;
      this.end = endOrChar as MockPosition;
    }
  }
  get isEmpty(): boolean {
    return this.start.line === this.end.line && this.start.character === this.end.character;
  }
  get isSingleLine(): boolean {
    return this.start.line === this.end.line;
  }
}

class MockSelection extends MockRange {
  readonly anchor: MockPosition;
  readonly active: MockPosition;
  constructor(anchor: MockPosition, active: MockPosition) {
    super(anchor, active);
    this.anchor = anchor;
    this.active = active;
  }
}

class MockUri {
  readonly scheme: string;
  readonly fsPath: string;
  readonly path: string;
  readonly query: string;
  readonly raw: string;

  constructor(scheme: string, fsPath: string, query = "", raw?: string) {
    this.scheme = scheme;
    this.fsPath = fsPath;
    this.path = fsPath;
    this.query = query;
    this.raw = raw ?? `${scheme}://${fsPath}${query ? `?${query}` : ""}`;
  }

  toString(): string {
    return this.raw;
  }

  static file(p: string): MockUri {
    return new MockUri("file", p, "", `file://${p}`);
  }

  static parse(value: string): MockUri {
    const m = /^([a-zA-Z][a-zA-Z0-9+.-]*):(?:\/\/)?([^?]*)(?:\?(.*))?$/.exec(value);
    if (m) {
      return new MockUri(m[1], m[2], m[3] ?? "", value);
    }
    return new MockUri("file", value, "", value);
  }

  static from(components: {
    readonly scheme: string;
    readonly authority?: string;
    readonly path?: string;
    readonly query?: string;
    readonly fragment?: string;
  }): MockUri {
    const p = components.path ?? "";
    const q = components.query ?? "";
    const auth = components.authority ?? "";
    const frag = components.fragment ?? "";
    const raw = `${components.scheme}:${auth ? `//${auth}` : ""}${p}${q ? `?${q}` : ""}${frag ? `#${frag}` : ""}`;
    return new MockUri(components.scheme, p, q, raw);
  }
}

class MockEventEmitter<T> {
  private readonly listeners: ((e: T) => unknown)[] = [];
  disposed = false;

  readonly event = (listener: (e: T) => unknown): DisposableLike => {
    this.listeners.push(listener);
    return new MockDisposable(() => {
      const idx = this.listeners.indexOf(listener);
      if (idx !== -1) {
        this.listeners.splice(idx, 1);
      }
    });
  };

  get size() { return this.listeners.length; }

  fire(data: T): void {
    for (const listener of [...this.listeners]) {
      listener(data);
    }
  }

  dispose(): void {
    this.disposed = true;
    this.listeners.length = 0;
  }
}

class MockTreeItem {
  label?: string | { label: string; highlights?: [number, number][] };
  id?: string;
  iconPath?: unknown;
  description?: string | boolean;
  resourceUri?: MockUri;
  tooltip?: string | MockMarkdownString;
  command?: { title: string; command: string; arguments?: unknown[] };
  collapsibleState?: number;
  contextValue?: string;
  checkboxState?: number | { state: number; tooltip?: string };

  constructor(
    labelOrUri: string | { label: string; highlights?: [number, number][] } | MockUri,
    collapsibleState?: number,
  ) {
    if (labelOrUri instanceof MockUri) {
      this.resourceUri = labelOrUri;
    } else {
      this.label = labelOrUri;
    }
    this.collapsibleState = collapsibleState;
  }
}

class MockMarkdownString {
  value: string;
  isTrusted = false;
  supportThemeIcons = false;
  constructor(value = "") {
    this.value = value;
  }
  appendText(v: string): this {
    this.value += v;
    return this;
  }
  appendMarkdown(v: string): this {
    this.value += v;
    return this;
  }
}

class MockCodeAction {
  title: string;
  kind?: { value: string };
  command?: { title: string; command: string; arguments?: unknown[] };
  diagnostics?: unknown[];
  isPreferred?: boolean;
  constructor(title: string, kind?: { value: string }) {
    this.title = title;
    this.kind = kind;
  }
}

class MockThemeIcon {
  readonly id: string;
  constructor(id: string) {
    this.id = id;
  }
}

class MockThemeColor {
  readonly id: string;
  constructor(id: string) {
    this.id = id;
  }
}

interface MockDecorationType extends DisposableLike {
  options: Record<string, unknown>;
  disposed: boolean;
}

interface MockTextEditor {
  document: MockTextDocument;
  selection: MockSelection;
  decorations: Map<MockDecorationType, MockRange[]>;
  decorationHistory: { decorationType: MockDecorationType; ranges: MockRange[] }[];
  setDecorations(decorationType: MockDecorationType, ranges: readonly MockRange[]): void;
}

function makeEditor(document: MockTextDocument, selection: MockSelection): MockTextEditor {
  const decorations = new Map<MockDecorationType, MockRange[]>();
  const decorationHistory: { decorationType: MockDecorationType; ranges: MockRange[] }[] = [];
  return {
    document,
    selection,
    decorations,
    decorationHistory,
    setDecorations(decorationType: MockDecorationType, ranges: readonly MockRange[]) {
      const copy = [...ranges];
      decorations.set(decorationType, copy);
      decorationHistory.push({ decorationType, ranges: copy });
    },
  };
}

function isMockTextEditor(
  editor: MockTextEditor | { document: MockTextDocument; selection: MockSelection },
): editor is MockTextEditor {
  return "setDecorations" in editor && typeof editor.setDecorations === "function";
}

class MockDisposable {
  private readonly fn: () => void;
  constructor(fn: () => void) {
    this.fn = fn;
  }
  dispose(): void {
    this.fn();
  }
  static from(...items: DisposableLike[]): MockDisposable {
    return new MockDisposable(() => {
      for (const item of items) {
        item.dispose();
      }
    });
  }
}

interface MockTextDocument {
  uri: MockUri;
  fileName: string;
  languageId: string;
  lineCount: number;
  lines: string[];
  lineAt(line: number): { text: string; lineNumber: number; range: MockRange };
  getText(range?: MockRange): string;
}

function makeDocument(uri: MockUri, languageId: string, lines: string[]): MockTextDocument {
  return {
    uri,
    fileName: uri.fsPath,
    languageId,
    lineCount: lines.length,
    lines,
    lineAt(line: number) {
      const text = lines[line] ?? "";
      return {
        text,
        lineNumber: line,
        range: new MockRange(new MockPosition(line, 0), new MockPosition(line, text.length)),
      };
    },
    getText(range?: MockRange): string {
      if (!range) {
        return lines.join("\n");
      }
      if (range.start.line === range.end.line) {
        return (lines[range.start.line] ?? "").slice(range.start.character, range.end.character);
      }
      const out: string[] = [];
      for (let i = range.start.line; i <= range.end.line && i < lines.length; i += 1) {
        const line = lines[i] ?? "";
        if (i === range.start.line) {
          out.push(line.slice(range.start.character));
        } else if (i === range.end.line) {
          out.push(line.slice(0, range.end.character));
        } else {
          out.push(line);
        }
      }
      return out.join("\n");
    },
  };
}

interface MockComment {
  body: string | MockMarkdownString;
  mode?: number;
  author?: { name: string };
  contextValue?: string;
}

interface MockCommentThread {
  uri: MockUri;
  range: MockRange;
  comments: MockComment[];
  canReply: boolean;
  collapsibleState: number;
  label?: string;
  contextValue?: string;
  disposed: boolean;
  dispose(): void;
}

function makeThread(uri: MockUri, range: MockRange): MockCommentThread {
  const thread: MockCommentThread = {
    uri,
    range,
    comments: [],
    canReply: true,
    collapsibleState: 1,
    disposed: false,
    dispose() {
      thread.disposed = true;
    },
  };
  return thread;
}

type QuickPickHandler = (
  items: unknown[],
  options?: Record<string, unknown>,
) => unknown;

type InputBoxHandler = (
  options?: Record<string, unknown>,
) => string | undefined | Promise<string | undefined>;

interface MockTreeDataProvider<T = unknown> {
  onDidChangeTreeData?: (listener: (e?: T | undefined | null | void) => unknown) => DisposableLike;
  getTreeItem(element: T): MockTreeItem | Promise<MockTreeItem>;
  getChildren(element?: T): T[] | Promise<T[]>;
}

interface MockTreeView<T = unknown> extends DisposableLike {
  readonly viewId: string;
  readonly options: {
    readonly treeDataProvider: MockTreeDataProvider<T>;
    readonly manageCheckboxStateManually?: boolean;
  };
  description: string | undefined;
  message: string | undefined;
  title: string | undefined;
  visible: boolean;
  disposed: boolean;
  changeCount: number;
  onDidChangeCheckboxState: (
    listener: (e: { readonly items: readonly [T, number][] }) => unknown,
  ) => DisposableLike;
  fireCheckboxChange(items: [T, number][]): void;
}

interface MockContentProviderRegistration {
  readonly scheme: string;
  readonly provider: {
    provideTextDocumentContent(uri: MockUri, token?: unknown): string | Promise<string>;
  };
  disposed: boolean;
}

interface MockDiffCall {
  left: MockUri;
  right: MockUri;
  title?: string;
  options?: unknown;
}

interface MockChangesCall {
  title: string;
  resources: [MockUri, MockUri | undefined, MockUri | undefined][];
}

interface MockMultiDiffResource {
  originalUri?: MockUri;
  modifiedUri?: MockUri;
}

interface MockMultiDiffCall {
  multiDiffSourceUri?: MockUri;
  title?: string;
  resources?: MockMultiDiffResource[];
  reveal?: MockMultiDiffResource;
}

interface MockClosedTabRecord {
  tabs: MockTab[];
  preserveFocus?: boolean;
}

class TextDiffInput {
  constructor(readonly original: MockUri, readonly modified: MockUri) {}
}

class TextMultiDiffInput {
  readonly textDiffs: TextDiffInput[];
  readonly multiDiffSourceUri?: MockUri;
  constructor(resources: readonly MockMultiDiffResource[], multiDiffSourceUri?: MockUri) {
    this.textDiffs = resources.map(
      (r) => new TextDiffInput(r.originalUri as MockUri, r.modifiedUri as MockUri),
    );
    this.multiDiffSourceUri = multiDiffSourceUri;
  }
}

interface MockTab {
  input: unknown;
  label: string;
  group?: MockTabGroup;
}

interface MockTabGroup {
  activeTab?: MockTab;
  tabs: MockTab[];
  viewColumn: number;
  isActive: boolean;
}

interface MockTabGroupChange {
  opened: MockTabGroup[];
  closed: MockTabGroup[];
  changed: MockTabGroup[];
}

interface MockHarness {
  group: MockTabGroup;
  readonly groups: MockTabGroup[];
  republishTabGroups(groupCount: 1 | 2): void;
  enableMultiDiff: boolean;
  failMultiDiff: boolean;
  multiDiffCalls: MockMultiDiffCall[];
  closedTabs: MockClosedTabRecord[];
  external: { command: string; args: unknown[] }[];
  shown: { uri: MockUri; selection?: MockRange }[];
  vscode: Record<string, unknown>;
  config: Record<string, unknown>;
  commands: Map<string, (...args: unknown[]) => unknown>;
  contextKeys: Map<string, unknown>;
  statusBarItems: {
    text: string;
    textHistory: string[];
    tooltip: string | MockMarkdownString | undefined;
    command: string | undefined;
    visible: boolean;
    disposed: boolean;
    show(): void;
    hide(): void;
    dispose(): void;
  }[];
  commentControllers: {
    id: string;
    label: string;
    commentingRangeProvider?: {
      provideCommentingRanges(doc: MockTextDocument): MockRange[];
    };
    options?: Record<string, unknown>;
    threads: MockCommentThread[];
    disposed: boolean;
    createCommentThread(uri: MockUri, range: MockRange, comments: MockComment[]): MockCommentThread;
    dispose(): void;
  }[];
  treeViews: MockTreeView[];
  contentProviders: MockContentProviderRegistration[];
  diffCalls: MockDiffCall[];
  changesCalls: MockChangesCall[];
  decorationTypes: MockDecorationType[];
  codeActionProviders: {
    provideCodeActions(
      doc: MockTextDocument,
      range: MockRange,
      context: { diagnostics: unknown[] },
    ): MockCodeAction[];
  }[];
  openedUrls: string[];
  infoMessages: string[];
  warningMessages: string[];
  errorMessages: string[];
  quickPickQueue: QuickPickHandler[];
  inputBoxQueue: InputBoxHandler[];
  documents: Map<string, MockTextDocument>;
  diagnostics: Map<string, unknown[]>;
  getDiagnosticsCalls: (MockUri | undefined)[];
  setActiveEditor(
    editor: MockTextEditor | { document: MockTextDocument; selection: MockSelection } | undefined,
  ): void;
  setVisibleEditors(editors: MockTextEditor[]): void;
  setWorkspaceFolders(paths: string[]): void;
  setFocused(focused: boolean): void;
  updateConfig(key: string, value: unknown): void;
  fireDidSaveTextDocument(doc: MockTextDocument): void;
  executeCommand(name: string, ...args: unknown[]): Promise<unknown>;
}

function createMockHarness(flotillaHome: string): MockHarness {
  const config: Record<string, unknown> = {
    home: flotillaHome,
    boardUrl: "http://127.0.0.1:8005",
    pollIntervalMs: 60_000,
    notifyQuestions: "matched",
  };
  const commands = new Map<string, (...args: unknown[]) => unknown>();
  const contextKeys = new Map<string, unknown>();
  const statusBarItems: MockHarness["statusBarItems"] = [];
  const commentControllers: MockHarness["commentControllers"] = [];
  const treeViews: MockTreeView[] = [];
  const contentProviders: MockContentProviderRegistration[] = [];
  const diffCalls: MockDiffCall[] = [];
  const changesCalls: MockChangesCall[] = [];
  const decorationTypes: MockDecorationType[] = [];
  const codeActionProviders: MockHarness["codeActionProviders"] = [];
  const openedUrls: string[] = [];
  const infoMessages: string[] = [];
  const warningMessages: string[] = [];
  const errorMessages: string[] = [];
  const quickPickQueue: QuickPickHandler[] = [];
  const inputBoxQueue: InputBoxHandler[] = [];
  const documents = new Map<string, MockTextDocument>();
  const diagnostics = new Map<string, unknown[]>();
  const getDiagnosticsCalls: (MockUri | undefined)[] = [];

  let activeTextEditor: MockTextEditor | undefined;
  let visibleTextEditors: MockTextEditor[] = [];
  let workspaceFolders: { uri: MockUri; name: string; index: number }[] | undefined;
  const windowState = { focused: true };

  const activeEditorListeners: ((e: unknown) => void)[] = [];
  const visibleEditorsListeners: ((editors: readonly MockTextEditor[]) => void)[] = [];
  const workspaceFolderListeners: ((e: unknown) => void)[] = [];
  const saveDocumentListeners: ((doc: MockTextDocument) => void)[] = [];
  const windowStateListeners: ((e: { focused: boolean }) => void)[] = [];
  const configListeners: ((e: { affectsConfiguration(s: string): boolean }) => void)[] = [];

  const tabGroupListeners = new MockEventEmitter<MockTabGroupChange>();
  let group: MockTabGroup = { tabs: [], viewColumn: 1, isActive: true };
  let groups = [group];
  const external: MockHarness["external"] = [];
  const shown: MockHarness["shown"] = [];
  const multiDiffCalls: MockMultiDiffCall[] = [];
  const closedTabs: MockClosedTabRecord[] = [];
  let enableMultiDiff = false;
  let failMultiDiff = false;
  const vscode: Record<string, unknown> = {
    TabInputTextDiff: TextDiffInput,
    TabInputTextMultiDiff: TextMultiDiffInput,
    Position: MockPosition,
    Range: MockRange,
    Selection: MockSelection,
    Uri: MockUri,
    MarkdownString: MockMarkdownString,
    EventEmitter: MockEventEmitter,
    TreeItem: MockTreeItem,
    TreeItemCollapsibleState: { None: 0, Collapsed: 1, Expanded: 2 },
    TreeItemCheckboxState: { Unchecked: 0, Checked: 1 },
    CodeAction: MockCodeAction,
    CodeActionKind: { QuickFix: { value: "quickfix" } },
    DiagnosticSeverity: { Error: 0, Warning: 1, Information: 2, Hint: 3 },
    StatusBarAlignment: { Left: 1, Right: 2 },
    CommentMode: { Editing: 0, Preview: 1 },
    CommentThreadCollapsibleState: { Collapsed: 0, Expanded: 1 },
    ThemeIcon: MockThemeIcon,
    ThemeColor: MockThemeColor,
    Disposable: MockDisposable,
    workspace: {
      get workspaceFolders() {
        return workspaceFolders;
      },
      get textDocuments() {
        return Array.from(documents.values());
      },
      getConfiguration(section?: string) {
        return {
          get<T>(key: string, defaultValue?: T): T | undefined {
            const k = (section ? `${section}.${key}` : key).replace(/^flotilla\./, "");
            return (k in config ? config[k] : defaultValue) as T | undefined;
          },
        };
      },
      openTextDocument: async (uriOrPath: MockUri | string): Promise<MockTextDocument> => {
        const key = typeof uriOrPath === "string" ? uriOrPath : uriOrPath.toString();
        const found =
          documents.get(key) ??
          documents.get(typeof uriOrPath === "string" ? `file://${uriOrPath}` : uriOrPath.fsPath);
        if (found) {
          return found;
        }
        const uri = typeof uriOrPath === "string" ? MockUri.file(uriOrPath) : uriOrPath;
        return makeDocument(uri, "plaintext", []);
      },
      registerTextDocumentContentProvider(
        scheme: string,
        provider: MockContentProviderRegistration["provider"],
      ) {
        const reg: MockContentProviderRegistration = {
          scheme,
          provider,
          disposed: false,
        };
        contentProviders.push(reg);
        return new MockDisposable(() => {
          reg.disposed = true;
        });
      },
      onDidSaveTextDocument(listener: (doc: MockTextDocument) => void) {
        saveDocumentListeners.push(listener);
        return new MockDisposable(() => {
          const idx = saveDocumentListeners.indexOf(listener);
          if (idx !== -1) {
            saveDocumentListeners.splice(idx, 1);
          }
        });
      },
      onDidChangeConfiguration(listener: (e: { affectsConfiguration(s: string): boolean }) => void) {
        configListeners.push(listener);
        return new MockDisposable(() => {
          const idx = configListeners.indexOf(listener);
          if (idx !== -1) {
            configListeners.splice(idx, 1);
          }
        });
      },
      onDidChangeWorkspaceFolders(listener: (e: unknown) => void) {
        workspaceFolderListeners.push(listener);
        return new MockDisposable(() => {
          const idx = workspaceFolderListeners.indexOf(listener);
          if (idx !== -1) {
            workspaceFolderListeners.splice(idx, 1);
          }
        });
      },
    },
    window: {
      tabGroups: {
        get activeTabGroup() { return group; },
        get all() { return groups; },
        onDidChangeTabGroups: tabGroupListeners.event,
        async close(tabOrTabs: MockTab | readonly MockTab[], preserveFocus?: boolean) {
          const list = Array.isArray(tabOrTabs) ? [...tabOrTabs] : [tabOrTabs];
          closedTabs.push({ tabs: list, preserveFocus });
          for (const target of list) {
            for (const g of groups) {
              const idx = g.tabs.indexOf(target);
              if (idx !== -1) {
                g.tabs.splice(idx, 1);
                if (g.activeTab === target) {
                  g.activeTab = g.tabs.at(-1);
                }
              }
            }
          }
          return true;
        },
      },
      async showTextDocument(doc: MockTextDocument | MockUri, options?: { selection?: MockRange }) {
        const uri = doc instanceof MockUri ? doc : doc.uri;
        const entry = { uri, selection: options?.selection };
        shown.push(entry);
        return {
          document: doc,
          set selection(value: MockRange) { entry.selection = value; },
          revealRange() {},
        };
      },
      get activeTextEditor() {
        return activeTextEditor;
      },
      get visibleTextEditors() {
        return visibleTextEditors;
      },
      get state() {
        return windowState;
      },
      createTreeView<T>(
        viewId: string,
        options: MockTreeView<T>["options"],
      ): MockTreeView<T> {
        const checkboxEmitter = new MockEventEmitter<{ readonly items: readonly [T, number][] }>();
        let changeSub: DisposableLike | undefined;
        const view: MockTreeView<T> = {
          viewId,
          options,
          description: undefined,
          message: undefined,
          title: undefined,
          visible: true,
          disposed: false,
          changeCount: 0,
          onDidChangeCheckboxState: checkboxEmitter.event,
          fireCheckboxChange(items: [T, number][]) {
            checkboxEmitter.fire({ items });
          },
          dispose() {
            view.disposed = true;
            checkboxEmitter.dispose();
            changeSub?.dispose();
          },
        };
        changeSub = options.treeDataProvider.onDidChangeTreeData?.(() => {
          view.changeCount += 1;
        });
        treeViews.push(view as unknown as MockTreeView);
        return view;
      },
      createTextEditorDecorationType(options: Record<string, unknown>): MockDecorationType {
        const dec: MockDecorationType = {
          options,
          disposed: false,
          dispose() {
            dec.disposed = true;
          },
        };
        decorationTypes.push(dec);
        return dec;
      },
      createStatusBarItem() {
        let text = "";
        const textHistory: string[] = [];
        const item = {
          get text() {
            return text;
          },
          set text(value: string) {
            text = value;
            textHistory.push(value);
          },
          textHistory,
          tooltip: undefined as string | MockMarkdownString | undefined,
          command: undefined as string | undefined,
          visible: false,
          disposed: false,
          show() {
            item.visible = true;
          },
          hide() {
            item.visible = false;
          },
          dispose() {
            item.disposed = true;
          },
        };
        statusBarItems.push(item);
        return item;
      },
      showQuickPick: async (itemsOrPromise: unknown, options?: Record<string, unknown>) => {
        const items = (await itemsOrPromise) as unknown[];
        const handler = quickPickQueue.shift();
        if (!handler) {
          return undefined;
        }
        return handler(items, options);
      },
      showInputBox: async (options?: Record<string, unknown>) => {
        const handler = inputBoxQueue.shift();
        if (!handler) {
          return undefined;
        }
        return handler(options);
      },
      showInformationMessage: async (msg: string) => {
        infoMessages.push(msg);
        return undefined;
      },
      showWarningMessage: async (msg: string) => {
        warningMessages.push(msg);
        return undefined;
      },
      showErrorMessage: async (msg: string) => {
        errorMessages.push(msg);
        return undefined;
      },
      onDidChangeActiveTextEditor(listener: (e: unknown) => void) {
        activeEditorListeners.push(listener);
        return new MockDisposable(() => undefined);
      },
      onDidChangeVisibleTextEditors(listener: (editors: readonly MockTextEditor[]) => void) {
        visibleEditorsListeners.push(listener);
        return new MockDisposable(() => {
          const idx = visibleEditorsListeners.indexOf(listener);
          if (idx !== -1) {
            visibleEditorsListeners.splice(idx, 1);
          }
        });
      },
      onDidChangeWindowState(listener: (e: { focused: boolean }) => void) {
        windowStateListeners.push(listener);
        return new MockDisposable(() => undefined);
      },
    },
    commands: {
      registerCommand(command: string, callback: (...args: unknown[]) => unknown) {
        commands.set(command, callback);
        return new MockDisposable(() => {
          commands.delete(command);
        });
      },
      executeCommand: async (command: string, ...args: unknown[]) => {
        if (command === "setContext") {
          contextKeys.set(String(args[0]), args[1]);
          return undefined;
        }
        if (["vscode.openFolder", "revealInExplorer", "vscode.open"].includes(command)) {
          external.push({ command, args });
          return;
        }
        if (command === "_workbench.openMultiDiffEditor") {
          if (!enableMultiDiff) {
            throw new Error(`Command not registered: ${command}`);
          }
          const opts = (args[0] ?? {}) as MockMultiDiffCall;
          multiDiffCalls.push(opts);
          if (failMultiDiff) {
            throw new Error("Simulated _workbench.openMultiDiffEditor failure");
          }
          const sourceKey = opts.multiDiffSourceUri?.toString();
          let existingTab: MockTab | undefined;
          let existingGroup: MockTabGroup | undefined;
          if (sourceKey) {
            for (const g of groups) {
              for (const t of g.tabs) {
                const inp = t.input as { multiDiffSourceUri?: MockUri } | undefined;
                if (inp?.multiDiffSourceUri?.toString() === sourceKey) {
                  existingTab = t;
                  existingGroup = g;
                  break;
                }
              }
              if (existingTab) {
                break;
              }
            }
          }
          const input = new TextMultiDiffInput(opts.resources ?? [], opts.multiDiffSourceUri);
          if (existingTab && existingGroup) {
            existingTab.label = opts.title ?? existingTab.label;
            existingTab.input = input;
            existingGroup.activeTab = existingTab;
          } else {
            const tab: MockTab = {
              label: opts.title ?? "Multi-Diff",
              input,
              group,
            };
            group.tabs.push(tab);
            group.activeTab = tab;
          }
          return undefined;
        }
        if (command === "vscode.diff" || command === "vscode.changes") {
          group.activeTab = command === "vscode.diff"
            ? { input: new TextDiffInput(args[0] as MockUri, args[1] as MockUri), label: String(args[2]), group }
            : { input: undefined, label: String(args[0]), group };
          group.tabs.push(group.activeTab);
        }
        if (command === "vscode.diff") {
          diffCalls.push({
            left: args[0] as MockUri,
            right: args[1] as MockUri,
            title: args[2] as string | undefined,
            options: args[3],
          });
          return undefined;
        }
        if (command === "vscode.changes") {
          changesCalls.push({
            title: String(args[0]),
            resources: (args[1] as MockChangesCall["resources"]) ?? [],
          });
          return undefined;
        }
        const fn = commands.get(command);
        if (!fn) {
          throw new Error(`Command not registered: ${command}`);
        }
        return await fn(...args);
      },
    },
    languages: {
      registerCodeActionsProvider(_selector: unknown, provider: MockHarness["codeActionProviders"][number]) {
        codeActionProviders.push(provider);
        return new MockDisposable(() => undefined);
      },
      getDiagnostics(uri?: MockUri) {
        getDiagnosticsCalls.push(uri);
        if (!uri) {
          return Array.from(diagnostics.entries()).map(([k, v]) => [MockUri.parse(k), v]);
        }
        return diagnostics.get(uri.toString()) ?? diagnostics.get(uri.fsPath) ?? [];
      },
    },
    comments: {
      createCommentController(id: string, label: string) {
        const controller = {
          id,
          label,
          commentingRangeProvider: undefined,
          options: undefined,
          threads: [] as MockCommentThread[],
          disposed: false,
          createCommentThread(uri: MockUri, range: MockRange, comments: MockComment[]) {
            const t = makeThread(uri, range);
            t.comments = [...comments];
            controller.threads.push(t);
            return t;
          },
          dispose() {
            controller.disposed = true;
          },
        };
        commentControllers.push(controller);
        return controller;
      },
    },
    env: {
      openExternal: async (target: MockUri) => {
        openedUrls.push(target.toString());
        return true;
      },
    },
  };

  return {
    vscode,
    get group() { return group; },
    get groups() { return groups; },
    get enableMultiDiff() { return enableMultiDiff; },
    set enableMultiDiff(v: boolean) { enableMultiDiff = v; },
    get failMultiDiff() { return failMultiDiff; },
    set failMultiDiff(v: boolean) { failMultiDiff = v; },
    multiDiffCalls,
    closedTabs,
    republishTabGroups(groupCount) {
      // The VS Code 1.95 full model update replaces group, tab and input wrappers.
      const previous = groups;
      groups = Array.from({ length: groupCount }, (_, index) => {
        const old = previous[index];
        const fresh: MockTabGroup = { tabs: [], viewColumn: index + 1, isActive: index === 0 };
        for (const tab of old?.tabs ?? []) {
          const input = tab.input && typeof tab.input === "object"
            ? Object.assign(Object.create(Object.getPrototypeOf(tab.input)), tab.input)
            : tab.input;
          if (Array.isArray(input?.textDiffs)) input.textDiffs = [...input.textDiffs];
          const rebuilt = { ...tab, input, group: fresh };
          fresh.tabs.push(rebuilt);
          if (tab === old.activeTab) fresh.activeTab = rebuilt;
        }
        return fresh;
      });
      group = groups[0];
      tabGroupListeners.fire({
        opened: groups.slice(previous.length),
        closed: previous.slice(groups.length),
        changed: groups.slice(0, previous.length),
      });
    },
    external, shown,
    config,
    commands,
    contextKeys,
    statusBarItems,
    commentControllers,
    treeViews,
    contentProviders,
    diffCalls,
    changesCalls,
    decorationTypes,
    codeActionProviders,
    openedUrls,
    infoMessages,
    warningMessages,
    errorMessages,
    quickPickQueue,
    inputBoxQueue,
    documents,
    diagnostics,
    getDiagnosticsCalls,
    setActiveEditor(editor) {
      activeTextEditor =
        editor === undefined
          ? undefined
          : isMockTextEditor(editor)
            ? editor
            : makeEditor(editor.document, editor.selection);
      for (const l of activeEditorListeners) {
        l(activeTextEditor);
      }
    },
    setVisibleEditors(editors) {
      visibleTextEditors = [...editors];
      for (const l of [...visibleEditorsListeners]) {
        l(visibleTextEditors);
      }
    },
    setWorkspaceFolders(paths) {
      workspaceFolders = paths.map((p, index) => ({
        uri: MockUri.file(p),
        name: path.basename(p),
        index,
      }));
      for (const l of workspaceFolderListeners) {
        l({});
      }
    },
    setFocused(focused) {
      windowState.focused = focused;
      for (const l of windowStateListeners) {
        l({ focused });
      }
    },
    updateConfig(key, value) {
      config[key] = value;
      const fullKey = `flotilla.${key}`;
      const event = {
        affectsConfiguration(s: string) {
          return s === "flotilla" || s === fullKey || fullKey.startsWith(`${s}.`);
        },
      };
      for (const l of configListeners) {
        l(event);
      }
    },
    fireDidSaveTextDocument(doc) {
      for (const l of [...saveDocumentListeners]) {
        l(doc);
      }
    },
    executeCommand: async (name: string, ...args: unknown[]) => {
      const fn = commands.get(name);
      assert.ok(fn, `expected command ${name} to be registered`);
      return await fn(...args);
    },
  };
}

interface FakeFlotillaBackend {
  homeDir: string;
  sessions: Record<string, BoardSession>;
  questionsText: string;
  waiting: unknown[];
  permissionReply: { code: number; message: string };
  sendReply: (name: string, text: string) => { code: number; message: string };
  answerReply: (id: string, answer: unknown) => { code: number; message: string };
  chatReply: (name: string, last?: number) => { code: number; message: string };
  artifactsReply: (name: string) => { code: number; message: string };
  beforeReply?: (req: Record<string, unknown>) => Promise<void> | void;
  requests: Record<string, unknown>[];
  close: () => Promise<void>;
}

async function startBackend(initialSessions: Record<string, BoardSession>): Promise<FakeFlotillaBackend> {
  const homeDir = fs.mkdtempSync(path.join(os.tmpdir(), "flotilla-ext-test-"));
  const stateDir = path.join(homeDir, "state");
  fs.mkdirSync(stateDir, { recursive: true });
  const sockPath = path.join(stateDir, "flotilla.sock");

  const backend: FakeFlotillaBackend = {
    homeDir,
    sessions: initialSessions,
    questionsText: "no open questions",
    waiting: [],
    permissionReply: { code: 0, message: "answered p1 (beta)" },
    sendReply: (name) => ({ code: 0, message: `queued s1 for ${name}` }),
    answerReply: (id, answer) => ({
      code: 0,
      message: `answered ${id} (alpha): ${Array.isArray(answer) ? answer.join(", ") : String(answer)}`,
    }),
    chatReply: () => ({ code: 0, message: "" }),
    artifactsReply: () => ({
      code: 0,
      message: JSON.stringify({ specs: [], decision_log: null, docs: [], starred: [] }),
    }),
    requests: [],
    close: async () => undefined,
  };

  const openSockets = new Set<net.Socket>();
  const server = net.createServer((socket) => {
    openSockets.add(socket);
    socket.on("close", () => openSockets.delete(socket));
    const chunks: Buffer[] = [];
    let handled = false;
    socket.on("data", (chunk: Buffer) => {
      if (handled) {
        return;
      }
      chunks.push(chunk);
      const buf = Buffer.concat(chunks);
      const nl = buf.indexOf(0x0a);
      if (nl === -1) {
        return;
      }
      handled = true;
      const req = JSON.parse(buf.subarray(0, nl).toString("utf8")) as Record<string, unknown>;
      backend.requests.push(req);
      const respond = () => {
        let reply: { code: number; message: string };
        if (req.op === "board") {
          reply = {
            code: 0,
            message: JSON.stringify({ sessions: backend.sessions, cards: [], messages: [] }),
          };
        } else if (req.op === "waiting") {
          reply = { code: 0, message: JSON.stringify(backend.waiting) };
        } else if (req.op === "answer_permission") {
          reply = backend.permissionReply;
        } else if (req.op === "questions") {
          reply = { code: 0, message: backend.questionsText };
        } else if (req.op === "send") {
          reply = backend.sendReply(String(req.name), String(req.text));
        } else if (req.op === "answer") {
          reply = backend.answerReply(String(req.id), req.answer);
        } else if (req.op === "chat") {
          reply = backend.chatReply(String(req.name), typeof req.last === "number" ? req.last : undefined);
        } else if (req.op === "artifacts") {
          reply = backend.artifactsReply(String(req.name));
        } else {
          reply = { code: 1, message: "unknown op" };
        }
        if (!socket.destroyed) {
          socket.end(JSON.stringify(reply) + "\n");
        }
      };
      if (backend.beforeReply) {
        Promise.resolve(backend.beforeReply(req)).then(respond, respond);
      } else {
        respond();
      }
    });
  });

  await new Promise<void>((resolve, reject) => {
    server.once("error", reject);
    server.listen(sockPath, () => {
      server.off("error", reject);
      resolve();
    });
  });

  backend.close = async () => {
    for (const s of openSockets) {
      s.destroy();
    }
    await new Promise<void>((resolve) => server.close(() => resolve()));
    fs.rmSync(homeDir, { recursive: true, force: true });
  };
  return backend;
}

// Compare the scope and viewed count across branch and Working Tree views.
function comparisonDescription(description?: string): string | undefined {
  return description?.replace(" (Working Tree)", "");
}

function assertReviewHeader(text: unknown, repo: string, scope: string) {
  const title = String(text).split("\n")[0];
  assert.ok(title.startsWith("Review comments ("), title);
  assert.ok(title.includes(repo), title);
  assert.ok(title.includes(scope), title);
}

function reviewBody(text: unknown) {
  const message = String(text);
  const start = message.indexOf("### `");
  assert.notEqual(start, -1, message);
  return message.slice(start);
}

function itemLabel(item: unknown): string {
  if (typeof item === "string") {
    return item;
  }
  if (item && typeof item === "object" && "label" in item) {
    return String((item as { label: unknown }).label);
  }
  return "";
}

function itemText(item: unknown): string {
  if (typeof item === "string") {
    return item;
  }
  if (item && typeof item === "object") {
    const obj = item as { label?: unknown; description?: unknown; detail?: unknown };
    return [obj.label, obj.description, obj.detail]
      .filter((v) => v != null)
      .map(String)
      .join(" ");
  }
  return "";
}

function commentBodyText(body: string | MockMarkdownString): string {
  return typeof body === "string" ? body : body.value;
}

function assertMarkdownBody(comment: MockComment, expected: string): void {
  assert.ok(
    comment.body instanceof MockMarkdownString,
    `expected MockMarkdownString body, got ${typeof comment.body}`,
  );
  assert.equal(comment.body.value, expected);
}

function rangeTuple(r: MockRange): [number, number, number, number] {
  return [r.start.line, r.start.character, r.end.line, r.end.character];
}

function editorHighlightTuples(
  editor: MockTextEditor,
  decorationType: MockDecorationType,
): [number, number, number, number][] {
  return (editor.decorations.get(decorationType) ?? []).map(rangeTuple);
}

async function waitFor(pred: () => boolean, timeoutMs = 2000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (pred()) {
      return;
    }
    await new Promise((r) => setTimeout(r, 10));
  }
  assert.ok(pred(), "condition did not become true within timeout");
}

function makeSession(overrides: Partial<BoardSession> = {}): BoardSession {
  return {
    dir: "/w/app",
    running: true,
    status: "idle",
    driver: "claude",
    kind: "sdk",
    ...overrides,
  };
}

interface MockWorkspaceState {
  readonly data: Map<string, unknown>;
  get<T>(key: string, defaultValue?: T): T | undefined;
  update(key: string, value: unknown): Promise<void>;
  keys(): readonly string[];
}

function createMockWorkspaceState(): MockWorkspaceState {
  const data = new Map<string, unknown>();
  return {
    data,
    get<T>(key: string, defaultValue?: T): T | undefined {
      return data.has(key) ? (data.get(key) as T) : defaultValue;
    },
    async update(key: string, value: unknown): Promise<void> {
      if (value === undefined) {
        data.delete(key);
      } else {
        data.set(key, value);
      }
    },
    keys(): readonly string[] {
      return [...data.keys()];
    },
  };
}

let activeCleanup: (() => Promise<void>) | null = null;
const tempGitDirs: string[] = [];

function gitSync(cwd: string, args: string[]): string {
  return execFileSync("git", args, { cwd, encoding: "utf8" }).trim();
}

function makeTempGitRepo(prefix = "flotilla-mr-ext-"): string {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tempGitDirs.push(dir);
  gitSync(dir, ["init", "-b", "main"]);
  gitSync(dir, ["config", "user.name", "Flotilla Test"]);
  gitSync(dir, ["config", "user.email", "test@flotilla.local"]);
  return dir;
}

async function activateExtension(
  harness: MockHarness,
  sharedWorkspaceState?: MockWorkspaceState,
  branchReviewOverrides?: Partial<typeof import("../branchReview.js")>,
): Promise<{
  subscriptions: DisposableLike[];
  workspaceState: MockWorkspaceState;
  deactivate: () => void;
  cleanup: () => Promise<void>;
}> {
  const modInternal = nodeModule.Module as unknown as {
    _resolveFilename: (
      request: string,
      parent: unknown,
      isMain: boolean,
      options?: unknown,
    ) => string;
  };
  const origResolve = modInternal._resolveFilename;
  require.cache[MOCK_VSCODE_ID] = {
    id: MOCK_VSCODE_ID,
    filename: MOCK_VSCODE_ID,
    loaded: true,
    exports: harness.vscode,
  } as unknown as NodeJS.Module;

  modInternal._resolveFilename = function (
    request: string,
    parent: unknown,
    isMain: boolean,
    options?: unknown,
  ): string {
    if (request === "vscode") {
      return MOCK_VSCODE_ID;
    }
    return origResolve.call(this, request, parent, isMain, options);
  };

  const brResolved = require.resolve("../branchReview.js");
  const prevBrCache = require.cache[brResolved];
  if (branchReviewOverrides) {
    const realBr = require("../branchReview.js") as Record<string, unknown>;
    require.cache[brResolved] = {
      id: brResolved,
      filename: brResolved,
      loaded: true,
      exports: { ...realBr, ...branchReviewOverrides },
    } as unknown as NodeJS.Module;
  }

  const extResolved = require.resolve("../extension.js");
  delete require.cache[extResolved];
  const ext = require("../extension.js") as {
    activate: (ctx: {
      subscriptions: DisposableLike[];
      workspaceState: MockWorkspaceState;
    }) => void;
    deactivate: () => void;
  };
  const subscriptions: DisposableLike[] = [];
  const workspaceState = sharedWorkspaceState ?? createMockWorkspaceState();
  ext.activate({ subscriptions, workspaceState });

  let cleaned = false;
  const cleanup = async () => {
    if (cleaned) {
      return;
    }
    cleaned = true;
    ext.deactivate();
    for (const d of subscriptions) {
      d.dispose();
    }
    delete require.cache[extResolved];
    if (branchReviewOverrides) {
      if (prevBrCache) {
        require.cache[brResolved] = prevBrCache;
      } else {
        delete require.cache[brResolved];
      }
    }
    delete require.cache[MOCK_VSCODE_ID];
    modInternal._resolveFilename = origResolve;
    if (activeCleanup === cleanup) {
      activeCleanup = null;
    }
  };
  activeCleanup = cleanup;

  return { subscriptions, workspaceState, deactivate: ext.deactivate, cleanup };
}

afterEach(async () => {
  if (activeCleanup) {
    const fn = activeCleanup;
    activeCleanup = null;
    await fn();
  }
  while (tempGitDirs.length > 0) {
    const dir = tempGitDirs.pop()!;
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

describe("D3–D6: extension integration with mock vscode", () => {
  it("D3/D6: status bar updates on poll, waiting_input offers Open in Flotilla, and showMenu adapts to pin/questions/drafts", async () => {
    const backend = await startBackend({
      alpha: makeSession({
        dir: "/w/app",
        status: "busy",
        activity: { phase: "waiting_input" },
      }),
      beta: makeSession({ dir: "/w/other" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);

      await waitFor(() => harness.statusBarItems.length === 1 && harness.statusBarItems[0].text.includes("alpha"));
      assert.equal(harness.statusBarItems[0].text, "$(bell-dot) alpha · waiting");

      // showMenu offers Open in Flotilla and opens sessionUrl.
      let menuLabels: string[] = [];
      harness.quickPickQueue.push((items) => {
        menuLabels = items.map(itemLabel);
        return items.find((i) => itemLabel(i).includes("Open in Flotilla"));
      });
      await harness.executeCommand("flotilla.showMenu");
      assert.ok(menuLabels.some((l) => l.includes("Switch") || l.includes("Pin")));
      assert.ok(menuLabels.some((l) => l.includes("Open in Flotilla")));
      assert.ok(menuLabels.some((l) => l.includes("Refresh")));
      assert.deepEqual(harness.openedUrls, ["http://127.0.0.1:8005/sessions/alpha"]);

      // Pin beta via switchSession, then verify "Auto-match workspace" appears.
      harness.quickPickQueue.push((items) => items.find((i) => itemLabel(i).includes("beta")));
      await harness.executeCommand("flotilla.switchSession");
      assert.equal(harness.statusBarItems[0].text, "$(check) beta · idle");

      let switchLabels: string[] = [];
      harness.quickPickQueue.push((items) => {
        switchLabels = items.map(itemLabel);
        return items.find((i) => itemLabel(i).includes("Auto-match workspace"));
      });
      await harness.executeCommand("flotilla.switchSession");
      assert.ok(switchLabels.some((l) => l.includes("Auto-match workspace")));
      assert.equal(harness.statusBarItems[0].text, "$(bell-dot) alpha · waiting");
    } finally {
      await backend.close();
    }
  });

  it("D4: sendSelection handles empty cursor line, Shift+Down col-0 trim, git: URI, Escape abort, and empty note", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const gitUri = new MockUri(
        "git",
        "/wrong/path.ts",
        JSON.stringify({ path: "/w/app/src/a.ts", ref: "HEAD" }),
      );
      const doc = makeDocument(gitUri, "typescript", [
        "const a = 1;",
        "const b = 2;",
        "const c = 3;",
        "const d = 4;",
      ]);
      harness.documents.set(gitUri.toString(), doc);

      // 1. Pressing Escape on InputBox aborts without calling client.send.
      harness.setActiveEditor({
        document: doc,
        selection: new MockSelection(new MockPosition(1, 3), new MockPosition(1, 3)),
      });
      harness.inputBoxQueue.push(() => undefined);
      await harness.executeCommand("flotilla.sendSelection");
      assert.equal(backend.requests.filter((r) => r.op === "send").length, 0);

      // 2. Empty selection uses cursor's current line (line 1 -> L2) and empty note omits note paragraph.
      harness.inputBoxQueue.push(() => "");
      await harness.executeCommand("flotilla.sendSelection");
      const sends1 = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends1.length, 1);
      assert.equal(sends1[0].name, "alpha");
      assert.equal(
        sends1[0].text,
        ["`src/a.ts:L2`", "", "```typescript", "const b = 2;", "```"].join("\n"),
      );

      // 3. Full-line Shift+Down selection ending at col 0 of line 3 trims endLine to L3 (excludes line 4).
      harness.setActiveEditor({
        document: doc,
        selection: new MockSelection(new MockPosition(1, 0), new MockPosition(3, 0)),
      });
      harness.inputBoxQueue.push(() => "check lines");
      await harness.executeCommand("flotilla.sendSelection");
      const sends2 = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends2.length, 2);
      assert.equal(
        sends2[1].text,
        [
          "`src/a.ts:L2-L3`",
          "",
          "check lines",
          "",
          "```typescript",
          "const b = 2;",
          "const c = 3;",
          "```",
        ].join("\n"),
      );
    } finally {
      await backend.close();
    }
  });

  it("D4: sendDiagnostic QuickFix CodeActionProvider and object code unwrapping", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      assert.equal(harness.codeActionProviders.length, 1);
      const provider = harness.codeActionProviders[0];
      const uri = MockUri.file("/w/app/flotilla/cli.py");
      const doc = makeDocument(uri, "python", ["l1", "l2", "l3", "bad_var = 1", "l5"]);
      harness.documents.set(uri.toString(), doc);

      // Empty diagnostics returns no code actions.
      assert.deepEqual(
        provider.provideCodeActions(doc, new MockRange(3, 0, 3, 5), { diagnostics: [] }),
        [],
      );

      const diag = {
        range: new MockRange(3, 0, 3, 7),
        message: "Local variable unused",
        severity: 0, // Error
        source: "ruff",
        code: { value: "F841", target: MockUri.parse("https://docs.astral.sh/ruff/rules/F841") },
      };
      harness.diagnostics.set(uri.toString(), [diag]);
      harness.setActiveEditor({
        document: doc,
        selection: new MockSelection(new MockPosition(3, 0), new MockPosition(3, 0)),
      });

      const actions = provider.provideCodeActions(doc, diag.range, { diagnostics: [diag] });
      assert.equal(actions.length, 1);
      assert.equal(actions[0].title, "Send diagnostic to Flotilla (alpha)");
      assert.equal(actions[0].kind?.value, "quickfix");
      assert.equal(actions[0].command?.command, "flotilla.sendDiagnostic");

      // Unmatched session emits title without (<session>).
      const otherDoc = makeDocument(MockUri.file("/unrelated/x.py"), "python", ["x = 1"]);
      harness.setWorkspaceFolders([]);
      harness.setActiveEditor({
        document: otherDoc,
        selection: new MockSelection(new MockPosition(0, 0), new MockPosition(0, 0)),
      });
      const unmatchedActions = provider.provideCodeActions(otherDoc, new MockRange(0, 0, 0, 1), {
        diagnostics: [{ range: new MockRange(0, 0, 0, 1), message: "warn", severity: 1 }],
      });
      assert.equal(unmatchedActions.length, 1);
      assert.equal(unmatchedActions[0].title, "Send diagnostic to Flotilla");

      // Restore matched workspace & execute the QuickFix command.
      harness.setWorkspaceFolders(["/w/app"]);
      harness.setActiveEditor({
        document: doc,
        selection: new MockSelection(new MockPosition(3, 0), new MockPosition(3, 0)),
      });
      await harness.executeCommand(
        actions[0].command!.command,
        ...(actions[0].command!.arguments ?? []),
      );
      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      assert.equal(sends[0].name, "alpha");
      const sentText = String(sends[0].text);
      assert.match(sentText, /^Diagnostic in `flotilla\/cli\.py:L4` \(Error, ruff, F841\):/);
      assert.match(sentText, /> Local variable unused/);
      assert.match(sentText, /> 4 \| bad_var = 1/);
    } finally {
      await backend.close();
    }
  });

  it("D5: inline review comments manage commentingRangeProvider, edit/cancel/save, context key, and preserve drafts on send failure", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers.find((c) => c.id === "flotilla-review");
      assert.ok(controller, "expected flotilla-review comment controller");
      assert.equal(controller.id, "flotilla-review");
      assert.equal(controller.label, "Flotilla Review");
      assert.ok(controller.commentingRangeProvider);

      const fileDoc = makeDocument(MockUri.file("/w/app/b.py"), "python", [
        "# header",
        "if not items:",
        "    return",
      ]);
      const gitUri = new MockUri("git", "/wrong", JSON.stringify({ path: "/w/app/b.py" }));
      const gitDoc = makeDocument(gitUri, "python", fileDoc.lines);
      const untitledDoc = makeDocument(new MockUri("untitled", "Untitled-1"), "plaintext", ["hi"]);
      const emptyDoc = makeDocument(MockUri.file("/w/app/empty.py"), "python", []);
      harness.documents.set(fileDoc.uri.toString(), fileDoc);
      harness.documents.set(gitUri.toString(), gitDoc);

      // commentingRangeProvider covers file and git schemes, rejects other schemes & 0-line docs.
      const fileRanges = controller.commentingRangeProvider.provideCommentingRanges(fileDoc);
      assert.equal(fileRanges.length, 1);
      assert.equal(fileRanges[0].start.line, 0);
      assert.equal(fileRanges[0].end.line, 2);
      assert.equal(controller.commentingRangeProvider.provideCommentingRanges(gitDoc).length, 1);
      assert.deepEqual(controller.commentingRangeProvider.provideCommentingRanges(untitledDoc), []);
      assert.deepEqual(controller.commentingRangeProvider.provideCommentingRanges(emptyDoc), []);

      // Add a review comment on a git diff thread.
      const thread = makeThread(gitUri, new MockRange(1, 0, 2, 14));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "handle empty input",
        thread,
      });
      assert.equal(thread.canReply, false);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.equal(thread.comments.length, 1);

      // Edit and cancel restores previous comment body.
      await harness.executeCommand("flotilla.editReviewComment", thread.comments[0]);
      assert.equal(thread.comments[0].mode, 0); // Editing
      thread.comments[0].body = "discarded edit";
      await harness.executeCommand("flotilla.cancelEditReviewComment", thread.comments[0]);
      assert.equal(thread.comments[0].mode, 1); // Preview
      assert.equal(commentBodyText(thread.comments[0].body), "handle empty input");

      // Edit and save persists updated comment body.
      await harness.executeCommand("flotilla.editReviewComment", thread.comments[0]);
      thread.comments[0].body = "handle empty list";
      await harness.executeCommand("flotilla.saveReviewComment", thread.comments[0]);
      assert.equal(thread.comments[0].mode, 1);

      // Failed send preserves all draft comments and threads!
      backend.sendReply = () => ({ code: 2, message: "session refused" });
      await harness.executeCommand("flotilla.sendReviewComments");
      assert.equal(thread.disposed, false);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);

      // Cancelling an ambiguous session picker also preserves draft comments and threads.
      backend.sessions.beta = makeSession({ dir: "/w/app" });
      await harness.executeCommand("flotilla.refresh");
      harness.setWorkspaceFolders([]);
      harness.quickPickQueue.push(() => undefined);
      await harness.executeCommand("flotilla.sendReviewComments");
      assert.equal(thread.disposed, false);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);

      // Restore matched workspace and retry after server succeeds -> disposes thread, clears store.
      delete backend.sessions.beta;
      await harness.executeCommand("flotilla.refresh");
      harness.setWorkspaceFolders(["/w/app"]);
      backend.sendReply = (name) => ({ code: 0, message: `queued s2 for ${name}` });
      await harness.executeCommand("flotilla.sendReviewComments");
      assert.equal(thread.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);

      const lastSend = backend.requests.filter((r) => r.op === "send").at(-1);
      assert.ok(lastSend);
      assert.equal(lastSend.name, "alpha");
      assert.equal(
        lastSend.text,
        [
          "Review comments (1):",
          "",
          "### `b.py`",
          "- **L2-L3**: handle empty list",
          "  ```python",
          "  if not items:",
          "      return",
          "  ```",
        ].join("\n"),
      );

      // deleteReviewComment removes draft and resets context key when empty.
      const thread2 = makeThread(fileDoc.uri, new MockRange(0, 0, 0, 8));
      await harness.executeCommand("flotilla.addReviewComment", { text: "temp note", thread: thread2 });
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);
      await harness.executeCommand("flotilla.deleteReviewComment", thread2.comments[0]);
      assert.equal(thread2.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);
    } finally {
      await backend.close();
    }
  });

  it("D5: addSelectionToReview queues exact single-word snippet in expanded thread and batches with gutter comments", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers.find((c) => c.id === "flotilla-review");
      assert.ok(controller, "expected flotilla-review comment controller");

      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
        "const c = 3;",
      ]);
      harness.documents.set(uri.toString(), doc);

      // Highlight the single word "computeScore" (cols 14..26) on line 0.
      harness.setActiveEditor({
        document: doc,
        selection: new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)),
      });
      await harness.executeCommand("flotilla.addSelectionToReview");

      assert.equal(controller.threads.length, 1);
      const wordThread = controller.threads[0];
      assert.equal(wordThread.uri.toString(), uri.toString());
      assert.equal(wordThread.range.start.line, 0);
      assert.equal(wordThread.range.end.line, 0);
      assert.equal(wordThread.canReply, true);
      assert.equal(wordThread.collapsibleState, 1); // Expanded
      assert.equal(wordThread.comments.length, 0);
      assert.equal(wordThread.label, 'Review L1');
      assert.notEqual(harness.contextKeys.get("flotilla.hasReviewComments"), true);

      // Submitting text via addReviewComment consumes the pending selection context
      // and collapses the saved thread so it does not float over lines below.
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "rename this helper",
        thread: wordThread,
      });
      assert.equal(wordThread.canReply, false);
      assert.equal(wordThread.collapsibleState, 0); // Collapsed
      assert.equal(wordThread.label, '→ alpha · L1');
      assert.equal(wordThread.comments.length, 1);
      assertMarkdownBody(wordThread.comments[0], "rename this helper");
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);

      // Editing re-expands the thread; saving or cancelling collapses it again.
      await harness.executeCommand("flotilla.editReviewComment", wordThread.comments[0]);
      assert.equal(wordThread.collapsibleState, 1); // Expanded
      await harness.executeCommand("flotilla.cancelEditReviewComment", wordThread.comments[0]);
      assert.equal(wordThread.collapsibleState, 0); // Collapsed
      await harness.executeCommand("flotilla.editReviewComment", wordThread.comments[0]);
      assert.equal(wordThread.collapsibleState, 1); // Expanded
      await harness.executeCommand("flotilla.saveReviewComment", wordThread.comments[0]);
      assert.equal(wordThread.collapsibleState, 0); // Collapsed

      // Add a gutter review comment on line 2 and send both in one batch.
      const gutterThread = makeThread(uri, new MockRange(2, 0, 2, 12));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "check constant",
        thread: gutterThread,
      });
      assert.equal(gutterThread.collapsibleState, 0); // Collapsed

      await harness.executeCommand("flotilla.sendReviewComments");
      assert.equal(wordThread.disposed, true);
      assert.equal(gutterThread.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);

      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      assert.equal(sends[0].name, "alpha");
      assert.equal(
        sends[0].text,
        [
          "Review comments (2):",
          "",
          "### `src/a.ts`",
          "- **L1**: rename this helper",
          "  ```typescript",
          "  computeScore",
          "  ```",
          "- **L3**: check constant",
          "  ```typescript",
          "  const c = 3;",
          "  ```",
        ].join("\n"),
      );
    } finally {
      await backend.close();
    }
  });

  it("D5: addSelectionToReview handles multi-line selection, Shift+Down col-0 trim, and empty cursor line fallback", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", [
        "const a = 1;",
        "const b = 2;",
        "const c = 3;",
        "const d = 4;",
      ]);
      harness.documents.set(uri.toString(), doc);

      // 1. Empty cursor line fallback uses the cursor's full current line (line 0 -> L1).
      harness.setActiveEditor({
        document: doc,
        selection: new MockSelection(new MockPosition(0, 4), new MockPosition(0, 4)),
      });
      await harness.executeCommand("flotilla.addSelectionToReview");
      const t0 = controller.threads[0];
      assert.equal(t0.canReply, true);
      assert.equal(t0.collapsibleState, 1);
      assert.equal(t0.comments.length, 0);
      assert.equal(t0.label, "Review L1");
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "check first line",
        thread: t0,
      });

      // 2. Shift+Down selection ending at col 0 of line 3 trims endLine to L3 (excludes line 4).
      harness.setActiveEditor({
        document: doc,
        selection: new MockSelection(new MockPosition(1, 0), new MockPosition(3, 0)),
      });
      await harness.executeCommand("flotilla.addSelectionToReview");
      const t1 = controller.threads[1];
      assert.equal(t1.canReply, true);
      assert.equal(t1.comments.length, 0);
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "check trimmed range",
        thread: t1,
      });

      // 3. Multi-line selection ending past col 0 includes the end line (line 2..3 -> L3-L4).
      harness.setActiveEditor({
        document: doc,
        selection: new MockSelection(new MockPosition(2, 0), new MockPosition(3, 12)),
      });
      await harness.executeCommand("flotilla.addSelectionToReview");
      const t2 = controller.threads[2];
      assert.equal(t2.canReply, true);
      assert.equal(t2.comments.length, 0);
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "check multiline",
        thread: t2,
      });

      assert.equal(controller.threads.length, 3);
      for (const thread of controller.threads) {
        assert.equal(thread.canReply, false);
        assert.equal(thread.collapsibleState, 0);
      }

      await harness.executeCommand("flotilla.sendReviewComments");
      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      assert.equal(
        sends[0].text,
        [
          "Review comments (3):",
          "",
          "### `src/a.ts`",
          "- **L1**: check first line",
          "  ```typescript",
          "  const a = 1;",
          "  ```",
          "- **L2-L3**: check trimmed range",
          "  ```typescript",
          "  const b = 2;",
          "  const c = 3;",
          "  ```",
          "- **L3-L4**: check multiline",
          "  ```typescript",
          "  const c = 3;",
          "  const d = 4;",
          "  ```",
        ].join("\n"),
      );
    } finally {
      await backend.close();
    }
  });

  it("D5: addSelectionToReview disposes thread on blank/whitespace submit without storing a draft, and deleteReviewComment removes draft and disposes thread", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", ["const token = 42;"]);
      harness.documents.set(uri.toString(), doc);
      harness.setActiveEditor({
        document: doc,
        selection: new MockSelection(new MockPosition(0, 6), new MockPosition(0, 11)),
      });

      // Blank or whitespace-only submit disposes the pending thread and stores no draft.
      for (const reply of ["", "   \t\n  "]) {
        await harness.executeCommand("flotilla.addSelectionToReview");
        const pending = controller.threads.at(-1)!;
        assert.equal(pending.canReply, true);
        assert.equal(pending.comments.length, 0);
        assert.equal(pending.label, 'Review L1');
        await harness.executeCommand("flotilla.addReviewComment", {
          text: reply,
          thread: pending,
        });
        assert.equal(pending.disposed, true);
      }
      assert.equal(controller.threads.filter((t) => !t.disposed).length, 0);
      assert.notEqual(harness.contextKeys.get("flotilla.hasReviewComments"), true);
      await harness.executeCommand("flotilla.sendReviewComments");
      assert.equal(backend.requests.filter((r) => r.op === "send").length, 0);

      // Creating a valid comment and deleting it via deleteReviewComment removes the draft and disposes the thread.
      await harness.executeCommand("flotilla.addSelectionToReview");
      const thread = controller.threads.at(-1)!;
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "temporary review note",
        thread,
      });
      assert.equal(thread.disposed, false);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);

      await harness.executeCommand("flotilla.deleteReviewComment", thread.comments[0]);
      assert.equal(thread.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);

      await harness.executeCommand("flotilla.sendReviewComments");
      assert.equal(backend.requests.filter((r) => r.op === "send").length, 0);
    } finally {
      await backend.close();
    }
  });

  it("D6: answerQuestion excludes forgotten questions, sorts matched first, and handles single-choice, custom, free-text, and multi-select", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
      beta: makeSession({ dir: "/w/other" }),
    });
    backend.questionsText = [
      "q1  (forgotten)  2026-12-16 01:00 UTC",
      "Forgotten question?",
      "  1. A",
      "",
      "q2  beta  2026-12-16 01:01 UTC",
      "Beta single choice?",
      "  1. First",
      "  2. Second",
      "",
      "q3  alpha  2026-12-16 01:02 UTC  (multi)",
      "Alpha multi choice?",
      "  1. Opt A",
      "  2. Opt B",
      "",
      "q4  alpha  2026-12-16 01:03 UTC",
      "Alpha free text?",
    ].join("\n");
    backend.waiting = [
      { ...ask, id: "q2", session: "beta", question: "Beta single choice?", options: ["First", "Second"] },
      { ...ask, id: "q3", question: "Alpha multi choice?", options: ["Opt A", "Opt B"], multi: true },
      { ...ask, id: "q4", question: "Alpha free text?" },
    ];

    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(bell-dot) alpha · 2 waiting");

      // 1. Verify forgotten question is excluded and matched-session (alpha) questions appear before beta;
      //    pick q2 (beta single-choice) and choose option index 1 (2nd option -> sends "2").
      let seenQuestionTexts: string[] = [];
      harness.quickPickQueue.push((items) => {
        seenQuestionTexts = items.map(itemText);
        return items.find((i) => itemText(i).includes("q2") || itemText(i).includes("Beta single choice"));
      });
      harness.quickPickQueue.push((items) => items.find((i) => itemText(i).includes("Second")));
      await harness.executeCommand("flotilla.answerQuestion");

      assert.equal(
        seenQuestionTexts.some((l) => l.includes("q1") || l.includes("Forgotten")),
        false,
      );
      const firstBetaIdx = seenQuestionTexts.findIndex(
        (l) => l.includes("q2") || l.includes("Beta single choice"),
      );
      const lastAlphaIdx = Math.max(
        seenQuestionTexts.findIndex((l) => l.includes("q3") || l.includes("Alpha multi choice")),
        seenQuestionTexts.findIndex((l) => l.includes("q4") || l.includes("Alpha free text")),
      );
      assert.ok(
        lastAlphaIdx >= 0 && firstBetaIdx > lastAlphaIdx,
        `expected alpha before beta: ${seenQuestionTexts.join(" | ")}`,
      );

      const answers1 = backend.requests.filter((r) => r.op === "answer");
      assert.deepEqual(answers1, [{ op: "answer", id: "q2", answer: "2" }]);

      // 2. Single-choice "Custom answer…" with trimmed text.
      harness.quickPickQueue.push((items) =>
        items.find((i) => itemText(i).includes("q2") || itemText(i).includes("Beta single choice")),
      );
      harness.quickPickQueue.push((items) => items.find((i) => itemText(i).includes("Custom answer")));
      harness.inputBoxQueue.push(() => "  custom choice  ");
      await harness.executeCommand("flotilla.answerQuestion");
      assert.deepEqual(backend.requests.filter((r) => r.op === "answer").at(-1), {
        op: "answer",
        id: "q2",
        answer: "custom choice",
      });

      // 3. Multi-select (canPickMany: true) with option + "Custom answer…".
      harness.quickPickQueue.push((items) =>
        items.find((i) => itemText(i).includes("q3") || itemText(i).includes("Alpha multi choice")),
      );
      harness.quickPickQueue.push((items, opts) => {
        assert.equal(opts?.canPickMany, true);
        return [
          items.find((i) => itemText(i).includes("Opt A")),
          items.find((i) => itemText(i).includes("Custom answer")),
        ];
      });
      harness.inputBoxQueue.push(() => "  Extra  ");
      await harness.executeCommand("flotilla.answerQuestion");
      assert.deepEqual(backend.requests.filter((r) => r.op === "answer").at(-1), {
        op: "answer",
        id: "q3",
        answer: ["Opt A", "Extra"],
      });

      // 4. Multi-select empty selection cancels without calling client.answer.
      const countBeforeCancel = backend.requests.filter((r) => r.op === "answer").length;
      harness.quickPickQueue.push((items) =>
        items.find((i) => itemText(i).includes("q3") || itemText(i).includes("Alpha multi choice")),
      );
      harness.quickPickQueue.push(() => []);
      await harness.executeCommand("flotilla.answerQuestion");
      assert.equal(backend.requests.filter((r) => r.op === "answer").length, countBeforeCancel);

      // 5. Free-text question: blank cancels, non-empty sends trimmed text.
      harness.quickPickQueue.push((items) =>
        items.find((i) => itemText(i).includes("q4") || itemText(i).includes("Alpha free text")),
      );
      harness.inputBoxQueue.push(() => "   ");
      await harness.executeCommand("flotilla.answerQuestion");
      assert.equal(backend.requests.filter((r) => r.op === "answer").length, countBeforeCancel);

      harness.quickPickQueue.push((items) =>
        items.find((i) => itemText(i).includes("q4") || itemText(i).includes("Alpha free text")),
      );
      harness.inputBoxQueue.push(() => "  go ahead  ");
      await harness.executeCommand("flotilla.answerQuestion");
      assert.deepEqual(backend.requests.filter((r) => r.op === "answer").at(-1), {
        op: "answer",
        id: "q4",
        answer: "go ahead",
      });
    } finally {
      await backend.close();
    }
  });

  it("D4: sendDiagnostic invoked from editor/context with a vscode.Uri resolves the open TextDocument and queries getDiagnostics(uri)", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const uri = MockUri.file("/w/app/flotilla/cli.py");
      const doc = makeDocument(uri, "python", ["l1", "l2", "l3", "bad_var = 1", "l5"]);
      harness.documents.set(uri.toString(), doc);

      const otherUri = MockUri.file("/w/app/flotilla/other.py");
      const diag = {
        range: new MockRange(3, 0, 3, 7),
        message: "Local variable unused",
        severity: 0, // Error
        source: "ruff",
        code: { value: "F841", target: MockUri.parse("https://docs.astral.sh/ruff/rules/F841") },
      };
      harness.diagnostics.set(uri.toString(), [diag]);
      harness.diagnostics.set(otherUri.toString(), [
        {
          range: new MockRange(0, 0, 0, 1),
          message: "Other file warning",
          severity: 1,
          source: "ruff",
          code: "W001",
        },
      ]);
      harness.setActiveEditor({
        document: doc,
        selection: new MockSelection(new MockPosition(3, 0), new MockPosition(3, 0)),
      });

      harness.getDiagnosticsCalls.length = 0;

      // VS Code passes a vscode.Uri (not a TextDocument) when invoking from editor/context.
      await harness.executeCommand("flotilla.sendDiagnostic", doc.uri);

      assert.deepEqual(harness.errorMessages, []);
      assert.deepEqual(
        harness.getDiagnosticsCalls.map((u) => u?.toString()),
        [uri.toString()],
      );

      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      assert.equal(sends[0].name, "alpha");
      assert.equal(
        sends[0].text,
        [
          "Diagnostic in `flotilla/cli.py:L4` (Error, ruff, F841):",
          "> Local variable unused",
          "",
          "```python",
          "1 | l1",
          "2 | l2",
          "3 | l3",
          "> 4 | bad_var = 1",
          "5 | l5",
          "```",
        ].join("\n"),
      );
    } finally {
      await backend.close();
    }
  });

  it("D3/D6: refresh guards in-flight polls against deactivate() and mid-poll flotilla.home changes", async () => {
    // (a) deactivate() while a poll is in flight prevents late response from mutating status bar or notifying.
    const backendA = await startBackend({
      alpha: makeSession({ dir: "/w/app", status: "idle" }),
    });
    let releaseBoardA: (() => void) | undefined;
    let extA: { deactivate: () => void; cleanup: () => Promise<void> } | undefined;
    try {
      const harnessA = createMockHarness(backendA.homeDir);
      harnessA.setWorkspaceFolders(["/w/app"]);
      extA = await activateExtension(harnessA);
      await waitFor(() => harnessA.statusBarItems[0]?.text === "$(check) alpha · idle");
      // Status can render before the activation poll finishes. Join it before gating the next poll.
      await harnessA.executeCommand("flotilla.refresh");
      assert.deepEqual(harnessA.infoMessages, []);

      let boardInFlightA = false;
      const boardGateA = new Promise<void>((resolve) => {
        releaseBoardA = resolve;
      });
      backendA.beforeReply = (req) => {
        if (req.op === "board") {
          boardInFlightA = true;
          return boardGateA;
        }
      };

      backendA.sessions = {
        alpha: makeSession({
          dir: "/w/app",
          status: "busy",
          activity: { phase: "waiting_input" },
        }),
      };
      backendA.questionsText = [
        "q99  alpha  2026-12-16 02:00 UTC",
        "Late question after deactivate?",
        "  1. Yes",
        "  2. No",
      ].join("\n");

      const refreshPromiseA = harnessA.executeCommand("flotilla.refresh");
      await waitFor(() => boardInFlightA);

      const historyLenBeforeDeactivate = harnessA.statusBarItems[0].textHistory.length;
      extA.deactivate();
      releaseBoardA?.();
      await refreshPromiseA;
      await new Promise((r) => setTimeout(r, 30));

      assert.equal(harnessA.statusBarItems[0].text, "$(check) alpha · idle");
      assert.equal(harnessA.statusBarItems[0].textHistory.length, historyLenBeforeDeactivate);
      assert.deepEqual(harnessA.infoMessages, []);
    } finally {
      releaseBoardA?.();
      if (extA) {
        await extA.cleanup();
      }
      await backendA.close();
    }

    // (b) flotilla.home changing mid-poll ignores stale old response and polls the new home once settled.
    const backendOld = await startBackend({
      old_sess: makeSession({ dir: "/w/app", status: "idle" }),
    });
    const backendNew = await startBackend({
      new_sess: makeSession({ dir: "/w/app", status: "idle" }),
    });
    let releaseOldBoard: (() => void) | undefined;
    let extB: { cleanup: () => Promise<void> } | undefined;
    try {
      const harnessB = createMockHarness(backendOld.homeDir);
      harnessB.setWorkspaceFolders(["/w/app"]);
      extB = await activateExtension(harnessB);
      await waitFor(() => harnessB.statusBarItems[0]?.text === "$(check) old_sess · idle");
      await harnessB.executeCommand("flotilla.refresh");

      let oldBoardInFlight = false;
      const oldBoardGate = new Promise<void>((resolve) => {
        releaseOldBoard = resolve;
      });
      backendOld.beforeReply = (req) => {
        if (req.op === "board") {
          oldBoardInFlight = true;
          return oldBoardGate;
        }
      };

      backendOld.sessions = {
        stale_sess: makeSession({
          dir: "/w/app",
          status: "busy",
          activity: { phase: "waiting_input" },
        }),
      };
      backendOld.questionsText = [
        "q77  stale_sess  2026-12-16 02:01 UTC",
        "Stale question from old home?",
        "  1. A",
      ].join("\n");

      const refreshPromiseB = harnessB.executeCommand("flotilla.refresh");
      await waitFor(() => oldBoardInFlight);

      const historyStart = harnessB.statusBarItems[0].textHistory.length;
      harnessB.updateConfig("home", backendNew.homeDir);

      releaseOldBoard?.();
      await refreshPromiseB;
      await waitFor(() => harnessB.statusBarItems[0]?.text === "$(check) new_sess · idle");

      assert.ok(backendNew.requests.some((r) => r.op === "board"));
      assert.equal(harnessB.statusBarItems[0].text, "$(check) new_sess · idle");
      const textsAfterHomeChange = harnessB.statusBarItems[0].textHistory.slice(historyStart);
      assert.equal(
        textsAfterHomeChange.some((t) => t.includes("stale_sess") || t.includes("waiting")),
        false,
        `stale old-home board leaked into status bar: ${textsAfterHomeChange.join(" | ")}`,
      );
      assert.deepEqual(harnessB.infoMessages, []);
    } finally {
      releaseOldBoard?.();
      if (extB) {
        await extB.cleanup();
      }
      await backendOld.close();
      await backendNew.close();
    }
  });

  it("D5: review comments highlight exact word and full-line ranges across visible editors, update on delete/send/clear, and dispose decoration type on deactivate", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    let ext: { deactivate: () => void; cleanup: () => Promise<void> } | undefined;
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      ext = await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const uriA = MockUri.file("/w/app/src/a.ts");
      const docA = makeDocument(uriA, "typescript", [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
        "const c = 3;",
      ]);
      const uriB = MockUri.file("/w/app/src/b.ts");
      const docB = makeDocument(uriB, "typescript", ["export const x = 1;"]);
      harness.documents.set(uriA.toString(), docA);
      harness.documents.set(uriB.toString(), docB);

      const editorA = makeEditor(docA, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      const editorB = makeEditor(docB, new MockSelection(new MockPosition(0, 0), new MockPosition(0, 0)));
      harness.setVisibleEditors([editorA, editorB]);
      harness.setActiveEditor(editorA);

      // 1. Single-word selection review comment applies exact word Range only to matching editor.
      await harness.executeCommand("flotilla.addSelectionToReview");
      const wordThread = controller.threads[0];
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "rename helper",
        thread: wordThread,
      });

      assert.equal(harness.decorationTypes.length, 1);
      const decType = harness.decorationTypes[0];
      assert.equal(decType.disposed, false);
      assert.deepEqual(editorHighlightTuples(editorA, decType), [[0, 14, 0, 26]]);
      assert.deepEqual(editorHighlightTuples(editorB, decType), []);

      // 2. Gutter review comment applies full-line Range to matching editor alongside the word Range.
      const gutterThread = makeThread(uriA, new MockRange(2, 0, 2, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "check constant",
        thread: gutterThread,
      });
      assert.deepEqual(editorHighlightTuples(editorA, decType), [
        [0, 14, 0, 26],
        [2, 0, 2, 12],
      ]);
      assert.deepEqual(editorHighlightTuples(editorB, decType), []);

      // 3. Changing visibleTextEditors applies existing highlights to newly visible matching editors.
      const editorA2 = makeEditor(docA, new MockSelection(new MockPosition(0, 0), new MockPosition(0, 0)));
      harness.setVisibleEditors([editorA2, editorB]);
      assert.deepEqual(editorHighlightTuples(editorA2, decType), [
        [0, 14, 0, 26],
        [2, 0, 2, 12],
      ]);
      assert.deepEqual(editorHighlightTuples(editorB, decType), []);

      // 4. Deleting one comment removes only that comment's range.
      await harness.executeCommand("flotilla.deleteReviewComment", gutterThread.comments[0]);
      assert.deepEqual(editorHighlightTuples(editorA2, decType), [[0, 14, 0, 26]]);

      // 5. Sending a single comment removes only its range, preserving other drafts' highlights.
      const gutterThread2 = makeThread(uriA, new MockRange(1, 0, 1, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "verify b",
        thread: gutterThread2,
      });
      assert.deepEqual(editorHighlightTuples(editorA2, decType), [
        [0, 14, 0, 26],
        [1, 0, 1, 12],
      ]);
      await harness.executeCommand("flotilla.sendSingleReviewComment", wordThread.comments[0]);
      assert.deepEqual(editorHighlightTuples(editorA2, decType), [[1, 0, 1, 12]]);

      // 6. Send All clears all remaining highlights.
      await harness.executeCommand("flotilla.sendReviewComments");
      assert.deepEqual(editorHighlightTuples(editorA2, decType), []);

      // 7. Clear All clears all highlights as well.
      harness.setVisibleEditors([editorA]);
      harness.setActiveEditor(editorA);
      await harness.executeCommand("flotilla.addSelectionToReview");
      const tempThread = controller.threads.at(-1)!;
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "temporary note",
        thread: tempThread,
      });
      assert.deepEqual(editorHighlightTuples(editorA, decType), [[0, 14, 0, 26]]);

      await harness.executeCommand("flotilla.clearReviewComments");
      assert.deepEqual(editorHighlightTuples(editorA, decType), []);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);

      // 8. deactivate() disposes the decoration type.
      assert.equal(decType.disposed, false);
      ext.deactivate();
      assert.equal(decType.disposed, true);
    } finally {
      if (ext) {
        await ext.cleanup();
      }
      await backend.close();
    }
  });

  it("D5: sendSingleReviewComment sends only that comment, keeps other drafts and highlights, and preserves draft on send error", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
        "const c = 3;",
      ]);
      harness.documents.set(uri.toString(), doc);

      const editor = makeEditor(doc, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      harness.setVisibleEditors([editor]);
      harness.setActiveEditor(editor);

      await harness.executeCommand("flotilla.addSelectionToReview");
      const wordThread = controller.threads[0];
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "rename helper",
        thread: wordThread,
      });

      const gutterThread = makeThread(uri, new MockRange(2, 0, 2, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "check constant",
        thread: gutterThread,
      });

      const decType = harness.decorationTypes[0];
      assert.deepEqual(editorHighlightTuples(editor, decType), [
        [0, 14, 0, 26],
        [2, 0, 2, 12],
      ]);

      // Send error preserves both drafts, threads, context key, and highlights.
      backend.sendReply = () => ({ code: 2, message: "session refused" });
      await harness.executeCommand("flotilla.sendSingleReviewComment", wordThread.comments[0]);
      assert.equal(wordThread.disposed, false);
      assert.equal(gutterThread.disposed, false);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.deepEqual(editorHighlightTuples(editor, decType), [
        [0, 14, 0, 26],
        [2, 0, 2, 12],
      ]);
      assert.ok(harness.errorMessages.length > 0);

      // Successful sendSingleReviewComment sends ONLY the targeted comment and leaves the other draft intact.
      backend.sendReply = (name) => ({ code: 0, message: `queued s1 for ${name}` });
      const sendsBefore = backend.requests.filter((r) => r.op === "send").length;
      await harness.executeCommand("flotilla.sendSingleReviewComment", wordThread.comments[0]);

      const sendsAfterFirst = backend.requests.filter((r) => r.op === "send");
      assert.equal(sendsAfterFirst.length, sendsBefore + 1);
      assert.equal(sendsAfterFirst.at(-1)?.name, "alpha");
      assert.equal(
        sendsAfterFirst.at(-1)?.text,
        [
          "Review comments (1):",
          "",
          "### `src/a.ts`",
          "- **L1**: rename helper",
          "  ```typescript",
          "  computeScore",
          "  ```",
        ].join("\n"),
      );
      assert.equal(wordThread.disposed, true);
      assert.equal(gutterThread.disposed, false);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.deepEqual(editorHighlightTuples(editor, decType), [[2, 0, 2, 12]]);

      // Sending the remaining comment clears the context key and highlights.
      await harness.executeCommand("flotilla.sendSingleReviewComment", gutterThread.comments[0]);
      const sendsAfterSecond = backend.requests.filter((r) => r.op === "send");
      assert.equal(sendsAfterSecond.length, sendsBefore + 2);
      assert.equal(sendsAfterSecond.at(-1)?.name, "alpha");
      assert.equal(
        sendsAfterSecond.at(-1)?.text,
        [
          "Review comments (1):",
          "",
          "### `src/a.ts`",
          "- **L3**: check constant",
          "  ```typescript",
          "  const c = 3;",
          "  ```",
        ].join("\n"),
      );
      assert.equal(gutterThread.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);
      assert.deepEqual(editorHighlightTuples(editor, decType), []);
    } finally {
      await backend.close();
    }
  });

  it("D5: review comments render MarkdownString in preview, plain string during edit, and live-update thread labels on session switch", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
      beta: makeSession({ dir: "/w/other" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
        "const c = 3;",
      ]);
      harness.documents.set(uri.toString(), doc);

      const editor = makeEditor(doc, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      harness.setVisibleEditors([editor]);
      harness.setActiveEditor(editor);

      // Selection comment uses MarkdownString in preview and includes quoted preview in thread label.
      await harness.executeCommand("flotilla.addSelectionToReview");
      const wordThread = controller.threads[0];
      assert.equal(wordThread.canReply, true);
      assert.equal(wordThread.comments.length, 0);
      assert.equal(wordThread.label, 'Review L1');
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "use **camelCase** for `computeScore`",
        thread: wordThread,
      });
      assert.equal(wordThread.canReply, false);
      assert.equal(wordThread.comments[0].mode, 1); // Preview
      assertMarkdownBody(wordThread.comments[0], "use **camelCase** for `computeScore`");
      assert.equal(wordThread.label, '→ alpha · L1');

      // Gutter comment uses MarkdownString in preview and shows session + line in thread label.
      const gutterThread = makeThread(uri, new MockRange(2, 0, 2, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "check _edge_ case",
        thread: gutterThread,
      });
      assert.equal(gutterThread.comments[0].mode, 1); // Preview
      assertMarkdownBody(gutterThread.comments[0], "check _edge_ case");
      assert.equal(gutterThread.label, "→ alpha · L3");

      // editReviewComment switches body to plain string; cancelEditReviewComment restores MarkdownString.
      await harness.executeCommand("flotilla.editReviewComment", wordThread.comments[0]);
      assert.equal(wordThread.comments[0].mode, 0); // Editing
      assert.equal(typeof wordThread.comments[0].body, "string");
      assert.equal(wordThread.comments[0].body, "use **camelCase** for `computeScore`");

      wordThread.comments[0].body = "discarded draft";
      await harness.executeCommand("flotilla.cancelEditReviewComment", wordThread.comments[0]);
      assert.equal(wordThread.comments[0].mode, 1); // Preview
      assertMarkdownBody(wordThread.comments[0], "use **camelCase** for `computeScore`");

      // editReviewComment -> saveReviewComment switches back to MarkdownString with updated text.
      await harness.executeCommand("flotilla.editReviewComment", wordThread.comments[0]);
      assert.equal(typeof wordThread.comments[0].body, "string");
      wordThread.comments[0].body = "updated **markdown** note";
      await harness.executeCommand("flotilla.saveReviewComment", wordThread.comments[0]);
      assert.equal(wordThread.comments[0].mode, 1); // Preview
      assertMarkdownBody(wordThread.comments[0], "updated **markdown** note");

      // Pinning another session updates all open review thread labels live.
      harness.quickPickQueue.push((items) => items.find((i) => itemLabel(i).includes("beta")));
      await harness.executeCommand("flotilla.switchSession");
      assert.equal(wordThread.label, '→ beta · L1');
      assert.equal(gutterThread.label, "→ beta · L3");

      // Switching back to Auto-match workspace updates all thread labels back to alpha.
      harness.quickPickQueue.push((items) =>
        items.find((i) => itemLabel(i).includes("Auto-match workspace")),
      );
      await harness.executeCommand("flotilla.switchSession");
      assert.equal(wordThread.label, '→ alpha · L1');
      assert.equal(gutterThread.label, "→ alpha · L3");
    } finally {
      await backend.close();
    }
  });

  it("D5: toggleReviewComments hides and restores comment threads, highlights, context key, showMenu labels, and still sends while hidden", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const decType = harness.decorationTypes[0];
      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
        "const c = 3;",
      ]);
      harness.documents.set(uri.toString(), doc);

      const editor = makeEditor(doc, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      harness.setVisibleEditors([editor]);
      harness.setActiveEditor(editor);

      // Add a selection comment and a gutter comment.
      await harness.executeCommand("flotilla.addSelectionToReview");
      const wordThread = controller.threads[0];
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "rename **helper**",
        thread: wordThread,
      });

      const gutterThread = makeThread(uri, new MockRange(2, 0, 2, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "check _constant_",
        thread: gutterThread,
      });

      assert.deepEqual(editorHighlightTuples(editor, decType), [
        [0, 14, 0, 26],
        [2, 0, 2, 12],
      ]);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);

      // Hide review comments: disposes visible threads, clears highlights, preserves drafts.
      await harness.executeCommand("flotilla.toggleReviewComments");
      assert.equal(wordThread.disposed, true);
      assert.equal(gutterThread.disposed, true);
      assert.deepEqual(editorHighlightTuples(editor, decType), []);
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), true);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);

      // showMenu reflects hidden state ("Show 2 review comments") and keeps "Send 2 review comments".
      let hiddenMenuLabels: string[] = [];
      harness.quickPickQueue.push((items) => {
        hiddenMenuLabels = items.map(itemLabel);
        return undefined;
      });
      await harness.executeCommand("flotilla.showMenu");
      assert.ok(
        hiddenMenuLabels.some((l) => l.includes("Show 2 review comments")),
        `expected 'Show 2 review comments' in menu: ${hiddenMenuLabels.join(" | ")}`,
      );
      assert.ok(
        hiddenMenuLabels.some((l) => l.includes("Send 2 review comments")),
        `expected 'Send 2 review comments' in menu: ${hiddenMenuLabels.join(" | ")}`,
      );

      // Show review comments: remounts all threads with Markdown bodies, labels, and highlights.
      await harness.executeCommand("flotilla.toggleReviewComments");
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), false);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.deepEqual(editorHighlightTuples(editor, decType), [
        [0, 14, 0, 26],
        [2, 0, 2, 12],
      ]);

      const remounted = controller.threads.filter((t) => !t.disposed);
      assert.equal(remounted.length, 2);
      const remountedWord = remounted.find((t) => t.range.start.line === 0);
      const remountedGutter = remounted.find((t) => t.range.start.line === 2);
      assert.ok(remountedWord);
      assert.ok(remountedGutter);
      assert.equal(remountedWord.canReply, false);
      assert.equal(remountedWord.label, '→ alpha · L1');
      assertMarkdownBody(remountedWord.comments[0], "rename **helper**");
      assert.equal(remountedGutter.canReply, false);
      assert.equal(remountedGutter.label, "→ alpha · L3");
      assertMarkdownBody(remountedGutter.comments[0], "check _constant_");

      // Hide again and verify Send All still sends all preserved drafts while hidden.
      await harness.executeCommand("flotilla.toggleReviewComments");
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), true);
      assert.deepEqual(editorHighlightTuples(editor, decType), []);

      await harness.executeCommand("flotilla.sendReviewComments");
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);
      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      assert.equal(sends[0].name, "alpha");
      assert.equal(
        sends[0].text,
        [
          "Review comments (2):",
          "",
          "### `src/a.ts`",
          "- **L1**: rename **helper**",
          "  ```typescript",
          "  computeScore",
          "  ```",
          "- **L3**: check _constant_",
          "  ```typescript",
          "  const c = 3;",
          "  ```",
        ].join("\n"),
      );
    } finally {
      await backend.close();
    }
  });

  it("D5: adding a new review comment while hidden automatically unhides and restores existing threads and highlights", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const decType = harness.decorationTypes[0];
      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
        "const c = 3;",
      ]);
      harness.documents.set(uri.toString(), doc);

      const editor = makeEditor(doc, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      harness.setVisibleEditors([editor]);
      harness.setActiveEditor(editor);

      // Add initial selection comment and hide comments.
      await harness.executeCommand("flotilla.addSelectionToReview");
      const initialThread = controller.threads[0];
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "first note",
        thread: initialThread,
      });
      await harness.executeCommand("flotilla.toggleReviewComments");
      assert.equal(initialThread.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), true);
      assert.deepEqual(editorHighlightTuples(editor, decType), []);

      // Adding a new gutter comment while hidden unhides and restores the existing thread + highlights.
      const gutterThread = makeThread(uri, new MockRange(2, 0, 2, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "second note",
        thread: gutterThread,
      });
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), false);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.deepEqual(editorHighlightTuples(editor, decType), [
        [0, 14, 0, 26],
        [2, 0, 2, 12],
      ]);

      const activeAfterGutter = controller.threads.filter((t) => !t.disposed);
      const restoredWord = activeAfterGutter.find((t) => t.range.start.line === 0);
      assert.ok(restoredWord, "expected previously hidden selection comment thread to be restored");
      assert.equal(restoredWord.label, '→ alpha · L1');
      assertMarkdownBody(restoredWord.comments[0], "first note");
      assert.equal(gutterThread.disposed, false);
      assertMarkdownBody(gutterThread.comments[0], "second note");

      // Hide again, then add a selection comment while hidden -> unhides and restores all threads + highlights.
      await harness.executeCommand("flotilla.toggleReviewComments");
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), true);
      assert.deepEqual(editorHighlightTuples(editor, decType), []);

      editor.selection = new MockSelection(new MockPosition(1, 6), new MockPosition(1, 7));
      await harness.executeCommand("flotilla.addSelectionToReview");
      const pendingSel = controller.threads.at(-1)!;
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "third note",
        thread: pendingSel,
      });
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), false);
      assert.deepEqual(editorHighlightTuples(editor, decType), [
        [0, 14, 0, 26],
        [2, 0, 2, 12],
        [1, 6, 1, 7],
      ]);
      assert.equal(controller.threads.filter((t) => !t.disposed).length, 3);
    } finally {
      await backend.close();
    }
  });

  it("D5: review drafts persist in workspaceState across add/edit/delete/send/clear and restore threads, highlights, and editing after reload", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    const sharedState = createMockWorkspaceState();
    let ext1: { cleanup: () => Promise<void> } | undefined;
    let ext2: { cleanup: () => Promise<void> } | undefined;
    try {
      const uri = MockUri.file("/w/app/src/a.ts");
      const lines = [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
        "const c = 3;",
      ];

      // First activation: add, edit, and delete comments and verify workspaceState saves each mutation.
      const harness1 = createMockHarness(backend.homeDir);
      harness1.setWorkspaceFolders(["/w/app"]);
      ext1 = await activateExtension(harness1, sharedState);
      await waitFor(() => harness1.statusBarItems[0]?.text === "$(check) alpha · idle");

      const doc1 = makeDocument(uri, "typescript", lines);
      harness1.documents.set(uri.toString(), doc1);
      const editor1 = makeEditor(doc1, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      harness1.setVisibleEditors([editor1]);
      harness1.setActiveEditor(editor1);

      await harness1.executeCommand("flotilla.addSelectionToReview");
      const wordThread1 = harness1.commentControllers[0].threads[0];
      await harness1.executeCommand("flotilla.addReviewComment", {
        text: "initial note",
        thread: wordThread1,
      });
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 1);

      const gutterThread1 = makeThread(uri, new MockRange(2, 0, 2, 0));
      await harness1.executeCommand("flotilla.addReviewComment", {
        text: "gutter note",
        thread: gutterThread1,
      });
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 2);

      // Edit persists to workspaceState.
      await harness1.executeCommand("flotilla.editReviewComment", wordThread1.comments[0]);
      wordThread1.comments[0].body = "edited **note**";
      await harness1.executeCommand("flotilla.saveReviewComment", wordThread1.comments[0]);
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 2);

      // Add then delete persists removal to workspaceState.
      const tempThread1 = makeThread(uri, new MockRange(1, 0, 1, 0));
      await harness1.executeCommand("flotilla.addReviewComment", {
        text: "temp note",
        thread: tempThread1,
      });
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 3);
      await harness1.executeCommand("flotilla.deleteReviewComment", tempThread1.comments[0]);
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 2);

      // Simulate reload: deactivate + dispose + activate fresh extension instance with same workspaceState.
      await ext1.cleanup();
      ext1 = undefined;

      const harness2 = createMockHarness(backend.homeDir);
      const doc2 = makeDocument(uri, "typescript", lines);
      harness2.documents.set(uri.toString(), doc2);
      const editor2 = makeEditor(doc2, new MockSelection(new MockPosition(0, 0), new MockPosition(0, 0)));
      harness2.setVisibleEditors([editor2]);
      harness2.setActiveEditor(editor2);
      harness2.setWorkspaceFolders(["/w/app"]);

      ext2 = await activateExtension(harness2, sharedState);
      await waitFor(() => harness2.statusBarItems[0]?.text === "$(check) alpha · idle");

      assert.equal(harness2.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.equal(harness2.contextKeys.get("flotilla.reviewCommentsHidden"), false);

      const controller2 = harness2.commentControllers[0];
      const decType2 = harness2.decorationTypes[0];
      const restored = controller2.threads.filter((t) => !t.disposed);
      assert.equal(restored.length, 2);
      const restoredWord = restored.find((t) => t.range.start.line === 0);
      const restoredGutter = restored.find((t) => t.range.start.line === 2);
      assert.ok(restoredWord);
      assert.ok(restoredGutter);
      assert.equal(restoredWord.canReply, false);
      assert.equal(restoredWord.label, '→ alpha · L1');
      assertMarkdownBody(restoredWord.comments[0], "edited **note**");
      assert.equal(restoredGutter.canReply, false);
      assert.equal(restoredGutter.label, "→ alpha · L3");
      assertMarkdownBody(restoredGutter.comments[0], "gutter note");

      assert.deepEqual(editorHighlightTuples(editor2, decType2), [
        [0, 14, 0, 26],
        [2, 0, 2, 12],
      ]);

      // Edit restored comment and send all comments after reload.
      await harness2.executeCommand("flotilla.editReviewComment", restoredWord.comments[0]);
      assert.equal(restoredWord.comments[0].body, "edited **note**");
      restoredWord.comments[0].body = "post-reload **edit**";
      await harness2.executeCommand("flotilla.saveReviewComment", restoredWord.comments[0]);
      assertMarkdownBody(restoredWord.comments[0], "post-reload **edit**");

      await harness2.executeCommand("flotilla.sendReviewComments");
      assert.equal(harness2.contextKeys.get("flotilla.hasReviewComments"), false);
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 0);
      assert.deepEqual(editorHighlightTuples(editor2, decType2), []);

      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      assert.equal(sends[0].name, "alpha");
      assert.equal(
        sends[0].text,
        [
          "Review comments (2):",
          "",
          "### `src/a.ts`",
          "- **L1**: post-reload **edit**",
          "  ```typescript",
          "  computeScore",
          "  ```",
          "- **L3**: gutter note",
          "  ```typescript",
          "  const c = 3;",
          "  ```",
        ].join("\n"),
      );

      // Clear All also clears persisted drafts in workspaceState.
      const clearThread = makeThread(uri, new MockRange(1, 0, 1, 0));
      await harness2.executeCommand("flotilla.addReviewComment", {
        text: "to be cleared",
        thread: clearThread,
      });
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 1);
      await harness2.executeCommand("flotilla.clearReviewComments");
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 0);
    } finally {
      if (ext1) {
        await ext1.cleanup();
      }
      if (ext2) {
        await ext2.cleanup();
      }
      await backend.close();
    }
  });

  it("D5: reloading while reviewHidden is true keeps comments and highlights hidden until toggled visible", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    const sharedState = createMockWorkspaceState();
    let ext1: { cleanup: () => Promise<void> } | undefined;
    let ext2: { cleanup: () => Promise<void> } | undefined;
    try {
      const uri = MockUri.file("/w/app/src/a.ts");
      const lines = ["const value = computeScore(foo, bar);", "const b = 2;"];

      const harness1 = createMockHarness(backend.homeDir);
      harness1.setWorkspaceFolders(["/w/app"]);
      ext1 = await activateExtension(harness1, sharedState);
      await waitFor(() => harness1.statusBarItems[0]?.text === "$(check) alpha · idle");

      const doc1 = makeDocument(uri, "typescript", lines);
      harness1.documents.set(uri.toString(), doc1);
      const editor1 = makeEditor(doc1, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      harness1.setVisibleEditors([editor1]);
      harness1.setActiveEditor(editor1);

      await harness1.executeCommand("flotilla.addSelectionToReview");
      const wordThread1 = harness1.commentControllers[0].threads[0];
      await harness1.executeCommand("flotilla.addReviewComment", {
        text: "hidden across reload",
        thread: wordThread1,
      });
      await harness1.executeCommand("flotilla.toggleReviewComments");
      assert.equal(sharedState.get("flotilla.reviewHidden"), true);
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 1);

      // Reload with same workspaceState.
      await ext1.cleanup();
      ext1 = undefined;

      const harness2 = createMockHarness(backend.homeDir);
      const doc2 = makeDocument(uri, "typescript", lines);
      harness2.documents.set(uri.toString(), doc2);
      const editor2 = makeEditor(doc2, new MockSelection(new MockPosition(0, 0), new MockPosition(0, 0)));
      harness2.setVisibleEditors([editor2]);
      harness2.setActiveEditor(editor2);
      harness2.setWorkspaceFolders(["/w/app"]);

      ext2 = await activateExtension(harness2, sharedState);
      await waitFor(() => harness2.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller2 = harness2.commentControllers[0];
      const decType2 = harness2.decorationTypes[0];
      assert.equal(harness2.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.equal(harness2.contextKeys.get("flotilla.reviewCommentsHidden"), true);
      assert.equal(controller2.threads.filter((t) => !t.disposed).length, 0);
      assert.deepEqual(editorHighlightTuples(editor2, decType2), []);

      // Toggling visible after reload remounts the saved thread and exact highlight range.
      await harness2.executeCommand("flotilla.toggleReviewComments");
      assert.equal(sharedState.get("flotilla.reviewHidden"), false);
      assert.equal(harness2.contextKeys.get("flotilla.reviewCommentsHidden"), false);
      const visibleThreads = controller2.threads.filter((t) => !t.disposed);
      assert.equal(visibleThreads.length, 1);
      assert.equal(visibleThreads[0].label, '→ alpha · L1');
      assertMarkdownBody(visibleThreads[0].comments[0], "hidden across reload");
      assert.deepEqual(editorHighlightTuples(editor2, decType2), [[0, 14, 0, 26]]);
    } finally {
      if (ext1) {
        await ext1.cleanup();
      }
      if (ext2) {
        await ext2.cleanup();
      }
      await backend.close();
    }
  });

  it("D5: double-clicking sendSingleReviewComment or sendReviewComments while in-flight sends only once", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    let releaseSingleSend: (() => void) | undefined;
    let releaseBatchSend: (() => void) | undefined;
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const decType = harness.decorationTypes[0];
      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
        "const c = 3;",
      ]);
      harness.documents.set(uri.toString(), doc);
      const editor = makeEditor(doc, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      harness.setVisibleEditors([editor]);
      harness.setActiveEditor(editor);

      await harness.executeCommand("flotilla.addSelectionToReview");
      const wordThread = controller.threads[0];
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "rename helper",
        thread: wordThread,
      });

      const gutterThread = makeThread(uri, new MockRange(2, 0, 2, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "check constant",
        thread: gutterThread,
      });

      // 1. Double-clicking sendSingleReviewComment while client.send() is in-flight sends once.
      let singleSendArrived = false;
      const singleSendGate = new Promise<void>((resolve) => {
        releaseSingleSend = resolve;
      });
      backend.beforeReply = (req) => {
        if (req.op === "send") {
          singleSendArrived = true;
          return singleSendGate;
        }
      };

      const single1 = harness.executeCommand("flotilla.sendSingleReviewComment", wordThread.comments[0]);
      await waitFor(() => singleSendArrived);
      const single2 = harness.executeCommand("flotilla.sendSingleReviewComment", wordThread.comments[0]);
      await single2;

      assert.equal(backend.requests.filter((r) => r.op === "send").length, 1);
      releaseSingleSend?.();
      await single1;

      assert.equal(backend.requests.filter((r) => r.op === "send").length, 1);
      assert.equal(wordThread.disposed, true);
      assert.equal(gutterThread.disposed, false);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.deepEqual(editorHighlightTuples(editor, decType), [[2, 0, 2, 12]]);

      // 2. Double-clicking sendReviewComments while client.send() is in-flight sends once.
      let batchSendArrived = false;
      const batchSendGate = new Promise<void>((resolve) => {
        releaseBatchSend = resolve;
      });
      backend.beforeReply = (req) => {
        if (req.op === "send") {
          batchSendArrived = true;
          return batchSendGate;
        }
      };

      const batch1 = harness.executeCommand("flotilla.sendReviewComments");
      await waitFor(() => batchSendArrived);
      const batch2 = harness.executeCommand("flotilla.sendReviewComments");
      await batch2;

      assert.equal(backend.requests.filter((r) => r.op === "send").length, 2);
      releaseBatchSend?.();
      await batch1;

      assert.equal(backend.requests.filter((r) => r.op === "send").length, 2);
      assert.equal(gutterThread.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);
      assert.deepEqual(editorHighlightTuples(editor, decType), []);
    } finally {
      releaseSingleSend?.();
      releaseBatchSend?.();
      await backend.close();
    }
  });

  it("D5: deleting a draft during resolveTargetSession aborts sendSingleReviewComment, and editing sends updated text", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
      beta: makeSession({ dir: "/w/app" }),
    });
    let resolveDeletePick: ((item: unknown) => void) | undefined;
    let resolveEditPick: ((item: unknown) => void) | undefined;
    try {
      const harness = createMockHarness(backend.homeDir);
      // Both sessions match the draft equally.
      harness.setWorkspaceFolders([]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems.length === 1 && backend.requests.some((r) => r.op === "board"));

      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", ["const a = 1;", "const b = 2;"]);
      harness.documents.set(uri.toString(), doc);

      // 1. Delete draft while picking target session -> sendSingleReviewComment aborts without sending.
      const deleteThread = makeThread(uri, new MockRange(0, 0, 0, 12));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "will be deleted during pick",
        thread: deleteThread,
      });

      let deletePickItems: unknown[] = [];
      let deletePickOpened = false;
      harness.quickPickQueue.push((items) => {
        deletePickItems = items;
        deletePickOpened = true;
        return new Promise((resolve) => {
          resolveDeletePick = resolve;
        });
      });

      const sendDeletedPromise = harness.executeCommand(
        "flotilla.sendSingleReviewComment",
        deleteThread.comments[0],
      );
      await waitFor(() => deletePickOpened);

      await harness.executeCommand("flotilla.deleteReviewComment", deleteThread.comments[0]);
      assert.equal(deleteThread.disposed, true);

      const alphaItem1 = deletePickItems.find((i) => itemLabel(i).includes("alpha"));
      assert.ok(alphaItem1, "expected alpha in session picker");
      resolveDeletePick?.(alphaItem1);
      await sendDeletedPromise;

      assert.equal(backend.requests.filter((r) => r.op === "send").length, 0);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);

      // 2. Edit draft while picking target session -> sendSingleReviewComment sends the updated text.
      const editThread = makeThread(uri, new MockRange(1, 0, 1, 12));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "original draft text",
        thread: editThread,
      });

      let editPickItems: unknown[] = [];
      let editPickOpened = false;
      harness.quickPickQueue.push((items) => {
        editPickItems = items;
        editPickOpened = true;
        return new Promise((resolve) => {
          resolveEditPick = resolve;
        });
      });

      const sendEditedPromise = harness.executeCommand(
        "flotilla.sendSingleReviewComment",
        editThread.comments[0],
      );
      await waitFor(() => editPickOpened);

      await harness.executeCommand("flotilla.editReviewComment", editThread.comments[0]);
      editThread.comments[0].body = "updated text during pick";
      await harness.executeCommand("flotilla.saveReviewComment", editThread.comments[0]);

      const alphaItem2 = editPickItems.find((i) => itemLabel(i).includes("alpha"));
      assert.ok(alphaItem2, "expected alpha in session picker");
      resolveEditPick?.(alphaItem2);
      await sendEditedPromise;

      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      assert.equal(sends[0].name, "alpha");
      assert.equal(
        sends[0].text,
        [
          "Review comments (1):",
          "",
          "### `src/a.ts`",
          "- **L2**: updated text during pick",
          "  ```typescript",
          "  const b = 2;",
          "  ```",
        ].join("\n"),
      );
      assert.equal(editThread.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);
    } finally {
      resolveDeletePick?.(undefined);
      resolveEditPick?.(undefined);
      await backend.close();
    }
  });

  it("D5: toggling Hide then Show while sendSingleReviewComment awaits client.send disposes the remounted thread cleanly", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    let releaseSend: (() => void) | undefined;
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const decType = harness.decorationTypes[0];
      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
        "const c = 3;",
      ]);
      harness.documents.set(uri.toString(), doc);
      const editor = makeEditor(doc, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      harness.setVisibleEditors([editor]);
      harness.setActiveEditor(editor);

      await harness.executeCommand("flotilla.addSelectionToReview");
      const wordThread = controller.threads[0];
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "send while hidden and shown",
        thread: wordThread,
      });

      const gutterThread = makeThread(uri, new MockRange(2, 0, 2, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "keep this draft",
        thread: gutterThread,
      });

      let sendArrived = false;
      const sendGate = new Promise<void>((resolve) => {
        releaseSend = resolve;
      });
      backend.beforeReply = (req) => {
        if (req.op === "send") {
          sendArrived = true;
          return sendGate;
        }
      };

      const sendPromise = harness.executeCommand("flotilla.sendSingleReviewComment", wordThread.comments[0]);
      await waitFor(() => sendArrived);

      // Hide then Show while client.send() is still awaiting.
      await harness.executeCommand("flotilla.toggleReviewComments");
      assert.equal(wordThread.disposed, true);
      assert.equal(gutterThread.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), true);

      await harness.executeCommand("flotilla.toggleReviewComments");
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), false);
      const remountedBeforeResolve = controller.threads.filter((t) => !t.disposed);
      assert.equal(remountedBeforeResolve.length, 2);
      const remountedL1 = remountedBeforeResolve.find((t) => t.range.start.line === 0);
      const remountedL3 = remountedBeforeResolve.find((t) => t.range.start.line === 2);
      assert.ok(remountedL1);
      assert.ok(remountedL3);

      releaseSend?.();
      await sendPromise;

      // The remounted thread for the sent draft must be disposed (no zombie thread left behind).
      assert.equal(remountedL1.disposed, true);
      assert.equal(remountedL3.disposed, false);
      const activeAfterResolve = controller.threads.filter((t) => !t.disposed);
      assert.equal(activeAfterResolve.length, 1);
      assert.equal(activeAfterResolve[0], remountedL3);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.deepEqual(editorHighlightTuples(editor, decType), [[2, 0, 2, 12]]);
    } finally {
      releaseSend?.();
      await backend.close();
    }
  });

  it("D5: adding a new draft while sendReviewComments awaits client.send sends only the original snapshot and preserves the new draft", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    const sharedState = createMockWorkspaceState();
    let releaseSend: (() => void) | undefined;
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness, sharedState);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const decType = harness.decorationTypes[0];
      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
        "const c = 3;",
      ]);
      harness.documents.set(uri.toString(), doc);
      const editor = makeEditor(doc, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      harness.setVisibleEditors([editor]);
      harness.setActiveEditor(editor);

      await harness.executeCommand("flotilla.addSelectionToReview");
      const firstThread = controller.threads[0];
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "original snapshot comment",
        thread: firstThread,
      });

      let sendArrived = false;
      const sendGate = new Promise<void>((resolve) => {
        releaseSend = resolve;
      });
      backend.beforeReply = (req) => {
        if (req.op === "send") {
          sendArrived = true;
          return sendGate;
        }
      };

      const sendAllPromise = harness.executeCommand("flotilla.sendReviewComments");
      await waitFor(() => sendArrived);

      // Add a new draft while sendReviewComments is awaiting client.send().
      const concurrentThread = makeThread(uri, new MockRange(2, 0, 2, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "added while sending",
        thread: concurrentThread,
      });

      releaseSend?.();
      await sendAllPromise;

      const sends1 = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends1.length, 1);
      assert.equal(sends1[0].name, "alpha");
      assert.equal(
        sends1[0].text,
        [
          "Review comments (1):",
          "",
          "### `src/a.ts`",
          "- **L1**: original snapshot comment",
          "  ```typescript",
          "  computeScore",
          "  ```",
        ].join("\n"),
      );

      assert.equal(firstThread.disposed, true);
      assert.equal(concurrentThread.disposed, false);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 1);
      assert.deepEqual(editorHighlightTuples(editor, decType), [[2, 0, 2, 12]]);

      // Sending again delivers the preserved newly added draft.
      backend.beforeReply = undefined;
      await harness.executeCommand("flotilla.sendReviewComments");
      const sends2 = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends2.length, 2);
      assert.equal(
        sends2[1].text,
        [
          "Review comments (1):",
          "",
          "### `src/a.ts`",
          "- **L3**: added while sending",
          "  ```typescript",
          "  const c = 3;",
          "  ```",
        ].join("\n"),
      );
      assert.equal(concurrentThread.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 0);
      assert.deepEqual(editorHighlightTuples(editor, decType), []);
    } finally {
      releaseSend?.();
      await backend.close();
    }
  });

  it("D5: unsubmitted addSelectionToReview pending threads are disposed on Hide, Clear, and Send All", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
        "const c = 3;",
      ]);
      harness.documents.set(uri.toString(), doc);
      const editor = makeEditor(doc, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      harness.setVisibleEditors([editor]);
      harness.setActiveEditor(editor);

      // 1. Hide (toggleReviewComments) disposes unsubmitted pending selection thread.
      const draftForHide = makeThread(uri, new MockRange(2, 0, 2, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "submitted draft",
        thread: draftForHide,
      });
      await harness.executeCommand("flotilla.addSelectionToReview");
      const pendingHide = controller.threads.at(-1)!;
      assert.equal(pendingHide.comments.length, 0);
      assert.equal(pendingHide.disposed, false);

      await harness.executeCommand("flotilla.toggleReviewComments");
      assert.equal(pendingHide.disposed, true);
      assert.equal(draftForHide.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), true);

      // Unhiding remounts only the submitted draft, not the disposed pending thread.
      await harness.executeCommand("flotilla.toggleReviewComments");
      assert.equal(controller.threads.filter((t) => !t.disposed).length, 1);

      // 2. Clear (clearReviewComments) disposes unsubmitted pending selection thread.
      await harness.executeCommand("flotilla.addSelectionToReview");
      const pendingClear = controller.threads.at(-1)!;
      assert.equal(pendingClear.comments.length, 0);
      assert.equal(pendingClear.disposed, false);

      await harness.executeCommand("flotilla.clearReviewComments");
      assert.equal(pendingClear.disposed, true);
      assert.equal(controller.threads.filter((t) => !t.disposed).length, 0);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);

      // 3. Send All (sendReviewComments) disposes unsubmitted pending selection thread and sends only submitted drafts.
      const draftForSend = makeThread(uri, new MockRange(2, 0, 2, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "submitted for send",
        thread: draftForSend,
      });
      await harness.executeCommand("flotilla.addSelectionToReview");
      const pendingSend = controller.threads.at(-1)!;
      assert.equal(pendingSend.comments.length, 0);
      assert.equal(pendingSend.disposed, false);

      await harness.executeCommand("flotilla.sendReviewComments");
      assert.equal(pendingSend.disposed, true);
      assert.equal(draftForSend.disposed, true);
      assert.equal(controller.threads.filter((t) => !t.disposed).length, 0);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);

      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      assert.equal(
        sends[0].text,
        [
          "Review comments (1):",
          "",
          "### `src/a.ts`",
          "- **L3**: submitted for send",
          "  ```typescript",
          "  const c = 3;",
          "  ```",
        ].join("\n"),
      );
    } finally {
      await backend.close();
    }
  });

  it("D5: showReviewComments unhides when hidden and is a no-op when already visible", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    const sharedState = createMockWorkspaceState();
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness, sharedState);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const controller = harness.commentControllers[0];
      const decType = harness.decorationTypes[0];
      const uri = MockUri.file("/w/app/src/a.ts");
      const doc = makeDocument(uri, "typescript", [
        "const value = computeScore(foo, bar);",
        "const b = 2;",
      ]);
      harness.documents.set(uri.toString(), doc);
      const editor = makeEditor(doc, new MockSelection(new MockPosition(0, 14), new MockPosition(0, 26)));
      harness.setVisibleEditors([editor]);
      harness.setActiveEditor(editor);

      await harness.executeCommand("flotilla.addSelectionToReview");
      const wordThread = controller.threads[0];
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "stay visible",
        thread: wordThread,
      });

      // Calling showReviewComments when already visible is a no-op (does not dispose or duplicate threads).
      const countBeforeNoop = controller.threads.length;
      await harness.executeCommand("flotilla.showReviewComments");
      assert.equal(wordThread.disposed, false);
      assert.equal(controller.threads.length, countBeforeNoop);
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), false);
      assert.deepEqual(editorHighlightTuples(editor, decType), [[0, 14, 0, 26]]);

      // Hide via toggleReviewComments, then unhide via showReviewComments.
      await harness.executeCommand("flotilla.toggleReviewComments");
      assert.equal(wordThread.disposed, true);
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), true);
      assert.equal(sharedState.get("flotilla.reviewHidden"), true);
      assert.deepEqual(editorHighlightTuples(editor, decType), []);

      await harness.executeCommand("flotilla.showReviewComments");
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), false);
      assert.equal(sharedState.get("flotilla.reviewHidden"), false);
      const visibleAfterShow = controller.threads.filter((t) => !t.disposed);
      assert.equal(visibleAfterShow.length, 1);
      assert.equal(visibleAfterShow[0].label, "→ alpha · L1");
      assertMarkdownBody(visibleAfterShow[0].comments[0], "stay visible");
      assert.deepEqual(editorHighlightTuples(editor, decType), [[0, 14, 0, 26]]);

      // Calling showReviewComments again while visible remains a no-op.
      const countAfterShow = controller.threads.length;
      await harness.executeCommand("flotilla.showReviewComments");
      assert.equal(visibleAfterShow[0].disposed, false);
      assert.equal(controller.threads.length, countAfterShow);
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), false);
      assert.deepEqual(editorHighlightTuples(editor, decType), [[0, 14, 0, 26]]);
    } finally {
      await backend.close();
    }
  });
});

describe("D4–D6: Branch Review panel, flotilla-base provider, and live-line sync", () => {
  function setupMultiStatusRepo(): { repoRoot: string; mergeBase: string } {
    const repoRoot = makeTempGitRepo();
    fs.mkdirSync(path.join(repoRoot, "src"), { recursive: true });
    fs.mkdirSync(path.join(repoRoot, "docs"), { recursive: true });
    fs.mkdirSync(path.join(repoRoot, "legacy"), { recursive: true });
    fs.mkdirSync(path.join(repoRoot, "assets"), { recursive: true });
    fs.writeFileSync(path.join(repoRoot, "src/app.ts"), "export const a = 1;\nexport const b = 2;\n");
    fs.writeFileSync(path.join(repoRoot, "docs/old name.md"), "# Title\nBody\n");
    fs.writeFileSync(path.join(repoRoot, "legacy/del.txt"), "gone\n");
    fs.writeFileSync(path.join(repoRoot, "assets/logo.bin"), Buffer.from([0x89, 0x50, 0x00, 0x01]));
    gitSync(repoRoot, ["add", "-A"]);
    gitSync(repoRoot, ["commit", "-m", "init"]);
    const mergeBase = gitSync(repoRoot, ["rev-parse", "HEAD"]);

    gitSync(repoRoot, ["checkout", "-b", "feat"]);
    fs.writeFileSync(
      path.join(repoRoot, "src/app.ts"),
      "export const a = 1;\nexport const b = 20;\nexport const c = 3;\n",
    );
    fs.writeFileSync(path.join(repoRoot, "src/added.ts"), "export const added = true;\n");
    fs.rmSync(path.join(repoRoot, "legacy/del.txt"));
    fs.renameSync(
      path.join(repoRoot, "docs/old name.md"),
      path.join(repoRoot, "docs/new name.md"),
    );
    fs.writeFileSync(path.join(repoRoot, "assets/logo.bin"), Buffer.from([0x89, 0x50, 0x00, 0x09, 0x08]));
    gitSync(repoRoot, ["add", "-A"]);
    gitSync(repoRoot, ["commit", "-m", "feat changes"]);

    fs.mkdirSync(path.join(repoRoot, "notes"), { recursive: true });
    fs.writeFileSync(path.join(repoRoot, "notes/todo.txt"), "untracked 1\nuntracked 2\n");
    return { repoRoot, mergeBase };
  }

  it("D4: registers flotilla-base TextDocumentContentProvider, serves base content & empty=1, allows commenting on non-empty flotilla-base while keeping empty=1 non-commentable, and disposes on deactivate", async () => {
    const { repoRoot, mergeBase } = setupMultiStatusRepo();
    const backend = await startBackend({
      alpha: makeSession({ dir: repoRoot }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot]);
      const ext = await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      assert.equal(harness.contentProviders.length, 1);
      const reg = harness.contentProviders[0];
      assert.equal(reg.scheme, "flotilla-base");
      assert.equal(reg.disposed, false);

      const baseUri = MockUri.from(
        buildBaseUriComponents({ repoRoot, ref: mergeBase, relPath: "src/app.ts" }),
      );
      const baseText = await reg.provider.provideTextDocumentContent(baseUri);
      assert.equal(baseText, "export const a = 1;\nexport const b = 2;\n");

      const emptyUri = MockUri.from(
        buildBaseUriComponents({ repoRoot, ref: mergeBase, relPath: "src/added.ts", empty: true }),
      );
      assert.equal(await reg.provider.provideTextDocumentContent(emptyUri), "");

      const badUri = MockUri.from({ scheme: "flotilla-base", path: "/x.ts", query: "" });
      assert.equal(await reg.provider.provideTextDocumentContent(badUri), "");

      // commentingRangeProvider covers non-empty flotilla-base, file:, and git:, while empty=1 returns [].
      const provider = harness.commentControllers[0].commentingRangeProvider!;
      const baseRanges = provider.provideCommentingRanges(
        makeDocument(baseUri, "typescript", ["l1", "l2"]),
      );
      assert.equal(baseRanges.length, 1);
      assert.equal(baseRanges[0].start.line, 0);
      assert.equal(baseRanges[0].end.line, 1);
      assert.deepEqual(
        provider.provideCommentingRanges(makeDocument(emptyUri, "typescript", ["l1", "l2"])),
        [],
      );
      assert.equal(
        provider.provideCommentingRanges(
          makeDocument(MockUri.file(path.join(repoRoot, "src/app.ts")), "typescript", ["l1", "l2"]),
        ).length,
        1,
      );
      assert.equal(
        provider.provideCommentingRanges(
          makeDocument(
            new MockUri("git", "/src/app.ts", JSON.stringify({ path: path.join(repoRoot, "src/app.ts") })),
            "typescript",
            ["l1", "l2"],
          ),
        ).length,
        1,
      );

      await ext.cleanup();
      assert.equal(reg.disposed, true);
    } finally {
      await backend.close();
    }
  });

  it("D5: tree view handles outside-Git-repo and 0-changed-files states and refreshes on workspace folder change", async () => {
    const cleanRepo = makeTempGitRepo();
    fs.writeFileSync(path.join(cleanRepo, "README.md"), "# Clean\n");
    gitSync(cleanRepo, ["add", "-A"]);
    gitSync(cleanRepo, ["commit", "-m", "init"]);
    gitSync(cleanRepo, ["checkout", "-b", "feat"]);

    const nonGitDir = fs.mkdtempSync(path.join(os.tmpdir(), "flotilla-nongit-"));
    tempGitDirs.push(nonGitDir);

    const backend = await startBackend({
      alpha: makeSession({ dir: cleanRepo }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([nonGitDir]);
      await activateExtension(harness);

      const view = harness.treeViews.find((v) => v.viewId === "flotilla.branchReview");
      assert.ok(view, "expected flotilla.branchReview tree view");
      assert.equal(view.viewId, "flotilla.branchReview");
      assert.equal(view.options.manageCheckboxStateManually, true);

      await waitFor(() => view.message === "Open a Git repository to review branch changes.");
      assert.equal(view.description, undefined);
      assert.deepEqual(await view.options.treeDataProvider.getChildren(), []);

      // Outside a Git repo, openAllBranchDiffs and pickReviewBase both warn.
      await harness.executeCommand("flotilla.openAllBranchDiffs");
      assert.deepEqual(harness.warningMessages, ["Flotilla: No Git repository found."]);
      assert.equal(harness.changesCalls.length, 0);

      let pickCalled = false;
      harness.quickPickQueue.push(() => {
        pickCalled = true;
        return undefined;
      });
      await harness.executeCommand("flotilla.pickReviewBase");
      assert.equal(pickCalled, false);
      assert.deepEqual(harness.warningMessages, [
        "Flotilla: No Git repository found.",
        "Flotilla: No Git repository found.",
      ]);

      // Switch workspace folder to clean Git repo -> onDidChangeWorkspaceFolders triggers refresh.
      harness.setWorkspaceFolders([cleanRepo]);
      await waitFor(() => view.message === "No changes vs main.");
      assert.equal(comparisonDescription(view.description), "main ↔ feat (tips) (0/0 viewed)");
      assert.deepEqual(await view.options.treeDataProvider.getChildren(), []);

      await harness.executeCommand("flotilla.openAllBranchDiffs");
      assert.deepEqual(harness.infoMessages, ["Flotilla: No changes vs main."]);
      assert.equal(harness.changesCalls.length, 0);
    } finally {
      await backend.close();
    }
  });

  it("D5: tree view renders exact TreeItem fields, tooltips, restored viewed state, checkbox persistence, and refreshBranchReview auto-uncheck", async () => {
    const { repoRoot } = setupMultiStatusRepo();
    const addedFp = fingerprintContent("export const added = true;\n");
    const legacyAddedKey = `${repoRoot}\0src/added.ts`;
    const legacyAppKey = `${repoRoot}\0src/app.ts`;
    const sharedState = createMockWorkspaceState();
    await sharedState.update("flotilla.reviewViewed", {
      [legacyAddedKey]: addedFp,
      [legacyAppKey]: "stale-fingerprint-should-be-unchecked",
    });

    const backend = await startBackend({
      alpha: makeSession({ dir: repoRoot }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot]);
      await activateExtension(harness, sharedState);

      const view = harness.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => comparisonDescription(view.description) === "main ↔ feat (tips) (0/6 viewed)");
      assert.equal(view.message, undefined);

      const children = await view.options.treeDataProvider.getChildren();
      assert.deepEqual(
        children.map((f) => f.relPath),
        [
          "assets/logo.bin",
          "docs/new name.md",
          "legacy/del.txt",
          "notes/todo.txt",
          "src/added.ts",
          "src/app.ts",
        ],
      );

      const ids = new Map<string, string>();
      for (const file of children) {
        const item = await view.options.treeDataProvider.getTreeItem(file);
        assert.ok(item.id);
        assert.ok(item.id.includes(file.relPath));
        assert.notEqual(item.id, `${repoRoot}\0${file.relPath}`);
        ids.set(file.relPath, item.id);
        assert.equal(item.label, path.posix.basename(file.relPath));
        assert.equal(item.collapsibleState, 0);
        assert.equal(item.resourceUri?.scheme, "file");
        assert.equal(item.resourceUri?.fsPath, path.join(repoRoot, file.relPath));
        const description = formatFileDescription(file, 0);
        const labels: Partial<Record<ChangedFile["status"], string>> = { D: "Deleted", A: "Added", U: "Untracked" };
        const status = labels[file.status];
        assert.equal(item.description, status ? `${status} · ${description}` : description);
        assert.equal(item.checkboxState, 0);
        assert.deepEqual(item.command, {
          title: "Open Diff",
          command: "flotilla.openBranchDiff",
          arguments: [file],
        });
        assert.ok(item.tooltip instanceof MockMarkdownString, `expected MarkdownString tooltip for ${file.relPath}`);
        assert.ok(
          item.tooltip.value.includes(`**${file.relPath}**`),
          `tooltip should bold relPath: ${item.tooltip.value}`,
        );
        if (file.added === null) {
          assert.ok(item.tooltip.value.toLowerCase().includes("binary"), item.tooltip.value);
        } else {
          assert.ok(item.tooltip.value.includes(`+${file.added} -${file.removed}`), item.tooltip.value);
        }
      }

      // Check src/app.ts via onDidChangeCheckboxState -> persists, updates description & tooltip, fires tree change.
      const appFile = children.find((f) => f.relPath === "src/app.ts")!;
      const addedFile = children.find((f) => f.relPath === "src/added.ts")!;
      const tooltipUnchecked = ((await view.options.treeDataProvider.getTreeItem(appFile)).tooltip as MockMarkdownString).value;
      const changesBeforeCheck = view.changeCount;
      view.fireCheckboxChange([[appFile, 1], [addedFile, 1]]);
      await waitFor(() => comparisonDescription(view.description) === "main ↔ feat (tips) (2/6 viewed)");
      assert.ok(view.changeCount > changesBeforeCheck);
      const storedAfterCheck = sharedState.get<Record<string, string>>("flotilla.reviewViewed");
      assert.equal(storedAfterCheck?.[ids.get(appFile.relPath)!], appFile.fingerprint);
      assert.equal(storedAfterCheck?.[ids.get(addedFile.relPath)!], addedFp);
      const tooltipChecked = ((await view.options.treeDataProvider.getTreeItem(appFile)).tooltip as MockMarkdownString).value;
      assert.notEqual(tooltipChecked, tooltipUnchecked);

      // Edit ONLY src/app.ts on disk and run refreshBranchReview -> src/app.ts unchecks, src/added.ts stays checked.
      fs.writeFileSync(
        path.join(repoRoot, "src/app.ts"),
        "export const a = 1;\nexport const b = 999;\n",
      );
      await harness.executeCommand("flotilla.refreshBranchReview");
      await waitFor(() => comparisonDescription(view.description) === "main ↔ feat (tips) (1/6 viewed)");
      const afterRefresh = await view.options.treeDataProvider.getChildren();
      const appAfter = afterRefresh.find((f) => f.relPath === "src/app.ts")!;
      const addedAfter = afterRefresh.find((f) => f.relPath === "src/added.ts")!;
      assert.equal((await view.options.treeDataProvider.getTreeItem(appAfter)).checkboxState, 0);
      assert.equal((await view.options.treeDataProvider.getTreeItem(addedAfter)).checkboxState, 1);

      // Uncheck src/added.ts via checkbox event -> removes from workspaceState and updates count to 0/6.
      view.fireCheckboxChange([[addedAfter, 0]]);
      await waitFor(() => comparisonDescription(view.description) === "main ↔ feat (tips) (0/6 viewed)");
      const storedAfterUncheck = sharedState.get<Record<string, string>>("flotilla.reviewViewed") ?? {};
      assert.equal(ids.get(addedFile.relPath)! in storedAfterUncheck, false);
    } finally {
      await backend.close();
    }
  });

  it("D5: openBranchDiff and openAllBranchDiffs call vscode.diff and vscode.changes with exact URIs and titles for M, R, A, U, D, and HEAD", async () => {
    const { repoRoot, mergeBase } = setupMultiStatusRepo();
    const backend = await startBackend({
      alpha: makeSession({ dir: repoRoot }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot]);
      await activateExtension(harness);

      const view = harness.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => comparisonDescription(view.description) === "main ↔ feat (tips) (0/6 viewed)");
      const files = await view.options.treeDataProvider.getChildren();
      const byPath = new Map(files.map((f) => [f.relPath, f]));

      // M
      await harness.executeCommand("flotilla.openBranchDiff", byPath.get("src/app.ts"));
      // R
      await harness.executeCommand("flotilla.openBranchDiff", byPath.get("docs/new name.md"));
      // A
      await harness.executeCommand("flotilla.openBranchDiff", byPath.get("src/added.ts"));
      // U
      await harness.executeCommand("flotilla.openBranchDiff", byPath.get("notes/todo.txt"));
      // D
      await harness.executeCommand("flotilla.openBranchDiff", byPath.get("legacy/del.txt"));

      assert.equal(harness.diffCalls.length, 2);
      assert.equal(harness.changesCalls.length, 3);

      // Verify M
      const diffM = harness.diffCalls[0];
      assert.equal(diffM.left.scheme, "flotilla-base");
      assert.equal(diffM.left.path, "/src/app.ts");
      assert.deepEqual(parseBaseUriQuery(diffM.left.query), {
        repoRoot,
        ref: mergeBase,
        relPath: "src/app.ts",
        empty: false,
      });
      assert.equal(diffM.right.scheme, "file");
      assert.equal(diffM.right.fsPath, path.join(repoRoot, "src/app.ts"));
      assert.ok(diffM.title?.startsWith("src/app.ts"), diffM.title);
      assert.match(diffM.title ?? "", /main ↔ feat \(tips\).*working tree/i);

      // Verify R
      const diffR = harness.diffCalls[1];
      assert.equal(diffR.left.scheme, "flotilla-base");
      assert.equal(diffR.left.path, "/docs/old name.md");
      assert.deepEqual(parseBaseUriQuery(diffR.left.query), {
        repoRoot,
        ref: mergeBase,
        relPath: "docs/old name.md",
        empty: false,
      });
      assert.equal(diffR.right.scheme, "file");
      assert.equal(diffR.right.fsPath, path.join(repoRoot, "docs/new name.md"));
      assert.ok(diffR.title?.startsWith("docs/old name.md → docs/new name.md"), diffR.title);
      assert.match(diffR.title ?? "", /main ↔ feat \(tips\).*working tree/i);

      // D2/D3: additions and deletions use native one-sided rows.
      for (const [index, rel, status] of [
        [0, "src/added.ts", "A"],
        [1, "notes/todo.txt", "U"],
        [2, "legacy/del.txt", "D"],
      ] as const) {
        const { resources, title } = harness.changesCalls[index];
        assert.equal(resources.length, 1);
        assert.equal(resources[0][0].fsPath, path.join(repoRoot, rel));
        assert.ok(title.includes(rel), title);
        assert.match(title, /main ↔ feat \(tips\).*working tree/i);
        if (status === "D") {
          assert.deepEqual(parseBaseUriQuery(resources[0][1]!.query), {
            repoRoot, ref: mergeBase, relPath: rel, empty: false,
          });
          assert.equal(resources[0][2], undefined);
        } else {
          assert.equal(resources[0][1], undefined);
          assert.deepEqual(resources[0][2], MockUri.file(path.join(repoRoot, rel)));
        }
        if (status === "U") {
          const item = await view.options.treeDataProvider.getTreeItem(byPath.get(rel)!);
          const tooltip = item.tooltip instanceof MockMarkdownString ? item.tooltip.value : item.tooltip;
          assert.match(`${item.label} ${item.description} ${tooltip}`, /Untracked|\bU\b/i);
        }
      }

      // D4/D7: Open All uses the same sides, including the renamed original.
      await harness.executeCommand("flotilla.openAllBranchDiffs");
      assert.equal(harness.changesCalls.length, 4);
      const changes = harness.changesCalls[3];
      assert.match(changes.title, /^Branch Review: main ↔ feat \(tips\).*working tree/i);
      assert.equal(changes.resources.length, files.length);
      for (let i = 0; i < files.length; i += 1) {
        const file = files[i];
        const [resourceUri, leftUri, rightUri] = changes.resources[i];
        assert.deepEqual(resourceUri, MockUri.file(path.join(repoRoot, file.relPath)));
        if (file.status === "D") assert.equal(rightUri, undefined);
        else assert.deepEqual(rightUri, resourceUri);
        if (file.status === "A" || file.status === "U") assert.equal(leftUri, undefined);
        else {
          assert.equal(leftUri?.scheme, "flotilla-base");
          assert.deepEqual(parseBaseUriQuery(leftUri!.query), {
            repoRoot,
            ref: mergeBase,
            relPath: file.status === "R" ? file.oldPath : file.relPath,
            empty: false,
          });
        }
      }

      // Switch base to HEAD -> openAllBranchDiffs uses "Branch Review: Uncommitted".
      harness.quickPickQueue.push((items) => items.find((it) => itemLabel(it) === "HEAD"));
      await harness.executeCommand("flotilla.pickReviewBase");
      await waitFor(() => comparisonDescription(view.description) === "Uncommitted (tips) (0/1 viewed)");

      await harness.executeCommand("flotilla.openAllBranchDiffs");
      assert.equal(harness.changesCalls.length, 5);
      assert.match(harness.changesCalls[4].title, /^Branch Review: Uncommitted.*tips/i);
      assert.equal(harness.changesCalls[4].resources.length, 1);
      assert.equal(
        harness.changesCalls[4].resources[0][0].fsPath,
        path.join(repoRoot, "notes/todo.txt"),
      );
    } finally {
      await backend.close();
    }
  });

  it("D5: pickReviewBase lists HEAD and branches with current tag, persists workspaceState, ignores cancel, and restores on reactivation", async () => {
    const { repoRoot } = setupMultiStatusRepo();
    gitSync(repoRoot, ["branch", "develop", "main"]);
    const sharedState = createMockWorkspaceState();
    const backend = await startBackend({
      alpha: makeSession({ dir: repoRoot }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot]);
      const ext1 = await activateExtension(harness, sharedState);

      const view = harness.treeViews[0];
      await waitFor(() => comparisonDescription(view.description) === "main ↔ feat (tips) (0/6 viewed)");

      // 1. Open QuickPick and cancel -> no state change.
      let seenItems1: { label?: string; description?: string }[] = [];
      harness.quickPickQueue.push((items) => {
        seenItems1 = items as { label?: string; description?: string }[];
        return undefined;
      });
      await harness.executeCommand("flotilla.pickReviewBase");
      assert.equal(seenItems1[0].label, "HEAD");
      assert.equal(seenItems1[0].description, "Uncommitted changes only");
      const branchLabels1 = seenItems1.slice(1).map((i) => i.label);
      assert.deepEqual(branchLabels1, ["develop", "feat", "main"]);
      const mainItem = seenItems1.find((i) => i.label === "main")!;
      const developItem = seenItems1.find((i) => i.label === "develop")!;
      assert.ok(itemText(mainItem).includes("(current)"), itemText(mainItem));
      assert.equal(itemText(developItem).includes("(current)"), false);
      assert.equal(sharedState.get("flotilla.reviewBaseBranch"), undefined);
      assert.equal(comparisonDescription(view.description), "main ↔ feat (tips) (0/6 viewed)");

      // 2. Select HEAD -> persists and updates description; next picker tags HEAD as current.
      harness.quickPickQueue.push((items) => items.find((i) => itemLabel(i) === "HEAD"));
      await harness.executeCommand("flotilla.pickReviewBase");
      await waitFor(() => comparisonDescription(view.description) === "Uncommitted (tips) (0/1 viewed)");
      assert.equal(sharedState.get("flotilla.reviewBaseBranch"), "HEAD");

      let seenItems2: { label?: string; description?: string }[] = [];
      harness.quickPickQueue.push((items) => {
        seenItems2 = items as { label?: string; description?: string }[];
        return items.find((i) => itemLabel(i) === "develop");
      });
      await harness.executeCommand("flotilla.pickReviewBase");
      assert.equal(seenItems2[0].label, "HEAD");
      assert.equal(seenItems2[0].description, "Uncommitted changes only · current");
      assert.equal(
        itemText(seenItems2.find((i) => i.label === "main")!).includes("(current)"),
        false,
      );
      await waitFor(() => comparisonDescription(view.description) === "develop ↔ feat (tips) (0/6 viewed)");
      assert.equal(sharedState.get("flotilla.reviewBaseBranch"), "develop");

      // 3. Reactivating restores "develop" from workspaceState.
      await ext1.cleanup();
      const harness2 = createMockHarness(backend.homeDir);
      harness2.setWorkspaceFolders([repoRoot]);
      await activateExtension(harness2, sharedState);
      await waitFor(() => comparisonDescription(harness2.treeViews[0]?.description) === "develop ↔ feat (tips) (0/6 viewed)");
    } finally {
      await backend.close();
    }
  });

  it("D5: auto-refresh debounces file saves (300ms), ignores non-file saves, updates review comment counts without git, discards out-of-order refreshes, and ignores post-deactivate completions", async () => {
    const repoRoot = "/w/app";
    let loadCalls = 0;
    let loadImpl: (cwd: string, configuredBase?: string | null) => Promise<BranchReviewSnapshot | null> =
      async () => ({
        repoRoot,
        branch: "feat",
        baseBranch: "main",
        diffMode: "tips",
        baseCommit: "1111111111111111111111111111111111111111",
        leftCommit: "1111111111111111111111111111111111111111",
        headCommit: "1111111111111111111111111111111111111111",
        targetBranch: null,
        targetCommit: null,
        files: [
          {
            relPath: "src/app.ts",
            status: "M",
            added: 2,
            removed: 1,
            fingerprint: "fp-app-1",
          },
        ],
      });

    const backend = await startBackend({
      alpha: makeSession({ dir: repoRoot }),
    });
    let releaseStale: (() => void) | undefined;
    let releasePostDeactivate: (() => void) | undefined;
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot]);
      const ext = await activateExtension(harness, undefined, {
        discoverRepos: async () => [repoRoot],
        loadBranchReview: async (cwd, configuredBase) => {
          loadCalls += 1;
          return loadImpl(cwd, configuredBase);
        },
      });

      const view = harness.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => comparisonDescription(view.description) === "main ↔ feat (tips) (0/1 viewed)");
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      // 1. Adding, deleting, clearing, and sending review comments updates tree counts immediately with 0 git calls.
      const callsBeforeComments = loadCalls;
      const appUri = MockUri.file("/w/app/src/app.ts");
      const appDoc = makeDocument(appUri, "typescript", ["line 1", "line 2", "line 3"]);
      harness.documents.set(appUri.toString(), appDoc);

      const t1 = makeThread(appUri, new MockRange(0, 0, 0, 6));
      const t2 = makeThread(appUri, new MockRange(1, 0, 1, 6));
      const changesBeforeAdd = view.changeCount;
      await harness.executeCommand("flotilla.addReviewComment", { text: "first", thread: t1 });
      await harness.executeCommand("flotilla.addReviewComment", { text: "second", thread: t2 });
      assert.ok(view.changeCount >= changesBeforeAdd + 2);
      assert.equal(loadCalls, callsBeforeComments);

      const appFile = (await view.options.treeDataProvider.getChildren())[0];
      const itemWith2 = await view.options.treeDataProvider.getTreeItem(appFile);
      assert.equal(itemWith2.description, "src · +2 -1 · 2 comments");
      assert.ok((itemWith2.tooltip as MockMarkdownString).value.includes("2"));

      // Delete one comment -> count drops to 1 without spawning git.
      await harness.executeCommand("flotilla.deleteReviewComment", t1.comments[0]);
      assert.equal(loadCalls, callsBeforeComments);
      const itemWith1 = await view.options.treeDataProvider.getTreeItem(appFile);
      assert.equal(itemWith1.description, "src · +2 -1 · 1 comment");

      // Send remaining comment -> count drops to 0 without spawning git.
      await harness.executeCommand("flotilla.sendReviewComments");
      assert.equal(loadCalls, callsBeforeComments);
      assert.equal((await view.options.treeDataProvider.getTreeItem(appFile)).description, "src · +2 -1");

      // Clear comment -> count drops to 0 without spawning git.
      const t3 = makeThread(appUri, new MockRange(2, 0, 2, 6));
      await harness.executeCommand("flotilla.addReviewComment", { text: "third", thread: t3 });
      assert.equal(
        (await view.options.treeDataProvider.getTreeItem(appFile)).description,
        "src · +2 -1 · 1 comment",
      );
      await harness.executeCommand("flotilla.clearReviewComments");
      assert.equal(loadCalls, callsBeforeComments);
      assert.equal((await view.options.treeDataProvider.getTreeItem(appFile)).description, "src · +2 -1");

      // 2. Non-file saves do not trigger a refresh.
      const callsBeforeNonFileSave = loadCalls;
      harness.fireDidSaveTextDocument(
        makeDocument(MockUri.from({ scheme: "flotilla-base", path: "/src/app.ts", query: "empty=1" }), "typescript", []),
      );
      harness.fireDidSaveTextDocument(
        makeDocument(MockUri.from({ scheme: "untitled", path: "Untitled-1" }), "plaintext", []),
      );
      await new Promise((r) => setTimeout(r, 400));
      assert.equal(loadCalls, callsBeforeNonFileSave);

      // 3. Multiple rapid file: saves coalesce into a single debounced refresh (~300ms).
      const callsBeforeSaveBurst = loadCalls;
      harness.fireDidSaveTextDocument(appDoc);
      harness.fireDidSaveTextDocument(appDoc);
      harness.fireDidSaveTextDocument(appDoc);
      harness.fireDidSaveTextDocument(appDoc);
      assert.equal(loadCalls, callsBeforeSaveBurst);
      await waitFor(() => loadCalls === callsBeforeSaveBurst + 1, 1500);
      await new Promise((r) => setTimeout(r, 150));
      assert.equal(loadCalls, callsBeforeSaveBurst + 1);

      // 4. Out-of-order concurrent refreshes discard stale result via monotonic sequence counter.
      let firstStarted = false;
      const staleGate = new Promise<void>((resolve) => {
        releaseStale = resolve;
      });
      loadImpl = async () => {
        firstStarted = true;
        await staleGate;
        return {
          repoRoot,
          branch: "stale-branch",
          baseBranch: "main",
          diffMode: "tips",
          baseCommit: "2222222222222222222222222222222222222222",
          leftCommit: "2222222222222222222222222222222222222222",
          headCommit: "2222222222222222222222222222222222222222",
          targetBranch: null,
          targetCommit: null,
          files: [],
        };
      };
      const p1 = harness.executeCommand("flotilla.refreshBranchReview");
      await waitFor(() => firstStarted);

      loadImpl = async () => ({
        repoRoot,
        branch: "fresh-branch",
        baseBranch: "main",
        diffMode: "tips",
        baseCommit: "3333333333333333333333333333333333333333",
        leftCommit: "3333333333333333333333333333333333333333",
        headCommit: "3333333333333333333333333333333333333333",
        targetBranch: null,
        targetCommit: null,
        files: [],
      });
      await harness.executeCommand("flotilla.refreshBranchReview");
      assert.equal(comparisonDescription(view.description), "main ↔ fresh-branch (tips) (0/0 viewed)");

      releaseStale?.();
      await p1;
      assert.equal(comparisonDescription(view.description), "main ↔ fresh-branch (tips) (0/0 viewed)");

      // 5. Post-deactivate completion and pending debounce timer do not mutate state or spawn refresh.
      let postDeactStarted = false;
      const postDeactGate = new Promise<void>((resolve) => {
        releasePostDeactivate = resolve;
      });
      loadImpl = async () => {
        postDeactStarted = true;
        await postDeactGate;
        return {
          repoRoot,
          branch: "after-deactivate",
          baseBranch: "main",
          diffMode: "tips",
          baseCommit: "4444444444444444444444444444444444444444",
          leftCommit: "4444444444444444444444444444444444444444",
          headCommit: "4444444444444444444444444444444444444444",
          targetBranch: null,
          targetCommit: null,
          files: [],
        };
      };
      const pAfter = harness.executeCommand("flotilla.refreshBranchReview");
      await waitFor(() => postDeactStarted);
      // Also arm the 300ms save debounce timer right before cleanup().
      harness.fireDidSaveTextDocument(appDoc);
      const callsAtDeactivate = loadCalls;
      const changesAtDeactivate = view.changeCount;

      await ext.cleanup();
      assert.equal(view.disposed, true);

      releasePostDeactivate?.();
      await pAfter;
      await new Promise((r) => setTimeout(r, 400));

      assert.equal(comparisonDescription(view.description), "main ↔ fresh-branch (tips) (0/0 viewed)");
      assert.equal(view.changeCount, changesAtDeactivate);
      assert.equal(loadCalls, callsAtDeactivate);
    } finally {
      releaseStale?.();
      releasePostDeactivate?.();
      await backend.close();
    }
  });

  it("D6: sendSingleReviewComment and sendReviewComments use live shifted thread.range line numbers", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const uri = MockUri.file("/w/app/src/a.ts");
      const lines = Array.from({ length: 15 }, (_, idx) => `const line${idx + 1} = ${idx + 1};`);
      const doc = makeDocument(uri, "typescript", lines);
      harness.documents.set(uri.toString(), doc);

      // Draft 1 created at L5-L6 (0-based 4..5), then VS Code shifts thread.range to 9..10 (L10-L11).
      const thread1 = makeThread(uri, new MockRange(4, 0, 5, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "shifted single send",
        thread: thread1,
      });
      thread1.range = new MockRange(9, 0, 10, 0);

      // Draft 2 created at L5-L6 (0-based 4..5), then shifted to 9..10 (L10-L11) for batch send.
      const thread2 = makeThread(uri, new MockRange(4, 0, 5, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "shifted batch multi",
        thread: thread2,
      });
      thread2.range = new MockRange(9, 0, 10, 0);

      // Draft 3 created at L2 (0-based 1..1), then shifted to single-line 11..11 (L12).
      const thread3 = makeThread(uri, new MockRange(1, 0, 1, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "shifted batch single",
        thread: thread3,
      });
      thread3.range = new MockRange(11, 0, 11, 0);

      // sendSingleReviewComment sends L10-L11.
      await harness.executeCommand("flotilla.sendSingleReviewComment", thread1.comments[0]);
      const sends1 = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends1.length, 1);
      assert.ok(String(sends1[0].text).includes("- **L10-L11**: shifted single send"), String(sends1[0].text));
      assert.equal(String(sends1[0].text).includes("L5-L6"), false);

      // sendReviewComments sends L10-L11 and L12.
      await harness.executeCommand("flotilla.sendReviewComments");
      const sends2 = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends2.length, 2);
      assert.ok(String(sends2[1].text).includes("- **L10-L11**: shifted batch multi"), String(sends2[1].text));
      assert.ok(String(sends2[1].text).includes("- **L12**: shifted batch single"), String(sends2[1].text));
      assert.equal(String(sends2[1].text).includes("L5-L6"), false);
      assert.equal(String(sends2[1].text).includes("- **L2**"), false);
    } finally {
      await backend.close();
    }
  });

  it("D6: sendSingleReviewComment and sendReviewComments fall back to stored startLine/endLine when hidden or thread.range is undefined", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    let resolvePick: ((item: unknown) => void) | undefined;
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      const ext1 = await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const uri = MockUri.file("/w/app/src/a.ts");
      const lines = Array.from({ length: 12 }, (_, idx) => `const line${idx + 1} = ${idx + 1};`);
      const doc = makeDocument(uri, "typescript", lines);
      harness.documents.set(uri.toString(), doc);

      // 1. thread.range === undefined -> sendSingleReviewComment falls back to stored L5-L6.
      const undefSingle = makeThread(uri, new MockRange(4, 0, 5, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "undef range single",
        thread: undefSingle,
      });
      (undefSingle as unknown as { range?: MockRange }).range = undefined;
      await harness.executeCommand("flotilla.sendSingleReviewComment", undefSingle.comments[0]);
      assert.ok(
        String(backend.requests.filter((r) => r.op === "send")[0].text).includes(
          "- **L5-L6**: undef range single",
        ),
      );

      // 2. thread.range === undefined -> sendReviewComments falls back to stored L3-L4.
      const undefBatch = makeThread(uri, new MockRange(2, 0, 3, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "undef range batch",
        thread: undefBatch,
      });
      (undefBatch as unknown as { range?: MockRange }).range = undefined;
      await harness.executeCommand("flotilla.sendReviewComments");
      assert.ok(
        String(backend.requests.filter((r) => r.op === "send")[1].text).includes(
          "- **L3-L4**: undef range batch",
        ),
      );

      // 3. Hidden review comments -> sendReviewComments falls back to stored L5-L6.
      const hiddenBatch = makeThread(uri, new MockRange(4, 0, 5, 0));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "hidden batch",
        thread: hiddenBatch,
      });
      hiddenBatch.range = new MockRange(9, 0, 10, 0);
      await harness.executeCommand("flotilla.toggleReviewComments");
      assert.equal(harness.contextKeys.get("flotilla.reviewCommentsHidden"), true);
      await harness.executeCommand("flotilla.sendReviewComments");
      assert.ok(
        String(backend.requests.filter((r) => r.op === "send")[2].text).includes(
          "- **L5-L6**: hidden batch",
        ),
      );

      // 4. Hidden during session pick -> sendSingleReviewComment falls back to stored L5-L6.
      await ext1.cleanup();
      const harness2 = createMockHarness(backend.homeDir);
      backend.sessions.beta = makeSession({ dir: "/w/app" });
      harness2.setWorkspaceFolders([]); // both sessions match the draft
      harness2.documents.set(uri.toString(), doc);
      await activateExtension(harness2);
      await waitFor(() => harness2.statusBarItems.length === 1 && backend.requests.some((r) => r.op === "board"));

      const hiddenSingle = makeThread(uri, new MockRange(4, 0, 5, 0));
      await harness2.executeCommand("flotilla.addReviewComment", {
        text: "hidden during pick",
        thread: hiddenSingle,
      });
      hiddenSingle.range = new MockRange(9, 0, 10, 0);

      let pickItems: unknown[] = [];
      let pickOpened = false;
      harness2.quickPickQueue.push((items) => {
        pickItems = items;
        pickOpened = true;
        return new Promise((resolve) => {
          resolvePick = resolve;
        });
      });

      const sendPromise = harness2.executeCommand(
        "flotilla.sendSingleReviewComment",
        hiddenSingle.comments[0],
      );
      await waitFor(() => pickOpened);
      await harness2.executeCommand("flotilla.toggleReviewComments");
      assert.equal(harness2.contextKeys.get("flotilla.reviewCommentsHidden"), true);

      const alphaItem = pickItems.find((i) => itemLabel(i).includes("alpha"));
      assert.ok(alphaItem, "expected alpha in picker");
      resolvePick?.(alphaItem);
      await sendPromise;

      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 4);
      assert.ok(String(sends[3].text).includes("- **L5-L6**: hidden during pick"), String(sends[3].text));
    } finally {
      resolvePick?.(undefined);
      await backend.close();
    }
  });

  it("D5: addResourceToReview accepts file Uri, directory Uri, ChangedFile, and active editor fallback, and cancels cleanly on undefined or blank input", async () => {
    const { repoRoot } = setupMultiStatusRepo();
    const sharedState = createMockWorkspaceState();
    const backend = await startBackend({
      alpha: makeSession({ dir: repoRoot }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot]);
      await activateExtension(harness, sharedState);

      const view = harness.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => comparisonDescription(view.description) === "main ↔ feat (tips) (0/6 viewed)");
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const files = await view.options.treeDataProvider.getChildren();
      const appFile = files.find((f) => f.relPath === "src/app.ts")!;
      const appUri = MockUri.file(path.join(repoRoot, "src/app.ts"));
      const addedUri = MockUri.file(path.join(repoRoot, "src/added.ts"));
      const srcDirUri = MockUri.file(path.join(repoRoot, "src"));
      const docsFileUri = MockUri.file(path.join(repoRoot, "docs/new name.md"));

      const addedDoc = makeDocument(addedUri, "typescript", ["export const added = true;"]);
      harness.documents.set(addedUri.toString(), addedDoc);
      const addedEditor = makeEditor(
        addedDoc,
        new MockSelection(new MockPosition(0, 0), new MockPosition(0, 0)),
      );
      harness.setVisibleEditors([addedEditor]);
      harness.setActiveEditor(addedEditor);

      // 1. Cancel (undefined) and blank/whitespace input add nothing.
      harness.inputBoxQueue.push(() => undefined);
      await harness.executeCommand("flotilla.addResourceToReview", appUri);
      harness.inputBoxQueue.push(() => "   \n\t  ");
      await harness.executeCommand("flotilla.addResourceToReview", appUri);
      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), false);
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 0);
      assert.equal(
        (await view.options.treeDataProvider.getTreeItem(appFile)).description,
        "src · +2 -1",
      );

      // 2. File vscode.Uri
      harness.inputBoxQueue.push(() => "check markdown links");
      await harness.executeCommand("flotilla.addResourceToReview", docsFileUri);

      // 3. Real directory vscode.Uri -> sets isDirectory: true
      harness.inputBoxQueue.push(() => "keep src modules cohesive");
      await harness.executeCommand("flotilla.addResourceToReview", srcDirUri);

      // 4. ChangedFile from Branch Review
      harness.inputBoxQueue.push(() => "revisit exports in app");
      await harness.executeCommand("flotilla.addResourceToReview", appFile);

      // 5. No argument -> falls back to active editor (src/added.ts)
      harness.inputBoxQueue.push(() => "add unit tests for added.ts");
      await harness.executeCommand("flotilla.addResourceToReview");

      assert.equal(harness.contextKeys.get("flotilla.hasReviewComments"), true);
      const drafts = (sharedState.get<
        {
          filePath: string;
          startLine: number | null;
          endLine: number | null;
          body: string;
          isDirectory?: boolean;
        }[]
      >("flotilla.reviewDrafts") ?? []);
      assert.equal(drafts.length, 4);

      const byPath = new Map(drafts.map((d) => [d.filePath, d]));
      assert.deepEqual(
        {
          startLine: byPath.get(docsFileUri.fsPath)?.startLine,
          endLine: byPath.get(docsFileUri.fsPath)?.endLine,
          body: byPath.get(docsFileUri.fsPath)?.body,
          isDirectory: Boolean(byPath.get(docsFileUri.fsPath)?.isDirectory),
        },
        { startLine: null, endLine: null, body: "check markdown links", isDirectory: false },
      );
      assert.deepEqual(
        {
          startLine: byPath.get(srcDirUri.fsPath)?.startLine,
          endLine: byPath.get(srcDirUri.fsPath)?.endLine,
          body: byPath.get(srcDirUri.fsPath)?.body,
          isDirectory: byPath.get(srcDirUri.fsPath)?.isDirectory,
        },
        { startLine: null, endLine: null, body: "keep src modules cohesive", isDirectory: true },
      );
      assert.deepEqual(
        {
          startLine: byPath.get(appUri.fsPath)?.startLine,
          endLine: byPath.get(appUri.fsPath)?.endLine,
          body: byPath.get(appUri.fsPath)?.body,
          isDirectory: Boolean(byPath.get(appUri.fsPath)?.isDirectory),
        },
        { startLine: null, endLine: null, body: "revisit exports in app", isDirectory: false },
      );
      assert.deepEqual(
        {
          startLine: byPath.get(addedUri.fsPath)?.startLine,
          endLine: byPath.get(addedUri.fsPath)?.endLine,
          body: byPath.get(addedUri.fsPath)?.body,
          isDirectory: Boolean(byPath.get(addedUri.fsPath)?.isDirectory),
        },
        { startLine: null, endLine: null, body: "add unit tests for added.ts", isDirectory: false },
      );

      // No line CommentThreads or editor highlights are mounted for resource comments.
      assert.equal(
        harness.commentControllers[0].threads.filter((t) => !t.disposed).length,
        0,
      );
      assert.deepEqual(editorHighlightTuples(addedEditor, harness.decorationTypes[0]), []);
    } finally {
      await backend.close();
    }
  });

  it("D5: addResourceToReview persists across reload without threads or highlights, updates Branch Review counts, and sends together with inline comments", async () => {
    const { repoRoot } = setupMultiStatusRepo();
    const sharedState = createMockWorkspaceState();
    const backend = await startBackend({
      alpha: makeSession({ dir: repoRoot }),
    });
    let ext1: { cleanup: () => Promise<void> } | undefined;
    let ext2: { cleanup: () => Promise<void> } | undefined;
    try {
      const appUri = MockUri.file(path.join(repoRoot, "src/app.ts"));
      const srcDirUri = MockUri.file(path.join(repoRoot, "src"));
      const appLines = ["export const a = 1;", "export const b = 20;", "export const c = 3;"];

      // First activation: add whole-file comment on src/app.ts and folder comment on src/.
      const harness1 = createMockHarness(backend.homeDir);
      harness1.setWorkspaceFolders([repoRoot]);
      ext1 = await activateExtension(harness1, sharedState);

      const view1 = harness1.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => comparisonDescription(view1.description) === "main ↔ feat (tips) (0/6 viewed)");
      await waitFor(() => harness1.statusBarItems[0]?.text === "$(check) alpha · idle");

      const doc1 = makeDocument(appUri, "typescript", appLines);
      harness1.documents.set(appUri.toString(), doc1);
      const editor1 = makeEditor(
        doc1,
        new MockSelection(new MockPosition(0, 0), new MockPosition(0, 0)),
      );
      harness1.setVisibleEditors([editor1]);
      harness1.setActiveEditor(editor1);

      const files1 = await view1.options.treeDataProvider.getChildren();
      const appFile1 = files1.find((f) => f.relPath === "src/app.ts")!;
      assert.equal(
        (await view1.options.treeDataProvider.getTreeItem(appFile1)).description,
        "src · +2 -1",
      );

      const changesBefore = view1.changeCount;
      harness1.inputBoxQueue.push(() => "whole-file feedback");
      await harness1.executeCommand("flotilla.addResourceToReview", appFile1);
      assert.ok(view1.changeCount > changesBefore);
      assert.equal(
        (await view1.options.treeDataProvider.getTreeItem(appFile1)).description,
        "src · +2 -1 · 1 comment",
      );

      harness1.inputBoxQueue.push(() => "folder-wide feedback");
      await harness1.executeCommand("flotilla.addResourceToReview", srcDirUri);

      assert.equal(
        harness1.commentControllers[0].threads.filter((t) => !t.disposed).length,
        0,
      );
      assert.deepEqual(editorHighlightTuples(editor1, harness1.decorationTypes[0]), []);

      // Reload extension with same workspaceState.
      await ext1.cleanup();
      ext1 = undefined;

      const harness2 = createMockHarness(backend.homeDir);
      harness2.setWorkspaceFolders([repoRoot]);
      const doc2 = makeDocument(appUri, "typescript", appLines);
      harness2.documents.set(appUri.toString(), doc2);
      const editor2 = makeEditor(
        doc2,
        new MockSelection(new MockPosition(0, 0), new MockPosition(0, 0)),
      );
      harness2.setVisibleEditors([editor2]);
      harness2.setActiveEditor(editor2);

      ext2 = await activateExtension(harness2, sharedState);
      const view2 = harness2.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => comparisonDescription(view2.description) === "main ↔ feat (tips) (0/6 viewed)");
      await waitFor(() => harness2.statusBarItems[0]?.text === "$(check) alpha · idle");

      // Resource drafts restored without mounting CommentThreads or editor highlights.
      assert.equal(harness2.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.equal(
        harness2.commentControllers[0].threads.filter((t) => !t.disposed).length,
        0,
      );
      assert.deepEqual(editorHighlightTuples(editor2, harness2.decorationTypes[0]), []);

      const files2 = await view2.options.treeDataProvider.getChildren();
      const appFile2 = files2.find((f) => f.relPath === "src/app.ts")!;
      assert.equal(
        (await view2.options.treeDataProvider.getTreeItem(appFile2)).description,
        "src · +2 -1 · 1 comment",
      );

      // Add an inline comment on src/app.ts L2 -> tree count rises to 2 comments.
      const inlineThread = makeThread(appUri, new MockRange(1, 0, 1, 0));
      await harness2.executeCommand("flotilla.addReviewComment", {
        text: "rename b",
        thread: inlineThread,
      });
      assert.equal(
        (await view2.options.treeDataProvider.getTreeItem(appFile2)).description,
        "src · +2 -1 · 2 comments",
      );

      // Send all comments -> includes directory comment, file-level comment before line comment, and inline comment.
      await harness2.executeCommand("flotilla.sendReviewComments");
      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      assert.equal(sends[0].name, "alpha");
      assertReviewHeader(sends[0].text, path.basename(repoRoot), "main ↔ feat (tips)");
      assert.equal(
        reviewBody(sends[0].text),
        [
          "### `src/`",
          "- folder-wide feedback",
          "",
          "### `src/app.ts`",
          "- whole-file feedback",
          "- **L2**: rename b",
          "  ```typescript",
          "  export const b = 20;",
          "  ```",
        ].join("\n"),
      );

      assert.equal(harness2.contextKeys.get("flotilla.hasReviewComments"), false);
      assert.equal((sharedState.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 0);
      assert.equal(
        (await view2.options.treeDataProvider.getTreeItem(appFile2)).description,
        "src · +2 -1",
      );
    } finally {
      if (ext1) {
        await ext1.cleanup();
      }
      if (ext2) {
        await ext2.cleanup();
      }
      await backend.close();
    }
  });

  it("D4/D5: sendSelection and addSelectionToReview on a flotilla-base left diff pane resolve repo-relative path and increment Branch Review comment count", async () => {
    const { repoRoot, mergeBase } = setupMultiStatusRepo();
    const backend = await startBackend({
      alpha: makeSession({ dir: repoRoot }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot]);
      await activateExtension(harness);

      const view = harness.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => comparisonDescription(view.description) === "main ↔ feat (tips) (0/6 viewed)");
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const files = await view.options.treeDataProvider.getChildren();
      const appFile = files.find((f) => f.relPath === "src/app.ts")!;
      assert.equal(
        (await view.options.treeDataProvider.getTreeItem(appFile)).description,
        "src · +2 -1",
      );

      await harness.executeCommand("flotilla.openBranchDiff", appFile);
      const baseUri = harness.diffCalls[0].left;
      assert.equal(parseBaseUriQuery(baseUri.query)?.ref, mergeBase);
      assert.equal(baseUri.scheme, "flotilla-base");
      assert.equal(baseUri.fsPath, "/src/app.ts");

      const baseDoc = makeDocument(baseUri, "typescript", [
        "export const a = 1;",
        "export const b = 2;",
      ]);
      harness.documents.set(baseUri.toString(), baseDoc);
      const baseEditor = makeEditor(
        baseDoc,
        new MockSelection(new MockPosition(1, 0), new MockPosition(1, 19)),
      );
      harness.setVisibleEditors([baseEditor]);
      harness.setActiveEditor(baseEditor);

      // 1. sendSelection resolves repo-relative "src/app.ts" (not OS-root "/src/app.ts").
      harness.inputBoxQueue.push(() => "compare with base value");
      await harness.executeCommand("flotilla.sendSelection");
      const sends1 = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends1.length, 1);
      assert.equal(sends1[0].name, "alpha");
      assert.match(String(sends1[0].text), /^Review context: .*main ↔ feat \(tips\)/);
      assert.equal(
        String(sends1[0].text).slice(String(sends1[0].text).indexOf("`src/app.ts:L2`")),
        [
          "`src/app.ts:L2`",
          "",
          "compare with base value",
          "",
          "```typescript",
          "export const b = 2;",
          "```",
        ].join("\n"),
      );

      // 2. addSelectionToReview on the flotilla-base: pane increments Branch Review file comment count
      //    and formats the batch header with repo-relative "src/app.ts".
      await harness.executeCommand("flotilla.addSelectionToReview");
      const controller = harness.commentControllers[0];
      assert.equal(controller.threads.length, 1);
      const thread = controller.threads[0];
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "base pane comment",
        thread,
      });

      assert.equal(
        (await view.options.treeDataProvider.getTreeItem(appFile)).description,
        "src · +2 -1 · 1 comment",
      );

      await harness.executeCommand("flotilla.sendReviewComments");
      const sends2 = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends2.length, 2);
      assert.equal(sends2[1].name, "alpha");
      assertReviewHeader(sends2[1].text, path.basename(repoRoot), "main ↔ feat (tips)");
      assert.equal(
        reviewBody(sends2[1].text),
        [
          "### `src/app.ts`",
          "- **L2**: base pane comment",
          "  ```typescript",
          "  export const b = 2;",
          "  ```",
        ].join("\n"),
      );
      assert.equal(
        (await view.options.treeDataProvider.getTreeItem(appFile)).description,
        "src · +2 -1",
      );

      // A pane opened before comparison context was stored only identifies a commit.
      const legacyUri = MockUri.from(
        buildBaseUriComponents({ repoRoot, ref: mergeBase, relPath: "src/app.ts" }),
      );
      harness.documents.set(legacyUri.toString(), makeDocument(legacyUri, "typescript", [
        "export const a = 1;",
        "export const b = 2;",
      ]));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "legacy pane comment",
        thread: makeThread(legacyUri, new MockRange(1, 0, 1, 19)),
      });
      await harness.executeCommand("flotilla.sendReviewComments");
      const sends3 = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends3.length, 3);
      assert.equal(String(sends3[2].text).split("\n")[0], "Review comments (1):");
    } finally {
      await backend.close();
    }
  });

  it("D5: addResourceToReview with ChangedFile is a no-op when reviewSnapshot is null and aborts cleanly if deactivated while showInputBox is open", async () => {
    const nonGitDir = fs.mkdtempSync(path.join(os.tmpdir(), "flotilla-nongit-res-"));
    tempGitDirs.push(nonGitDir);
    const activeFilePath = path.join(nonGitDir, "active.ts");
    fs.writeFileSync(activeFilePath, "export const active = true;\n");

    const { repoRoot } = setupMultiStatusRepo();
    const backend = await startBackend({
      alpha: makeSession({ dir: repoRoot }),
    });
    let resolveInputBox: ((value: string | undefined) => void) | undefined;
    let ext1: { cleanup: () => Promise<void>; deactivate: () => void } | undefined;
    let ext2: { cleanup: () => Promise<void>; deactivate: () => void } | undefined;
    try {
      // Part 1: reviewSnapshot === null + ChangedFile arg must NOT fall back to activeTextEditor.
      const state1 = createMockWorkspaceState();
      const harness1 = createMockHarness(backend.homeDir);
      harness1.setWorkspaceFolders([nonGitDir]);
      ext1 = await activateExtension(harness1, state1);

      const view1 = harness1.treeViews[0];
      await waitFor(() => view1.message === "Open a Git repository to review branch changes.");

      const activeUri = MockUri.file(activeFilePath);
      const activeDoc = makeDocument(activeUri, "typescript", ["export const active = true;"]);
      harness1.documents.set(activeUri.toString(), activeDoc);
      harness1.setActiveEditor({
        document: activeDoc,
        selection: new MockSelection(new MockPosition(0, 0), new MockPosition(0, 0)),
      });

      let inputBoxCalledForNullSnapshot = false;
      harness1.inputBoxQueue.push(() => {
        inputBoxCalledForNullSnapshot = true;
        return "should never be added";
      });
      const orphanFile: ChangedFile = {
        relPath: "src/app.ts",
        status: "M",
        added: 2,
        removed: 1,
        fingerprint: "fp-orphan",
      };
      await harness1.executeCommand("flotilla.addResourceToReview", orphanFile);

      assert.equal(inputBoxCalledForNullSnapshot, false);
      assert.equal(harness1.contextKeys.get("flotilla.hasReviewComments"), false);
      assert.equal((state1.get<unknown[]>("flotilla.reviewDrafts") ?? []).length, 0);
      assert.equal(harness1.commentControllers[0].threads.length, 0);

      await ext1.cleanup();
      ext1 = undefined;

      // Part 2: deactivate() while showInputBox is open aborts without mutating reviewStore or workspaceState.
      const state2 = createMockWorkspaceState();
      const harness2 = createMockHarness(backend.homeDir);
      harness2.setWorkspaceFolders([repoRoot]);
      ext2 = await activateExtension(harness2, state2);

      const view2 = harness2.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => comparisonDescription(view2.description) === "main ↔ feat (tips) (0/6 viewed)");
      await waitFor(() => harness2.statusBarItems[0]?.text === "$(check) alpha · idle");

      const files2 = await view2.options.treeDataProvider.getChildren();
      const appFile2 = files2.find((f) => f.relPath === "src/app.ts")!;
      const appUri2 = MockUri.file(path.join(repoRoot, "src/app.ts"));

      let inputBoxOpened = false;
      harness2.inputBoxQueue.push(() => {
        inputBoxOpened = true;
        return new Promise<string | undefined>((resolve) => {
          resolveInputBox = resolve;
        });
      });

      const addPromise = harness2.executeCommand("flotilla.addResourceToReview", appUri2);
      await waitFor(() => inputBoxOpened);

      const changesBeforeDeactivate = view2.changeCount;
      ext2.deactivate();

      resolveInputBox?.("late comment after deactivate");
      resolveInputBox = undefined;
      await addPromise;

      assert.equal(state2.get("flotilla.reviewDrafts"), undefined);
      assert.equal(harness2.contextKeys.get("flotilla.hasReviewComments"), false);
      assert.equal(view2.changeCount, changesBeforeDeactivate);
      assert.equal(
        (await view2.options.treeDataProvider.getTreeItem(appFile2)).description,
        "src · +2 -1",
      );
    } finally {
      resolveInputBox?.(undefined);
      if (ext1) {
        await ext1.cleanup();
      }
      if (ext2) {
        await ext2.cleanup();
      }
      await backend.close();
    }
  });

  it("D3 (vscode-diff-branches): pickReviewRepo switches between two repos, prefixes description with repo basename, persists selection, and scopes Viewed state per repo without collisions", async () => {
    const repoA = makeTempGitRepo("flotilla-repo-a-");
    fs.mkdirSync(path.join(repoA, "src"), { recursive: true });
    fs.writeFileSync(path.join(repoA, "src/shared.ts"), "export const v = 1;\n");
    gitSync(repoA, ["add", "-A"]);
    gitSync(repoA, ["commit", "-m", "init a"]);
    gitSync(repoA, ["checkout", "-b", "feat-a"]);
    fs.writeFileSync(path.join(repoA, "src/shared.ts"), "export const v = 2;\n");
    fs.writeFileSync(path.join(repoA, "src/only-a.ts"), "export const onlyA = true;\n");
    gitSync(repoA, ["add", "-A"]);
    gitSync(repoA, ["commit", "-m", "feat a"]);

    const repoB = makeTempGitRepo("flotilla-repo-b-");
    fs.mkdirSync(path.join(repoB, "src"), { recursive: true });
    fs.writeFileSync(path.join(repoB, "src/shared.ts"), "export const v = 1;\n");
    gitSync(repoB, ["add", "-A"]);
    gitSync(repoB, ["commit", "-m", "init b"]);
    gitSync(repoB, ["checkout", "-b", "feat-b"]);
    // Identical path and content/fingerprint as repoA to verify repo-scoped viewed keys never collide.
    fs.writeFileSync(path.join(repoB, "src/shared.ts"), "export const v = 2;\n");
    gitSync(repoB, ["add", "-A"]);
    gitSync(repoB, ["commit", "-m", "feat b"]);

    const nameA = path.basename(repoA);
    const nameB = path.basename(repoB);
    const sharedState = createMockWorkspaceState();
    const backend = await startBackend({
      alpha: makeSession({ dir: repoA }),
    });
    let ext1: { cleanup: () => Promise<void> } | undefined;
    let ext2: { cleanup: () => Promise<void> } | undefined;
    try {
      const harness1 = createMockHarness(backend.homeDir);
      harness1.setWorkspaceFolders([repoA, repoB]);
      ext1 = await activateExtension(harness1, sharedState);

      const view1 = harness1.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => comparisonDescription(view1.description) === `${nameA} · main ↔ feat-a (tips) (0/2 viewed)`);

      const filesA = await view1.options.treeDataProvider.getChildren();
      assert.deepEqual(
        filesA.map((f) => f.relPath),
        ["src/only-a.ts", "src/shared.ts"],
      );
      const sharedFileA = filesA.find((f) => f.relPath === "src/shared.ts")!;
      const keyA = (await view1.options.treeDataProvider.getTreeItem(sharedFileA)).id;
      assert.ok(keyA);
      assert.ok(keyA.includes(repoA));

      // Mark src/shared.ts viewed in repoA.
      view1.fireCheckboxChange([[sharedFileA, 1]]);
      await waitFor(() => comparisonDescription(view1.description) === `${nameA} · main ↔ feat-a (tips) (1/2 viewed)`);
      const storedAfterA = sharedState.get<Record<string, string>>("flotilla.reviewViewed") ?? {};
      assert.equal(storedAfterA[keyA], sharedFileA.fingerprint);
      assert.equal("src/shared.ts" in storedAfterA, false);
      assert.equal(`${repoB}\0src/shared.ts` in storedAfterA, false);

      // Cancel pickReviewRepo -> leaves repoA active.
      let pickItems1: unknown[] = [];
      harness1.quickPickQueue.push((items) => {
        pickItems1 = items;
        return undefined;
      });
      await harness1.executeCommand("flotilla.pickReviewRepo");
      assert.equal(pickItems1.length, 2);
      const itemA1 = pickItems1.find((it) => itemText(it).includes(nameA));
      const itemB1 = pickItems1.find((it) => itemText(it).includes(nameB));
      assert.ok(itemA1, `expected ${nameA} in repo picker`);
      assert.ok(itemB1, `expected ${nameB} in repo picker`);
      assert.ok(itemText(itemA1).includes(repoA), itemText(itemA1));
      assert.ok(itemText(itemA1).includes("current"), itemText(itemA1));
      assert.equal(itemText(itemB1).includes("current"), false);
      assert.equal(comparisonDescription(view1.description), `${nameA} · main ↔ feat-a (tips) (1/2 viewed)`);

      // Switch to repoB -> description updates with repoB prefix and src/shared.ts is NOT viewed in repoB.
      harness1.quickPickQueue.push((items) => items.find((it) => itemText(it).includes(nameB)));
      await harness1.executeCommand("flotilla.pickReviewRepo");
      await waitFor(() => comparisonDescription(view1.description) === `${nameB} · main ↔ feat-b (tips) (0/1 viewed)`);

      const filesB = await view1.options.treeDataProvider.getChildren();
      assert.deepEqual(
        filesB.map((f) => f.relPath),
        ["src/shared.ts"],
      );
      const sharedFileB = filesB[0];
      assert.equal(sharedFileB.fingerprint, sharedFileA.fingerprint);
      const treeItemB = await view1.options.treeDataProvider.getTreeItem(sharedFileB);
      const keyB = treeItemB.id;
      assert.ok(keyB);
      assert.ok(keyB.includes(repoB));
      assert.notEqual(keyA, keyB);
      assert.equal(treeItemB.checkboxState, 0);

      // Mark src/shared.ts viewed in repoB as well -> both repo-scoped keys coexist.
      view1.fireCheckboxChange([[sharedFileB, 1]]);
      await waitFor(() => comparisonDescription(view1.description) === `${nameB} · main ↔ feat-b (tips) (1/1 viewed)`);
      const storedAfterB = sharedState.get<Record<string, string>>("flotilla.reviewViewed") ?? {};
      assert.equal(storedAfterB[keyA], sharedFileA.fingerprint);
      assert.equal(storedAfterB[keyB], sharedFileB.fingerprint);

      // Switching back to repoA preserves repoA's viewed state.
      harness1.quickPickQueue.push((items) => items.find((it) => itemText(it).includes(nameA)));
      await harness1.executeCommand("flotilla.pickReviewRepo");
      await waitFor(() => comparisonDescription(view1.description) === `${nameA} · main ↔ feat-a (tips) (1/2 viewed)`);

      // Switch to repoB and reactivate -> persisted selected repo and viewed state restore cleanly.
      harness1.quickPickQueue.push((items) => items.find((it) => itemText(it).includes(nameB)));
      await harness1.executeCommand("flotilla.pickReviewRepo");
      await waitFor(() => comparisonDescription(view1.description) === `${nameB} · main ↔ feat-b (tips) (1/1 viewed)`);

      await ext1.cleanup();
      ext1 = undefined;

      const harness2 = createMockHarness(backend.homeDir);
      harness2.setWorkspaceFolders([repoA, repoB]);
      ext2 = await activateExtension(harness2, sharedState);
      const view2 = harness2.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => comparisonDescription(view2.description) === `${nameB} · main ↔ feat-b (tips) (1/1 viewed)`);
    } finally {
      if (ext1) {
        await ext1.cleanup();
      }
      if (ext2) {
        await ext2.cleanup();
      }
      await backend.close();
    }
  });

  it("D3 (vscode-diff-branches): distinct repositories with identical comparison labels use the count header", async () => {
    const { repoRoot } = setupMultiStatusRepo();
    gitSync(repoRoot, ["checkout", "main"]);
    const parent = fs.mkdtempSync(path.join(os.tmpdir(), "flotilla-copy-"));
    tempGitDirs.push(parent);
    const copy = path.join(parent, path.basename(repoRoot));
    // Keep even the commit IDs identical so only the repository roots differ.
    fs.cpSync(repoRoot, copy, { recursive: true });

    const backend = await startBackend({
      alpha: makeSession({ dir: repoRoot }),
      beta: makeSession({ dir: copy }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot, copy]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");
      for (const root of [repoRoot, copy]) {
        harness.quickPickQueue.push((items) => items.find((item) => itemText(item).includes(root)));
        for (const branch of ["main", "feat"]) {
          harness.quickPickQueue.push((items) => items.find((item) => itemLabel(item) === branch));
        }
        await harness.executeCommand("flotilla.diffBranches");
        const [, , right] = harness.changesCalls.at(-1)!.resources.find(
          ([, , uri]) => uri && parseBaseUriQuery(uri.query)?.relPath === "src/app.ts",
        )!;
        assert.ok(right);
        assert.equal(parseBaseUriQuery(right.query)?.repoRoot, root);
        const content = await harness.contentProviders[0].provider.provideTextDocumentContent(right);
        harness.documents.set(right.toString(), makeDocument(right, "typescript", content.split("\n")));
        await harness.executeCommand("flotilla.addReviewComment", {
          text: root === repoRoot ? "first repo" : "second repo",
          thread: makeThread(right, new MockRange(1, 0, 1, 20)),
        });
      }
      await harness.executeCommand("flotilla.sendReviewComments");
      const sends = backend.requests.filter((r) => r.op === "send");
      assert.deepEqual(sends.map((r) => String(r.text).split("\n")[0]), ["Review comments (2):"]);
      assert.deepEqual(sends.map((r) => r.name), ["beta"]);
    } finally {
      await backend.close();
    }
  });

  it("D3 (vscode-diff-branches): drafts from mixed comparisons use the count header", async () => {
    const { repoRoot } = setupMultiStatusRepo();
    gitSync(repoRoot, ["branch", "other", "feat"]);
    const backend = await startBackend({ alpha: makeSession({ dir: repoRoot }) });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot]);
      await activateExtension(harness);
      const view = harness.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => comparisonDescription(view.description) === "main ↔ feat (tips) (0/6 viewed)");
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");
      for (const target of ["feat", "other"]) {
        for (const branch of ["main", target]) {
          harness.quickPickQueue.push((items) => items.find((item) => itemLabel(item) === branch));
        }
        await harness.executeCommand("flotilla.diffBranches");
        const files = await view.options.treeDataProvider.getChildren();
        const app = files.find((file) => file.relPath === "src/app.ts")!;
        harness.inputBoxQueue.push(() => target);
        await harness.executeCommand("flotilla.addResourceToReview", app);
      }
      await harness.executeCommand("flotilla.sendReviewComments");
      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      const text = String(sends[0].text);
      assert.match(text, /^Review comments \(2\):/);
      assert.ok(text.includes("main ↔ feat (tips)"));
      assert.ok(text.includes("main ↔ other (tips)"));
      assert.ok(text.includes("### `src/app.ts`"));
      assert.ok(text.includes("- feat"));
      assert.ok(text.includes("- other"));
    } finally {
      await backend.close();
    }
  });

  it("D3 (vscode-diff-branches): both pickers offer local topic/HEAD and exclude the symbolic remote HEAD", async () => {
    const repoRoot = makeTempGitRepo();
    gitSync(repoRoot, ["commit", "--allow-empty", "-m", "base"]);
    gitSync(repoRoot, ["branch", "topic/HEAD"]);
    gitSync(repoRoot, ["update-ref", "refs/remotes/origin/main", "main"]);
    gitSync(repoRoot, ["symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"]);

    const backend = await startBackend({ alpha: makeSession({ dir: repoRoot }) });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot]);
      await activateExtension(harness);
      await waitFor(() => comparisonDescription(harness.treeViews[0]?.description) === "main ↔ main (tips) (0/0 viewed)");

      const choices: string[][] = [];
      for (const branch of ["main", "topic/HEAD"]) {
        harness.quickPickQueue.push((items) => {
          choices.push(items.slice(1).map(itemLabel).sort());
          return items.find((item) => itemLabel(item) === branch);
        });
      }
      await harness.executeCommand("flotilla.diffBranches");
      const expected = ["main", "origin/main", "topic/HEAD"];
      assert.deepEqual(choices, [expected, expected]);
    } finally {
      await backend.close();
    }
  });

  it("D3 (vscode-diff-branches): diffBranches picks base and target branch, opens vscode.changes with flotilla-base URIs on both sides and (base ↔ target) titles, and preserves the draft’s original comparison after switching", async () => {
    const repoRoot = makeTempGitRepo("flotilla-diff-branches-");
    fs.mkdirSync(path.join(repoRoot, "src"), { recursive: true });
    fs.mkdirSync(path.join(repoRoot, "legacy"), { recursive: true });
    fs.writeFileSync(
      path.join(repoRoot, "src/app.ts"),
      "export const a = 1;\nexport const b = 2;\n",
    );
    fs.writeFileSync(path.join(repoRoot, "legacy/old.txt"), "old content\n");
    gitSync(repoRoot, ["add", "-A"]);
    gitSync(repoRoot, ["commit", "-m", "base commit"]);
    const mergeBase = gitSync(repoRoot, ["rev-parse", "HEAD"]);

    gitSync(repoRoot, ["checkout", "-b", "feature"]);
    fs.writeFileSync(
      path.join(repoRoot, "src/app.ts"),
      "export const a = 1;\nexport const b = 200;\nexport const c = 3;\n",
    );
    fs.writeFileSync(path.join(repoRoot, "src/new.ts"), "export const added = true;\n");
    fs.rmSync(path.join(repoRoot, "legacy/old.txt"));
    gitSync(repoRoot, ["add", "-A"]);
    gitSync(repoRoot, ["commit", "-m", "feature changes"]);
    const featureCommit = gitSync(repoRoot, ["rev-parse", "HEAD"]);

    // Switch back to main and advance main so mergeBase != tip of main.
    gitSync(repoRoot, ["checkout", "main"]);
    fs.writeFileSync(path.join(repoRoot, "main-only.txt"), "main only\n");
    gitSync(repoRoot, ["add", "-A"]);
    gitSync(repoRoot, ["commit", "-m", "advance main"]);

    const repoName = path.basename(repoRoot);
    const backend = await startBackend({
      alpha: makeSession({ dir: repoRoot }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.config["branchReview.diffMode"] = "mergeBase";
      harness.setWorkspaceFolders([repoRoot]);
      await activateExtension(harness);

      const view = harness.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");
      await waitFor(() => comparisonDescription(view.description) === "main → main (since split) (0/0 viewed)");

      // Pick base = "main", target = "feature".
      let baseItems: unknown[] = [];
      let targetItems: unknown[] = [];
      harness.quickPickQueue.push((items) => {
        baseItems = items;
        return items.find((it) => itemLabel(it) === "main");
      });
      harness.quickPickQueue.push((items) => {
        targetItems = items;
        return items.find((it) => itemLabel(it) === "feature");
      });

      await harness.executeCommand("flotilla.diffBranches");

      assert.equal(itemLabel(baseItems[0]), "HEAD");
      assert.ok(baseItems.some((it) => itemLabel(it) === "main"));
      assert.ok(baseItems.some((it) => itemLabel(it) === "feature"));
      assert.ok(itemLabel(targetItems[0]).includes("Working Tree"), itemLabel(targetItems[0]));
      assert.ok(targetItems.some((it) => itemLabel(it) === "feature"));

      assert.equal(comparisonDescription(view.description), "main → feature (since split) (0/3 viewed)");
      const files = await view.options.treeDataProvider.getChildren();
      assert.deepEqual(
        files.map((f) => f.relPath),
        ["legacy/old.txt", "src/app.ts", "src/new.ts"],
      );

      // vscode.changes immediately opens the comparison.
      assert.equal(harness.changesCalls.length, 1);
      const changes = harness.changesCalls[0];
      assert.equal(changes.title, "Branch Review: main → feature (since split)");
      assert.equal(changes.resources.length, 3);

      const byRel = new Map(
        files.map((f, idx) => [f.relPath, { file: f, triple: changes.resources[idx] }] as const),
      );

      // Modified file: both sides flotilla-base: with mergeBase and featureCommit.
      const [, appLeft, appRight] = byRel.get("src/app.ts")!.triple;
      assert.ok(appLeft && appRight);
      assert.equal(appLeft.scheme, "flotilla-base");
      assert.deepEqual(parseBaseUriQuery(appLeft.query), {
        repoRoot,
        ref: mergeBase,
        relPath: "src/app.ts",
        empty: false,
      });
      assert.equal(appRight.scheme, "flotilla-base");
      assert.deepEqual(parseBaseUriQuery(appRight.query), {
        repoRoot,
        ref: featureCommit,
        relPath: "src/app.ts",
        empty: false,
      });

      // D2: the addition has no original resource.
      const [, newLeft, newRight] = byRel.get("src/new.ts")!.triple;
      assert.equal(newLeft, undefined);
      assert.equal(newRight?.scheme, "flotilla-base");
      assert.deepEqual(parseBaseUriQuery(newRight.query), {
        repoRoot,
        ref: featureCommit,
        relPath: "src/new.ts",
        empty: false,
      });

      // D1: the deletion has no modified resource.
      const [, delLeft, delRight] = byRel.get("legacy/old.txt")!.triple;
      assert.equal(delLeft?.scheme, "flotilla-base");
      assert.deepEqual(parseBaseUriQuery(delLeft.query), {
        repoRoot,
        ref: mergeBase,
        relPath: "legacy/old.txt",
        empty: false,
      });
      assert.equal(delRight, undefined);

      // openBranchDiff uses flotilla-base: on both sides and "(main ↔ feature)" title.
      await harness.executeCommand("flotilla.openBranchDiff", byRel.get("src/app.ts")!.file);
      assert.equal(harness.diffCalls.length, 1);
      assert.equal(harness.diffCalls[0].left.scheme, "flotilla-base");
      assert.equal(harness.diffCalls[0].right.scheme, "flotilla-base");
      assert.match(harness.diffCalls[0].title ?? "", /src\/app\.ts.*main → feature \(since split\)/);

      // Content provider serves target branch content for the right-side flotilla-base URI.
      const contentProvider = harness.contentProviders[0].provider;
      const rightContent = await contentProvider.provideTextDocumentContent(appRight);
      assert.equal(
        rightContent,
        "export const a = 1;\nexport const b = 200;\nexport const c = 3;\n",
      );

      // Inline gutter review comment on the right-side flotilla-base pane decodes to repo file
      // and sends with "Review comments (<repo>: main → feature (since split)):" header.
      const rightDoc = makeDocument(appRight, "typescript", rightContent.trimEnd().split("\n"));
      harness.documents.set(appRight.toString(), rightDoc);
      const commentRanges =
        harness.commentControllers[0].commentingRangeProvider!.provideCommentingRanges(rightDoc);
      assert.equal(commentRanges.length, 1);
      assert.equal(commentRanges[0].start.line, 0);
      assert.equal(commentRanges[0].end.line, 2);

      const thread = makeThread(appRight, new MockRange(1, 0, 1, 21));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "avoid magic number",
        thread,
      });
      assert.equal(
        (await view.options.treeDataProvider.getTreeItem(byRel.get("src/app.ts")!.file)).description,
        "src · +2 -1 · 1 comment",
      );

      // Diffing identical branches shows the empty-diff info message without calling vscode.changes.
      harness.quickPickQueue.push((items) => items.find((it) => itemLabel(it) === "main"));
      harness.quickPickQueue.push((items) => items.find((it) => itemLabel(it) === "main"));
      await harness.executeCommand("flotilla.diffBranches");
      assert.equal(harness.changesCalls.length, 1);
      assert.ok(
        harness.infoMessages.includes("Flotilla: No changes between main and main."),
        `expected empty-diff message, got: ${JSON.stringify(harness.infoMessages)}`,
      );
      assert.equal(comparisonDescription(view.description), "main → main (since split) (0/0 viewed)");

      await harness.executeCommand("flotilla.sendReviewComments");
      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      assert.equal(sends[0].name, "alpha");
      assertReviewHeader(sends[0].text, repoName, "main → feature (since split)");
      assert.equal(
        reviewBody(sends[0].text),
        [
          "### `src/app.ts`",
          "- **L2**: avoid magic number",
          "  ```typescript",
          "  export const b = 200;",
          "  ```",
        ].join("\n"),
      );
    } finally {
      await backend.close();
    }
  });
});

const ask = {
  kind: "ask_user", id: "q1", session: "alpha", ts: "2026-12-16T12:00:40.000Z",
  question: "Which option?", options: [] as string[], multi: false,
};
const permission = {
  kind: "permission", id: "p1", session: "beta", ts: "2026-12-16T12:00:05.000Z",
  question: "Guardrail: review required\nAllow this operation?", options: ["Allow", "Deny"],
  prompt: "opaque-token", tool: "run_command",
};

function choose(pattern: RegExp): QuickPickHandler {
  return (items) => {
    const found = items.find((item) => pattern.test(itemText(item)));
    assert.ok(found, `Missing ${pattern} in ${items.map(itemText).join(" | ")}`);
    return found;
  };
}

async function pin(h: MockHarness, name: string) {
  h.quickPickQueue.push(choose(new RegExp(name)));
  await h.executeCommand("flotilla.switchSession");
  assert.ok(h.statusBarItems[0].text.includes(name));
}

describe("VS Code polish: session menu and waiting", () => {
  let backend: FakeFlotillaBackend;
  let h: MockHarness;
  async function setup() {
    backend = await startBackend({
      alpha: makeSession({ dir: "/w/a" }), beta: makeSession({ dir: "/w/b", parent: "parent" }),
    });
    h = createMockHarness(backend.homeDir);
    h.config.notifyQuestions = "off";
    h.setWorkspaceFolders(["/w/a"]);
    await activateExtension(h);
    await waitFor(() => h.statusBarItems[0]?.text.includes("alpha"));
    // The status bar renders before the activation poll finishes.
    await h.executeCommand("flotilla.refresh");
  }
  afterEach(async () => { await backend.close(); });

  it("D17/D23: open the pinned worktree from palette and status menu", async () => {
    await setup();
    await pin(h, "beta");
    await h.executeCommand("flotilla.openSessionInNewWindow");
    h.quickPickQueue.push(choose(/Open Session in New Window/i));
    await h.executeCommand("flotilla.showMenu");
    const open = { command: "vscode.openFolder", args: [MockUri.file("/w/b"), { forceNewWindow: true }] };
    assert.deepEqual(h.external, [open, open]);
    backend.sessions.beta.dir = "";
    await h.executeCommand("flotilla.refresh");
    await h.executeCommand("flotilla.openSessionInNewWindow");
    assert.deepEqual(h.external, [open, open]);
    assert.equal(h.warningMessages.at(-1), "Flotilla: No session directory.");
  });

  it("D17: cancel or select a session among equally ranked worktrees", async () => {
    await setup();
    backend.sessions.beta.dir = "/w/a";
    await h.executeCommand("flotilla.refresh");
    h.quickPickQueue.push(() => undefined, choose(/beta/));
    await h.executeCommand("flotilla.openSessionInNewWindow");
    assert.deepEqual(h.external, []);
    await h.executeCommand("flotilla.openSessionInNewWindow");
    assert.equal(h.quickPickQueue.length, 0);
    assert.deepEqual(h.external, [{ command: "vscode.openFolder", args: [MockUri.file("/w/a"), { forceNewWindow: true }] }]);
  });

  it("D18/D20: permission first by seconds, full guardrail prompt, no implicit answer", async () => {
    await setup();
    await pin(h, "alpha");
    backend.waiting = [permission, ask];
    let displayed = "";
    let labels: string[] = [];
    h.quickPickQueue.push((items, opts) => {
      displayed = [opts?.title, opts?.placeHolder, ...items.map(itemText)].join(" ");
      labels = items.map(itemLabel);
    });
    await h.executeCommand("flotilla.nextWaiting");
    assert.deepEqual(labels, permission.options);
    for (const part of ["beta", permission.tool, ...permission.question.split("\n")]) {
      assert.ok(displayed.includes(part), displayed);
    }
    assert.deepEqual(backend.requests.filter(r => String(r.op).startsWith("answer")), []);
    backend.waiting = [];
    await h.executeCommand("flotilla.nextWaiting");
    assert.equal(h.infoMessages.at(-1), "Flotilla: No open questions.");
  });

  it("D19: refetch and answer ask_user directly, preserving tie order and the existing answer formats", async () => {
    await setup();
    const first = { ...ask, ts: "2026-12-16T12:00:01.000Z" };
    backend.waiting = [first, permission];
    h.inputBoxQueue.push(() => "  free text  ");
    await h.executeCommand("flotilla.nextWaiting");
    const options = ["Red", "Blue"];
    backend.waiting = [{ ...first, id: "q2", options, ts: permission.ts }, permission];
    h.quickPickQueue.push(choose(/Blue/));
    await h.executeCommand("flotilla.nextWaiting");
    backend.waiting = [{ ...first, id: "q3", options }];
    h.quickPickQueue.push(choose(/Custom answer/));
    h.inputBoxQueue.push(() => "custom");
    await h.executeCommand("flotilla.nextWaiting");
    backend.waiting = [{ ...first, id: "q4", multi: true, options }];
    h.quickPickQueue.push((items) => [items[0], items[1]]);
    await h.executeCommand("flotilla.nextWaiting");
    assert.deepEqual(backend.requests.filter(r => String(r.op).startsWith("answer")), [
      { op: "answer", id: "q1", answer: "free text" },
      { op: "answer", id: "q2", answer: "2" },
      { op: "answer", id: "q3", answer: "custom" },
      { op: "answer", id: "q4", answer: options },
    ]);
  });

  it("D20/D21: menu with no polled questions, matched first, exact permission labels and refusal", async () => {
    await setup();
    await pin(h, "alpha");
    backend.waiting = [permission, ask];
    let listed: string[] = [];
    h.quickPickQueue.push(choose(/answer.*question/i), (items) => {
      listed = items.map(itemText);
      return items[1];
    }, choose(/^Deny/));
    await h.executeCommand("flotilla.showMenu");
    assert.equal(listed.length, 2);
    assert.match(listed[0], /alpha/);
    assert.match(listed[1], /beta/);
    const payload = {
      op: "answer_permission", name: "beta", id: "p1", ts: permission.ts, prompt: permission.prompt, answer: "Deny",
    };
    const answers = () => backend.requests.filter(r => String(r.op).startsWith("answer"));
    assert.deepEqual(answers(), [payload]);
    backend.waiting = [ask, { ...permission, ts: null, options: ["Allow once", "Reject once"] }];
    backend.permissionReply = { code: 2, message: "refused: no open permission p1" };
    const before = h.infoMessages.length;
    h.quickPickQueue.push(choose(/beta/), choose(/^Reject once/));
    await h.executeCommand("flotilla.answerQuestion");
    assert.deepEqual(answers(), [payload, { ...payload, ts: null, answer: "Reject once" }]);
    assert.equal(h.infoMessages.length, before);
    assert.match(h.errorMessages.join(" "), /no open permission p1/);
  });

  it("D20: allow a guardrail prompt through Next Waiting", async () => {
    await setup();
    backend.waiting = [permission];
    h.quickPickQueue.push(choose(/^Allow/));
    await h.executeCommand("flotilla.nextWaiting");
    assert.deepEqual(backend.requests.filter(r => r.op === "answer_permission"), [{
      op: "answer_permission", name: "beta", id: "p1", ts: permission.ts, prompt: permission.prompt, answer: "Allow",
    }]);
  });

  it("D24: route the older native form to its parent session page regardless of pin", async () => {
    await setup();
    await pin(h, "alpha");
    backend.waiting = [{ kind: "native_question", session: "beta", id: "n1", ts: "2026-12-16T12:00:00.000Z" }, permission, ask];
    await h.executeCommand("flotilla.nextWaiting");
    assert.deepEqual(h.openedUrls, [`${h.config.boardUrl}/sessions/parent/agents/beta`]);
    assert.deepEqual(backend.requests.filter(r => String(r.op).startsWith("answer")), []);
  });
});

function reviewRepo() {
  const root = makeTempGitRepo();
  const git = (...args: string[]) => gitSync(root, args);
  fs.mkdirSync(path.join(root, "src/lib"), { recursive: true });
  for (const file of ["README.md", "src/x.ts", "src/lib/y.ts", "gone.ts", "old.ts"]) {
    fs.writeFileSync(path.join(root, file), `base ${file}\n`);
  }
  git("add", ".");
  git("commit", "-qm", "base");
  git("checkout", "-qb", "release");
  git("mv", "old.ts", "renamed.ts");
  git("rm", "gone.ts");
  fs.writeFileSync(path.join(root, "new.ts"), "release only\n");
  fs.writeFileSync(path.join(root, "src/x.ts"), "release\n");
  git("add", ".");
  git("commit", "-qm", "release");
  git("checkout", "-qb", "topic", "main");
  for (const file of ["README.md", "src/x.ts", "src/lib/y.ts"]) {
    fs.writeFileSync(path.join(root, file), "one\ntwo\nthree\n");
  }
  git("commit", "-qam", "topic");
  return root;
}

function gitFixture(root: string) {
  const changed = new MockEventEmitter<void>();
  const repo = () => ({ rootUri: MockUri.file(root), state: { onDidChange: changed.event } });
  const opened = new MockEventEmitter<ReturnType<typeof repo>>();
  const closed = new MockEventEmitter<ReturnType<typeof repo>>();
  const api = { repositories: [repo()], onDidOpenRepository: opened.event, onDidCloseRepository: closed.event };
  const exports = { getAPI: (version: number) => { assert.equal(version, 1); return api; } };
  const extension = {
    isActive: false, exports,
    async activate() { this.isActive = true; return exports; },
  };
  return {
    extension, changed, opened, closed, api, repo,
    extensions: { getExtension: (id: string) => id === "vscode.git" ? extension : undefined },
  };
}

describe("VS Code polish: Branch Review", () => {
  let a: string, b: string, h: MockHarness, backend: FakeFlotillaBackend, state: MockWorkspaceState;
  let ext: Awaited<ReturnType<typeof activateExtension>>;
  let view: MockTreeView<ChangedFile>;
  let tree: MockTreeDataProvider<ChangedFile>;
  let gitEvents: ReturnType<typeof gitFixture>;
  const git = (...args: string[]) => gitSync(b, args);
  const local = (file: string) => MockUri.file(path.join(b, file));
  const x = "src/x.ts";
  const y = "src/lib/y.ts";
  const paths = async () => (await tree.getChildren()).map(f => f.relPath);
  const sendRequests = () => backend.requests.filter(r => r.op === "send");
  const run = (name: string, ...args: unknown[]) => h.executeCommand("flotilla." + name, ...args);

  function focus(uri: MockUri) {
    const doc = makeDocument(uri, "typescript", ["one", "two", "three", "four", "five"]);
    h.documents.set(uri.toString(), doc);
    const editor = makeEditor(doc, new MockSelection(new MockPosition(2, 0), new MockPosition(2, 5)));
    h.setActiveEditor(editor);
    h.setVisibleEditors([editor]);
    return editor;
  }

  async function activate(folders = [a, b], useGit = true) {
    h = createMockHarness(backend.homeDir);
    h.setWorkspaceFolders(folders);
    focus(MockUri.file(path.join(a, x)));
    if (useGit) h.vscode.extensions = gitEvents.extensions;
    ext = await activateExtension(h, state);
    view = h.treeViews[0] as MockTreeView<ChangedFile>;
    tree = view.options.treeDataProvider;
    await waitFor(() => Boolean(view.description) && h.statusBarItems[0]?.text.includes("alpha"));
  }

  async function select(root: string) {
    h.quickPickQueue.push(items => items.find(i => itemText(i).includes(root)));
    await run("pickReviewRepo");
    await waitFor(() => Boolean(view.description?.includes(path.basename(root))));
  }

  async function setup(useGit = true) {
    a = reviewRepo();
    b = reviewRepo();
    state = createMockWorkspaceState();
    backend = await startBackend({ alpha: makeSession({ dir: a }), beta: makeSession({ dir: b }) });
    gitEvents = gitFixture(b);
    gitEvents.api.repositories.unshift({ rootUri: MockUri.file(a), state: { onDidChange: new MockEventEmitter<void>().event } });
    await activate([a, b], useGit);
    await select(b);
    assert.deepEqual(await paths(), ["README.md", y, x]);
  }

  afterEach(async () => { await backend.close(); });

  async function compare(target = "release", base = "main") {
    const root = view.description?.startsWith(path.basename(a)) ? a : b;
    h.quickPickQueue.push(items => items.find(i => itemText(i).includes(root)));
    h.quickPickQueue.push(items => items.find(i => itemLabel(i) === base),
      items => items.find(i => itemLabel(i).includes(target)));
    await run("diffBranches");
    assert.equal(h.quickPickQueue.length, 0);
  }

  async function file(rel: string) {
    const entry = (await tree.getChildren()).find(f => f.relPath === rel);
    assert.ok(entry, rel);
    return entry;
  }

  it("D1/D2: activate Git and coalesce state events and saves, unchecking only the changed file", async (t) => {
    await setup();
    assert.equal(gitEvents.extension.isActive, true);
    assert.equal(gitEvents.changed.size, 1);
    view.fireCheckboxChange([[await file(x), 1], [await file(y), 1]]);
    await waitFor(() => Boolean(view.description?.includes("2/3 viewed")));
    fs.appendFileSync(local(x).fsPath, "four\n");
    const count = view.changeCount;
    t.mock.timers.enable({ apis: ["setTimeout"] });
    gitEvents.changed.fire();
    t.mock.timers.tick(100);
    gitEvents.changed.fire();
    t.mock.timers.tick(100);
    h.fireDidSaveTextDocument(makeDocument(local(y), "typescript", []));
    t.mock.timers.tick(299);
    assert.equal(view.changeCount, count);
    t.mock.timers.tick(1);
    t.mock.timers.reset();
    await waitFor(() => Boolean(view.description?.includes("1/3 viewed")));
    assert.equal(view.changeCount, count + 1);
    assert.equal((await tree.getTreeItem(await file(x))).checkboxState, 0);
    assert.equal((await tree.getTreeItem(await file(y))).checkboxState, 1);
    assert.equal((await file(x)).added, 4);
  });

  it("D2/D3: subscribe by root across wrapper changes, refresh on Git alone and unsubscribe on disposal", async () => {
    await setup();
    const { opened, closed, changed, repo } = gitEvents;
    assert.equal(changed.size, 1);
    closed.fire(repo());
    assert.equal(changed.size, 0);
    opened.fire(repo());
    opened.fire(repo());
    assert.equal(changed.size, 1);
    git("checkout", "-qb", "next");
    fs.writeFileSync(local("added.ts").fsPath, "added\n");
    changed.fire();
    await waitFor(() => Boolean(comparisonDescription(view.description)?.includes("main ↔ next (tips) (0/4 viewed)")));
    const automatic = await paths();
    assert.deepEqual(automatic, ["README.md", "added.ts", y, x]);
    git("add", ".");
    git("commit", "-qm", "add");
    const previous = view.changeCount;
    changed.fire();
    await waitFor(() => view.changeCount > previous);
    assert.equal((await file("added.ts")).status, "A");
    await run("refreshBranchReview");
    assert.deepEqual(await paths(), automatic);
    changed.fire();
    await ext.cleanup();
    assert.deepEqual([opened.size, closed.size, changed.size], [0, 0, 0]);
  });

  it("D2: without Git API a save and manual refresh still load worktree edits", async () => {
    await setup(false);
    const before = view.changeCount;
    fs.appendFileSync(local(x).fsPath, "four\n");
    h.fireDidSaveTextDocument(makeDocument(local(x), "typescript", []));
    await waitFor(() => (view.description ?? "").includes("0/3 viewed") && view.changeCount > before);
    assert.equal((await file(x)).added, 4);
    fs.appendFileSync(local(x).fsPath, "five\n");
    await run("refreshBranchReview");
    assert.equal((await file(x)).added, 5);
  });

  it("D3/D4: cancel a pending refresh for explicit targets and restore working-tree refresh", async () => {
    await setup();
    const save = () => h.fireDidSaveTextDocument(makeDocument(local(x), "typescript", []));
    save();
    await compare();
    const count = view.changeCount;
    save();
    gitEvents.changed.fire();
    await new Promise(resolve => setTimeout(resolve, 450));
    assert.equal(view.changeCount, count);
    await ext.cleanup();
    await activate();
    assert.equal(comparisonDescription(view.description), `${path.basename(b)} · main ↔ release (tips) (0/4 viewed)`);
    assert.equal(state.get("flotilla.reviewTargetBranch"), "release");
    await compare("Working Tree");
    assert.equal(state.get("flotilla.reviewTargetBranch"), undefined);
    fs.writeFileSync(local("extra").fsPath, "untracked");
    gitEvents.changed.fire();
    await waitFor(() => Boolean(comparisonDescription(view.description)?.includes("main ↔ topic (tips) (0/4 viewed)")));
    await compare();
    await select(a);
    assert.equal(state.get("flotilla.reviewTargetBranch"), undefined);
    assert.ok(view.description?.includes("main ↔ topic (tips)"));
  });

  it("D5: a transient Git read failure preserves the explicit target until a successful enumeration", async () => {
    await setup();
    await compare();
    const config = local(".git/config").fsPath;
    const valid = fs.readFileSync(config);
    try {
      fs.appendFileSync(config, "[invalid\n");
      await run("refreshBranchReview");
      assert.equal(state.get("flotilla.reviewTargetBranch"), "release");
    } finally {
      fs.writeFileSync(config, valid);
    }
    await run("refreshBranchReview");
    assert.equal(comparisonDescription(view.description), `${path.basename(b)} · main ↔ release (tips) (0/4 viewed)`);
  });

  it("D5: retain a missing repo's target without applying it to fallback and clear a deleted branch", async () => {
    await setup();
    await compare();
    await ext.cleanup();
    await activate([a], false);
    assert.equal(comparisonDescription(view.description), "main ↔ topic (tips) (0/3 viewed)");
    assert.equal(state.get("flotilla.reviewTargetBranch"), "release");
    await ext.cleanup();
    git("branch", "-D", "release");
    await activate();
    assert.equal(comparisonDescription(view.description), `${path.basename(b)} · main ↔ topic (tips) (0/3 viewed)`);
    assert.equal(state.get("flotilla.reviewTargetBranch"), undefined);
  });

  it("D6/D7: reload the active single rename from the old pane, then the original multi tab", async () => {
    await setup();
    await compare();
    const multi = h.group.activeTab!;
    await run("openBranchDiff", await file("renamed.ts"));
    focus(h.diffCalls[0].left);
    git("checkout", "-q", "release");
    git("commit", "--allow-empty", "-qm", "advance");
    const release = git("rev-parse", "HEAD");
    await run("reloadBranchDiff");
    assert.equal(h.diffCalls.length, 2);
    assert.equal(h.changesCalls.length, 1);
    assert.equal(parseBaseUriQuery(h.diffCalls[1].left.query)?.relPath, "old.ts");
    assert.equal(parseBaseUriQuery(h.diffCalls[1].right.query)?.ref, release);
    h.group.activeTab = multi;
    focus(h.changesCalls[0].resources[0][1]!);
    await run("reloadBranchDiff");
    assert.equal(h.diffCalls.length, 2);
    assert.equal(h.changesCalls.length, 2);
    const triples = h.changesCalls[1].resources;
    assert.deepEqual(triples.map(([uri]) => path.relative(b, uri.fsPath)), ["gone.ts", "new.ts", "renamed.ts", x]);
    assert.equal(triples[0][2], undefined);
    assert.equal(triples[1][1], undefined);
    assert.equal(parseBaseUriQuery(triples[2][1]!.query)?.relPath, "old.ts");
    for (const [, , right] of triples.slice(1)) assert.equal(parseBaseUriQuery(right!.query)?.ref, release);
  });

  it("D6: reload both fresh commits from the target pane", async () => {
    await setup();
    await compare();
    await run("openBranchDiff", await file(x));
    focus(h.diffCalls[0].right);
    git("checkout", "-q", "release");
    git("branch", "-f", "main", "HEAD");
    fs.appendFileSync(local(x).fsPath, "next\n");
    git("commit", "-qam", "new target");
    await run("reloadBranchDiff");
    assert.deepEqual(await paths(), [x]);
    assert.equal(h.diffCalls.length, 2);
    for (const [uri, branch] of [[h.diffCalls[1].left, "main"], [h.diffCalls[1].right, "release"]] as const) {
      assert.deepEqual(parseBaseUriQuery(uri.query), { repoRoot: b, relPath: x, ref: git("rev-parse", branch), empty: false });
    }
  });

  for (const metadata of [false, true]) {
    it(`D7/D8: reload changed and empty multi comparison via ${metadata ? "textDiffs" : "stable tab"}`, async () => {
      await setup();
      await run("openAllBranchDiffs");
      const resources = h.changesCalls[0].resources;
      focus(resources[1][2]!);
      if (metadata) {
        class MultiDiffInput {
          readonly textDiffs = resources.map(([, left, right]) => new TextDiffInput(left!, right!));
        }
        h.vscode.TabInputTextMultiDiff = MultiDiffInput;
        const input = new MultiDiffInput();
        h.group.activeTab = { label: h.group.activeTab!.label, input };
        h.group.tabs = [h.group.activeTab];
      }
      git("restore", "--source=main", y);
      fs.writeFileSync(local("src/z.ts").fsPath, "new\n");
      await run("reloadBranchDiff");
      assert.deepEqual(await paths(), ["README.md", x, "src/z.ts"]);
      assert.equal(h.diffCalls.length, 0);
      assert.equal(h.changesCalls.length, 2);
      assert.deepEqual(h.changesCalls[1].resources.map(([, , right]) => right), [local("README.md"), local(x), local("src/z.ts")]);
      git("restore", "--source=main", ".");
      fs.rmSync(local("src/z.ts").fsPath);
      await run("reloadBranchDiff");
      assert.equal(h.changesCalls.length, 2);
      assert.equal(h.infoMessages.at(-1), "Flotilla: No changes vs main.");
    });
  }

  it("D8: unknown tabs and unrelated diffs stay intact, missing single file drops from the tree", async () => {
    await setup();
    await run("openBranchDiff", await file(x));
    const single = h.group.activeTab!;
    focus(h.diffCalls[0].right);
    for (const input of [undefined, new TextDiffInput(local("README.md"), local(x))]) {
      h.group.activeTab = { label: single.label, input };
      await run("reloadBranchDiff");
      assert.equal(h.diffCalls.length, 1);
      assert.equal(h.changesCalls.length, 0);
    }
    h.group.activeTab = single;
    await run("reloadBranchDiff");
    assert.equal(h.diffCalls.length, 2);
    assert.deepEqual(h.diffCalls[1].right, local(x));
    git("restore", "--source=main", x);
    await run("reloadBranchDiff");
    assert.deepEqual(await paths(), ["README.md", y]);
    assert.equal(h.diffCalls.length, 2);
  });

  it("D8: disposing during reload prevents a late diff from opening", async () => {
    await setup();
    await run("openBranchDiff", await file(x));
    const pending = run("reloadBranchDiff");
    await ext.cleanup();
    await pending;
    assert.equal(h.diffCalls.length, 1);
  });

  it("D8: a repository switch during reload cannot reopen the old comparison", async () => {
    await setup();
    await run("openBranchDiff", await file(x));
    let chooseRepo!: () => void;
    h.quickPickQueue.push(items => new Promise(resolve => {
      chooseRepo = () => resolve(items.find(item => itemText(item).includes(a)));
    }));
    const switching = run("pickReviewRepo");
    await waitFor(() => Boolean(chooseRepo));
    const pending = run("reloadBranchDiff");
    chooseRepo();
    await Promise.all([pending, switching]);
    assert.equal(h.diffCalls.length, 1);
    assert.equal(comparisonDescription(view.description), `${path.basename(a)} · main ↔ topic (tips) (0/3 viewed)`);
  });

  it("D9: grouping persists, directories expand and every file retains its action, Viewed and count", async () => {
    await setup();
    view.fireCheckboxChange([[await file(y), 1]]);
    await waitFor(() => Boolean(view.description?.includes("1/3 viewed")));
    await run("toggleReviewGrouping");
    assert.equal(state.get("flotilla.reviewGroupByFolder"), true);
    for (const restore of [false, true]) {
      if (restore) {
        await ext.cleanup();
        await activate();
      }
      const children = async (parent?: ChangedFile) => {
        const nodes = await tree.getChildren(parent);
        const items = await Promise.all(nodes.map(n => tree.getTreeItem(n)));
        assert.equal(new Set(items.map(item => item.label)).size, nodes.length);
        return new Map(items.map((item, i) => [item.label, { item, node: nodes[i] }]));
      };
      const root = await children();
      assert.deepEqual([...root.keys()].sort(), ["README.md", "src"]);
      const src = await children(root.get("src")!.node);
      assert.deepEqual([...src.keys()].sort(), ["lib", "x.ts"]);
      const lib = await children(src.get("lib")!.node);
      assert.deepEqual([...lib.keys()], ["y.ts"]);
      for (const dir of [root.get("src")!, src.get("lib")!]) {
        assert.ok([1, 2].includes(dir.item.collapsibleState!));
        assert.equal(dir.item.checkboxState, undefined);
        assert.equal(dir.item.command, undefined);
      }
      for (const leaf of [root.get("README.md")!, src.get("x.ts")!, lib.get("y.ts")!]) {
        assert.equal(leaf.item.checkboxState, leaf.node.relPath === y ? 1 : 0);
        assert.equal(leaf.item.command?.command, "flotilla.openBranchDiff");
        assert.deepEqual(leaf.item.command?.arguments, [leaf.node]);
      }
      if (!restore) await add(lib.get("y.ts")!.node, "grouped");
      else assert.match(String(lib.get("y.ts")!.item.description), /1 comment/);
    }
    await run("toggleReviewGrouping");
    assert.equal(state.get("flotilla.reviewGroupByFolder"), false);
    assert.deepEqual(await paths(), ["README.md", y, x]);
    assert.match(String((await tree.getTreeItem(await file(y))).description), /1 comment/);
  });

  async function add(resource: ChangedFile | MockUri, body: string) {
    h.inputBoxQueue.push(() => body);
    await run("addResourceToReview", resource);
    assert.equal(h.inputBoxQueue.length, 0);
  }

  async function inspect(body?: string, action?: string) {
    let list: string[] = [];
    h.quickPickQueue.push(items => {
      list = items.map(itemText);
      if (body) return choose(new RegExp(body))(items);
    });
    if (action) h.quickPickQueue.push(choose(new RegExp(action, "i")));
    await run("manageReviewComments");
    assert.equal(h.quickPickQueue.length, 0);
    return list;
  }

  async function drafts() {
    const editor = focus(local(x));
    const thread = makeThread(local(x), editor.selection);
    await run("addReviewComment", { thread, text: "inline feedback" });
    await add(await file(x), "first");
    await add(local("src"), "folder feedback");
    return thread;
  }

  it("D10: restore deleted and target-only drafts with usable original comparison URIs", async () => {
    await setup();
    fs.rmSync(local("gone.ts").fsPath);
    await compare();
    for (const rel of ["gone.ts", "new.ts"]) {
      assert.equal(fs.existsSync(local(rel).fsPath), false);
      await add(await file(rel), "review " + rel);
    }
    await compare("Working Tree");
    await ext.cleanup();
    await activate();
    for (const [rel, branch, expected] of [["gone.ts", "main", "base gone.ts\n"], ["new.ts", "release", "release only\n"]]) {
      await inspect("review " + rel, "Jump");
      const uri = h.shown.at(-1)!.uri;
      assert.equal(uri.scheme, "flotilla-base");
      assert.deepEqual(parseBaseUriQuery(uri.query), { repoRoot: b, ref: git("rev-parse", branch), relPath: rel, empty: false });
      assert.equal(await h.contentProviders[0].provider.provideTextDocumentContent(uri), expected);
    }
    await run("sendReviewComments");
    assertReviewHeader(sendRequests()[0].text, path.basename(b), "main ↔ release (tips)");
  });

  it("D11/D23: manage visible, hidden and restored drafts, jump to live lines and reveal folders", async () => {
    await setup();
    await run("manageReviewComments");
    assert.equal(h.infoMessages.at(-1), "Flotilla: No draft review comments to send.");
    const thread = await drafts();
    await inspect("inline feedback", "Jump");
    assert.deepEqual(h.shown.at(-1)?.uri, local(x));
    assert.equal(h.shown.at(-1)?.selection?.start.line, 2);
    thread.range = new MockRange(4, 0, 4, 4);
    await inspect("inline feedback", "Jump");
    assert.equal(h.shown.at(-1)?.selection?.start.line, 4);
    await run("toggleReviewComments");
    for (const restore of [false, true]) {
      if (restore) {
        await ext.cleanup();
        await activate();
      }
      const list = await inspect();
      assert.equal(list.length, 3);
      assert.ok(list.some(s => s.includes(x) && s.includes("inline feedback") && /3|5/.test(s)));
      assert.ok(list.some(s => s.includes(x) && s.includes("first") && /file/i.test(s)));
      assert.ok(list.some(s => s.includes("src") && s.includes("folder feedback") && /src\/|folder/i.test(s)));
    }
    h.quickPickQueue.push(choose(/manage review comments/i), choose(/folder feedback/), choose(/Jump/i));
    await run("showMenu");
    assert.deepEqual(h.external, [{ command: "revealInExplorer", args: [local("src")] }]);
  });

  it("D12: edit only the body, preserve cancelled edits and delete just the chosen folder", async () => {
    await setup();
    const thread = await drafts();
    const editor = focus(local(x));
    const decoration = h.decorationTypes[0];
    for (const input of [undefined, "  ", "second"]) {
      h.inputBoxQueue.push(() => input);
      await inspect("first", "Edit");
      assert.equal(h.inputBoxQueue.length, 0);
    }
    h.inputBoxQueue.push(() => "updated inline");
    await inspect("inline feedback", "Edit");
    assertMarkdownBody(thread.comments[0], "updated inline");
    assert.deepEqual(editorHighlightTuples(editor, decoration), [[2, 0, 2, 5]]);
    await inspect("folder feedback", "Delete");
    await ext.cleanup();
    await activate();
    const list = await inspect();
    assert.equal(list.length, 2);
    assert.ok(list.some(s => s.includes(x) && s.includes("second")));
    assert.ok(list.some(s => s.includes(x) && s.includes("updated inline")));
    const [restored] = h.commentControllers[0].threads.filter(t => !t.disposed);
    assertMarkdownBody(restored.comments[0], "updated inline");
    assert.match(String((await tree.getTreeItem(await file(x))).description), /2 comments/);
    const visible = focus(local(x));
    await inspect("updated inline", "Delete");
    assert.deepEqual(editorHighlightTuples(visible, h.decorationTypes[0]), []);
    assert.equal(restored.disposed, true);
    assert.match(String((await tree.getTreeItem(await file(x))).description), /1 comment/);
  });

  it("D13: preserve all drafts on cancellation and refusal, send only the folder on retry", async () => {
    await setup();
    await drafts();
    h.quickPickQueue.push(choose(/folder feedback/), () => undefined);
    await run("manageReviewComments");
    assert.deepEqual(sendRequests(), []);
    backend.sendReply = () => ({ code: 2, message: "refused" });
    await inspect("folder feedback", "Send");
    assert.equal((await inspect()).length, 3);
    backend.sendReply = () => ({ code: 0, message: "queued" });
    await inspect("folder feedback", "Send");
    assert.deepEqual(sendRequests().map(r => r.name), ["beta", "beta"]);
    for (const { text } of sendRequests()) {
      assertReviewHeader(text, path.basename(b), "main ↔ topic (tips)");
      assert.equal(reviewBody(text), "### `src/`\n- folder feedback");
    }
    const remaining = await inspect();
    const remainingDrafts = remaining.filter(s => !s.includes("[Sent]"));
    assert.equal(remainingDrafts.length, 2);
    assert.ok(remainingDrafts.every(s => s.includes(x)));
  });

  it("D13: inspector send and overlapping Send All never queue the same draft twice", async () => {
    await setup();
    await drafts();
    let release!: () => void;
    const pending = new Promise<void>(resolve => { release = resolve; });
    backend.beforeReply = req => req.op === "send" ? pending : undefined;
    assert.ok(h.commands.has("flotilla.manageReviewComments"), "Manage Review Comments must be registered");
    const sending = inspect("inline feedback", "Send");
    try {
      await waitFor(() => sendRequests().length === 1);
      const all = run("sendReviewComments");
      release();
      await Promise.all([sending, all]);
      assert.equal(sendRequests().map(r => r.text).join("\n").split("inline feedback").length - 1, 1);
    } finally {
      release();
      await sending;
    }
  });

  it("D14: counts use the full comparison including repo, base and target commit", async () => {
    await setup();
    await select(a);
    await compare();
    await add(await file(x), "other repo");
    await select(b);
    git("branch", "alternate", "main");
    await compare("release", "alternate");
    await add(await file(x), "other base");
    await compare();
    await add(await file(x), "old release");
    git("checkout", "-q", "release");
    git("commit", "--allow-empty", "-qm", "advance release");
    git("checkout", "-q", "topic");
    await run("refreshBranchReview");
    await add(await file(x), "current one");
    await add(await file(x), "current two");
    await add(local("src"), "directory");
    const item = await tree.getTreeItem(await file(x));
    assert.match(String(item.description), /\b2 comments\b/);
    assert.ok(item.tooltip instanceof MockMarkdownString);
    assert.match(item.tooltip.value, /\b2 pending comments\b/);
    assert.equal((await inspect()).length, 6);
  });

  it("D15: review sends follow b despite a or no editor, and an explicit pin wins", async () => {
    await setup();
    for (const editor of ["a", "none", "pinned"]) {
      if (editor === "none") h.setActiveEditor(undefined);
      if (editor === "pinned") await pin(h, "alpha");
      await add(await file(x), editor);
      await run("sendReviewComments");
    }
    assert.deepEqual(sendRequests().map(r => r.name), ["beta", "beta", "alpha"]);
  });

  it("D15: single send follows the draft while ordinary editor sends still follow a", async () => {
    await setup();
    const thread = await drafts();
    const editor = focus(MockUri.file(path.join(a, x)));
    await run("sendSingleReviewComment", thread.comments[0]);
    h.inputBoxQueue.push(() => "note");
    await run("sendSelection");
    const uri = editor.document.uri;
    h.diagnostics.set(uri.toString(), [{ range: editor.selection, severity: 0, message: "Unused variable" }]);
    await run("sendDiagnostic", uri);
    assert.deepEqual(sendRequests().map(r => r.name), ["beta", "alpha", "alpha"]);
  });

  it("D16: prefix only context-bearing selections, even after switching comparisons", async () => {
    await setup();
    await compare();
    await run("openBranchDiff", await file(x));
    const uri = h.diffCalls[0].right;
    await compare("Working Tree");
    const legacy = MockUri.from(buildBaseUriComponents({ repoRoot: b, ref: git("rev-parse", "release"), relPath: x }));
    for (const pane of [uri, legacy, local(x)]) {
      if (pane.scheme === "file") {
        // The same file in the all-changes tab is a review pane. Open its ordinary editor.
        const ordinaryTab = { input: undefined, label: path.basename(x) };
        h.group.tabs.push(ordinaryTab);
        h.group.activeTab = ordinaryTab;
      }
      focus(pane);
      h.inputBoxQueue.push(() => "note");
      await run("sendSelection");
    }
    const message = ["`src/x.ts:L3`", "", "note", "", "```typescript", "three", "```"].join("\n");
    const [contextual, ...ordinary] = sendRequests().map(r => r.text);
    assert.match(String(contextual), /^Review context: .*main ↔ release \(tips\)/);
    assert.ok(String(contextual).endsWith(message));
    assert.deepEqual(ordinary, [message, message]);
  });

  for (const scenario of ["tag", "remote", "local and remote"]) {
    it(`D25: restore a short saved branch against a conflicting ref (${scenario})`, async () => {
      await setup();
      await compare();
      const release = git("rev-parse", "refs/heads/release");
      await ext.cleanup();
      const saved = scenario === "tag" ? "release" : "origin/release";
      await state.update("flotilla.reviewTargetBranch", saved);
      if (scenario === "tag") {
        git("tag", "release", "main");
      } else if (scenario === "remote") {
        git("update-ref", "refs/remotes/origin/release", release);
        git("tag", saved, "main");
      } else {
        git("branch", saved, release);
        git("update-ref", "refs/remotes/origin/release", "main");
      }
      await activate();
      const namespace = scenario === "remote" ? "remotes" : "heads";
      const names = [saved, `${namespace}/${saved}`, `refs/${namespace}/${saved}`];
      const restored = state.get<string>("flotilla.reviewTargetBranch");
      assert.ok(restored && names.includes(restored), `Expected a saved ${saved} branch, got ${restored}`);
      assert.ok(names.some(name => comparisonDescription(view.description) === `${path.basename(b)} · main ↔ ${name} (tips) (0/4 viewed)`), view.description);
      await run("openBranchDiff", await file(x));
      assert.deepEqual(parseBaseUriQuery(h.diffCalls[0].right.query), {
        repoRoot: b, ref: release, relPath: x, empty: false,
      });
    });
  }

  for (const multi of [false, true]) {
    it(`D26: leave a custom ${multi ? "multi" : "single"} diff with mismatched x and y panes intact`, async () => {
      await setup();
      await run("openBranchDiff", await file(x));
      const mixed = new TextDiffInput(h.diffCalls[0].left, local(y));
      if (multi) {
        await run("openAllBranchDiffs");
        const entries = h.changesCalls[0].resources.map(([, left, right]) => new TextDiffInput(left!, right!));
        entries[entries.length - 1] = mixed;
        class MultiDiffInput {
          readonly textDiffs = entries;
        }
        h.vscode.TabInputTextMultiDiff = MultiDiffInput;
        h.group.activeTab = { label: h.group.activeTab!.label, input: new MultiDiffInput() };
      } else {
        h.group.activeTab = { label: "Compare Selected", input: mixed };
      }
      h.group.tabs.push(h.group.activeTab);
      focus(mixed.modified);
      await run("reloadBranchDiff");
      assert.deepEqual([h.diffCalls.length, h.changesCalls.length], [1, multi ? 1 : 0]);
    });
  }

  for (const trigger of ["save", "Git state"]) {
    it(`D27: refresh the fallback repo on ${trigger} without losing the unavailable repo's target`, async () => {
      await setup();
      await compare();
      await ext.cleanup();
      gitEvents = gitFixture(a);
      await activate([a], trigger === "Git state");
      assert.equal(comparisonDescription(view.description), "main ↔ topic (tips) (0/3 viewed)");
      const added = MockUri.file(path.join(a, "newfile"));
      fs.writeFileSync(added.fsPath, "outside edit\n");
      if (trigger === "save") {
        h.fireDidSaveTextDocument(makeDocument(added, "plaintext", ["outside edit"]));
      } else {
        assert.equal(gitEvents.changed.size, 1);
        gitEvents.changed.fire();
      }
      await waitFor(() => comparisonDescription(view.description) === "main ↔ topic (tips) (0/4 viewed)");
      assert.deepEqual(await paths(), ["README.md", "newfile", y, x]);
      assert.equal(state.get("flotilla.reviewTargetBranch"), "release");
      await ext.cleanup();
      await activate([a, b], false);
      assert.equal(comparisonDescription(view.description), `${path.basename(b)} · main ↔ release (tips) (0/4 viewed)`);
    });
  }

  it("D28: count only current original-pane drafts on the rename and keep old.ts for Jump and Send", async () => {
    await setup();
    await compare();
    await run("openBranchDiff", await file("renamed.ts"));
    const original = h.diffCalls[0].left;
    assert.equal(parseBaseUriQuery(original.query)?.relPath, "old.ts");
    const addOriginal = async (uri: MockUri, text: string) => {
      h.documents.set(uri.toString(), makeDocument(uri, "typescript", ["base old.ts"]));
      await run("addReviewComment", { thread: makeThread(uri, new MockRange(0, 0, 0, 11)), text });
    };
    await addOriginal(original, "old revision");
    git("checkout", "-q", "release");
    git("commit", "--allow-empty", "-qm", "advance target");
    git("checkout", "-q", "topic");
    await run("refreshBranchReview");
    const leaf = async () => tree.getTreeItem(await file("renamed.ts"));
    assert.doesNotMatch(String((await leaf()).description), /\d+ comments?\b/);
    await run("openBranchDiff", await file("renamed.ts"));
    const current = h.diffCalls[1].left;
    await addOriginal(current, "current revision");
    await inspect("current revision", "Jump");
    assert.equal(h.shown.at(-1)?.uri.toString(), current.toString());
    assert.equal(h.shown.at(-1)?.selection?.start.line, 0);
    const item = await leaf();
    await inspect("current revision", "Send");
    assert.equal(sendRequests().length, 1);
    assertReviewHeader(sendRequests()[0].text, path.basename(b), "main ↔ release (tips)");
    assert.equal(reviewBody(sendRequests()[0].text), [
      "### `old.ts`",
      "- **L1**: current revision", "  ```typescript", "  base old.ts", "  ```",
    ].join("\n"));
    assert.match(String(item.description), /\b1 comment\b/);
    assert.ok(item.tooltip instanceof MockMarkdownString);
    assert.match(item.tooltip.value, /\b1 pending comment\b/);
    assert.doesNotMatch(String((await leaf()).description), /\d+ comments?\b/);
  });
});

describe("Branch Review mode integration", () => {
  const modeKey = "flotilla.reviewDiffMode";

  async function openFixture() {
    const repoRoot = makeTempGitRepo();
    const git = (args: string[]) => gitSync(repoRoot, args);
    const revisions = divergentReviewFixture(repoRoot, git);
    const backend = await startBackend({ alpha: makeSession({ dir: repoRoot }) });
    return { repoRoot, git, revisions, backend };
  }

  async function pickComparison(harness: MockHarness, target = "target", base = "main") {
    for (const label of [base, target]) {
      harness.quickPickQueue.push((items) => items.find((item) => itemLabel(item) === label));
    }
    await harness.executeCommand("flotilla.diffBranches");
  }

  function requireContext(text: unknown, mode: string, commits: string[]) {
    const message = String(text);
    assert.ok(message.includes(mode), message);
    for (const commit of commits) assert.ok(message.includes(commit), message);
  }

  it("D1/D4/D5/D6/D7: title toggle reopens pinned panes and isolates Viewed, including after reload", async () => {
    const { repoRoot, git, revisions, backend } = await openFixture();
    const state = createMockWorkspaceState();
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot]);
      const extension = await activateExtension(harness, state);
      const view = harness.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));
      await pickComparison(harness);

      assert.equal(state.get(modeKey), undefined);
      assert.match(view.description ?? "", /main ↔ target \(tips\)/);
      assert.match(harness.changesCalls[0].title, /main ↔ target \(tips\)/);
      assert.deepEqual((await tree.getChildren()).map((file) => file.relPath), [comparisonPath, "other.txt"]);
      const [oldRow] = await tree.getChildren();
      const oldItem = await tree.getTreeItem(oldRow);
      assert.equal(oldItem.checkboxState, 0);
      view.fireCheckboxChange([[oldRow, 1]]);
      await waitFor(() => view.description?.includes("1/2 viewed") ?? false);
      await harness.executeCommand("flotilla.openBranchDiff", oldRow);

      const firstDiff = harness.diffCalls[0];
      assert.match(firstDiff.title ?? "", /main ↔ target \(tips\)/);
      const content = harness.contentProviders[0].provider;
      assert.equal(await content.provideTextDocumentContent(firstDiff.left), "base tip version\n");
      assert.equal(await content.provideTextDocumentContent(firstDiff.right), "target tip version\n");
      const originalTab = harness.group.activeTab;
      await harness.executeCommand("flotilla.toggleReviewDiffMode");

      assert.equal(state.get(modeKey), "mergeBase");
      assert.match(view.description ?? "", /main → target \(since split\)/);
      assert.deepEqual((await tree.getChildren()).map((file) => file.relPath), [comparisonPath, "other.txt", dependencyPath]);
      assert.equal(harness.diffCalls.length, 2);
      const secondDiff = harness.diffCalls[1];
      assert.match(secondDiff.title ?? "", /main → target \(since split\)/);
      assert.equal(await content.provideTextDocumentContent(secondDiff.left), "ancestor version\n");
      assert.equal(parseBaseUriQuery(secondDiff.right.query)?.ref, revisions.target);
      const [newRow] = await tree.getChildren();
      const newItem = await tree.getTreeItem(newRow);
      assert.notEqual(newItem.id, oldItem.id);
      assert.equal(newItem.checkboxState, 0);
      view.fireCheckboxChange([[oldRow, 1]]);
      assert.equal((await tree.getTreeItem(newRow)).checkboxState, 0);
      view.fireCheckboxChange([[newRow, 1]]);
      await waitFor(() => view.description?.includes("1/3 viewed") ?? false);
      view.fireCheckboxChange([[newRow, 0]]);
      await waitFor(() => view.description?.includes("0/3 viewed") ?? false);

      revisions.write("other.txt", "a newer target file\n");
      const nextTarget = revisions.commit("advance target");
      git(["branch", "-f", "main", revisions.ancestor]);
      const fixedChangeCount = view.changeCount;
      harness.fireDidSaveTextDocument(makeDocument(MockUri.file(path.join(repoRoot, "other.txt")), "plaintext", []));
      await new Promise((resolve) => setTimeout(resolve, 350));
      assert.equal(view.changeCount, fixedChangeCount);
      harness.group.activeTab = originalTab;
      await harness.executeCommand("flotilla.reloadBranchDiff");
      assert.equal(parseBaseUriQuery(harness.diffCalls.at(-1)!.right.query)?.ref, nextTarget);
      assert.equal(parseBaseUriQuery(harness.diffCalls.at(-1)!.left.query)?.ref, revisions.ancestor);

      await harness.executeCommand("flotilla.toggleReviewDiffMode");
      assert.equal(state.get(modeKey), "tips");
      assert.equal((await tree.getTreeItem((await tree.getChildren())[0])).checkboxState, 0);

      git(["branch", "-f", "main", revisions.base]);
      await harness.executeCommand("flotilla.refreshBranchReview");
      const [restoredRow] = await tree.getChildren();
      assert.equal((await tree.getTreeItem(restoredRow)).checkboxState, 1);

      await harness.executeCommand("flotilla.openAllBranchDiffs");
      const multiBefore = harness.changesCalls.length;
      await harness.executeCommand("flotilla.toggleReviewDiffMode");
      assert.equal(harness.changesCalls.length, multiBefore + 1);
      assert.match(harness.changesCalls.at(-1)!.title, /main → target \(since split\)/);
      assert.deepEqual(harness.changesCalls.at(-1)!.resources.map(([uri]) => path.basename(uri.fsPath)),
        [comparisonPath, "other.txt", dependencyPath]);
      await harness.executeCommand("flotilla.toggleReviewDiffMode");
      assert.equal(state.get(modeKey), "tips");
      assert.deepEqual(harness.changesCalls.at(-1)!.resources.map(([uri]) => path.basename(uri.fsPath)),
        [comparisonPath, "other.txt"]);
      await extension.cleanup();

      const restarted = createMockHarness(backend.homeDir);
      restarted.config["branchReview.diffMode"] = "mergeBase";
      restarted.setWorkspaceFolders([repoRoot]);
      await activateExtension(restarted, state);
      const restored = restarted.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => /main ↔ target \(tips\)/.test(restored.description ?? ""));
      assert.equal(state.get(modeKey), "tips");
      const restoredTree = restored.options.treeDataProvider;
      assert.equal((await restoredTree.getTreeItem((await restoredTree.getChildren())[0])).checkboxState, 1);

      restarted.updateConfig("pollIntervalMs", 65_000);
      assert.equal(state.get(modeKey), "tips");
      restarted.updateConfig("branchReview.diffMode", "tips");
      await waitFor(() => state.get(modeKey) === undefined);
      restarted.updateConfig("branchReview.diffMode", "mergeBase");
      await waitFor(() => /main → target \(since split\)/.test(restored.description ?? ""));
      assert.equal(state.get(modeKey), undefined);
    } finally {
      await backend.close();
    }
  });

  it("D8: a working-tree selection draft and a committed draft keep their captured modes and commits in one send", async () => {
    const { repoRoot, git, revisions, backend } = await openFixture();
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders([repoRoot]);
      await activateExtension(harness);
      const view = harness.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description) && harness.statusBarItems[0]?.text === "$(check) alpha · idle");
      const comparison = (await tree.getChildren()).find((f) => f.relPath === comparisonPath)!;
      await harness.executeCommand("flotilla.openBranchDiff", comparison);
      const workingDiff = harness.diffCalls.at(-1)!;
      assert.equal(workingDiff.right.scheme, "file");
      const workingDoc = makeDocument(workingDiff.right, "plaintext", ["target tip version"]);
      harness.documents.set(workingDiff.right.toString(), workingDoc);
      const selecting = makeEditor(workingDoc, new MockSelection(new MockPosition(0, 0), new MockPosition(0, 6)));
      harness.setActiveEditor(selecting);
      harness.setVisibleEditors([selecting]);
      const controller = harness.commentControllers[0];
      const provider = controller.commentingRangeProvider!;
      const reviewTab = harness.group.activeTab;
      assert.ok(reviewTab);
      assert.deepEqual(provider.provideCommentingRanges(workingDoc), []);
      const virtualDoc = makeDocument(workingDiff.left, "plaintext", ["base tip version"]);
      assert.equal(provider.provideCommentingRanges(virtualDoc).length, 1);

      const ordinaryTab = { input: undefined, label: comparisonPath };
      harness.group.tabs.push(ordinaryTab);
      harness.group.activeTab = ordinaryTab;
      assert.equal(provider.provideCommentingRanges(workingDoc).length, 1);
      harness.group.activeTab = reviewTab;

      // A template already open before a mode switch can reach the submit command without a saved origin.
      const nativeTemplate = makeThread(workingDiff.right, new MockRange(0, 0, 0, 6));
      harness.inputBoxQueue.push(() => "selected text");
      await harness.executeCommand("flotilla.sendSelection");
      const sends = () => backend.requests.filter((r) => r.op === "send");
      assert.equal(sends().length, 1);
      requireContext(sends()[0].text, "tips", [revisions.base, revisions.target]);
      assert.match(String(sends()[0].text), /Working Tree/i);
      await harness.executeCommand("flotilla.addSelectionToReview");
      const openThread = controller.threads.at(-1);
      assert.ok(openThread);

      await harness.executeCommand("flotilla.toggleReviewDiffMode");
      assert.match(view.description ?? "", /main → target \(since split\)/);
      git(["commit", "--allow-empty", "-m", "advance target before save"]);
      const newTarget = git(["rev-parse", "HEAD"]);
      await harness.executeCommand("flotilla.addReviewComment", { text: "original working draft", thread: openThread });
      await harness.executeCommand("flotilla.addReviewComment", { text: "native draft without a known origin", thread: nativeTemplate });
      assert.ok(nativeTemplate.comments[0]);
      await harness.executeCommand("flotilla.sendSingleReviewComment", nativeTemplate.comments[0]);
      assert.equal(sends().length, 2);
      const nativePayload = String(sends()[1].text);
      assert.match(nativePayload, /native draft without a known origin/);
      assert.doesNotMatch(nativePayload, /Review context|Working Tree|mergeBase|\btips\b/i);
      for (const commit of [revisions.base, revisions.target, newTarget, revisions.ancestor]) {
        assert.ok(!nativePayload.includes(commit), nativePayload);
      }
      await pickComparison(harness);
      const dependency = (await tree.getChildren()).find((f) => f.relPath === dependencyPath)!;
      harness.inputBoxQueue.push(() => "merge-base draft");
      await harness.executeCommand("flotilla.addResourceToReview", dependency);
      const current = (await tree.getChildren()).find((f) => f.relPath === comparisonPath)!;
      assert.doesNotMatch(String((await tree.getTreeItem(current)).description), /\b1 comment\b/);

      await harness.executeCommand("flotilla.sendReviewComments");
      assert.equal(sends().length, 3);
      assert.deepEqual(sends().map((request) => request.name), ["alpha", "alpha", "alpha"]);
      const payload = sends().at(-1)?.text;
      requireContext(payload, "tips", [revisions.base, revisions.target]);
      requireContext(payload, "since split", [revisions.base, newTarget, revisions.ancestor]);
      assert.match(String(payload), /original working draft/);
      assert.match(String(payload), /merge-base draft/);
    } finally {
      await backend.close();
    }
  });
});

describe("Branch Review missing diff sides", () => {
  const deleted = "gone.txt";
  const added = "new.txt";
  const zero = "zero.txt";
  const removedText = "one\ntwo\n";
  const addedText = "three\nfour\n";
  type Metadata = "full" | "none" | "two-sided";

  async function setup(mode: "tips" | "mergeBase", working = false, metadata: Metadata = "none") {
    const repoRoot = makeTempGitRepo();
    const git = (...args: string[]) => gitSync(repoRoot, args);
    const local = (file: string) => MockUri.file(path.join(repoRoot, file));
    const write = (file: string, value: string) => fs.writeFileSync(local(file).fsPath, value);
    const commit = (subject: string) => {
      git("add", "--all");
      git("commit", "-qm", subject);
      return git("rev-parse", "HEAD");
    };
    write(deleted, removedText);
    write(zero, "previous content\n");
    const ancestor = commit("common ancestor");
    git("checkout", "-qb", "target");
    fs.rmSync(local(deleted).fsPath);
    write(added, addedText);
    write(zero, "");
    const target = commit("target changes");
    // The base-only commit leaves the tracked paths unchanged.
    git("checkout", "-qb", "base", ancestor);
    git("commit", "--allow-empty", "-qm", "advance base");
    const base = git("rev-parse", "HEAD");
    git("checkout", "-q", "target");
    let workingHead = target;
    if (working) {
      git("checkout", "-qb", "working", ancestor);
      git("commit", "--allow-empty", "-qm", "advance working HEAD");
      workingHead = git("rev-parse", "HEAD");
      fs.rmSync(local(deleted).fsPath);
      write(added, addedText);
      git("add", added);
      write(zero, "");
      write("untracked.txt", "untracked\n");
    }

    const backend = await startBackend({ alpha: makeSession({ dir: repoRoot }) });
    const h = createMockHarness(backend.homeDir);
    h.config["branchReview.diffMode"] = mode;
    h.setWorkspaceFolders([repoRoot]);
    if (metadata !== "none") {
      const execute = h.vscode.commands as { executeCommand: (id: string, ...args: unknown[]) => Promise<unknown> };
      const delegate = execute.executeCommand;
      class NativeMultiDiffInput {
        readonly textDiffs;
        constructor(rows: MockChangesCall["resources"]) {
          this.textDiffs = rows.filter(([, left, right]) => metadata === "full" || (left && right))
            .map(([, original, modified]) => ({ original, modified }));
        }
      }
      h.vscode.TabInputTextMultiDiff = NativeMultiDiffInput;
      execute.executeCommand = async (id, ...args) => {
        const result = await delegate(id, ...args);
        if (id === "vscode.changes") {
          h.group.activeTab!.input = new NativeMultiDiffInput(h.changesCalls.at(-1)!.resources);
        }
        return result;
      };
    }
    await activateExtension(h);
    const view = h.treeViews[0] as MockTreeView<ChangedFile>;
    const tree = view.options.treeDataProvider;
    await waitFor(() => Boolean(view.description) && h.statusBarItems[0]?.text === "$(check) alpha · idle");
    const run = (name: string, ...args: unknown[]) => h.executeCommand("flotilla." + name, ...args);
    h.quickPickQueue.push(
      items => items.find(item => itemLabel(item) === "base"),
      items => items.find(item => itemLabel(item).includes(working ? "Working Tree" : "target")),
    );
    await run("diffBranches");
    const file = async (rel: string) => {
      const entry = (await tree.getChildren()).find(row => row.relPath === rel);
      assert.ok(entry, rel);
      return entry;
    };
    const content = async (uri: MockUri) => h.contentProviders[0].provider.provideTextDocumentContent(uri);
    return { h, backend, run, git, repoRoot, local, write, tree, file, content, ancestor, base, target, workingHead };
  }

  function pinned(uri: MockUri | undefined, repoRoot: string, ref: string, relPath: string): asserts uri is MockUri {
    assert.equal(uri?.scheme, "flotilla-base");
    assert.deepEqual(parseBaseUriQuery(uri.query), { repoRoot, ref, relPath, empty: false });
  }

  for (const mode of ["tips", "mergeBase"] as const) {
    for (const working of [false, true]) {
      for (const [filename, status, marker] of [[deleted, "D", "Deleted"], [added, "A", "Added"]] as const) {
        it(`D1–D4: native ${marker} row and pinned source in ${mode}, ${working ? "Working Tree" : "branches"}`, async () => {
          const f = await setup(mode, working);
          try {
            const row = await f.file(filename);
            assert.equal(row.status, status);
            await f.run("openBranchDiff", row);
            assert.equal(f.h.diffCalls.length, 0, "an absent side needs the native one-sided diff command");
            assert.equal(f.h.changesCalls.length, 2);
            const single = f.h.changesCalls[1];
            assert.equal(single.resources.length, 1);
            assert.ok(single.title.includes(filename), single.title);
            assert.match(single.title, new RegExp(`\\b${marker}\\b`, "i"));
            assert.ok(single.title.includes(`base ${mode === "tips" ? "↔" : "→"} ${working ? "working" : "target"} (${mode === "tips" ? "tips" : "since split"})`), single.title);
            if (working) assert.match(single.title, /Working Tree/i);
            const item = await f.tree.getTreeItem(row);
            assert.match(`${item.label} ${item.description}`, new RegExp(`\\b(${status}|${marker})\\b`, "i"));
            const [label, left, right] = single.resources[0];
            assert.deepEqual(label, f.local(filename));
            if (status === "D") {
              assert.equal(right, undefined);
              pinned(left, f.repoRoot, mode === "tips" ? f.base : f.ancestor, filename);
              assert.equal(await f.content(left), removedText);
              assert.equal(fs.existsSync(f.local(filename).fsPath), false);
            } else {
              assert.equal(left, undefined);
              if (working) {
                assert.deepEqual(right, f.local(filename));
                assert.equal(fs.readFileSync(right!.fsPath, "utf8"), addedText);
              } else {
                pinned(right, f.repoRoot, f.target, filename);
                assert.equal(await f.content(right), addedText);
              }
            }
            await f.run("openAllBranchDiffs");
            for (const all of [f.h.changesCalls[0], f.h.changesCalls[2]]) {
              assert.deepEqual(all.resources.find(([uri]) => uri.fsPath === label.fsPath), single.resources[0]);
            }
          } finally {
            await f.backend.close();
          }
        });
      }
    }

    it(`D4/D7: a tracked zero-byte modification keeps two source resources in ${mode}`, async () => {
      const f = await setup(mode);
      try {
        const row = await f.file(zero);
        assert.equal(row.status, "M");
        await f.run("openBranchDiff", row);
        assert.equal(f.h.diffCalls.length, 1);
        const { left, right } = f.h.diffCalls[0];
        pinned(left, f.repoRoot, mode === "tips" ? f.base : f.ancestor, zero);
        pinned(right, f.repoRoot, f.target, zero);
        assert.equal(await f.content(left), "previous content\n");
        assert.equal(await f.content(right), "");
        assert.deepEqual(f.h.changesCalls[0].resources.find(([uri]) => uri.fsPath === f.local(zero).fsPath),
          [f.local(zero), left, right]);
      } finally {
        await f.backend.close();
      }
    });
  }

  for (const [metadata, rel] of [["full", added], ["none", deleted], ["two-sided", deleted]] as const) {
    it(`D5: reload and mode toggle retain one ${rel} row with ${metadata} tab metadata`, async () => {
      const f = await setup("tips", false, metadata);
      try {
        await f.run("openBranchDiff", await f.file(rel));
        assert.equal(f.h.changesCalls.length, 2);
        await f.run("reloadBranchDiff");
        assert.equal(f.h.changesCalls.length, 3);
        assert.deepEqual(f.h.changesCalls[2].resources.map(([label]) => label), [f.local(rel)]);
        await f.run("toggleReviewDiffMode");
        assert.equal(f.h.changesCalls.length, 4);
        const toggled = f.h.changesCalls[3];
        assert.match(toggled.title, /base → target \(since split\)/);
        assert.deepEqual(toggled.resources.map(([label]) => label), [f.local(rel)]);
        const [, left, right] = toggled.resources[0];
        if (rel === deleted) {
          pinned(left, f.repoRoot, f.ancestor, rel);
          assert.equal(right, undefined);
        } else {
          assert.equal(left, undefined);
          pinned(right, f.repoRoot, f.target, rel);
        }
      } finally {
        await f.backend.close();
      }
    });
  }

  it("D5: reload and mode toggle retain the deleted row after VS Code republishes its tab groups", async () => {
    const f = await setup("tips", false, "two-sided");
    try {
      await f.run("openBranchDiff", await f.file(deleted));
      assert.equal(f.h.changesCalls.length, 2);
      const original = f.h.group.activeTab!;
      const nativeInput = original.input as { textDiffs: unknown[] };
      assert.deepEqual(nativeInput.textDiffs, []);

      f.h.republishTabGroups(2);
      const rebuilt = f.h.group.activeTab!;
      assert.notEqual(rebuilt, original);
      assert.notEqual(rebuilt.input, nativeInput);
      assert.equal(rebuilt.label, original.label);
      const rebuiltEntries = (rebuilt.input as typeof nativeInput).textDiffs;
      assert.notEqual(rebuiltEntries, nativeInput.textDiffs);
      assert.deepEqual(rebuiltEntries, []);
      await f.run("reloadBranchDiff");
      assert.equal(f.h.changesCalls.length, 3, "reload must reopen the recorded deleted row");
      assert.deepEqual(f.h.changesCalls[2].resources.map(([label]) => label), [f.local(deleted)]);

      f.h.republishTabGroups(1);
      await f.run("toggleReviewDiffMode");
      assert.equal(f.h.changesCalls.length, 4);
      const toggled = f.h.changesCalls[3];
      assert.match(toggled.title, /base → target \(since split\)/);
      assert.deepEqual(toggled.resources.map(([label]) => label), [f.local(deleted)]);
      const [, left, right] = toggled.resources[0];
      pinned(left, f.repoRoot, f.ancestor, deleted);
      assert.equal(right, undefined);
    } finally {
      await f.backend.close();
    }
  });

  it("D5: reload a deleted row as Modified, then stop reopening after its change disappears", async () => {
    const f = await setup("tips", true, "two-sided");
    try {
      await f.run("openBranchDiff", await f.file(deleted));
      assert.equal(f.h.changesCalls.length, 2);
      f.write(deleted, "changed on disk\n");
      await f.run("reloadBranchDiff");
      assert.equal(f.h.diffCalls.length, 1);
      const modified = f.h.diffCalls[0];
      pinned(modified.left, f.repoRoot, f.base, deleted);
      assert.deepEqual(modified.right, f.local(deleted));
      f.write(deleted, removedText);
      await f.run("reloadBranchDiff");
      assert.deepEqual([f.h.diffCalls.length, f.h.changesCalls.length], [1, 2]);
      assert.deepEqual((await f.tree.getChildren()).map(row => row.relPath).sort(), [added, "untracked.txt", zero]);
    } finally {
      await f.backend.close();
    }
  });

  it("D5: a one-row Open All retains all scope as changes grow, and ignores a custom partial tab", async () => {
    const f = await setup("mergeBase", true, "two-sided");
    try {
      f.git("restore", "--staged", added);
      fs.rmSync(f.local(added).fsPath);
      fs.rmSync(f.local("untracked.txt").fsPath);
      f.git("restore", zero);
      await f.run("refreshBranchReview");
      await f.run("openAllBranchDiffs");
      const singleRow = f.h.changesCalls.at(-1)!;
      assert.deepEqual(singleRow.resources.map(([uri]) => uri), [f.local(deleted)]);
      const openedTab = f.h.group.activeTab!;
      const openedInput = openedTab.input as { textDiffs: unknown[] };
      const customInput = Object.create(Object.getPrototypeOf(openedInput)) as typeof openedInput;
      customInput.textDiffs = [...openedInput.textDiffs];
      const impostor = { ...openedTab, input: customInput };
      f.h.group.tabs.push(impostor);
      f.h.group.activeTab = impostor;
      const before = f.h.changesCalls.length;
      f.write(zero, "modified afterwards\n");
      await f.run("reloadBranchDiff");
      assert.equal(f.h.changesCalls.length, before, "ignore a tab with partial metadata that the extension did not open");

      f.h.group.activeTab = openedTab;
      await f.run("reloadBranchDiff");
      assert.equal(f.h.changesCalls.length, before + 1);
      assert.deepEqual(f.h.changesCalls.at(-1)!.resources.map(([uri]) => uri), [f.local(deleted), f.local(zero)]);
      await f.run("toggleReviewDiffMode");
      assert.equal(f.h.changesCalls.length, before + 2);
      assert.deepEqual(f.h.changesCalls.at(-1)!.resources.map(([uri]) => uri), [f.local(deleted), f.local(zero)]);
    } finally {
      await f.backend.close();
    }
  });

  for (const working of [false, true]) {
    it(`D6: jump and send keep a deleted original comment in captured ${working ? "Working Tree" : "target"} context`, async () => {
      const f = await setup("mergeBase", working, "two-sided");
      try {
        const row = await f.file(deleted);
        await f.run("openBranchDiff", row);
        assert.equal(f.h.changesCalls.length, 2);
        const [, original] = f.h.changesCalls[1].resources[0];
        pinned(original, f.repoRoot, f.ancestor, deleted);
        const doc = makeDocument(original, "plaintext", ["one", "two"]);
        f.h.documents.set(original.toString(), doc);
        const controller = f.h.commentControllers[0];
        assert.ok(controller.commentingRangeProvider!.provideCommentingRanges(doc).some(range =>
          range.start.line <= 1 && range.end.line >= 1));
        const thread = makeThread(original, new MockRange(1, 0, 1, 3));
        await f.run("addReviewComment", { thread, text: "removed second line" });
        f.h.inputBoxQueue.push(() => "whole deleted file");
        await f.run("addResourceToReview", row);
        await f.run("toggleReviewDiffMode");
        for (const [body, line] of [["removed second line", 1], ["whole deleted file", undefined]] as const) {
          f.h.quickPickQueue.push(choose(new RegExp(body)), choose(/Jump/i));
          await f.run("manageReviewComments");
          assert.deepEqual(f.h.shown.at(-1)?.uri, original);
          if (line !== undefined) assert.equal(f.h.shown.at(-1)?.selection?.start.line, line);
        }
        await f.run("sendReviewComments");
        const sends = f.backend.requests.filter(req => req.op === "send");
        assert.equal(sends.length, 1);
        const message = String(sends[0].text);
        for (const token of ["since split", f.base, f.ancestor, working ? f.workingHead : f.target]) {
          assert.ok(message.includes(token), message);
        }
        assert.match(message, /### `gone\.txt`/);
        assert.match(message, /\*\*L2\*\*: removed second line/);
        assert.match(message, /whole deleted file/);
      } finally {
        await f.backend.close();
      }
    });
  }
});

describe("Branch Review comparison wording", () => {
  it("D9: both titles show the action for the other mode across toggle, reload and setting changes", async () => {
    const repoRoot = makeTempGitRepo();
    divergentReviewFixture(repoRoot, args => gitSync(repoRoot, args));
    const backend = await startBackend({ alpha: makeSession({ dir: repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.setWorkspaceFolders([repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0];
      await waitFor(() => Boolean(view.description));
      for (const branch of ["main", "target"]) {
        h.quickPickQueue.push(items => items.find(i => itemLabel(i) === branch));
      }
      await h.executeCommand("flotilla.diffBranches");
      const manifest = JSON.parse(fs.readFileSync(path.resolve(__dirname, "../../package.json"), "utf8")) as {
        contributes: {
          commands: { command: string; title: string }[];
          menus: Record<string, { command: string; when: string }[]>;
        };
      };
      const labels = new Map(manifest.contributes.commands.map(command => [command.command, command.title]));
      const modeActions = ["Compare tips", "Compare since split point"];
      const context = (key: string) => {
        if (key === "view") return "flotilla.branchReview";
        if (key === "activeEditor") return "multiDiffEditor";
        return h.contextKeys.get(key);
      };
      const condition = (term: string) => {
        const expression = term.trim();
        const equality = /^([\w.-]+)\s*(==|!=)\s*['"]?([\w.-]+)['"]?$/.exec(expression);
        if (equality) {
          const equal = String(context(equality[1])) === equality[3];
          return equality[2] === "==" ? equal : !equal;
        }
        assert.match(expression, /^!?[\w.]+$/);
        return expression.startsWith("!") ? !context(expression.slice(1)) : Boolean(context(expression));
      };
      const visible = (when: string) => when.split("&&").every(group =>
        group.trim().replace(/^\((.*)\)$/, "$1").split("||").some(condition));
      const action = (menu: "view/title" | "editor/title", label: string) => {
        const entries = manifest.contributes.menus[menu].filter(entry =>
          modeActions.includes(labels.get(entry.command) ?? "") && visible(entry.when));
        assert.deepEqual(entries.map(entry => labels.get(entry.command)), [label], menu);
        return entries[0].command;
      };
      const assertActions = (label: string) => {
        action("view/title", label);
        const palette = manifest.contributes.menus.commandPalette ?? [];
        const visibleModeActions = manifest.contributes.commands.filter(entry => {
          if (entry.command !== "flotilla.toggleReviewDiffMode" && !modeActions.includes(entry.title)) return false;
          // A contributed command without a palette when-clause is visible by default.
          const overrides = palette.filter(item => item.command === entry.command);
          return overrides.length === 0 || overrides.some(item => visible(item.when));
        });
        assert.deepEqual(visibleModeActions.map(entry => entry.title), [label], "commandPalette");
        return action("editor/title", label);
      };

      assert.match(view.description ?? "", /main ↔ target \(tips\)/);
      assert.match(h.changesCalls.at(-1)!.title, /main ↔ target \(tips\)/);
      await h.executeCommand(assertActions("Compare since split point"));
      assert.match(view.description ?? "", /main → target \(since split\)/);
      assert.match(h.changesCalls.at(-1)!.title, /main → target \(since split\)/);
      assertActions("Compare tips");
      await h.executeCommand("flotilla.reloadBranchDiff");
      assertActions("Compare tips");

      h.updateConfig("branchReview.diffMode", "tips");
      await waitFor(() => view.description?.includes("main ↔ target (tips)") ?? false);
      assertActions("Compare since split point");
      h.updateConfig("branchReview.diffMode", "mergeBase");
      await waitFor(() => view.description?.includes("main → target (since split)") ?? false);
      assertActions("Compare tips");
    } finally {
      await backend.close();
    }
  });

  for (const mode of ["tips", "mergeBase"] as const) {
    it(`D9: a legacy ${mode} draft keeps its identity and commits when displaying and sending it`, async () => {
      const repoRoot = makeTempGitRepo();
      const { base, ancestor, target } = divergentReviewFixture(repoRoot, args => gitSync(repoRoot, args));
      const backend = await startBackend({ alpha: makeSession({ dir: repoRoot }) });
      const state = createMockWorkspaceState();
      const stateKey = "flotilla.reviewDrafts";
      type Saved = { body: string; reviewContext: { label: string; key: string; diffMode?: string } };
      try {
        const h = createMockHarness(backend.homeDir);
        h.config["branchReview.diffMode"] = mode;
        h.setWorkspaceFolders([repoRoot]);
        const original = await activateExtension(h, state);
        const view = h.treeViews[0] as MockTreeView<ChangedFile>;
        await waitFor(() => Boolean(view.description) && h.statusBarItems[0]?.text === "$(check) alpha · idle");
        for (const branch of ["main", "target"]) {
          h.quickPickQueue.push(items => items.find(i => itemLabel(i) === branch));
        }
        await h.executeCommand("flotilla.diffBranches");
        const row = (await view.options.treeDataProvider.getChildren()).find(file => file.relPath === comparisonPath);
        assert.ok(row);
        h.inputBoxQueue.push(() => "legacy review");
        await h.executeCommand("flotilla.addResourceToReview", row);
        await original.cleanup();
        const [captured] = state.get<Saved[]>(stateKey) ?? [];
        assert.ok(captured?.reviewContext);
        const legacy: Saved = {
          ...captured,
          reviewContext: {
            ...captured.reviewContext,
            label: mode === "tips" ? "main..target" : "main...target",
          },
        };
        // Older serialized comparisons can omit diffMode and specify it in the label.
        delete legacy.reviewContext.diffMode;
        await state.update(stateKey, [legacy]);

        const reopened = createMockHarness(backend.homeDir);
        reopened.setWorkspaceFolders([repoRoot]);
        await activateExtension(reopened, state);
        await waitFor(() => reopened.statusBarItems[0]?.text === "$(check) alpha · idle");
        const scope = mode === "tips" ? "main ↔ target (tips)" : "main → target (since split)";
        reopened.quickPickQueue.push(items => {
          assert.equal(items.length, 1);
          assert.ok(itemText(items[0]).includes(scope), itemText(items[0]));
          return undefined;
        });
        await reopened.executeCommand("flotilla.manageReviewComments");
        const [restored] = state.get<Saved[]>(stateKey) ?? [];
        assert.equal(restored?.reviewContext.key, captured.reviewContext.key);

        await reopened.executeCommand("flotilla.sendReviewComments");
        const sends = backend.requests.filter(req => req.op === "send");
        assert.equal(sends.length, 1);
        const text = String(sends[0].text);
        for (const expected of [scope, base, target, "legacy review", ...(mode === "mergeBase" ? [ancestor] : [])]) {
          assert.ok(text.includes(expected), text);
        }
      } finally {
        await backend.close();
      }
    });
  }
});

describe("Wave 1 (vscode-ext-batch): Multi-Diff deduplication, clean badges, in-tab reveal, and GitLab MR review", () => {
  function branchReviewMultiDiffTabs(h: MockHarness): MockTab[] {
    return h.groups.flatMap((g) => g.tabs).filter((t) => t.label.startsWith("Branch Review:"));
  }

  function createRichRepo(): {
    repoRoot: string;
    git: (...args: string[]) => string;
    write: (rel: string, content: string) => void;
    local: (rel: string) => MockUri;
    ancestorSha: string;
    mainSha: string;
    featureSha: string;
  } {
    const repoRoot = makeTempGitRepo("flotilla-w1-");
    const git = (...args: string[]) => gitSync(repoRoot, args);
    const local = (rel: string) => MockUri.file(path.join(repoRoot, rel));
    const write = (rel: string, content: string) => {
      const p = path.join(repoRoot, rel);
      fs.mkdirSync(path.dirname(p), { recursive: true });
      fs.writeFileSync(p, content);
    };

    write("src/mod.ts", "export const v = 1;\n");
    write("legacy/del.txt", "gone soon\n");
    write("docs/old.md", "same content for rename detection\nline two\nline three\n");
    git("add", "-A");
    git("commit", "-qm", "ancestor");
    const ancestorSha = git("rev-parse", "HEAD");

    git("checkout", "-qb", "feature");
    write("src/mod.ts", "export const v = 2;\nexport const extra = true;\n");
    write("src/added.ts", "export const added = 1;\n");
    fs.unlinkSync(path.join(repoRoot, "legacy/del.txt"));
    fs.renameSync(path.join(repoRoot, "docs/old.md"), path.join(repoRoot, "docs/renamed.md"));
    git("add", "-A");
    git("commit", "-qm", "feature changes");
    const featureSha = git("rev-parse", "HEAD");

    git("checkout", "-q", "main");
    write("main-only.txt", "only on main\n");
    git("add", "-A");
    git("commit", "-qm", "advance main");
    const mainSha = git("rev-parse", "HEAD");

    git("checkout", "-q", "feature");
    return { repoRoot, git, write, local, ancestorSha, mainSha, featureSha };
  }

  async function pickDiffBranches(
    h: MockHarness,
    base: string,
    target: string,
    repoMatch?: string,
  ): Promise<void> {
    if (repoMatch) {
      h.quickPickQueue.push((items) => items.find((i) => itemText(i).includes(repoMatch)));
    }
    h.quickPickQueue.push(
      (items) => items.find((i) => itemLabel(i) === base),
      (items) => items.find((i) => itemLabel(i) === target || itemLabel(i).includes(target)),
    );
    await h.executeCommand("flotilla.diffBranches");
    assert.equal(h.quickPickQueue.length, 0, "expected all diffBranches quickPicks to be consumed");
  }

  it("D1: openAllBranchDiffs closes existing Branch Review Multi-Diff tab in active or other tab group while keeping unrelated and single-file diff tabs open", async () => {
    const repo = createRichRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      const unrelatedTab: MockTab = { label: "notes.md", input: undefined, group: h.group };
      h.group.tabs.push(unrelatedTab);
      const modFile = (await tree.getChildren()).find((f) => f.relPath === "src/mod.ts")!;
      await h.executeCommand("flotilla.openBranchDiff", modFile);
      const singleDiffTab = h.group.activeTab!;
      assert.equal(h.diffCalls.length, 1);

      // First openAllBranchDiffs opens 1 Multi-Diff tab.
      await h.executeCommand("flotilla.openAllBranchDiffs");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      const firstMultiTab = branchReviewMultiDiffTabs(h)[0];

      // Second openAllBranchDiffs in active tab group closes the previous Multi-Diff tab first.
      const closedBefore = h.closedTabs.length;
      await h.executeCommand("flotilla.openAllBranchDiffs");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      const closeCall1 = h.closedTabs.slice(closedBefore).find((c) => c.tabs.includes(firstMultiTab));
      assert.ok(closeCall1, "expected tabGroups.close([firstMultiTab], true)");
      assert.equal(closeCall1.preserveFocus, true);
      assert.ok(h.group.tabs.includes(unrelatedTab), "unrelated tab must remain open");
      assert.ok(h.group.tabs.includes(singleDiffTab), "single-file diff tab must remain open");

      // Move the Multi-Diff tab to a second (inactive) tab group, activate group 1, and call openAllBranchDiffs again.
      const secondMultiTab = branchReviewMultiDiffTabs(h)[0];
      h.republishTabGroups(2);
      const movedMultiTab = branchReviewMultiDiffTabs(h)[0];
      const g0 = h.groups[0];
      const g1 = h.groups[1];
      g0.tabs.splice(g0.tabs.indexOf(movedMultiTab), 1);
      movedMultiTab.group = g1;
      g1.tabs.push(movedMultiTab);
      g1.activeTab = movedMultiTab;
      g0.activeTab = g0.tabs.find((t) => t.label === "notes.md");

      const closedBefore2 = h.closedTabs.length;
      await h.executeCommand("flotilla.openAllBranchDiffs");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      assert.equal(g1.tabs.includes(movedMultiTab), false, "stale Multi-Diff tab in other group must be closed");
      const closeCall2 = h.closedTabs.slice(closedBefore2).find((c) => c.tabs.includes(movedMultiTab));
      assert.ok(closeCall2, "expected tabGroups.close on inactive-group Multi-Diff tab");
      assert.equal(closeCall2.preserveFocus, true);
      assert.ok(g0.tabs.some((t) => t.label === "notes.md"), "unrelated tab must remain open");
      assert.ok(g0.tabs.some((t) => t.label === singleDiffTab.label), "single-file diff tab must remain open");
      assert.notEqual(secondMultiTab, branchReviewMultiDiffTabs(h)[0]);
    } finally {
      await backend.close();
    }
  });

  it("D2: reloadBranchDiff refreshes tracked, rebuilt, and textDiffs-recognized Multi-Diff tabs and closes stale tab when 0 files remain", async () => {
    const repo = createRichRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => Boolean(view.description));

      await h.executeCommand("flotilla.openAllBranchDiffs");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      const tab1 = branchReviewMultiDiffTabs(h)[0];

      // 1. Tracked tab reload picks up new working-tree file and closes tab1.
      repo.write("src/extra.ts", "export const x = 42;\n");
      const closedBefore1 = h.closedTabs.length;
      await h.executeCommand("flotilla.reloadBranchDiff");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      assert.ok(
        h.closedTabs.slice(closedBefore1).some((c) => c.tabs.includes(tab1)),
        "tracked Multi-Diff tab must be closed on reload",
      );
      const latestResources1 = h.multiDiffCalls.at(-1)!.resources ?? [];
      assert.ok(
        latestResources1.some((r) => r.modifiedUri?.fsPath === path.join(repo.repoRoot, "src/extra.ts")),
        "reloaded Multi-Diff tab must include src/extra.ts",
      );

      // 2. Rebuilt tab across onDidChangeTabGroups reload closes rebuilt tab and updates list.
      h.republishTabGroups(2);
      const rebuiltTab = branchReviewMultiDiffTabs(h)[0];
      repo.write("src/extra2.ts", "export const y = 99;\n");
      const closedBefore2 = h.closedTabs.length;
      await h.executeCommand("flotilla.reloadBranchDiff");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      assert.ok(
        h.closedTabs.slice(closedBefore2).some((c) => c.tabs.includes(rebuiltTab)),
        "rebuilt Multi-Diff tab must be closed on reload",
      );
      const latestResources2 = h.multiDiffCalls.at(-1)!.resources ?? [];
      assert.ok(
        latestResources2.some((r) => r.modifiedUri?.fsPath === path.join(repo.repoRoot, "src/extra2.ts")),
      );

      // 3. Untracked tab recognized via TabInputTextMultiDiff.textDiffs before refresh.
      const prevTab = branchReviewMultiDiffTabs(h)[0];
      const recognizedInput = new TextMultiDiffInput(
        (h.multiDiffCalls.at(-1)!.resources ?? []).filter((r) => r.originalUri && r.modifiedUri),
      );
      const recognizedTab: MockTab = { label: prevTab.label, input: recognizedInput, group: h.group };
      h.group.tabs = [recognizedTab];
      h.group.activeTab = recognizedTab;
      fs.unlinkSync(path.join(repo.repoRoot, "src/extra2.ts"));
      const closedBefore3 = h.closedTabs.length;
      await h.executeCommand("flotilla.reloadBranchDiff");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      assert.ok(
        h.closedTabs.slice(closedBefore3).some((c) => c.tabs.includes(recognizedTab)),
        "textDiffs-recognized Multi-Diff tab must be closed on reload",
      );
      assert.equal(
        (h.multiDiffCalls.at(-1)!.resources ?? []).some(
          (r) => r.modifiedUri?.fsPath === path.join(repo.repoRoot, "src/extra2.ts"),
        ),
        false,
      );

      // 4. When refreshed comparison has 0 changed files, stale Multi-Diff tab is closed, no new one opened, and info shown.
      const staleTab = branchReviewMultiDiffTabs(h)[0];
      fs.unlinkSync(path.join(repo.repoRoot, "src/extra.ts"));
      repo.git("checkout", "-q", "main");
      const multiCountBeforeEmpty = h.multiDiffCalls.length;
      const closedBeforeEmpty = h.closedTabs.length;
      await h.executeCommand("flotilla.reloadBranchDiff");
      assert.equal(branchReviewMultiDiffTabs(h).length, 0, "stale Multi-Diff tab must be closed when 0 files remain");
      assert.ok(
        h.closedTabs.slice(closedBeforeEmpty).some((c) => c.tabs.includes(staleTab)),
        "tabGroups.close must be called for the stale Multi-Diff tab",
      );
      assert.equal(h.multiDiffCalls.length, multiCountBeforeEmpty, "must not open a new Multi-Diff tab when 0 files remain");
      assert.match(h.infoMessages.at(-1) ?? "", /^Flotilla: No changes /);
    } finally {
      await backend.close();
    }
  });

  it("D3: switching diff mode via all 4 paths and running diffBranches replace existing Multi-Diff tab without duplicates", async () => {
    const repo = createRichRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0];
      await waitFor(() => Boolean(view.description));

      await h.executeCommand("flotilla.openAllBranchDiffs");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);

      // 1. compareReviewSinceSplit
      let prev = branchReviewMultiDiffTabs(h)[0];
      await h.executeCommand("flotilla.compareReviewSinceSplit");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      assert.match(branchReviewMultiDiffTabs(h)[0].label, /since split/);
      assert.ok(h.closedTabs.some((c) => c.tabs.includes(prev)));

      // 2. compareReviewTips
      prev = branchReviewMultiDiffTabs(h)[0];
      await h.executeCommand("flotilla.compareReviewTips");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      assert.match(branchReviewMultiDiffTabs(h)[0].label, /tips/);
      assert.ok(h.closedTabs.some((c) => c.tabs.includes(prev)));

      // 3. toggleReviewDiffMode
      prev = branchReviewMultiDiffTabs(h)[0];
      await h.executeCommand("flotilla.toggleReviewDiffMode");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      assert.match(branchReviewMultiDiffTabs(h)[0].label, /since split/);
      assert.ok(h.closedTabs.some((c) => c.tabs.includes(prev)));

      // 4. Settings change flotilla.branchReview.diffMode
      prev = branchReviewMultiDiffTabs(h)[0];
      h.updateConfig("branchReview.diffMode", "tips");
      await waitFor(() => (view.description ?? "").includes("(tips)"));
      await waitFor(() => branchReviewMultiDiffTabs(h)[0]?.label.includes("(tips)") ?? false);
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      assert.ok(h.closedTabs.some((c) => c.tabs.includes(prev)));

      // 5. diffBranches closes prior Multi-Diff tab and opens 1 tab for main <-> feature
      prev = branchReviewMultiDiffTabs(h)[0];
      await pickDiffBranches(h, "main", "feature");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      assert.match(branchReviewMultiDiffTabs(h)[0].label, /main ↔ feature/);
      assert.ok(h.closedTabs.some((c) => c.tabs.includes(prev)));
    } finally {
      await backend.close();
    }
  });

  it("D4: reloadBranchDiff on an unrecognized custom multi-diff tab does not close it or open a replacement", async () => {
    const repo = createRichRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      await h.executeCommand("flotilla.openAllBranchDiffs");
      const firstOriginal = MockUri.from(
        buildBaseUriComponents({
          repoRoot: repo.repoRoot,
          ref: repo.mainSha,
          relPath: "src/mod.ts",
        }),
      );
      const customInput = new TextMultiDiffInput([
        { originalUri: firstOriginal, modifiedUri: repo.local("docs/renamed.md") },
      ]);
      const customTab: MockTab = {
        label: "Custom Multi-Diff",
        input: customInput,
        group: h.group,
      };
      h.group.tabs.push(customTab);
      h.group.activeTab = customTab;

      const closedBefore = h.closedTabs.length;
      const multiBefore = h.multiDiffCalls.length;
      const changesBefore = h.changesCalls.length;
      await h.executeCommand("flotilla.reloadBranchDiff");

      assert.ok(h.group.tabs.includes(customTab), "unrecognized custom multi-diff tab must stay open");
      assert.equal(
        h.closedTabs.slice(closedBefore).some((c) => c.tabs.includes(customTab)),
        false,
        "must not call tabGroups.close on unrecognized custom multi-diff tab",
      );
      assert.equal(h.multiDiffCalls.length, multiBefore);
      assert.equal(h.changesCalls.length, changesBefore);
      assert.ok((await tree.getChildren()).length > 0);
    } finally {
      await backend.close();
    }
  });

  it("D5: reloadBranchDiff on a single-file diff tab reloads that single-file diff without touching a background Multi-Diff tab", async () => {
    const repo = createRichRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      // Open single-file diff tabs for a Modified file and a Deleted file BEFORE opening Multi-Diff.
      const files = await tree.getChildren();
      const modFile = files.find((f) => f.relPath === "src/mod.ts")!;
      const delFile = files.find((f) => f.relPath === "legacy/del.txt")!;

      await h.executeCommand("flotilla.openBranchDiff", modFile);
      const singleModTab = h.group.activeTab!;
      assert.equal(h.diffCalls.length, 1);

      await h.executeCommand("flotilla.openBranchDiff", delFile);
      const singleDelTab = h.group.activeTab!;
      assert.equal(h.changesCalls.length, 1);

      // Now open a Multi-Diff tab in the background.
      await h.executeCommand("flotilla.openAllBranchDiffs");
      const bgMultiTab = branchReviewMultiDiffTabs(h)[0];
      assert.ok(bgMultiTab);

      // Reload single-file Modified tab.
      h.group.activeTab = singleModTab;
      const multiBeforeMod = h.multiDiffCalls.length;
      const diffBeforeMod = h.diffCalls.length;
      await h.executeCommand("flotilla.reloadBranchDiff");
      assert.equal(h.diffCalls.length, diffBeforeMod + 1, "must reload single-file Modified tab via vscode.diff");
      assert.equal(h.multiDiffCalls.length, multiBeforeMod, "must not jump into Multi-Diff tab");
      assert.ok(h.group.tabs.includes(bgMultiTab), "background Multi-Diff tab must not be closed");

      // Reload single-file Deleted tab.
      h.group.activeTab = singleDelTab;
      const multiBeforeDel = h.multiDiffCalls.length;
      const changesBeforeDel = h.changesCalls.length;
      await h.executeCommand("flotilla.reloadBranchDiff");
      assert.equal(
        h.changesCalls.length,
        changesBeforeDel + 1,
        "must reload single-file Deleted tab via single-file vscode.changes",
      );
      assert.equal(h.changesCalls.at(-1)!.resources.length, 1);
      assert.equal(h.multiDiffCalls.length, multiBeforeDel, "must not jump into Multi-Diff tab");
      assert.ok(h.group.tabs.includes(bgMultiTab), "background Multi-Diff tab must remain open");
    } finally {
      await backend.close();
    }
  });

  it("D6 & D7: committed comparisons omit resourceUri on files (M/A/D/R) and folders while Working Tree retains file:// resourceUri", async () => {
    const repo = createRichRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      // D7: Working Tree comparison retains file:// resourceUri on files and folders.
      repo.write("notes/untracked.txt", "u\n");
      await h.executeCommand("flotilla.refreshBranchReview");
      const wtFiles = await tree.getChildren();
      assert.ok(wtFiles.length >= 4);
      for (const file of wtFiles) {
        const item = await tree.getTreeItem(file);
        assert.equal(item.resourceUri?.scheme, "file", `Working Tree file ${file.relPath}`);
        assert.equal(item.resourceUri?.fsPath, path.join(repo.repoRoot, file.relPath));
      }

      // Check Working Tree folder grouping.
      await h.executeCommand("flotilla.toggleReviewGrouping");
      const wtRootNodes = await tree.getChildren();
      let wtFolderCount = 0;
      for (const node of wtRootNodes) {
        const item = await tree.getTreeItem(node);
        if (item.collapsibleState === 1 || item.collapsibleState === 2) {
          wtFolderCount += 1;
          assert.equal(item.resourceUri?.scheme, "file", `Working Tree folder ${String(item.label)}`);
          assert.equal(item.resourceUri?.fsPath, path.join(repo.repoRoot, String(item.label)));
        }
      }
      assert.ok(wtFolderCount >= 2);
      await h.executeCommand("flotilla.toggleReviewGrouping");

      // D6: Committed branch-to-branch comparison (main -> feature) has resourceUri === undefined on all M/A/D/R files and folders.
      await pickDiffBranches(h, "main", "feature");
      const committedFiles = await tree.getChildren();
      const statuses = new Set(committedFiles.map((f) => f.status));
      for (const expectedStatus of ["M", "A", "D", "R"] as const) {
        assert.ok(statuses.has(expectedStatus), `expected status ${expectedStatus} in committed diff`);
      }

      // Add a draft comment on src/mod.ts so we also verify comment count stays intact.
      const modFile = committedFiles.find((f) => f.relPath === "src/mod.ts")!;
      h.inputBoxQueue.push(() => "looks good");
      await h.executeCommand("flotilla.addResourceToReview", modFile);

      // Mark src/added.ts viewed to verify checkbox state stays intact.
      const addedFile = committedFiles.find((f) => f.relPath === "src/added.ts")!;
      view.fireCheckboxChange([[addedFile, 1]]);
      await waitFor(() => (view.description ?? "").includes("1/"));

      for (const file of committedFiles) {
        const item = await tree.getTreeItem(file);
        assert.equal(item.resourceUri, undefined, `committed ${file.status} file ${file.relPath} must omit resourceUri`);
        assert.equal(item.label, path.posix.basename(file.relPath));
        assert.ok(item.id && item.id.includes(file.relPath));
        assert.equal(item.checkboxState, file.relPath === "src/added.ts" ? 1 : 0);
        assert.ok(item.tooltip instanceof MockMarkdownString);
        assert.ok(item.tooltip.value.includes(`**${file.relPath}**`));
        assert.deepEqual(item.command, {
          title: "Open Diff",
          command: "flotilla.openBranchDiff",
          arguments: [file],
        });
        if (file.status === "A") {
          assert.match(String(item.description), /Added/);
        }
        if (file.status === "D") {
          assert.match(String(item.description), /Deleted/);
        }
        if (file.relPath === "src/mod.ts") {
          assert.match(String(item.description), /1 comment/);
        }
      }

      // Folder grouping in committed mode also omits resourceUri on every folder and child file.
      await h.executeCommand("flotilla.toggleReviewGrouping");
      let committedFolderCount = 0;
      const walk = async (parent?: ChangedFile) => {
        const nodes = await tree.getChildren(parent);
        for (const node of nodes) {
          const item = await tree.getTreeItem(node);
          assert.equal(item.resourceUri, undefined, `committed node ${String(item.label)} must omit resourceUri`);
          if (item.collapsibleState === 1 || item.collapsibleState === 2) {
            committedFolderCount += 1;
            await walk(node);
          }
        }
      };
      await walk();
      assert.ok(committedFolderCount >= 3);
    } finally {
      await backend.close();
    }
  });

  it("D8: addResourceToReview on committed items (resourceUri === undefined) resolves rightUri ?? leftUri with snapshot reviewContext", async () => {
    const repo = createRichRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      await pickDiffBranches(h, "main", "feature");
      const files = await tree.getChildren();
      const modFile = files.find((f) => f.relPath === "src/mod.ts")!;
      const addedFile = files.find((f) => f.relPath === "src/added.ts")!;
      const delFile = files.find((f) => f.relPath === "legacy/del.txt")!;

      for (const f of [modFile, addedFile, delFile]) {
        assert.equal((await tree.getTreeItem(f)).resourceUri, undefined);
      }

      h.inputBoxQueue.push(() => "comment on modified");
      await h.executeCommand("flotilla.addResourceToReview", modFile);
      h.inputBoxQueue.push(() => "comment on added");
      await h.executeCommand("flotilla.addResourceToReview", addedFile);
      h.inputBoxQueue.push(() => "comment on deleted");
      await h.executeCommand("flotilla.addResourceToReview", delFile);

      // Jump to each comment via manageReviewComments and verify exact target URI (rightUri for M/A, leftUri for D).
      const checkJump = async (body: string, expectedRef: string, expectedRelPath: string) => {
        h.quickPickQueue.push(choose(new RegExp(body)), choose(/Jump/i));
        await h.executeCommand("flotilla.manageReviewComments");
        const jumped = h.shown.at(-1)?.uri;
        assert.ok(jumped, `expected jump URI for ${body}`);
        assert.equal(jumped.scheme, "flotilla-base");
        assert.deepEqual(parseBaseUriQuery(jumped.query), {
          repoRoot: fs.realpathSync(repo.repoRoot),
          ref: expectedRef,
          relPath: expectedRelPath,
          empty: false,
        });
      };

      await checkJump("comment on modified", repo.featureSha, "src/mod.ts");
      await checkJump("comment on added", repo.featureSha, "src/added.ts");
      await checkJump("comment on deleted", repo.mainSha, "legacy/del.txt");

      // Send review comments and verify snapshot reviewContext is included.
      await h.executeCommand("flotilla.sendReviewComments");
      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      const sentText = String(sends[0].text);
      assert.ok(sentText.includes("main ↔ feature (tips)"), sentText);
      assert.ok(sentText.includes(repo.mainSha), sentText);
      assert.ok(sentText.includes(repo.featureSha), sentText);
      assert.ok(sentText.includes("comment on modified"), sentText);
      assert.ok(sentText.includes("comment on added"), sentText);
      assert.ok(sentText.includes("comment on deleted"), sentText);
    } finally {
      await backend.close();
    }
  });

  it("D9: openAllBranchDiffs uses _workbench.openMultiDiffEditor with deterministic multiDiffSourceUri and falls back to vscode.changes on error", async () => {
    const repo = createRichRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      await waitFor(() => Boolean(view.description));

      await pickDiffBranches(h, "main", "feature");
      const snapshot = (await loadBranchReview(repo.repoRoot, "main", undefined, "feature", "tips"))!;
      const expectedSourceUri = MockUri.from(buildMultiDiffSourceUriComponents(snapshot));
      const expectedTitle = `Branch Review: ${formatReviewScope(snapshot)}`;

      // D9 happy path
      assert.equal(h.multiDiffCalls.length, 1);
      assert.equal(h.changesCalls.length, 0);
      const call = h.multiDiffCalls[0];
      assert.equal(call.multiDiffSourceUri?.scheme, MULTI_DIFF_URI_SCHEME);
      assert.equal(call.multiDiffSourceUri?.toString(), expectedSourceUri.toString());
      assert.equal(call.title, expectedTitle);
      assert.equal(call.resources?.length, snapshot.files.length);

      const byPath = new Map(
        call.resources!.map((r) => {
          const uri = r.modifiedUri ?? r.originalUri!;
          const parsed = parseBaseUriQuery(uri.query);
          return [parsed?.relPath ?? "", r];
        }),
      );
      // M has both sides, A has only modifiedUri, D has only originalUri, R has originalUri(oldPath) & modifiedUri(relPath).
      const modRes = byPath.get("src/mod.ts")!;
      assert.equal(parseBaseUriQuery(modRes.originalUri!.query)?.ref, repo.mainSha);
      assert.equal(parseBaseUriQuery(modRes.modifiedUri!.query)?.ref, repo.featureSha);

      const addRes = byPath.get("src/added.ts")!;
      assert.equal(addRes.originalUri, undefined);
      assert.equal(parseBaseUriQuery(addRes.modifiedUri!.query)?.ref, repo.featureSha);

      const delRes = byPath.get("legacy/del.txt")!;
      assert.equal(parseBaseUriQuery(delRes.originalUri!.query)?.ref, repo.mainSha);
      assert.equal(delRes.modifiedUri, undefined);

      const renRes = byPath.get("docs/renamed.md")!;
      assert.equal(parseBaseUriQuery(renRes.originalUri!.query)?.relPath, "docs/old.md");
      assert.equal(parseBaseUriQuery(renRes.modifiedUri!.query)?.relPath, "docs/renamed.md");

      // D9 fallback when _workbench.openMultiDiffEditor rejects
      h.failMultiDiff = true;
      await h.executeCommand("flotilla.openAllBranchDiffs");
      assert.equal(h.multiDiffCalls.length, 2, "must attempt _workbench.openMultiDiffEditor first");
      assert.equal(h.changesCalls.length, 1, "must fall back to vscode.changes");
      assert.equal(h.changesCalls[0].title, expectedTitle);
      assert.equal(h.changesCalls[0].resources.length, snapshot.files.length);
    } finally {
      await backend.close();
    }
  });

  it("D10: openBranchDiff reveals M/R/A/U/D files inside an open Multi-Diff tab in active or inactive tab group without calling vscode.diff or vscode.changes", async () => {
    const repo = createRichRepo();
    repo.write("notes/untracked.txt", "hello\n");
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      await h.executeCommand("flotilla.openAllBranchDiffs");
      const openCall = h.multiDiffCalls[0];
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);

      // Move Multi-Diff tab into an inactive second tab group to verify tabGroups.all matching.
      h.republishTabGroups(2);
      const multiTab = branchReviewMultiDiffTabs(h)[0];
      h.groups[0].tabs.splice(h.groups[0].tabs.indexOf(multiTab), 1);
      multiTab.group = h.groups[1];
      h.groups[1].tabs.push(multiTab);
      h.groups[1].activeTab = multiTab;
      const otherTab: MockTab = { label: "README.md", input: undefined, group: h.groups[0] };
      h.groups[0].tabs.push(otherTab);
      h.groups[0].activeTab = otherTab;

      const files = await tree.getChildren();
      const byStatus = (rel: string) => files.find((f) => f.relPath === rel)!;
      const testCases: Array<{ file: ChangedFile; expectLeft: boolean; expectRight: boolean; leftRel?: string }> = [
        { file: byStatus("src/mod.ts"), expectLeft: true, expectRight: true },
        { file: byStatus("docs/renamed.md"), expectLeft: true, expectRight: true, leftRel: "docs/old.md" },
        { file: byStatus("src/added.ts"), expectLeft: false, expectRight: true },
        { file: byStatus("notes/untracked.txt"), expectLeft: false, expectRight: true },
        { file: byStatus("legacy/del.txt"), expectLeft: true, expectRight: false },
      ];

      for (const tc of testCases) {
        await h.executeCommand("flotilla.openBranchDiff", tc.file);
        assert.equal(h.diffCalls.length, 0, `must not call vscode.diff for ${tc.file.relPath}`);
        assert.equal(h.changesCalls.length, 0, `must not call vscode.changes for ${tc.file.relPath}`);
        const revealCall = h.multiDiffCalls.at(-1)!;
        assert.equal(revealCall.multiDiffSourceUri?.toString(), openCall.multiDiffSourceUri?.toString());
        assert.equal(revealCall.title, openCall.title);
        assert.equal(revealCall.resources?.length, openCall.resources?.length);
        assert.ok(revealCall.reveal, `expected reveal payload for ${tc.file.relPath}`);

        if (tc.expectLeft && tc.expectRight) {
          assert.ok(revealCall.reveal.originalUri, `expected originalUri for ${tc.file.relPath}`);
          assert.ok(revealCall.reveal.modifiedUri, `expected modifiedUri for ${tc.file.relPath}`);
          assert.equal(
            parseBaseUriQuery(revealCall.reveal.originalUri.query)?.relPath,
            tc.leftRel ?? tc.file.relPath,
          );
          assert.equal(revealCall.reveal.modifiedUri.fsPath, path.join(repo.repoRoot, tc.file.relPath));
        } else if (!tc.expectLeft && tc.expectRight) {
          assert.equal("originalUri" in revealCall.reveal, false, `A/U reveal must omit originalUri for ${tc.file.relPath}`);
          assert.equal(revealCall.reveal.modifiedUri?.fsPath, path.join(repo.repoRoot, tc.file.relPath));
        } else {
          assert.equal("modifiedUri" in revealCall.reveal, false, `D reveal must omit modifiedUri for ${tc.file.relPath}`);
          assert.equal(parseBaseUriQuery(revealCall.reveal.originalUri!.query)?.relPath, tc.file.relPath);
        }
        assert.equal(branchReviewMultiDiffTabs(h).length, 1, "reveal must never duplicate Multi-Diff tab");
      }
    } finally {
      await backend.close();
    }
  });

  it("D11: openBranchDiff falls back when reveal fails and opens single-file diff directly when no matching Multi-Diff tab is open", async () => {
    const repo = createRichRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      const files = await tree.getChildren();
      const modFile = files.find((f) => f.relPath === "src/mod.ts")!;
      const delFile = files.find((f) => f.relPath === "legacy/del.txt")!;

      // D11(b) Case 1: no Multi-Diff tab open -> calls vscode.diff directly without calling _workbench.openMultiDiffEditor.
      await h.executeCommand("flotilla.openBranchDiff", modFile);
      assert.equal(h.multiDiffCalls.length, 0);
      assert.equal(h.diffCalls.length, 1);

      // D11(a): Multi-Diff tab open, then _workbench.openMultiDiffEditor rejects during reveal -> falls back to vscode.diff / vscode.changes.
      await h.executeCommand("flotilla.openAllBranchDiffs");
      assert.equal(h.multiDiffCalls.length, 1);
      h.failMultiDiff = true;

      await h.executeCommand("flotilla.openBranchDiff", modFile);
      assert.equal(h.multiDiffCalls.length, 2, "must attempt reveal before falling back");
      assert.equal(h.diffCalls.length, 2, "M file fallback must use vscode.diff");

      await h.executeCommand("flotilla.openBranchDiff", delFile);
      assert.equal(h.multiDiffCalls.length, 3, "must attempt reveal before falling back");
      assert.equal(h.changesCalls.length, 1, "D file fallback must use single-file vscode.changes");
      assert.equal(h.changesCalls[0].resources.length, 1);

      // D11(b) Case 2: Multi-Diff tab closed -> openBranchDiff goes straight to vscode.diff without calling _workbench.openMultiDiffEditor.
      h.failMultiDiff = false;
      const openTabs = branchReviewMultiDiffTabs(h);
      await (h.vscode.window as { tabGroups: { close(t: MockTab[]): Promise<boolean> } }).tabGroups.close(openTabs);
      assert.equal(branchReviewMultiDiffTabs(h).length, 0);

      const multiCountClosed = h.multiDiffCalls.length;
      const diffCountClosed = h.diffCalls.length;
      await h.executeCommand("flotilla.openBranchDiff", modFile);
      assert.equal(h.multiDiffCalls.length, multiCountClosed, "closed Multi-Diff tab must not invoke openMultiDiffEditor");
      assert.equal(h.diffCalls.length, diffCountClosed + 1);

      // D11(b) Case 3: Multi-Diff tab open for a DIFFERENT comparison key (e.g. pickReviewBase changes current without reopening Multi-Diff).
      await h.executeCommand("flotilla.openAllBranchDiffs");
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      repo.write("src/mod.ts", "export const v = 999;\n");
      h.quickPickQueue.push((items) => items.find((i) => itemLabel(i) === "HEAD"));
      await h.executeCommand("flotilla.pickReviewBase");
      const newFiles = await tree.getChildren();
      const newMod = newFiles.find((f) => f.relPath === "src/mod.ts")!;
      const multiCountDiffKey = h.multiDiffCalls.length;
      const diffCountDiffKey = h.diffCalls.length;
      await h.executeCommand("flotilla.openBranchDiff", newMod);
      assert.equal(
        h.multiDiffCalls.length,
        multiCountDiffKey,
        "mismatched Multi-Diff tab comparison key must not invoke openMultiDiffEditor",
      );
      assert.equal(h.diffCalls.length, diffCountDiffKey + 1);
    } finally {
      await backend.close();
    }
  });

  async function startFakeGitLabFixture(): Promise<{
    rootDir: string;
    bareDir: string;
    srcDir: string;
    localRepo: string;
    originUrl: string;
    token: string;
    mainSha: string;
    mr24HeadSha: string;
    mr24BaseSha: string;
    mr25HeadSha: string;
    mrState: Map<number, Record<string, unknown>>;
    mrRequests: { url: string; token?: string }[];
    failApi: boolean;
    pushNewMr24Commit: (relPath: string, content: string) => string;
    close: () => Promise<void>;
  }> {
    const rootDir = fs.mkdtempSync(path.join(os.tmpdir(), "flotilla-gitlab-e2e-"));
    tempGitDirs.push(rootDir);
    const bareDir = path.join(rootDir, "art/tools/app.git");
    fs.mkdirSync(bareDir, { recursive: true });
    gitSync(bareDir, ["init", "--bare", "-b", "main"]);

    const srcDir = path.join(rootDir, "src");
    gitSync(rootDir, ["clone", bareDir, srcDir]);
    gitSync(srcDir, ["config", "user.name", "Flotilla Test"]);
    gitSync(srcDir, ["config", "user.email", "test@flotilla.local"]);
    fs.writeFileSync(path.join(srcDir, "app.ts"), "export const v = 1;\n");
    gitSync(srcDir, ["add", "-A"]);
    gitSync(srcDir, ["commit", "-qm", "initial"]);
    gitSync(srcDir, ["push", "-q", "origin", "main"]);
    const baseSha = gitSync(srcDir, ["rev-parse", "HEAD"]);

    // Clone localRepo BEFORE creating MR commits so localRepo genuinely needs git fetch!
    const localRepo = path.join(rootDir, "local");
    gitSync(rootDir, ["clone", bareDir, localRepo]);
    gitSync(localRepo, ["config", "user.name", "Flotilla Test"]);
    gitSync(localRepo, ["config", "user.email", "test@flotilla.local"]);

    // Advance main on remote after split so mergeBase excludes main-only commits.
    fs.writeFileSync(path.join(srcDir, "main-after-split.ts"), "export const mainOnly = true;\n");
    gitSync(srcDir, ["add", "-A"]);
    gitSync(srcDir, ["commit", "-qm", "advance main after split"]);
    gitSync(srcDir, ["push", "-q", "origin", "main"]);
    const mainSha = gitSync(srcDir, ["rev-parse", "HEAD"]);

    // MR !24: pushed ONLY to refs/merge-requests/24/head (no feat-24 branch on remote).
    gitSync(srcDir, ["checkout", "-qb", "feat/mr-24", baseSha]);
    fs.writeFileSync(path.join(srcDir, "app.ts"), "export const v = 2;\n");
    fs.writeFileSync(path.join(srcDir, "mr24.ts"), "export const mr = 24;\n");
    gitSync(srcDir, ["add", "-A"]);
    gitSync(srcDir, ["commit", "-qm", "MR 24 commit"]);
    const mr24HeadSha = gitSync(srcDir, ["rev-parse", "HEAD"]);
    gitSync(srcDir, ["push", "-q", "origin", "HEAD:refs/merge-requests/24/head"]);

    // MR !25: pushed ONLY as branch feat/mr-25 (no refs/merge-requests/25/head -> tests fallback fetch).
    gitSync(srcDir, ["checkout", "-qb", "feat/mr-25", baseSha]);
    fs.writeFileSync(path.join(srcDir, "mr25.ts"), "export const mr = 25;\n");
    gitSync(srcDir, ["add", "-A"]);
    gitSync(srcDir, ["commit", "-qm", "MR 25 commit"]);
    const mr25HeadSha = gitSync(srcDir, ["rev-parse", "HEAD"]);
    gitSync(srcDir, ["push", "-q", "origin", "feat/mr-25"]);

    gitSync(bareDir, ["update-server-info"]);

    const mrState = new Map<number, Record<string, unknown>>();
    const mrRequests: { url: string; token?: string }[] = [];
    const token = "glpat-e2e-secret-token";
    const fixture = { failApi: false };

    const server = http.createServer((req, res) => {
      const reqUrl = req.url ?? "/";
      const cleanPath = reqUrl.split("?")[0];

      if (cleanPath.startsWith("/api/v4/projects/")) {
        mrRequests.push({
          url: reqUrl,
          token: typeof req.headers["private-token"] === "string" ? req.headers["private-token"] : undefined,
        });
        if (fixture.failApi) {
          res.writeHead(503, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ message: "Service Unavailable" }));
          return;
        }
        const match = /^\/api\/v4\/projects\/([^/]+)\/merge_requests\/(\d+)$/.exec(cleanPath);
        if (!match || req.headers["private-token"] !== token) {
          res.writeHead(401, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ message: "Unauthorized" }));
          return;
        }
        const project = decodeURIComponent(match[1]);
        const iid = Number(match[2]);
        const data = project === "art/tools/app" ? mrState.get(iid) : undefined;
        if (!data) {
          res.writeHead(404, { "Content-Type": "application/json" });
          res.end(JSON.stringify({ message: "Not Found" }));
          return;
        }
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify(data));
        return;
      }

      // Serve bare repo files over Git dumb HTTP transport.
      const rel = cleanPath.replace(/^\/+/, "");
      const filePath = path.resolve(rootDir, rel);
      if (!filePath.startsWith(rootDir + path.sep) || !fs.existsSync(filePath) || !fs.statSync(filePath).isFile()) {
        res.writeHead(404);
        res.end("Not Found");
        return;
      }
      res.writeHead(200);
      fs.createReadStream(filePath).pipe(res);
    });

    await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
    const port = (server.address() as { port: number }).port;
    const originUrl = `http://127.0.0.1:${port}`;
    gitSync(localRepo, ["remote", "set-url", "origin", `${originUrl}/art/tools/app.git`]);

    mrState.set(24, {
      iid: 24,
      title: "Implement MR 24",
      state: "opened",
      web_url: `${originUrl}/art/tools/app/-/merge_requests/24`,
      source_branch: "feat/mr-24",
      target_branch: "main",
      sha: mr24HeadSha,
      diff_refs: { head_sha: mr24HeadSha, base_sha: baseSha },
      head_pipeline: { status: "running", web_url: `${originUrl}/art/tools/app/-/pipelines/240` },
    });
    mrState.set(25, {
      iid: 25,
      title: "Implement MR 25",
      state: "opened",
      web_url: `${originUrl}/art/tools/app/-/merge_requests/25`,
      source_branch: "feat/mr-25",
      target_branch: "main",
      sha: mr25HeadSha,
      diff_refs: { head_sha: mr25HeadSha, base_sha: baseSha },
      head_pipeline: { status: "success", web_url: `${originUrl}/art/tools/app/-/pipelines/250` },
    });

    const pushNewMr24Commit = (relPath: string, content: string): string => {
      gitSync(srcDir, ["checkout", "-q", "feat/mr-24"]);
      fs.writeFileSync(path.join(srcDir, relPath), content);
      gitSync(srcDir, ["add", "-A"]);
      gitSync(srcDir, ["commit", "-qm", `update ${relPath}`]);
      const newSha = gitSync(srcDir, ["rev-parse", "HEAD"]);
      gitSync(srcDir, ["push", "-qf", "origin", "HEAD:refs/merge-requests/24/head"]);
      gitSync(bareDir, ["update-server-info"]);
      const prev = mrState.get(24)!;
      mrState.set(24, {
        ...prev,
        sha: newSha,
        diff_refs: { head_sha: newSha, base_sha: baseSha },
        head_pipeline: { status: "success", web_url: `${originUrl}/art/tools/app/-/pipelines/241` },
      });
      return newSha;
    };

    return {
      rootDir,
      bareDir,
      srcDir,
      localRepo,
      originUrl,
      token,
      mainSha,
      mr24HeadSha,
      mr24BaseSha: baseSha,
      mr25HeadSha,
      mrState,
      mrRequests,
      get failApi() { return fixture.failApi; },
      set failApi(v: boolean) { fixture.failApi = v; },
      pushNewMr24Commit,
      close: async () => {
        await new Promise<void>((resolve) => server.close(() => resolve()));
      },
    };
  }

  it("D16: openGitLabMr resolves repo (including external session dir), fetches refs/merge-requests/<iid>/head and sourceBranch fallback, sets mergeBase MR diff, badges, context key, and auto-pins matching session", async () => {
    const gl = await startFakeGitLabFixture();
    const otherWorkspace = makeTempGitRepo("flotilla-other-ws-");
    fs.writeFileSync(path.join(otherWorkspace, "other.txt"), "hello\n");
    gitSync(otherWorkspace, ["add", "-A"]);
    gitSync(otherWorkspace, ["commit", "-qm", "init"]);

    const prevUrl = process.env.GITLAB_URL;
    const prevToken = process.env.GITLAB_TOKEN;
    process.env.GITLAB_URL = gl.originUrl;
    process.env.GITLAB_TOKEN = gl.token;

    const backend = await startBackend({
      mrWorker: makeSession({ dir: gl.localRepo, worktree: { branch: "feat/mr-24" } }),
      mainWorker: makeSession({ dir: gl.localRepo, worktree: { branch: "main" } }),
      unrelated: makeSession({ dir: otherWorkspace }),
    });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      // Workspace only contains otherWorkspace; gl.localRepo is discovered from Flotilla session dir!
      h.setWorkspaceFolders([otherWorkspace]);
      const ext = await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description) && h.statusBarItems[0]?.text.includes("unrelated"));

      // Open MR !24 by URL via inputBox (no initialInput) -> fetches refs/merge-requests/24/head.
      h.inputBoxQueue.push(() => `${gl.originUrl}/art/tools/app/-/merge_requests/24/diffs#note_1`);
      await h.executeCommand("flotilla.openGitLabMr");

      assert.equal(h.inputBoxQueue.length, 0, "should prompt when initialInput is omitted");
      assert.equal(h.contextKeys.get("flotilla.hasActiveMr"), true);
      assert.match(view.description ?? "", /MR !24/);
      assert.match(view.description ?? "", /CI:\s*running/i);

      // Shows MR changes since split (app.ts + mr24.ts), NOT main-after-split.ts.
      const mr24Files = await tree.getChildren();
      assert.deepEqual(mr24Files.map((f) => f.relPath), ["app.ts", "mr24.ts"]);
      // D6: committed GitLab MR items omit resourceUri.
      for (const f of mr24Files) {
        assert.equal((await tree.getTreeItem(f)).resourceUri, undefined);
      }
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);

      // Matched and pinned mrWorker (same repo + sourceBranch === feat/mr-24).
      assert.equal(ext.workspaceState.get("flotilla.pinnedSession"), "mrWorker");
      assert.match(h.statusBarItems[0]?.text ?? "", /mrWorker/);

      // Open MR !25 passing initialInput directly (skips inputBox) -> falls back to fetching sourceBranch feat/mr-25.
      // Because neither session has branch feat/mr-25 and two sessions share gl.localRepo, pinnedName stays unchanged!
      h.inputBoxQueue.push(() => {
        throw new Error("showInputBox must be skipped when initialInput is passed");
      });
      await h.executeCommand("flotilla.openGitLabMr", "!25");
      assert.equal(h.inputBoxQueue.length, 1, "initialInput must bypass showInputBox");
      assert.equal(h.contextKeys.get("flotilla.hasActiveMr"), true);
      assert.match(view.description ?? "", /MR !25/);
      assert.match(view.description ?? "", /CI:\s*success/i);
      const mr25Files = await tree.getChildren();
      assert.deepEqual(mr25Files.map((f) => f.relPath), ["mr25.ts"]);
      assert.equal(branchReviewMultiDiffTabs(h).length, 1, "must replace previous MR Multi-Diff tab");
      assert.equal(
        ext.workspaceState.get("flotilla.pinnedSession"),
        "mrWorker",
        "ambiguous repo sessions must leave pinnedName unchanged",
      );
    } finally {
      if (prevUrl === undefined) delete process.env.GITLAB_URL;
      else process.env.GITLAB_URL = prevUrl;
      if (prevToken === undefined) delete process.env.GITLAB_TOKEN;
      else process.env.GITLAB_TOKEN = prevToken;
      await backend.close();
      await gl.close();
    }
  });

  it("D17: openMrInGitLab opens webUrl or warns when inactive; refresh re-fetches live MR metadata with fallback; pickReviewRepo and diffBranches clear activeMr", async () => {
    const gl = await startFakeGitLabFixture();
    const secondRepo = makeTempGitRepo("flotilla-second-repo-");
    fs.writeFileSync(path.join(secondRepo, "b.txt"), "hello\n");
    gitSync(secondRepo, ["add", "-A"]);
    gitSync(secondRepo, ["commit", "-qm", "init second"]);
    const prevUrl = process.env.GITLAB_URL;
    const prevToken = process.env.GITLAB_TOKEN;
    process.env.GITLAB_URL = gl.originUrl;
    process.env.GITLAB_TOKEN = gl.token;

    const backend = await startBackend({
      solo: makeSession({ dir: gl.localRepo }),
    });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([gl.localRepo, secondRepo]);
      await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      // Inactive MR -> openMrInGitLab warns and does not open URL.
      await h.executeCommand("flotilla.openMrInGitLab");
      assert.equal(h.openedUrls.length, 0);
      assert.equal(h.warningMessages.at(-1), "Flotilla: No active GitLab MR.");

      // Activate MR !24.
      await h.executeCommand("flotilla.openGitLabMr", "!24");
      assert.equal(h.contextKeys.get("flotilla.hasActiveMr"), true);
      assert.match(view.description ?? "", /CI:\s*running/i);

      // Active MR -> openMrInGitLab opens webUrl.
      await h.executeCommand("flotilla.openMrInGitLab");
      assert.equal(h.openedUrls.at(-1), `${gl.originUrl}/art/tools/app/-/merge_requests/24`);

      // Push a new commit to MR !24 and update pipeline to success; refreshBranchReview picks up both!
      gl.pushNewMr24Commit("mr24-v2.ts", "export const v2 = true;\n");
      const apiCallsBefore = gl.mrRequests.length;
      await h.executeCommand("flotilla.refreshBranchReview");
      assert.ok(gl.mrRequests.length > apiCallsBefore, "refresh must re-fetch live MR metadata");
      assert.match(view.description ?? "", /MR !24/);
      assert.match(view.description ?? "", /CI:\s*success/i);
      assert.deepEqual((await tree.getChildren()).map((f) => f.relPath), ["app.ts", "mr24-v2.ts", "mr24.ts"]);

      // When GitLab API is temporarily unreachable, reloadBranchDiff falls back to cached MR metadata cleanly.
      gl.failApi = true;
      await h.executeCommand("flotilla.reloadBranchDiff");
      assert.equal(h.contextKeys.get("flotilla.hasActiveMr"), true);
      assert.match(view.description ?? "", /MR !24/);
      assert.deepEqual((await tree.getChildren()).map((f) => f.relPath), ["app.ts", "mr24-v2.ts", "mr24.ts"]);
      gl.failApi = false;

      // Switching repo via pickReviewRepo clears activeMr and flotilla.hasActiveMr.
      h.quickPickQueue.push((items) => items.find((i) => itemText(i).includes(path.basename(secondRepo))));
      await h.executeCommand("flotilla.pickReviewRepo");
      assert.equal(h.contextKeys.get("flotilla.hasActiveMr"), false);
      assert.doesNotMatch(view.description ?? "", /MR !24/);

      // Re-open MR !24, then clear via diffBranches (workspace has 2 repos so diffBranches prompts Repo -> Base -> Target).
      await h.executeCommand("flotilla.openGitLabMr", `${gl.originUrl}/art/tools/app/-/merge_requests/24`);
      assert.equal(h.contextKeys.get("flotilla.hasActiveMr"), true);

      await pickDiffBranches(h, "main", "Working Tree", fs.realpathSync(gl.localRepo));
      assert.equal(h.contextKeys.get("flotilla.hasActiveMr"), false);
      assert.doesNotMatch(view.description ?? "", /MR !24/);

      const openedBefore = h.openedUrls.length;
      await h.executeCommand("flotilla.openMrInGitLab");
      assert.equal(h.openedUrls.length, openedBefore);
      assert.equal(h.warningMessages.at(-1), "Flotilla: No active GitLab MR.");
    } finally {
      if (prevUrl === undefined) delete process.env.GITLAB_URL;
      else process.env.GITLAB_URL = prevUrl;
      if (prevToken === undefined) delete process.env.GITLAB_TOKEN;
      else process.env.GITLAB_TOKEN = prevToken;
      await backend.close();
      await gl.close();
    }
  });

  it("D37 (Property): any sequence of openAllBranchDiffs, reloadBranchDiff, openBranchDiff, and mode toggles never produces more than 1 Branch Review Multi-Diff tab", async () => {
    const repo = createRichRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h);
      const view = h.treeViews[0] as MockTreeView<ChangedFile>;
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      let seed = 0x1337c0de;
      const nextRand = () => {
        seed = (seed + 0x6d2b79f5) >>> 0;
        let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
        t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
        return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
      };

      const ops = [
        "openAll",
        "reload",
        "openFile",
        "sinceSplit",
        "tips",
        "toggleMode",
        "republish",
      ] as const;

      for (let step = 0; step < 30; step++) {
        const op = step === 0 ? "openAll" : ops[Math.floor(nextRand() * ops.length)];
        if (op === "openAll") {
          await h.executeCommand("flotilla.openAllBranchDiffs");
        } else if (op === "reload") {
          await h.executeCommand("flotilla.reloadBranchDiff");
        } else if (op === "openFile") {
          const files = await tree.getChildren();
          if (files.length > 0) {
            const pick = files[Math.floor(nextRand() * files.length)];
            await h.executeCommand("flotilla.openBranchDiff", pick);
          }
        } else if (op === "sinceSplit") {
          await h.executeCommand("flotilla.compareReviewSinceSplit");
        } else if (op === "tips") {
          await h.executeCommand("flotilla.compareReviewTips");
        } else if (op === "toggleMode") {
          await h.executeCommand("flotilla.toggleReviewDiffMode");
        } else if (op === "republish") {
          h.republishTabGroups(nextRand() < 0.5 ? 1 : 2);
        }

        const count = branchReviewMultiDiffTabs(h).length;
        assert.ok(
          count <= 1,
          `step ${step} (${op}): expected <= 1 Branch Review Multi-Diff tab, got ${count}`,
        );
      }
    } finally {
      await backend.close();
    }
  });
});

describe("Wave 2 (vscode-ext-batch): Review rounds, persistent review threads, Review Inbox, and Specs & Starred", () => {
  function findTreeView<T = unknown>(h: MockHarness, viewId: string): MockTreeView<T> {
    const view = h.treeViews.find((v) => v.viewId === viewId);
    assert.ok(view, `expected TreeView ${viewId} to be registered`);
    return view as unknown as MockTreeView<T>;
  }

  function findCommentController(h: MockHarness, id: string) {
    const ctrl = h.commentControllers.find((c) => c.id === id);
    assert.ok(ctrl, `expected CommentController ${id} to be registered`);
    return ctrl;
  }

  async function waitForAsync(pred: () => Promise<boolean>, timeoutMs = 2000): Promise<void> {
    const deadline = Date.now() + timeoutMs;
    while (Date.now() < deadline) {
      if (await pred()) {
        return;
      }
      await new Promise((r) => setTimeout(r, 10));
    }
    assert.ok(await pred(), "async condition did not become true within timeout");
  }

  function branchReviewMultiDiffTabs(h: MockHarness): MockTab[] {
    return h.groups.flatMap((g) => g.tabs).filter((t) => t.label.startsWith("Branch Review:"));
  }

  function createFeatureRepo(): {
    repoRoot: string;
    git: (...args: string[]) => string;
    write: (rel: string, content: string) => void;
    commitFile: (rel: string, content: string, msg: string) => string;
    mainSha: string;
    round1Sha: string;
  } {
    const repoRoot = makeTempGitRepo("flotilla-w2-");
    const git = (...args: string[]) => gitSync(repoRoot, args);
    const write = (rel: string, content: string) => {
      const p = path.join(repoRoot, rel);
      fs.mkdirSync(path.dirname(p), { recursive: true });
      fs.writeFileSync(p, content);
    };
    const commitFile = (rel: string, content: string, msg: string): string => {
      write(rel, content);
      git("add", "-A");
      git("commit", "-qm", msg);
      return git("rev-parse", "HEAD");
    };

    const mainSha = commitFile("src/base.ts", "export const base = 1;\n", "initial");
    git("checkout", "-qb", "feature");
    write("src/mod.ts", "export const a = 1;\nexport const b = 2;\n");
    write("src/added.ts", "export const added = true;\n");
    git("add", "-A");
    git("commit", "-qm", "round 1 changes");
    const round1Sha = git("rev-parse", "HEAD");
    return { repoRoot, git, write, commitFile, mainSha, round1Sha };
  }

  async function pickDiffBranchesW2(
    h: MockHarness,
    base: string,
    target: string,
    repoMatch?: string,
  ): Promise<void> {
    if (repoMatch) {
      h.quickPickQueue.push((items) => items.find((i) => itemText(i).includes(repoMatch)));
    }
    h.quickPickQueue.push(
      (items) => items.find((i) => itemLabel(i) === base),
      (items) => items.find((i) => itemLabel(i) === target || itemLabel(i).includes(target)),
    );
    await h.executeCommand("flotilla.diffBranches");
    assert.equal(h.quickPickQueue.length, 0, "expected diffBranches quickPicks to be consumed");
  }

  it("D18: finishReviewRound saves & increments ReviewRoundCheckpoint, preserves unsent drafts, and warns on unborn repo", async () => {
    const repo = createFeatureRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.setWorkspaceFolders([repo.repoRoot]);
      const ext = await activateExtension(h);
      const view = findTreeView<ChangedFile>(h, "flotilla.branchReview");
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      await pickDiffBranchesW2(h, "main", "feature");

      // Add an unsent draft comment to verify finishReviewRound preserves drafts.
      const modFile = (await tree.getChildren()).find((f) => f.relPath === "src/mod.ts")!;
      h.inputBoxQueue.push(() => "keep this unsent draft");
      await h.executeCommand("flotilla.addResourceToReview", modFile);
      assert.equal(h.contextKeys.get("flotilla.hasReviewComments"), true);

      await h.executeCommand("flotilla.finishReviewRound");
      assert.equal(h.contextKeys.get("flotilla.hasReviewRound"), true);
      assert.equal(h.contextKeys.get("flotilla.reviewingNewChanges"), false);
      assert.equal(h.contextKeys.get("flotilla.hasReviewComments"), true, "unsent drafts must be preserved");
      assert.equal(
        h.infoMessages.at(-1),
        `Flotilla: Saved Review Round 1 at ${repo.round1Sha.slice(0, 7)}.`,
      );

      const saved1 = ext.workspaceState.get<Record<string, ReviewRoundCheckpoint>>("flotilla.reviewRounds");
      assert.ok(saved1);
      const entries1 = Object.values(saved1);
      assert.equal(entries1.length, 1);
      assert.equal(entries1[0].round, 1);
      assert.equal(entries1[0].reviewedCommit, repo.round1Sha);
      assert.equal(entries1[0].baseBranch, "main");

      // Commit a follow-up and finish Round 2 -> increments round to 2.
      const round2Sha = repo.commitFile("src/round2.ts", "export const r2 = 2;\n", "round 2");
      await h.executeCommand("flotilla.refreshBranchReview");
      await h.executeCommand("flotilla.finishReviewRound");
      assert.equal(
        h.infoMessages.at(-1),
        `Flotilla: Saved Review Round 2 at ${round2Sha.slice(0, 7)}.`,
      );
      const saved2 = ext.workspaceState.get<Record<string, ReviewRoundCheckpoint>>("flotilla.reviewRounds");
      assert.equal(Object.values(saved2!)[0].round, 2);
      assert.equal(Object.values(saved2!)[0].reviewedCommit, round2Sha);
      await ext.cleanup();

      // Unborn repository (no commits): warns and writes nothing.
      const unbornRepo = makeTempGitRepo("flotilla-unborn-w2-");
      const h2 = createMockHarness(backend.homeDir);
      h2.setWorkspaceFolders([unbornRepo]);
      const ext2 = await activateExtension(h2);
      const view2 = findTreeView<ChangedFile>(h2, "flotilla.branchReview");
      await waitFor(() => Boolean(view2.description));

      await h2.executeCommand("flotilla.finishReviewRound");
      assert.equal(
        h2.warningMessages.at(-1),
        "Flotilla: Cannot finish review round without a commit.",
      );
      const unbornRounds = ext2.workspaceState.get<Record<string, ReviewRoundCheckpoint>>("flotilla.reviewRounds");
      assert.equal(unbornRounds ? Object.keys(unbornRounds).length : 0, 0);
    } finally {
      await backend.close();
    }
  });

  it("D19 & D22: reviewNewChanges reports no-new-changes when unchanged, shows incremental diff after new commits, and showFullBranchReview / switching exits incremental mode", async () => {
    const repo = createFeatureRepo();
    const secondRepo = makeTempGitRepo("flotilla-w2-second-");
    fs.writeFileSync(path.join(secondRepo, "README.md"), "second\n");
    gitSync(secondRepo, ["add", "-A"]);
    gitSync(secondRepo, ["commit", "-qm", "init second"]);

    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([repo.repoRoot, secondRepo]);
      await activateExtension(h);
      const view = findTreeView<ChangedFile>(h, "flotilla.branchReview");
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      await pickDiffBranchesW2(h, "main", "feature", fs.realpathSync(repo.repoRoot));
      await h.executeCommand("flotilla.finishReviewRound");

      // D19: Same commit -> shows "No new changes since Round 1 (<shortSha>)."
      await h.executeCommand("flotilla.reviewNewChanges");
      assert.equal(
        h.infoMessages.at(-1),
        `Flotilla: No new changes since Round 1 (${repo.round1Sha.slice(0, 7)}).`,
      );

      // Add a new commit on feature and invoke reviewNewChanges.
      repo.commitFile("src/round2.ts", "export const r2 = true;\n", "round 2 commit");
      await h.executeCommand("flotilla.reviewNewChanges");

      assert.equal(h.contextKeys.get("flotilla.reviewingNewChanges"), true);
      assert.ok(
        (view.description ?? "").includes(`Round 1 (${repo.round1Sha.slice(0, 7)}) → feature`),
        `unexpected description: ${String(view.description)}`,
      );
      assert.deepEqual(
        (await tree.getChildren()).map((f) => f.relPath),
        ["src/round2.ts"],
      );
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);

      // D22: showFullBranchReview exits incremental mode, restores full tree, and replaces Multi-Diff tab.
      const incTab = branchReviewMultiDiffTabs(h)[0];
      await h.executeCommand("flotilla.showFullBranchReview");
      assert.equal(h.contextKeys.get("flotilla.reviewingNewChanges"), false);
      assert.equal(
        (view.description ?? "").includes("Round 1"),
        false,
        `expected full description, got: ${String(view.description)}`,
      );
      assert.deepEqual(
        (await tree.getChildren()).map((f) => f.relPath),
        ["src/added.ts", "src/mod.ts", "src/round2.ts"],
      );
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);
      assert.ok(h.closedTabs.some((c) => c.tabs.includes(incTab)));

      // D22: Re-enter incremental mode, then switch repo -> exits incremental mode and updates hasReviewRound.
      await h.executeCommand("flotilla.reviewNewChanges");
      assert.equal(h.contextKeys.get("flotilla.reviewingNewChanges"), true);
      assert.equal(h.contextKeys.get("flotilla.hasReviewRound"), true);

      h.quickPickQueue.push((items) => items.find((i) => itemText(i).includes(path.basename(secondRepo))));
      await h.executeCommand("flotilla.pickReviewRepo");
      assert.equal(h.contextKeys.get("flotilla.reviewingNewChanges"), false);
      assert.equal(h.contextKeys.get("flotilla.hasReviewRound"), false);
    } finally {
      await backend.close();
    }
  });

  it("D20 & D21: reviewNewChanges warns and renders [rebased] on diverged history, and falls back to full diff when saved commit is missing", async () => {
    const repo = createFeatureRepo();
    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([repo.repoRoot]);
      const ext = await activateExtension(h);
      const view = findTreeView<ChangedFile>(h, "flotilla.branchReview");
      const tree = view.options.treeDataProvider;
      await waitFor(() => Boolean(view.description));

      await pickDiffBranchesW2(h, "main", "feature");
      await h.executeCommand("flotilla.finishReviewRound");

      // D20: Keep old round1Sha alive in a tag, then reset feature onto main with a new commit (simulating rebase/force-push).
      repo.git("tag", "keep-round1", repo.round1Sha);
      repo.git("reset", "--hard", repo.mainSha);
      repo.commitFile("src/rebased.ts", "export const rebased = true;\n", "rebased feature");

      await h.executeCommand("flotilla.reviewNewChanges");
      assert.equal(
        h.warningMessages.at(-1),
        `Flotilla: Branch was rebased or force-pushed since Round 1 (${repo.round1Sha.slice(0, 7)}); diff may include rebased changes.`,
      );
      assert.equal(h.contextKeys.get("flotilla.reviewingNewChanges"), true);
      assert.ok(
        (view.description ?? "").includes(`Round 1 (${repo.round1Sha.slice(0, 7)}) → feature [rebased]`),
        `unexpected description: ${String(view.description)}`,
      );
      assert.equal(branchReviewMultiDiffTabs(h).length, 1);

      // D21: Mutate saved reviewedCommit to a missing SHA and reactivate -> warns and falls back to full diff.
      const missingSha = "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef";
      const rounds = ext.workspaceState.get<Record<string, ReviewRoundCheckpoint>>("flotilla.reviewRounds")!;
      const mutated: Record<string, ReviewRoundCheckpoint> = {};
      for (const [k, v] of Object.entries(rounds)) {
        mutated[k] = { ...v, reviewedCommit: missingSha };
      }
      await ext.workspaceState.update("flotilla.reviewRounds", mutated);
      await ext.cleanup();

      const h2 = createMockHarness(backend.homeDir);
      h2.enableMultiDiff = true;
      h2.setWorkspaceFolders([repo.repoRoot]);
      await activateExtension(h2, ext.workspaceState);
      const view2 = findTreeView<ChangedFile>(h2, "flotilla.branchReview");
      const tree2 = view2.options.treeDataProvider;
      await waitFor(() => Boolean(view2.description));
      await pickDiffBranchesW2(h2, "main", "feature");

      await h2.executeCommand("flotilla.reviewNewChanges");
      assert.equal(
        h2.warningMessages.at(-1),
        `Flotilla: Saved reviewed commit ${missingSha.slice(0, 7)} from Round 1 is no longer available locally; showing full branch diff.`,
      );
      assert.equal(h2.contextKeys.get("flotilla.reviewingNewChanges"), false);
      assert.deepEqual(
        (await tree2.getChildren()).map((f) => f.relPath),
        ["src/rebased.ts"],
      );
    } finally {
      await backend.close();
    }
  });

  it("D23, D25, D26, D27, D28: persistent submitted review threads, chat polling reconciliation, lifecycle commands, Show Fix, and Manage Review Comments", async () => {
    const repo = createFeatureRepo();
    const backend = await startBackend({
      alpha: makeSession({ dir: repo.repoRoot, status: "busy" }),
    });
    try {
      const h = createMockHarness(backend.homeDir);
      h.setWorkspaceFolders([repo.repoRoot]);
      const ext = await activateExtension(h);
      const view = findTreeView<ChangedFile>(h, "flotilla.branchReview");
      await waitFor(() => Boolean(view.description) && h.statusBarItems[0]?.text.includes("alpha"));

      const draftCtrl = findCommentController(h, "flotilla-review");
      const submittedCtrl = findCommentController(h, "flotilla-review-threads");

      // Add 2 inline draft comments on src/mod.ts (L1) and src/added.ts (L1) via addSelectionToReview + addReviewComment.
      const modUri = MockUri.file(path.join(repo.repoRoot, "src/mod.ts"));
      const modDoc = makeDocument(modUri, "typescript", ["export const a = 1;", "export const b = 2;"]);
      h.documents.set(modUri.toString(), modDoc);
      h.setActiveEditor(makeEditor(modDoc, new MockSelection(new MockPosition(0, 0), new MockPosition(0, 19))));
      await h.executeCommand("flotilla.addSelectionToReview");
      await h.executeCommand("flotilla.addReviewComment", {
        text: "Rename constant a to count",
        thread: draftCtrl.threads.at(-1)!,
      });

      const addedUri = MockUri.file(path.join(repo.repoRoot, "src/added.ts"));
      const addedDoc = makeDocument(addedUri, "typescript", ["export const added = true;"]);
      h.documents.set(addedUri.toString(), addedDoc);
      h.setActiveEditor(makeEditor(addedDoc, new MockSelection(new MockPosition(0, 0), new MockPosition(0, 20))));
      await h.executeCommand("flotilla.addSelectionToReview");
      await h.executeCommand("flotilla.addReviewComment", {
        text: "Export explicit boolean type",
        thread: draftCtrl.threads.at(-1)!,
      });

      assert.equal(draftCtrl.threads.filter((t) => !t.disposed).length, 2);

      // D23: Send first draft via sendSingleReviewComment, then remaining via sendReviewComments.
      const firstDraftThread = draftCtrl.threads.find((t) => t.uri.fsPath.endsWith("src/mod.ts"))!;
      await h.executeCommand("flotilla.sendSingleReviewComment", firstDraftThread.comments[0]);
      assert.equal(firstDraftThread.disposed, true);
      assert.equal(h.contextKeys.get("flotilla.hasReviewComments"), true);
      assert.equal(h.contextKeys.get("flotilla.hasSubmittedReviewThreads"), true);

      await h.executeCommand("flotilla.sendReviewComments");
      assert.equal(h.contextKeys.get("flotilla.hasReviewComments"), false);
      assert.equal(draftCtrl.threads.filter((t) => !t.disposed).length, 0);

      const mounted = submittedCtrl.threads.filter((t) => !t.disposed);
      assert.equal(mounted.length, 2);
      for (const t of mounted) {
        assert.equal(t.contextValue, "flotilla-thread-sent");
        assert.match(t.label ?? "", /\[Sent\].*alpha.*L1/);
      }

      const persisted = ext.workspaceState.get<SubmittedReviewThread[]>("flotilla.submittedReviewThreads")!;
      assert.equal(persisted.length, 2);
      assert.equal(persisted[0].status, "sent");
      assert.equal(persisted[0].sessionName, "alpha");
      assert.equal(persisted[0].sentBaseCommit, repo.round1Sha);

      // D23: Persisted submitted threads restore on reactivation.
      await ext.cleanup();
      const h2 = createMockHarness(backend.homeDir);
      h2.setWorkspaceFolders([repo.repoRoot]);
      const ext2 = await activateExtension(h2, ext.workspaceState);
      const submittedCtrl2 = findCommentController(h2, "flotilla-review-threads");
      await waitFor(() => submittedCtrl2.threads.filter((t) => !t.disposed).length === 2);
      assert.equal(h2.contextKeys.get("flotilla.hasSubmittedReviewThreads"), true);

      // D25: Poll chat -> assistant reply without verified SHA advances thread 1 to agent_responded.
      backend.chatReply = () => ({
        code: 0,
        message: [
          "[10:01] you: Review comments (1):\n### `src/mod.ts`\n- **L1**: Rename constant a to count",
          "[10:02] assistant:",
          "Working on renaming constant a now.",
        ].join("\n"),
      });
      await h2.executeCommand("flotilla.refresh");
      assert.ok(
        backend.requests.some((r) => r.op === "chat" && r.name === "alpha" && r.last === 20),
        "expected client.chat('alpha', 20) poll",
      );

      const modThread = submittedCtrl2.threads.find((t) => !t.disposed && t.uri.fsPath.endsWith("src/mod.ts"))!;
      assert.equal(modThread.contextValue, "flotilla-thread-agent_responded");
      assert.match(modThread.label ?? "", /\[Agent responded\]/);
      assert.equal(modThread.comments.length, 2);
      assert.equal(modThread.comments[1].author?.name, "alpha");
      assert.ok(commentBodyText(modThread.comments[1].body).includes("Working on renaming constant a now."));

      // D25: Commit a real fix and include its short SHA in assistant reply -> ready_for_verification.
      const fixModSha = repo.commitFile(
        "src/mod.ts",
        "export const count = 1;\nexport const b = 2;\n",
        "rename a to count",
      );
      backend.chatReply = () => ({
        code: 0,
        message: [
          "[10:01] you: Review comments (1):\n### `src/mod.ts`\n- **L1**: Rename constant a to count",
          "[10:03] assistant:",
          `Renamed to count in ${fixModSha.slice(0, 7)}.`,
          "[10:04] you: Review comments (1):\n### `src/added.ts`\n- **L1**: Export explicit boolean type",
          "[10:05] assistant:",
          "Added the explicit boolean annotation.",
        ].join("\n"),
      });
      // Also commit a touching fix for src/added.ts and mark session idle to test touching-commit detection.
      const fixAddedSha = repo.commitFile(
        "src/added.ts",
        "export const added: boolean = true;\n",
        "add boolean annotation",
      );
      backend.sessions.alpha = makeSession({ dir: repo.repoRoot, status: "idle" });
      await h2.executeCommand("flotilla.refresh");

      assert.equal(modThread.contextValue, "flotilla-thread-ready_for_verification");
      assert.match(modThread.label ?? "", new RegExp(`\\[Ready for verification\\].*alpha.*L1.*\\(${fixModSha.slice(0, 7)}\\)`));

      const addedThread = submittedCtrl2.threads.find((t) => !t.disposed && t.uri.fsPath.endsWith("src/added.ts"))!;
      assert.equal(addedThread.contextValue, "flotilla-thread-ready_for_verification");
      assert.match(addedThread.label ?? "", new RegExp(`\\(${fixAddedSha.slice(0, 7)}\\)`));

      // D27: showReviewThreadFix with commitRef opens vscode.diff between sentBaseCommit and commitRef with selection.
      const storedAfterPoll = ext2.workspaceState.get<SubmittedReviewThread[]>("flotilla.submittedReviewThreads")!;
      const modRecord = storedAfterPoll.find((t) => t.relPath === "src/mod.ts")!;
      assert.equal(modRecord.commitRef, fixModSha);

      const diffsBefore = h2.diffCalls.length;
      await h2.executeCommand("flotilla.showReviewThreadFix", modThread);
      assert.equal(h2.diffCalls.length, diffsBefore + 1);
      const fixDiff = h2.diffCalls.at(-1)!;
      assert.equal(fixDiff.left.scheme, "flotilla-base");
      assert.equal(parseBaseUriQuery(fixDiff.left.query)?.ref, repo.round1Sha);
      assert.equal(fixDiff.right.scheme, "flotilla-base");
      assert.equal(parseBaseUriQuery(fixDiff.right.query)?.ref, fixModSha);
      assert.equal(fixDiff.title, `src/mod.ts (Fix ${fixModSha.slice(0, 7)})`);
      assert.ok((fixDiff.options as { selection?: MockRange } | undefined)?.selection);

      // D27: showReviewThreadFix when commitRef is null but sentBaseCommit is present -> diff base vs file://.
      const noCommitRecord: SubmittedReviewThread = {
        ...modRecord,
        id: "no-commit-id",
        commitRef: null,
        status: "sent",
        agentReply: null,
      };
      const noBaseRecord: SubmittedReviewThread = {
        ...modRecord,
        id: "no-base-id",
        commitRef: null,
        sentBaseCommit: null,
        repoRoot: null,
        status: "sent",
        agentReply: null,
      };
      await ext2.workspaceState.update("flotilla.submittedReviewThreads", [
        ...storedAfterPoll,
        noCommitRecord,
        noBaseRecord,
      ]);
      await ext2.cleanup();

      const h3 = createMockHarness(backend.homeDir);
      h3.setWorkspaceFolders([repo.repoRoot]);
      const ext3 = await activateExtension(h3, ext2.workspaceState);
      const submittedCtrl3 = findCommentController(h3, "flotilla-review-threads");
      await waitFor(() => submittedCtrl3.threads.filter((t) => !t.disposed).length === 4);

      await h3.executeCommand("flotilla.showReviewThreadFix", "no-commit-id");
      const sinceDiff = h3.diffCalls.at(-1)!;
      assert.equal(sinceDiff.left.scheme, "flotilla-base");
      assert.equal(parseBaseUriQuery(sinceDiff.left.query)?.ref, repo.round1Sha);
      assert.equal(sinceDiff.right.scheme, "file");
      assert.equal(sinceDiff.right.fsPath, path.join(repo.repoRoot, "src/mod.ts"));
      assert.equal(sinceDiff.title, `src/mod.ts (Fix since ${repo.round1Sha.slice(0, 7)})`);

      const shownBefore = h3.shown.length;
      await h3.executeCommand("flotilla.showReviewThreadFix", "no-base-id");
      assert.equal(h3.shown.length, shownBefore + 1);
      assert.equal(h3.shown.at(-1)!.uri.toString(), noBaseRecord.uri);

      // D26: markReviewThreadReady, resolveReviewThread, reopenReviewThread, dismissReviewThread.
      await h3.executeCommand("flotilla.markReviewThreadReady", "no-commit-id");
      assert.equal(
        ext3.workspaceState.get<SubmittedReviewThread[]>("flotilla.submittedReviewThreads")!.find(
          (t) => t.id === "no-commit-id",
        )?.status,
        "ready_for_verification",
      );

      const modThread3 = submittedCtrl3.threads.find((t) => !t.disposed && t.label?.includes(fixModSha.slice(0, 7)))!;
      await h3.executeCommand("flotilla.resolveReviewThread", modThread3);
      assert.equal(modThread3.disposed, true);
      assert.equal(
        ext3.workspaceState.get<SubmittedReviewThread[]>("flotilla.submittedReviewThreads")!.find(
          (t) => t.id === modRecord.id,
        )?.status,
        "resolved",
      );

      // Reopen a resolved thread with agentReply -> ready_for_verification & remounted; without agentReply -> sent.
      await h3.executeCommand("flotilla.reopenReviewThread", modRecord.id);
      assert.equal(
        ext3.workspaceState.get<SubmittedReviewThread[]>("flotilla.submittedReviewThreads")!.find(
          (t) => t.id === modRecord.id,
        )?.status,
        "ready_for_verification",
      );
      assert.ok(submittedCtrl3.threads.some((t) => !t.disposed && t.label?.includes(fixModSha.slice(0, 7))));

      await h3.executeCommand("flotilla.resolveReviewThread", "no-base-id");
      await h3.executeCommand("flotilla.reopenReviewThread", "no-base-id");
      assert.equal(
        ext3.workspaceState.get<SubmittedReviewThread[]>("flotilla.submittedReviewThreads")!.find(
          (t) => t.id === "no-base-id",
        )?.status,
        "sent",
      );

      await h3.executeCommand("flotilla.dismissReviewThread", "no-base-id");
      assert.equal(
        ext3.workspaceState.get<SubmittedReviewThread[]>("flotilla.submittedReviewThreads")!.some(
          (t) => t.id === "no-base-id",
        ),
        false,
      );

      // D28: manageReviewComments lists both Drafts and Submitted threads with their respective actions.
      const draftCtrl3 = findCommentController(h3, "flotilla-review");
      const modDoc3 = makeDocument(modUri, "typescript", ["export const count = 1;"]);
      h3.documents.set(modUri.toString(), modDoc3);
      h3.setActiveEditor(makeEditor(modDoc3, new MockSelection(new MockPosition(0, 0), new MockPosition(0, 10))));
      await h3.executeCommand("flotilla.addSelectionToReview");
      await h3.executeCommand("flotilla.addReviewComment", {
        text: "Unsent draft note",
        thread: draftCtrl3.threads.at(-1)!,
      });

      // Resolve one thread so we verify [Resolved] appears alongside [Ready for verification] and Draft.
      await h3.executeCommand("flotilla.resolveReviewThread", modRecord.id);

      let topItems: string[] = [];
      let draftActions: string[] = [];
      h3.quickPickQueue.push(
        (items) => {
          topItems = items.map(itemText);
          return items.find((i) => itemText(i).includes("Unsent draft note"));
        },
        (items) => {
          draftActions = items.map(itemLabel);
          return undefined;
        },
      );
      await h3.executeCommand("flotilla.manageReviewComments");
      assert.ok(topItems.some((t) => t.includes("Draft") && t.includes("Unsent draft note")), topItems.join("\n"));
      assert.ok(topItems.some((t) => t.includes("[Ready for verification]") && t.includes(fixAddedSha.slice(0, 7))), topItems.join("\n"));
      assert.ok(topItems.some((t) => t.includes("[Resolved]")), topItems.join("\n"));
      for (const action of ["Jump", "Edit", "Delete", "Send"]) {
        assert.ok(draftActions.some((a) => a.includes(action)), `expected draft action ${action} in ${draftActions.join(", ")}`);
      }

      let threadActions: string[] = [];
      h3.quickPickQueue.push(
        (items) => items.find((i) => itemText(i).includes("[Ready for verification]") && itemText(i).includes(fixAddedSha.slice(0, 7))),
        (items) => {
          threadActions = items.map(itemLabel);
          return undefined;
        },
      );
      await h3.executeCommand("flotilla.manageReviewComments");
      for (const action of ["Show Fix", "Jump", "Resolve", "Dismiss"]) {
        assert.ok(
          threadActions.some((a) => a.includes(action)),
          `expected submitted thread action ${action} in ${threadActions.join(", ")}`,
        );
      }

      // Check resolved thread exposes Reopen action.
      let resolvedActions: string[] = [];
      h3.quickPickQueue.push(
        (items) => items.find((i) => itemText(i).includes("[Resolved]")),
        (items) => {
          resolvedActions = items.map(itemLabel);
          return undefined;
        },
      );
      await h3.executeCommand("flotilla.manageReviewComments");
      assert.ok(
        resolvedActions.some((a) => a.includes("Reopen")),
        `expected Reopen action in ${resolvedActions.join(", ")}`,
      );
    } finally {
      await backend.close();
    }
  });

  it("D30 & D31: Review Inbox renders empty/populated items, dismisses until newer signal, and 1-click openReviewInboxItem restores full review context", async () => {
    const wsRepo = makeTempGitRepo("flotilla-w2-ws-");
    fs.writeFileSync(path.join(wsRepo, "ws.txt"), "workspace\n");
    gitSync(wsRepo, ["add", "-A"]);
    gitSync(wsRepo, ["commit", "-qm", "init ws"]);

    // External worktree repo OUTSIDE vscode.workspace.workspaceFolders.
    const extRepo = createFeatureRepo();

    const backend = await startBackend({
      wsWorker: makeSession({ dir: wsRepo }),
      wtWorker: makeSession({
        dir: extRepo.repoRoot,
        worktree: { path: extRepo.repoRoot, branch: "feature", base: "main" },
      }),
    });
    try {
      const h = createMockHarness(backend.homeDir);
      h.enableMultiDiff = true;
      h.setWorkspaceFolders([wsRepo]);
      const ext = await activateExtension(h);
      const inboxView = findTreeView<ReviewInboxEntry>(h, "flotilla.reviewInbox");
      const branchView = findTreeView<ChangedFile>(h, "flotilla.branchReview");
      await waitFor(() => Boolean(branchView.description));

      // D30: Empty inbox shows "No reviews waiting."
      assert.deepEqual(await inboxView.options.treeDataProvider.getChildren(), []);
      assert.equal(inboxView.message, "No reviews waiting.");

      // Seed a review round on extRepo (Round 1 at round1Sha), then commit a round 2 file so incremental mode triggers on click!
      const hSetup = createMockHarness(backend.homeDir);
      hSetup.setWorkspaceFolders([extRepo.repoRoot]);
      const extSetup = await activateExtension(hSetup, ext.workspaceState);
      const setupView = findTreeView<ChangedFile>(hSetup, "flotilla.branchReview");
      await waitFor(() => Boolean(setupView.description));
      await pickDiffBranchesW2(hSetup, "main", "feature");
      await hSetup.executeCommand("flotilla.finishReviewRound");
      // Also add a draft comment on extRepo and hide comments.
      const setupDraftCtrl = findCommentController(hSetup, "flotilla-review");
      const modDoc = makeDocument(
        MockUri.file(path.join(extRepo.repoRoot, "src/mod.ts")),
        "typescript",
        ["export const a = 1;"],
      );
      hSetup.documents.set(modDoc.uri.toString(), modDoc);
      hSetup.setActiveEditor(makeEditor(modDoc, new MockSelection(new MockPosition(0, 0), new MockPosition(0, 10))));
      await hSetup.executeCommand("flotilla.addSelectionToReview");
      await hSetup.executeCommand("flotilla.addReviewComment", {
        text: "Check round 2",
        thread: setupDraftCtrl.threads.at(-1)!,
      });
      await extSetup.cleanup();

      // Add a new commit after Round 1 on extRepo.
      extRepo.commitFile("src/after-round1.ts", "export const after = 1;\n", "after round 1");

      // Now activate on wsRepo (with extRepo NOT in workspaceFolders!) and surface a review request question for wtWorker.
      backend.questionsText = [
        "q10  wtWorker  2026-12-25 12:00 UTC",
        "Ready for review: please check branch feature",
      ].join("\n");

      const h2 = createMockHarness(backend.homeDir);
      h2.enableMultiDiff = true;
      h2.setWorkspaceFolders([wsRepo]);
      const ext2 = await activateExtension(h2, ext.workspaceState);
      const inboxView2 = findTreeView<ReviewInboxEntry>(h2, "flotilla.reviewInbox");
      const branchView2 = findTreeView<ChangedFile>(h2, "flotilla.branchReview");
      await waitForAsync(async () => (await inboxView2.options.treeDataProvider.getChildren()).length === 1);

      // Hide review comments before clicking inbox item to verify D31 step 5 unhides them.
      await h2.executeCommand("flotilla.toggleReviewComments");
      assert.equal(h2.contextKeys.get("flotilla.reviewCommentsHidden"), true);

      const entries = await inboxView2.options.treeDataProvider.getChildren();
      assert.equal(entries.length, 1);
      const entry = entries[0];
      assert.equal(entry.sessionName, "wtWorker");
      const treeItem = await inboxView2.options.treeDataProvider.getTreeItem(entry);
      assert.ok(String(treeItem.label).includes("wtWorker"));
      assert.ok(String(treeItem.description).includes(path.basename(extRepo.repoRoot)));
      assert.match(String(treeItem.description), /Round 1|R1/i);

      // D31: 1-click openReviewInboxItem restores full review context!
      await h2.executeCommand("flotilla.openReviewInboxItem", entry);

      // 1. Pins wtWorker and updates status bar.
      assert.equal(ext2.workspaceState.get("flotilla.pinnedSession"), "wtWorker");
      assert.match(h2.statusBarItems[0]?.text ?? "", /wtWorker/);
      // 2 & 3 & 4. Selects external repo, activates incremental Review New Changes mode since round1Sha.
      assert.equal(h2.contextKeys.get("flotilla.reviewingNewChanges"), true);
      assert.deepEqual(
        (await branchView2.options.treeDataProvider.getChildren()).map((f) => f.relPath),
        ["src/after-round1.ts"],
      );
      // 5. Unhides comments and mounts inline draft thread.
      assert.equal(h2.contextKeys.get("flotilla.reviewCommentsHidden"), false);
      const draftCtrl2 = findCommentController(h2, "flotilla-review");
      assert.ok(draftCtrl2.threads.some((t) => !t.disposed && t.uri.fsPath.endsWith("src/mod.ts")));
      // 6. Opens stacked Branch Review Multi-Diff tab.
      assert.equal(branchReviewMultiDiffTabs(h2).length, 1);

      // D30: dismissReviewInboxItem hides the entry until a newer signal arrives.
      await h2.executeCommand("flotilla.dismissReviewInboxItem", entry);
      assert.deepEqual(await inboxView2.options.treeDataProvider.getChildren(), []);
      assert.equal(inboxView2.message, "No reviews waiting.");

      // Newer question ID resurfaces the entry!
      backend.questionsText = [
        "q11  wtWorker  2026-12-25 12:30 UTC",
        "Ready for review: round 2 fixes pushed",
      ].join("\n");
      await h2.executeCommand("flotilla.refreshReviewInbox");
      const resurfaced = await inboxView2.options.treeDataProvider.getChildren();
      assert.equal(resurfaced.length, 1);
      assert.equal(resurfaced[0].questionId, "q11");
    } finally {
      await backend.close();
    }
  });

  it("D34, D35, D36: Specs & Starred view renders groups, falls back to disk on older serve / down, handles missing stars, and supports inline Markdown spec comments", async () => {
    const repo = createFeatureRepo();
    repo.write("specs/plan.md", "# Feature Plan\n\n## Done when\n- D1: works\n");
    repo.write("decision_log.md", "## 2026-12-25\n- Shipped\n");
    repo.write("README.md", "# Project\n");
    repo.write("docs/guide.md", "# Guide\n");
    repo.git("add", "-A");
    repo.git("commit", "-qm", "add docs and spec");

    const backend = await startBackend({ alpha: makeSession({ dir: repo.repoRoot }) });
    backend.artifactsReply = () => ({
      code: 0,
      message: JSON.stringify({
        specs: [{ path: "specs/plan.md", mtime: "2026-12-25T10:00:00Z" }],
        decision_log: { path: "decision_log.md", mtime: "2026-12-25T09:00:00Z" },
        docs: [
          { path: "README.md", mtime: "2026-12-25T08:00:00Z" },
          { path: "docs/guide.md", mtime: "2026-12-25T07:00:00Z" },
        ],
        starred: [
          { kind: "path", value: "docs/guide.md", mtime: "2026-12-25T07:00:00Z", missing: false },
          { kind: "abs", value: "/tmp/nonexistent-starred-file.md", mtime: null, missing: true },
        ],
      }),
    });

    try {
      const h = createMockHarness(backend.homeDir);
      h.setWorkspaceFolders([repo.repoRoot]);
      const ext = await activateExtension(h);
      const filesView = findTreeView<unknown>(h, "flotilla.sessionFiles");
      const filesTree = filesView.options.treeDataProvider;
      await waitForAsync(async () => (await filesTree.getChildren()).length === 3);

      // D35: Groups are Specs (Expanded=2), Starred (Expanded=2), Docs & Decision Log (Collapsed=1).
      const groups = await filesTree.getChildren();
      const groupItems = await Promise.all(groups.map((g) => filesTree.getTreeItem(g)));
      assert.deepEqual(
        groupItems.map((i) => [String(i.label), i.collapsibleState]),
        [
          ["Specs", 2],
          ["Starred", 2],
          ["Docs & Decision Log", 1],
        ],
      );

      // Clicking an existing file opens vscode.Uri.file(absPath) via showTextDocument.
      const specChildren = await filesTree.getChildren(groups[0]);
      assert.equal(specChildren.length, 1);
      const specItem = await filesTree.getTreeItem(specChildren[0]);
      assert.equal(specItem.command?.command, "flotilla.openSessionFile");
      await h.executeCommand("flotilla.openSessionFile", ...(specItem.command?.arguments ?? [specChildren[0]]));
      assert.equal(h.shown.at(-1)?.uri.fsPath, path.join(repo.repoRoot, "specs/plan.md"));

      // Clicking a missing starred entry warns without throwing and does not open a document.
      const starredChildren = await filesTree.getChildren(groups[1]);
      assert.equal(starredChildren.length, 2);
      const missingStarItem = await filesTree.getTreeItem(starredChildren[1]);
      const shownBeforeMissing = h.shown.length;
      await h.executeCommand(
        "flotilla.openSessionFile",
        ...(missingStarItem.command?.arguments ?? [starredChildren[1]]),
      );
      assert.equal(h.shown.length, shownBeforeMissing);
      assert.equal(
        h.warningMessages.at(-1),
        "Flotilla: File is missing: /tmp/nonexistent-starred-file.md",
      );

      // D36: Inline Markdown spec comments — provideCommentingRanges, addSelectionToReview, badge count, addResourceToReview, send with Spec header & SubmittedReviewThread.
      const draftCtrl = findCommentController(h, "flotilla-review");
      const submittedCtrl = findCommentController(h, "flotilla-review-threads");

      const specUri = MockUri.file(path.join(repo.repoRoot, "specs/plan.md"));
      const specLines = ["# Feature Plan", "", "## Done when", "- D1: works"];
      const specDoc = makeDocument(specUri, "markdown", specLines);
      h.documents.set(specUri.toString(), specDoc);
      const specRanges = draftCtrl.commentingRangeProvider?.provideCommentingRanges(specDoc) ?? [];
      assert.equal(specRanges.length, 1);
      assert.equal(specRanges[0].start.line, 0);
      assert.equal(specRanges[0].end.line, specLines.length - 1);

      // Add comment via addSelectionToReview + addReviewComment on specs/plan.md.
      h.setActiveEditor(makeEditor(specDoc, new MockSelection(new MockPosition(3, 0), new MockPosition(3, 11))));
      await h.executeCommand("flotilla.addSelectionToReview");
      await h.executeCommand("flotilla.addReviewComment", {
        text: "Clarify edge case in D1",
        thread: draftCtrl.threads.at(-1)!,
      });

      // SessionFiles tree shows "1 comment" on specs/plan.md.
      const specItem1 = await filesTree.getTreeItem(specChildren[0]);
      assert.match(String(specItem1.description ?? ""), /1 comment/);

      // Add a second comment via addResourceToReview on the tree item.
      h.inputBoxQueue.push(() => "Add rollback plan");
      await h.executeCommand("flotilla.addResourceToReview", specChildren[0]);
      const specItem2 = await filesTree.getTreeItem(specChildren[0]);
      assert.match(String(specItem2.description ?? ""), /2 comments/);

      // Send review comments -> uses "Review comments (Spec: specs/plan.md):" header, delivers to alpha, and creates SubmittedReviewThreads!
      await h.executeCommand("flotilla.sendReviewComments");
      const sends = backend.requests.filter((r) => r.op === "send");
      assert.equal(sends.length, 1);
      assert.equal(sends[0].name, "alpha");
      const sentText = String(sends[0].text);
      assert.ok(sentText.startsWith("Review comments (Spec: specs/plan.md):"), sentText);
      assert.ok(sentText.includes("Clarify edge case in D1"), sentText);
      assert.ok(sentText.includes("Add rollback plan"), sentText);
      assert.equal(submittedCtrl.threads.filter((t) => !t.disposed).length, 2);
      assert.equal(
        ext.workspaceState.get<SubmittedReviewThread[]>("flotilla.submittedReviewThreads")?.length,
        2,
      );

      // Non-spec README.md does NOT receive a "Spec:" review context when commented and sent.
      const readmeUri = MockUri.file(path.join(repo.repoRoot, "README.md"));
      const readmeDoc = makeDocument(readmeUri, "markdown", ["# Project"]);
      h.documents.set(readmeUri.toString(), readmeDoc);
      h.setActiveEditor(makeEditor(readmeDoc, new MockSelection(new MockPosition(0, 0), new MockPosition(0, 9))));
      await h.executeCommand("flotilla.addSelectionToReview");
      await h.executeCommand("flotilla.addReviewComment", {
        text: "Update title",
        thread: draftCtrl.threads.at(-1)!,
      });
      await h.executeCommand("flotilla.sendReviewComments");
      const readmeSend = backend.requests.filter((r) => r.op === "send").at(-1)!;
      assert.equal(String(readmeSend.text).startsWith("Review comments (Spec:"), false, String(readmeSend.text));

      // D34: Older serve returning "unknown request 'artifacts'" falls back to disk discovery cleanly (omitting empty Starred group).
      backend.artifactsReply = () => ({ code: 2, message: "unknown request 'artifacts'" });
      await h.executeCommand("flotilla.refreshSessionFiles");
      const fallbackGroups = await filesTree.getChildren();
      const fallbackLabels = (await Promise.all(fallbackGroups.map((g) => filesTree.getTreeItem(g)))).map(
        (i) => String(i.label),
      );
      assert.deepEqual(fallbackLabels, ["Specs", "Docs & Decision Log"]);
      const fallbackSpecs = await filesTree.getChildren(fallbackGroups[0]);
      assert.equal(fallbackSpecs.length, 1);

      // D35: Empty artifacts show "No specs or starred files for alpha."
      backend.artifactsReply = () => ({
        code: 0,
        message: JSON.stringify({ specs: [], decision_log: null, docs: [], starred: [] }),
      });
      await h.executeCommand("flotilla.refreshSessionFiles");
      assert.deepEqual(await filesTree.getChildren(), []);
      assert.equal(filesView.message, "No specs or starred files for alpha.");

      // D34: Server down falls back to disk discovery cleanly while session dir is known.
      await backend.close();
      await h.executeCommand("flotilla.refreshSessionFiles");
      const downGroups = await filesTree.getChildren();
      const downLabels = (await Promise.all(downGroups.map((g) => filesTree.getTreeItem(g)))).map(
        (i) => String(i.label),
      );
      assert.deepEqual(downLabels, ["Specs", "Docs & Decision Log"]);
    } finally {
      await backend.close();
    }

    // D35: Unmatched workspace shows "No session matched."
    const unmatchedRepo = makeTempGitRepo("flotilla-unmatched-files-");
    const backend2 = await startBackend({});
    try {
      const hUnmatched = createMockHarness(backend2.homeDir);
      hUnmatched.setWorkspaceFolders([unmatchedRepo]);
      await activateExtension(hUnmatched);
      const filesViewUnmatched = findTreeView<unknown>(hUnmatched, "flotilla.sessionFiles");
      await waitFor(() => filesViewUnmatched.message === "No session matched.");
      assert.deepEqual(await filesViewUnmatched.options.treeDataProvider.getChildren(), []);
    } finally {
      await backend2.close();
    }
  });
});

describe("D8: neutral VS Code extension defaults and GitLab prompts", () => {
  it("D8: defaults boardUrl to http://127.0.0.1:8005, uses neutral GitLab MR placeholder, and explains FLOTILLA_GITLAB_ENV when credentials are absent", async () => {
    const repoDir = makeTempGitRepo("flotilla-d8-neutral-");
    const backend = await startBackend({
      alpha: { dir: repoDir, running: true, status: "idle", driver: "claude", kind: "sdk" },
    });
    const prevUrl = process.env.GITLAB_URL;
    const prevToken = process.env.GITLAB_TOKEN;
    const prevEnv = process.env.FLOTILLA_GITLAB_ENV;
    delete process.env.GITLAB_URL;
    delete process.env.GITLAB_TOKEN;
    delete process.env.FLOTILLA_GITLAB_ENV;
    try {
      const h = createMockHarness(backend.homeDir);
      delete h.config.boardUrl;
      h.setWorkspaceFolders([repoDir]);
      await activateExtension(h);
      await waitFor(() => h.statusBarItems[0]?.text.includes("alpha"));

      await h.executeCommand("flotilla.openInBrowser");
      assert.deepEqual(h.openedUrls, ["http://127.0.0.1:8005/sessions/alpha"]);

      let capturedPlaceholder: unknown;
      h.inputBoxQueue.push((options) => {
        capturedPlaceholder = options?.placeHolder;
        return "!24";
      });
      await h.executeCommand("flotilla.openGitLabMr");
      assert.equal(
        capturedPlaceholder,
        "!24 or https://gitlab.example.com/group/project/-/merge_requests/24",
      );
      const notices = [...h.warningMessages, ...h.errorMessages];
      assert.ok(
        notices.includes(
          "Flotilla: GitLab credentials not found (set GITLAB_URL and GITLAB_TOKEN or FLOTILLA_GITLAB_ENV).",
        ),
        `expected missing-credentials message, got: ${JSON.stringify(notices)}`,
      );
    } finally {
      if (prevUrl === undefined) delete process.env.GITLAB_URL;
      else process.env.GITLAB_URL = prevUrl;
      if (prevToken === undefined) delete process.env.GITLAB_TOKEN;
      else process.env.GITLAB_TOKEN = prevToken;
      if (prevEnv === undefined) delete process.env.FLOTILLA_GITLAB_ENV;
      else process.env.FLOTILLA_GITLAB_ENV = prevEnv;
      await backend.close();
    }
  });
});

describe("Collapsed review threads", () => {
  it("restores saved draft threads and mounts submitted threads collapsed so they do not cover following lines", async () => {
    const backend = await startBackend({
      alpha: makeSession({ dir: "/w/app" }),
    });
    try {
      const harness = createMockHarness(backend.homeDir);
      harness.setWorkspaceFolders(["/w/app"]);
      await activateExtension(harness);
      await waitFor(() => harness.statusBarItems[0]?.text === "$(check) alpha · idle");

      const draftController = harness.commentControllers[0];
      const submittedController = harness.commentControllers[1];
      const uri = MockUri.file("/w/app/README.md");
      const doc = makeDocument(uri, "markdown", ["# Title", "", "Line 3", "", "Line 5"]);
      harness.documents.set(uri.toString(), doc);

      // Add a draft comment -> collapses immediately after saving.
      const t1 = makeThread(uri, new MockRange(2, 0, 2, 6));
      await harness.executeCommand("flotilla.addReviewComment", {
        text: "note on line 3",
        thread: t1,
      });
      assert.equal(t1.collapsibleState, 0);

      // Hide and show comments -> re-mounted draft thread starts collapsed.
      await harness.executeCommand("flotilla.toggleReviewComments");
      await harness.executeCommand("flotilla.toggleReviewComments");
      const remounted = draftController.threads.filter((t) => !t.disposed);
      assert.equal(remounted.length, 1);
      assert.equal(remounted[0].collapsibleState, 0);

      // Editing via Manage Review Comments collapses an expanded thread on save.
      remounted[0].collapsibleState = 1;
      harness.quickPickQueue.push(
        (items) => items[0],
        (items) => items.find((i) => (i as { label?: string }).label === "Edit"),
      );
      harness.inputBoxQueue.push(() => "updated note on line 3");
      await harness.executeCommand("flotilla.manageReviewComments");
      assert.equal(remounted[0].collapsibleState, 0);

      // Send review comments -> mounted submitted thread starts collapsed.
      await harness.executeCommand("flotilla.sendReviewComments");
      const submitted = submittedController.threads.filter((t) => !t.disposed);
      assert.equal(submitted.length, 1);
      assert.equal(submitted[0].collapsibleState, 0);
    } finally {
      await backend.close();
    }
  });
});
