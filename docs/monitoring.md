# How token savings are measured

codemode-mcp reports two kinds of numbers.

## 1. Estimates (every call, automatic)

Each `run_code`, `search_tools` and direct (hybrid) tool call is recorded in
`~/.codemode-mcp/usage.db` (or `$CODEMODE_HOME`, or `codemode.usage_db`). Tokens are
counted with tiktoken `o200k_base` when it's installed, or about 4 characters per token
otherwise.

| | Code Mode (actual) | Classic MCP (estimate) |
|---|---|---|
| `run_code` | Code Mode tool definitions + the code + the output returned to the model | For **each** upstream call: classic tool definitions (all tools) + call arguments + the full raw result |
| `search_tools` | definitions + query + results | 0, because classic clients don't need to search |
| direct tool | Code Mode definitions + arguments + result | classic definitions + arguments + result |

The estimate is **conservative**:

- It assumes one LLM turn per upstream call, but doesn't count conversation history re-sent
  on later turns. Real classic agents re-send every earlier result on every turn, which
  usually costs far more.
- It ignores the model's output tokens. These are often larger in classic mode, because the
  model has to repeat data between calls (for example, copying a document from one tool
  into another).
- It assumes a classic client would have made exactly the same upstream calls.

## 2. Measurements (`codemode-mcp benchmark`, agent loops)

`codemode-mcp benchmark -c mcp.json -m MODEL "prompt"` runs the prompt twice with a real
LLM:

1. **Classic:** every upstream tool is given to the model directly; results go back into
   the conversation, as in a standard MCP client.
2. **Code Mode:** `run_code` (+ `search_tools`).

It reports the provider's token usage, LLM turns, tool calls, elapsed time and both
answers, so you can check the quality too. Results are stored as `benchmark` events and
shown on the dashboard. The `run_openai` / `run_anthropic` loops and `codemode-mcp chat`
also log provider-reported usage per request (`llm` events).

## Privacy

The usage database stores timestamps, counts, durations, tool names and (for benchmarks)
the first 200 characters of the prompt. It never stores code, tool arguments or results.
To keep a full record of what was run, enable `audit_log`. To turn tracking off, set
`"usage_tracking": false`. `codemode-mcp usage --clear` deletes the data.
