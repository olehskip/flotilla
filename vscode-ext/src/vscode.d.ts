declare module "vscode" {
  export interface Disposable {
    dispose(): unknown;
  }

  export class Uri {
    readonly scheme: string;
    readonly path: string;
    readonly fsPath: string;
    readonly query: string;
    toString(): string;
    static parse(value: string): Uri;
    static file(path: string): Uri;
    static from(components: {
      readonly scheme: string;
      readonly authority?: string;
      readonly path?: string;
      readonly query?: string;
      readonly fragment?: string;
    }): Uri;
  }

  export type Event<T> = (listener: (e: T) => unknown) => Disposable;

  export class EventEmitter<T> implements Disposable {
    readonly event: Event<T>;
    fire(data?: T): void;
    dispose(): void;
  }

  export class Position {
    readonly line: number;
    readonly character: number;
    constructor(line: number, character: number);
  }

  export class Range {
    readonly start: Position;
    readonly end: Position;
    readonly isEmpty: boolean;
    constructor(start: Position, end: Position);
    constructor(startLine: number, startCharacter: number, endLine: number, endCharacter: number);
  }

  export class Selection extends Range {
    readonly anchor: Position;
    readonly active: Position;
    constructor(anchor: Position, active: Position);
    constructor(anchorLine: number, anchorCharacter: number, activeLine: number, activeCharacter: number);
  }

  export interface TextLine {
    readonly lineNumber: number;
    readonly text: string;
    readonly range: Range;
  }

  export interface TextDocument {
    readonly uri: Uri;
    readonly languageId: string;
    readonly lineCount: number;
    getText(range?: Range): string;
    lineAt(line: number): TextLine;
  }

  export class ThemeColor {
    readonly id: string;
    constructor(id: string);
  }

  export class ThemeIcon {
    readonly id: string;
    constructor(id: string);
  }

  export interface DecorationRenderOptions {
    backgroundColor?: string | ThemeColor;
    borderRadius?: string;
    border?: string;
    overviewRulerColor?: string | ThemeColor;
    isWholeLine?: boolean;
  }

  export interface TextEditorDecorationType extends Disposable {}

  export interface TextEditor {
    readonly document: TextDocument;
    selection: Selection;
    setDecorations(decorationType: TextEditorDecorationType, rangesOrOptions: readonly Range[]): void;
  }

  export interface WorkspaceFolder {
    readonly uri: Uri;
    readonly name: string;
    readonly index: number;
  }

  export enum StatusBarAlignment {
    Left = 1,
    Right = 2,
  }

  export interface StatusBarItem extends Disposable {
    text: string;
    tooltip: string | MarkdownString | undefined;
    command: string | Command | undefined;
    show(): void;
    hide(): void;
  }

  export interface QuickPickItem {
    label: string;
    description?: string;
    detail?: string;
    picked?: boolean;
  }

  export interface QuickPickOptions {
    title?: string;
    placeHolder?: string;
    canPickMany?: boolean;
    matchOnDescription?: boolean;
    matchOnDetail?: boolean;
  }

  export interface InputBoxOptions {
    title?: string;
    prompt?: string;
    placeHolder?: string;
    value?: string;
  }

  export enum DiagnosticSeverity {
    Error = 0,
    Warning = 1,
    Information = 2,
    Hint = 3,
  }

  export interface Diagnostic {
    range: Range;
    message: string;
    severity: DiagnosticSeverity;
    source?: string;
    code?: string | number | { value: string | number; target?: Uri };
  }

  export class CodeActionKind {
    static readonly QuickFix: CodeActionKind;
  }

  export interface Command {
    title: string;
    command: string;
    arguments?: unknown[];
  }

  export class CodeAction {
    title: string;
    kind?: CodeActionKind;
    diagnostics?: Diagnostic[];
    command?: Command;
    constructor(title: string, kind?: CodeActionKind);
  }

  export interface CodeActionContext {
    readonly diagnostics: readonly Diagnostic[];
  }

  export interface CodeActionProvider {
    provideCodeActions(
      document: TextDocument,
      range: Range | Selection,
      context: CodeActionContext,
    ): CodeAction[] | undefined;
  }

  export interface CodeActionProviderMetadata {
    readonly providedCodeActionKinds?: readonly CodeActionKind[];
  }

  export class MarkdownString {
    value: string;
    constructor(value?: string);
  }

  export enum CommentMode {
    Editing = 0,
    Preview = 1,
  }

  export enum CommentThreadCollapsibleState {
    Collapsed = 0,
    Expanded = 1,
  }

  export interface CommentAuthorInformation {
    name: string;
  }

  export interface Comment {
    body: string | MarkdownString;
    mode: CommentMode;
    author: CommentAuthorInformation;
    label?: string;
    contextValue?: string;
  }

  export interface CommentThread extends Disposable {
    readonly uri: Uri;
    range: Range | undefined;
    comments: readonly Comment[];
    collapsibleState: CommentThreadCollapsibleState;
    canReply: boolean;
    label?: string;
    contextValue?: string;
  }

  export interface CommentReply {
    text: string;
    thread: CommentThread;
  }

  export interface CommentingRangeProvider {
    provideCommentingRanges(document: TextDocument): Range[] | undefined;
  }

  export interface CommentController extends Disposable {
    commentingRangeProvider?: CommentingRangeProvider;
    options?: { prompt?: string; placeHolder?: string };
    createCommentThread(uri: Uri, range: Range, comments: readonly Comment[]): CommentThread;
  }

  export interface Memento {
    get<T>(key: string): T | undefined;
    update(key: string, value: unknown): PromiseLike<void>;
  }

  export interface ExtensionContext {
    readonly subscriptions: Disposable[];
    readonly workspaceState: Memento;
  }

  export interface WorkspaceConfiguration {
    get<T>(section: string): T | undefined;
    get<T>(section: string, defaultValue: T): T;
  }

  export interface ConfigurationChangeEvent {
    affectsConfiguration(section: string): boolean;
  }

  export interface WindowState {
    readonly focused: boolean;
  }

  export enum TreeItemCollapsibleState {
    None = 0,
    Collapsed = 1,
    Expanded = 2,
  }

  export enum TreeItemCheckboxState {
    Unchecked = 0,
    Checked = 1,
  }

  export class TreeItem {
    id?: string;
    label?: string;
    description?: string | boolean;
    tooltip?: string | MarkdownString;
    iconPath?: ThemeIcon;
    resourceUri?: Uri;
    collapsibleState?: TreeItemCollapsibleState;
    checkboxState?: TreeItemCheckboxState | { readonly state: TreeItemCheckboxState; readonly tooltip?: string };
    command?: Command;
    contextValue?: string;
    constructor(label: string, collapsibleState?: TreeItemCollapsibleState);
    constructor(resourceUri: Uri, collapsibleState?: TreeItemCollapsibleState);
  }

  export interface TreeDataProvider<T> {
    readonly onDidChangeTreeData?: Event<T | undefined | null | void>;
    getTreeItem(element: T): TreeItem | PromiseLike<TreeItem>;
    getChildren(element?: T): T[] | PromiseLike<T[]>;
  }

  export interface TreeCheckboxChangeEvent<T> {
    readonly items: ReadonlyArray<[T, TreeItemCheckboxState]>;
  }

  export interface TreeViewOptions<T> {
    treeDataProvider: TreeDataProvider<T>;
    manageCheckboxStateManually?: boolean;
  }

  export interface TreeView<T> extends Disposable {
    title?: string;
    description?: string;
    message?: string;
    readonly onDidChangeCheckboxState: Event<TreeCheckboxChangeEvent<T>>;
  }

  export interface TextDocumentContentProvider {
    readonly onDidChange?: Event<Uri>;
    provideTextDocumentContent(uri: Uri): string | PromiseLike<string>;
  }

  export interface Tab {
    readonly label: string;
    readonly input: unknown;
  }

  export interface TabGroup {
    readonly activeTab: Tab | undefined;
    readonly tabs: readonly Tab[];
  }

  export namespace extensions {
    export function getExtension<T>(id: string): {
      readonly isActive: boolean;
      readonly exports: T;
      activate(): PromiseLike<T>;
    } | undefined;
  }

  export namespace window {
    export const tabGroups: {
      readonly activeTabGroup: TabGroup;
      readonly all: readonly TabGroup[];
      readonly onDidChangeTabGroups: Event<{ opened: readonly TabGroup[]; closed: readonly TabGroup[] }>;
      close(tab: Tab | readonly Tab[], preserveFocus?: boolean): PromiseLike<boolean>;
    };
    export function showTextDocument(uri: Uri, options?: { selection?: Range }): PromiseLike<TextEditor>;
    export const activeTextEditor: TextEditor | undefined;
    export const visibleTextEditors: readonly TextEditor[];
    export const state: WindowState;
    export function createStatusBarItem(alignment?: StatusBarAlignment, priority?: number): StatusBarItem;
    export function createTreeView<T>(viewId: string, options: TreeViewOptions<T>): TreeView<T>;
    export function createTextEditorDecorationType(options: DecorationRenderOptions): TextEditorDecorationType;
    export function showQuickPick<T extends QuickPickItem>(
      items: readonly T[],
      options: QuickPickOptions & { canPickMany: true },
    ): PromiseLike<T[] | undefined>;
    export function showQuickPick<T extends QuickPickItem>(
      items: readonly T[],
      options?: QuickPickOptions,
    ): PromiseLike<T | undefined>;
    export function showInputBox(options?: InputBoxOptions): PromiseLike<string | undefined>;
    export function showInformationMessage<T extends string>(
      message: string,
      ...items: T[]
    ): PromiseLike<T | undefined>;
    export function showWarningMessage<T extends string>(
      message: string,
      ...items: T[]
    ): PromiseLike<T | undefined>;
    export function showErrorMessage<T extends string>(
      message: string,
      ...items: T[]
    ): PromiseLike<T | undefined>;
    export function onDidChangeActiveTextEditor(listener: (editor: TextEditor | undefined) => unknown): Disposable;
    export function onDidChangeVisibleTextEditors(listener: (editors: readonly TextEditor[]) => unknown): Disposable;
    export function onDidChangeWindowState(listener: (state: WindowState) => unknown): Disposable;
  }

  export namespace workspace {
    export const workspaceFolders: readonly WorkspaceFolder[] | undefined;
    export const textDocuments: readonly TextDocument[];
    export function getConfiguration(section?: string): WorkspaceConfiguration;
    export function onDidChangeConfiguration(listener: (e: ConfigurationChangeEvent) => unknown): Disposable;
    export function onDidChangeWorkspaceFolders(listener: () => unknown): Disposable;
    export function onDidSaveTextDocument(listener: (document: TextDocument) => unknown): Disposable;
    export function registerTextDocumentContentProvider(
      scheme: string,
      provider: TextDocumentContentProvider,
    ): Disposable;
  }

  export namespace commands {
    export function registerCommand(command: string, callback: (...args: any[]) => unknown): Disposable;
    export function executeCommand<T = unknown>(command: string, ...rest: unknown[]): PromiseLike<T>;
  }

  export namespace languages {
    export function getDiagnostics(resource: Uri): Diagnostic[];
    export function registerCodeActionsProvider(
      selector: string | { scheme?: string; pattern?: string },
      provider: CodeActionProvider,
      metadata?: CodeActionProviderMetadata,
    ): Disposable;
  }

  export namespace comments {
    export function createCommentController(id: string, label: string): CommentController;
  }

  export namespace env {
    export function openExternal(target: Uri): PromiseLike<boolean>;
  }
}
