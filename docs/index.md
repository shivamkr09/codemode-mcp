---
hide:
  - navigation
---

# codemode-mcp

**Give your LLM every tool from every MCP server, for a fraction of the tokens.**

codemode-mcp is a Python implementation of the *Code Mode* pattern for the
[Model Context Protocol](https://modelcontextprotocol.io). Instead of loading hundreds of
tool schemas into the model's context and sending every intermediate result back through
the LLM, the model writes a short Python script that calls your tools as typed async
functions. The script runs in a locked-down WebAssembly sandbox, and only the final,
compact answer goes back to the model.

```bash
pip install codemode-mcp
codemode-mcp setup
codemode-mcp init --from claude --install   # your existing MCP servers, now in Code Mode
```

<div class="grid cards" markdown>

-   :material-lightning-bolt: **84–98% fewer tokens**

    ---

    Bounded tool definitions (about 1–2k tokens for *any* number of tools). Intermediate
    results stay in the sandbox instead of the context window.

-   :material-puzzle: **Works with any MCP server and client**

    ---

    It reads the `mcp.json` you already have. Use it as an MCP server for Claude Desktop,
    VS Code, Cursor or Windsurf, or as a Python library with OpenAI, Anthropic, Ollama and more.

-   :material-shield-lock: **Secure by design**

    ---

    Code runs in Pyodide inside a Deno process with no network, file, env or process
    access. Credentials never enter the sandbox. Risky tools can require human approval.

-   :material-chart-bar: **See what you save**

    ---

    Built-in usage tracking, a local dashboard and head-to-head LLM benchmarks against
    classic MCP.

</div>

## The idea in one picture

=== "Classic MCP"

    ```text
    LLM  ← all tool schemas, on every request (can be 50k–1M+ tokens)
     → call list_customers()
     ← 40 customers, full JSON            (into the context)
     → call get_orders(1)
     ← orders JSON                        (into the context)
     → call get_orders(2) …               × N round-trips
     → finally answers, after carrying all the raw data
    ```

=== "Code Mode"

    ```text
    LLM  ← run_code (+ search_tools): about 1–2k tokens
     → run_code("""
         custs = await shop.list_customers(country="IN")
         spend = {c["name"]: sum(o["total"] for o in await shop.get_orders(c["id"])) for c in custs}
         sorted(spend.items(), key=lambda kv: -kv[1])[:3]
       """)
     ← [["Customer 8", 12086], ["Customer 32", 9990], ["Customer 26", 7694]]
    ```

## Measured savings

| Scenario | Classic MCP | codemode-mcp | Saved |
|---|---:|---:|---:|
| 306 tools: tool-definition tokens per request | 78,933 | 1,505 | **98.1%** |
| "Top 3 customers in India by spend": 14 tool calls, total input tokens | 8,463 | 1,302 | **84.6%** |

Token counts use tiktoken `o200k_base`, with the bundled example servers. You can measure
your own workload with [`codemode-mcp benchmark`](monitoring.md#benchmarks).

## Where to next?

- [Getting started](getting-started.md): install and make your first run in five minutes.
- [How it works](how-it-works.md): the architecture, and what the model actually sees.
- [Use with MCP clients](guides/mcp-clients.md): Claude Desktop, VS Code, Cursor, Windsurf.
- [Python library & LLMs](guides/library.md): OpenAI, Anthropic, Ollama and any framework.
- [Monitoring savings](monitoring.md): the dashboard, usage reports and benchmarks.

!!! info "Credits"
    Inspired by Cloudflare's [Code Mode](https://blog.cloudflare.com/code-mode-mcp/) and
    Anthropic's work on code execution with MCP. codemode-mcp is an independent, MIT-licensed
    implementation for the Python ecosystem.
