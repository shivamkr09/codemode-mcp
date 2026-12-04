# Changelog

## 0.2.0

### Monitoring
- **Token accounting:** every call is recorded locally in SQLite: Code Mode tokens against
  a conservative classic-MCP estimate. tiktoken is used when installed.
- **`codemode-mcp usage`:** terminal summary.
- **`codemode-mcp dashboard`:** offline web dashboard; also served at `/dashboard/` in
  HTTP mode, or with `--dashboard-port`.
- **`codemode-mcp benchmark`:** runs a prompt through a real LLM with both classic tool
  calling and Code Mode, then compares the provider-measured tokens, turns and answers.

### Connectivity
- **OAuth 2.1 for remote servers** (`"oauth": true`): dynamic client registration or a
  pre-registered client, a browser sign-in with a localhost callback, and stored,
  auto-refreshed tokens. Adds `codemode-mcp login`.
- **Resources and prompts:** the proxy passes them through. Inside the sandbox, use
  `resources.list()` / `resources.read()`.

### Tools and execution
- **Hybrid mode** (`expose_tools`): selected tools are also exposed directly.
- **`persistent_state`:** keeps variables between `run_code` calls.
- **`require_approval`:** human approval through MCP elicitation, with suspend/resume on
  2026-07-28+ connections, a y/N prompt in the CLI, or a callback in the library.
- **`audit_log`:** JSONL record of each run's code, tool calls and output.

### Packaging
- **`codemode-mcp init`:** imports servers from Claude Desktop, Cursor, VS Code or
  Windsurf, and can rewrite the client config (`--install`, with a backup).
- **Proxy rebuilt** on the low-level MCP server API.
- **Project infrastructure:** CI matrix (3 OSes × Python 3.11–3.13), PyPI Trusted
  Publishing, a Docker image, ruff, issue templates, and security and contributing guides.

## 0.1.0

- First release: `search_tools` + `run_code` over any MCP servers, a Deno + Pyodide
  sandbox, an MCP proxy, a Python library, OpenAI/Anthropic agent loops and the CLI.
