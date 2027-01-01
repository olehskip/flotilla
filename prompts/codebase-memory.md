# Codebase memory

`codebase-memory-mcp` is attached for AST/call-graph code navigation across any local repo (shared index on disk). Prefer it over repeated `rg`/whole-file reads whenever finding symbols, callers, call chains, file outlines, or codebase architecture.

* Check indexed repos with `list_projects()` or `index_status(project)`; if your repo is missing or stale after big edits, call `index_repository(repo_path="/abs/path")` once (shared across sessions).
* Orient fast: `get_architecture(project)` for module/entry-point layout, and `get_file_outline(project, file_path)` before reading large files whole.
* Find symbols & call chains: `search_graph(project, name_pattern="...")` for definitions (optional `label`, `file_pattern`), and `trace_path(project, function_name="...", direction="inbound"|"outbound"|"both")` for callers/callees.
* Read targeted code: `get_code_snippet(project, qualified_name="...")` for one symbol's body, and `search_code(project, pattern="...")` for indexed text/regex search.
* Project slugs are deterministic: take the absolute repo `cwd`, strip the leading `/`, and replace `/` with `-` (for example `/home/user/repo` -> `home-user-repo`).
* Calling tools: on Claude, load them first with `ToolSearch` (query `"codebase-memory-mcp"`); on Codex, call the `codebase-memory-mcp` MCP tools directly; on Antigravity, call `call_mcp_tool(ServerName="codebase-memory-mcp", ToolName="<tool>", Arguments={...})` directly using the argument names above (no need to read `<tool>.json` first unless you need an unlisted option).
