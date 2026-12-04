# Security policy

## Reporting a vulnerability

Please report security issues privately, using GitHub's **Report a vulnerability** button
(Security tab), not in public issues. We aim to reply within 3 business days.

## Threat model

codemode-mcp runs code written by an LLM. We assume the code may be malicious, for example
because the model was prompt-injected by data returned from a tool.

**Goals**

1. The code cannot read host files, environment variables or credentials, open network
   connections, start processes or write to disk.
2. The code can reach the outside world only by calling catalogued tools on configured
   servers, and only tools allowed by `include_tools` / `exclude_tools`.
3. Tools that match `require_approval` run only after explicit human approval.
4. Runaway code is stopped: there are limits on wall-clock time, tool calls per run,
   output size and V8 heap size.

**Mechanisms**

- Python runs in Pyodide (WebAssembly) inside Deno with
  `--deny-net --deny-env --deny-run --deny-write --deny-ffi --deny-sys --no-prompt`, and
  read access only to Deno's npm cache.
- The `Deno`, `fetch`, `WebSocket`, `XMLHttpRequest`, `EventSource` and `Worker` globals
  are removed before user code runs (defence in depth).
- The host checks every tool request against the catalogue and allow lists before
  forwarding it. Forged messages from inside the sandbox can't call unknown tools.
- Secrets (env vars for stdio servers, HTTP headers, OAuth tokens) live only in the host
  process.

**Out of scope / known limits**

- **Intended tool use:** a compromised model can still misuse the tools you give it.
  Use `require_approval`, `exclude_tools` and least-privilege credentials, as you would
  with plain MCP.
- **Upstream servers:** they run with your privileges. Only configure servers you trust.
- **Wasm memory:** WebAssembly memory isn't fully bounded by `memory_mb`. A run that
  allocates heavily can use a lot of RAM until its timeout kills it.
- **Shared HTTP state:** with `persistent_state`, variables are shared by every client of
  one HTTP proxy process.
- **Usage database:** it isn't encrypted. It contains only counts and tool names.
