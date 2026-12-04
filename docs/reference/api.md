# Python API

The main entry point is `CodeMode`. Most applications only need `from_config`,
`tools()`, `call()` and `usage()`. See [Python library & LLMs](../guides/library.md) for
worked examples.

## CodeMode

::: codemode_mcp.CodeMode
    options:
      members:
        - from_config
        - from_servers
        - start
        - close
        - tools
        - tool_definitions
        - call
        - run_code
        - search_tools
        - call_direct
        - reset_state
        - handle_openai_tool_call
        - handle_anthropic_tool_use
        - system_prompt
        - usage
        - stats
        - record_llm_usage

## Agent loops

::: codemode_mcp.agent.run_openai

::: codemode_mcp.agent.run_anthropic

::: codemode_mcp.agent.AgentResult

## Benchmarks

::: codemode_mcp.benchmark.run_benchmark

::: codemode_mcp.benchmark.BenchmarkResult

## Configuration

::: codemode_mcp.Config

::: codemode_mcp.ServerConfig

::: codemode_mcp.Settings

## Usage data

::: codemode_mcp.UsageStore

::: codemode_mcp.UsageEvent

## MCP server

::: codemode_mcp.server.build_server
