"""Load real board UI exports in frontend Node/TypeScript harnesses."""

BOARD_UI_LOADER = r"""
function loadBoardUi(fixedNow) {
  const modules = new Map();
  function load(file) {
    if (modules.has(file)) return modules.get(file);
    const exports = {};
    modules.set(file, exports);
    const { outputText } = ts.transpileModule(fs.readFileSync(file, "utf8"), {
      fileName: file,
      compilerOptions: {
        module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022,
        jsx: ts.JsxEmit.ReactJSX, esModuleInterop: true,
      },
    });
    function resolve(id) {
      if (id.endsWith(".css")) return {};
      if (!id.startsWith(".")) return require(id);
      const base = path.resolve(path.dirname(file), id);
      return load([".ts", ".tsx", "/index.ts", "/index.tsx"].map(ext => base + ext).find(fs.existsSync));
    }
    new Function("exports", "require", outputText)(exports, resolve);
    return exports;
  }
  const ui = load(require.resolve("#board-ui"));
  return fixedNow === undefined ? ui : { ...ui, useNow: () => fixedNow };
}
"""
