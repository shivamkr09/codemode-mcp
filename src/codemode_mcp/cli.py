"""Command line interface: ``codemode-mcp <command>``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

from .config import Config, ConfigError
from .core import CodeMode, default_config_path
from .httpauth import HttpAuthError, resolve_token


def _config_arg(value: str | None) -> str:
    if value:
        return value
    found = default_config_path()
    if found is None:
        raise SystemExit(
            "No config given and no mcp.json found. Use --config path/to/mcp.json "
            "(or create one with `codemode-mcp init --from claude`)"
        )
    return str(found)


def _usage_store(config: str | None):
    from .usage import UsageStore

    path = None
    cfg = config or (str(default_config_path()) if default_config_path() else None)
    if cfg:
        with contextlib.suppress(Exception):
            path = Config.load(cfg).settings.usage_db
    return UsageStore(path)


async def _terminal_approver(server: str, tool: str, args: dict[str, Any]) -> bool:
    print(f"\n[approval] {server}.{tool} {json.dumps(args, ensure_ascii=False)[:500]}", file=sys.stderr)
    answer = await asyncio.to_thread(input, "Allow this call? [y/N] ")
    return answer.strip().lower() in ("y", "yes")


# -- commands ---------------------------------------------------------------------------


async def _stats(args: argparse.Namespace) -> None:
    async with CodeMode.from_config(_config_arg(args.config), usage_tracking=False) as cm:
        s = cm.stats()
        if args.json:
            print(json.dumps(s, indent=2))
            return
        print(f"Servers: {s['servers']}   Tools: {s['tools']}   Strategy: {s['mode']}   Tokenizer: {s['tokenizer']}")
        print(f"Tool-definition tokens per LLM request, classic MCP : {s['classic_mcp_tokens']:>9,}")
        print(f"Tool-definition tokens per LLM request, Code Mode   : {s['codemode_tokens']:>9,}")
        print(f"Saved per request (definitions only)                : {s['saved_pct']:>8}%")
        print("Intermediate tool results also stay in the sandbox. See `codemode-mcp usage` for real savings.")


async def _search(args: argparse.Namespace) -> None:
    async with CodeMode.from_config(_config_arg(args.config), usage_tracking=False) as cm:
        print(cm.search_tools(args.query, args.limit))


async def _run(args: argparse.Namespace) -> None:
    code = Path(args.file).read_text(encoding="utf-8") if args.file else args.code
    if not code:
        raise SystemExit("Provide code as an argument or with --file")
    async with CodeMode.from_config(_config_arg(args.config), approval_callback=_terminal_approver) as cm:
        print(await cm.run_code(code))
        ev = cm.last_event
        if cm.last_run and ev:
            calls = [f"{c.server}.{c.tool}" for c in cm.last_run.calls]
            shown = ", ".join(calls[:6]) + (" ..." if len(calls) > 6 else "")
            print(
                f"\n[{len(calls)} tool call(s){': ' + shown if calls else ''}]"
                f" [tokens: Code Mode {ev.codemode_tokens:,} vs classic ~{ev.classic_tokens:,}]",
                file=sys.stderr,
            )


async def _tools(args: argparse.Namespace) -> None:
    async with CodeMode.from_config(_config_arg(args.config), usage_tracking=False) as cm:
        print(json.dumps(cm.tools(args.format), indent=2))


async def _setup(args: argparse.Namespace) -> None:
    from .sandbox import DenoSandbox

    print("Preparing sandbox (first run downloads Pyodide, ~10 MB)...")
    sb = DenoSandbox()

    async def no_tools(server: str, tool: str, a: dict) -> None:
        raise RuntimeError("no tools configured")

    try:
        r = await sb.execute("import sys; f'Python {sys.version.split()[0]} ready'", no_tools, timeout=120)
    finally:
        await sb.close()
    print(r.result if r.ok else f"Sandbox failed: {r.error}")
    if not r.ok:
        raise SystemExit(1)


async def _chat(args: argparse.Namespace) -> None:
    from . import agent

    def on_event(kind: str, payload: Any) -> None:
        if not args.verbose:
            return
        if kind == "tool_call":
            arg = payload["arguments"]
            if isinstance(arg, str):
                with contextlib.suppress(Exception):
                    arg = json.loads(arg)
            body = arg.get("code") if isinstance(arg, dict) and "code" in arg else json.dumps(arg)
            print(f"\n--- {payload['name']} ---\n{body}", file=sys.stderr)
        else:
            text = str(payload)
            print(f"--- result ---\n{text[:1500]}{'...' if len(text) > 1500 else ''}", file=sys.stderr)

    async with CodeMode.from_config(_config_arg(args.config), approval_callback=_terminal_approver) as cm:
        while True:
            prompt = args.prompt or (await asyncio.to_thread(input, "\nyou> ")).strip()
            if not prompt:
                return
            api_key = os.environ.get(args.api_key_env) if args.api_key_env else None
            if args.provider == "anthropic":
                res = await agent.run_anthropic(cm, prompt, model=args.model, api_key=api_key, on_event=on_event)
            else:
                res = await agent.run_openai(
                    cm, prompt, model=args.model, base_url=args.base_url, api_key=api_key, on_event=on_event
                )
            print(f"\n{res.text}")
            s = cm.usage()
            print(
                f"\n[{res.turns} LLM turns, {res.input_tokens:,} in + {res.output_tokens:,} out tokens | "
                f"tool activity: Code Mode {s['codemode_tokens']:,} vs classic ~{s['classic_tokens']:,} "
                f"({s['saved_pct']}% saved)]",
                file=sys.stderr,
            )
            if args.prompt:
                return


async def _benchmark(args: argparse.Namespace) -> None:
    from .benchmark import format_result, run_benchmark

    async with CodeMode.from_config(_config_arg(args.config)) as cm:
        api_key = os.environ.get(args.api_key_env) if args.api_key_env else None
        result = await run_benchmark(
            cm,
            args.prompt,
            model=args.model,
            provider=args.provider,
            base_url=args.base_url,
            api_key=api_key,
            max_turns=args.max_turns,
        )
        print(json.dumps(result.to_dict(), indent=2) if args.json else format_result(result))


async def _usage(args: argparse.Namespace) -> None:
    from .dashboard import RANGES

    store = _usage_store(args.config)
    if args.clear:
        print(f"Deleted {store.clear()} usage records from {store.path}")
        return
    seconds = RANGES[args.range]
    s = store.summary(since=None if seconds is None else time.time() - seconds)
    if args.json:
        print(json.dumps(s, indent=2))
        return
    label = {"1d": "last 24h", "7d": "last 7 days", "30d": "last 30 days", "all": "all time"}[args.range]
    print(f"codemode-mcp usage ({label})  -  {store.path}\n")
    print(f"  Code Mode calls            {s['calls']:>12,}    upstream tool calls {s['upstream_calls']:,}")
    print(f"  Code Mode tokens           {s['codemode_tokens']:>12,}")
    print(f"  Classic MCP (estimate)     {s['classic_tokens_estimate']:>12,}")
    print(f"  Saved                      {s['saved_tokens']:>12,}    ({s['saved_pct']}%)")
    if s["by_kind"]:
        print("\n  by type        calls     Code Mode   classic est.")
        for k in s["by_kind"]:
            print(f"  {k['kind']:<12}{k['n']:>8,}{k['cm']:>14,}{k['cl']:>15,}")
    if s["top_tools"]:
        print("\n  top tools: " + ", ".join(f"{t} ({n})" for t, n in s["top_tools"][:8]))
    if s["llm"]["requests_logged"]:
        llm = s["llm"]
        print(
            f"\n  measured LLM usage: {llm['requests_logged']:,} requests, {llm['input_tokens']:,} in + "
            f"{llm['output_tokens']:,} out tokens"
        )
    if s["benchmarks"]:
        print("\n  benchmarks (measured)               model                classic   Code Mode   saved")
        for b in s["benchmarks"][:10]:
            print(
                f"  {(b.get('prompt') or '')[:34]:<36}{(b.get('model') or '')[:18]:<18}"
                f"{b['classic_tokens']:>10,}{b['codemode_tokens']:>12,}{b['saved_pct']:>7}%"
            )
    print("\nEstimates are conservative; see `codemode-mcp dashboard` and the README for the method.")


async def _dashboard(args: argparse.Namespace) -> None:
    from .dashboard import serve_dashboard

    token = resolve_token(args.host, args.token_env)
    store = _usage_store(args.config)
    url = f"http://{args.host}:{args.port}/"
    print(f"codemode-mcp dashboard: {url}  (data: {store.path})  Ctrl+C to stop")
    if not args.no_open:
        import webbrowser

        asyncio.get_running_loop().call_later(1.0, webbrowser.open, url)
    await serve_dashboard(store, host=args.host, port=args.port, token=token)


async def _init(args: argparse.Namespace) -> None:
    from . import clients

    out = Path(args.output).expanduser()
    if args.source:
        kind, path = clients.resolve_client(args.source)
        servers = clients.import_servers(kind, path)
        clients.write_codemode_config(servers, out)
        print(f"Imported {len(servers)} server(s) from {path} into {out}: {', '.join(servers) or '(none)'}")
    else:
        kind, path = "generic", None
        if not out.exists():
            clients.write_codemode_config({}, out)
            print(f'Created {out}. Add your servers under "mcpServers".')
    if args.install:
        if path is None:
            raise SystemExit("--install needs --from CLIENT")
        backup = clients.install_into_client(kind, path, out)
        print(f"Updated {path} to use codemode-mcp (backup: {backup}). Restart the client to apply.")
    else:
        entry = clients.serve_entry(out, kind)
        key = "servers" if kind == "vscode" else "mcpServers"
        print(
            "\nPoint your MCP client at codemode-mcp with:\n"
            + json.dumps({key: {clients.SERVER_NAME: entry}}, indent=2)
        )
        if args.source:
            print("\n(or rerun with --install to update the client config automatically; a backup is kept)")


async def _login(args: argparse.Namespace) -> None:
    from .oauth import FileTokenStorage, token_path
    from .upstream import Upstreams

    config = Config.load(_config_arg(args.config))
    cfg = next((s for s in config.servers if s.name == args.server), None)
    if cfg is None:
        raise SystemExit(f"No server named {args.server!r} in the config")
    if cfg.oauth is None:
        raise SystemExit(f'Server {args.server!r} is not configured for OAuth (add "oauth": true)')
    if args.logout:
        FileTokenStorage(token_path(cfg)).clear()
        print(f"Removed stored credentials for {cfg.name}")
        return
    ups = Upstreams([cfg], tool_call_timeout=config.settings.tool_call_timeout)
    try:
        catalog = await ups.start()
    finally:
        await ups.close()
    print(f"Signed in to {cfg.name}: {len(catalog)} tools available. Tokens stored in {token_path(cfg)}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="codemode-mcp", description="Code Mode for MCP: fewer tokens, same tools.")
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help)
        p.add_argument("-c", "--config", help="mcp.json path (default: ./mcp.json, ./.mcp.json, ./.vscode/mcp.json)")
        return p

    def llm_args(p: argparse.ArgumentParser) -> None:
        p.add_argument("-m", "--model", required=True)
        p.add_argument(
            "--provider",
            choices=["openai", "anthropic"],
            default="openai",
            help="'openai' covers any OpenAI-compatible API via --base-url",
        )
        p.add_argument("--base-url", help="OpenAI-compatible endpoint (Ollama, OpenRouter, GitHub Models, ...)")
        p.add_argument("--api-key-env", help="Env var holding the API key (default: provider SDK default)")

    p = add("serve", "Run as an MCP server proxying the configured servers")
    p.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--dashboard-port", type=int, help="Also serve the usage dashboard on this port")
    p.add_argument(
        "--token-env",
        default="CODEMODE_TOKEN",
        help="Env var holding the access token for HTTP (required when --host is not localhost)",
    )

    p = add("stats", "Compare tool-definition token cost: classic MCP vs Code Mode")
    p.add_argument("--json", action="store_true")

    p = add("usage", "Show token usage and savings recorded so far")
    p.add_argument("--range", choices=["1d", "7d", "30d", "all"], default="7d")
    p.add_argument("--json", action="store_true")
    p.add_argument("--clear", action="store_true", help="Delete all recorded usage")

    p = add("dashboard", "Open the local savings dashboard in your browser")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument(
        "--token-env",
        default="CODEMODE_TOKEN",
        help="Env var holding the access token for HTTP (required when --host is not localhost)",
    )
    p.add_argument("--no-open", action="store_true")

    p = add("benchmark", "Run a prompt via classic MCP and via Code Mode with a real LLM; compare measured tokens")
    p.add_argument("prompt")
    llm_args(p)
    p.add_argument("--max-turns", type=int, default=25)
    p.add_argument("--json", action="store_true")

    p = add("search", "Search tools and print their Python signatures")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=8)

    p = add("run", "Execute Python code against the configured tools")
    p.add_argument("code", nargs="?")
    p.add_argument("-f", "--file")

    p = add("tools", "Print the tool definitions given to the LLM")
    p.add_argument("--format", default="openai", choices=["openai", "openai-responses", "anthropic", "mcp"])

    p = add("chat", "Chat with an LLM that uses the tools through Code Mode")
    p.add_argument("prompt", nargs="?", help="One-shot prompt (omit for interactive mode)")
    llm_args(p)

    p = sub.add_parser("init", help="Create mcp.json, optionally importing servers from an MCP client")
    p.add_argument("--from", dest="source", help="claude | cursor | vscode | windsurf | path/to/config.json")
    p.add_argument("-o", "--output", default="mcp.json")
    p.add_argument("--install", action="store_true", help="Point the client at codemode-mcp (keeps a backup)")

    p = add("login", "Sign in to an OAuth-protected remote MCP server")
    p.add_argument("server")
    p.add_argument("--logout", action="store_true", help="Forget stored credentials instead")

    sub.add_parser("setup", help="Download Pyodide and verify the sandbox works")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.WARNING,
        stream=sys.stderr,
        format="%(levelname)s %(name)s: %(message)s",
    )
    if args.command == "serve":
        from .server import serve

        runner = serve(
            _config_arg(args.config),
            transport=args.transport,
            host=args.host,
            port=args.port,
            dashboard_port=args.dashboard_port,
            token_env=args.token_env,
        )
    else:
        runner = {
            "stats": _stats,
            "search": _search,
            "run": _run,
            "tools": _tools,
            "chat": _chat,
            "setup": _setup,
            "usage": _usage,
            "dashboard": _dashboard,
            "benchmark": _benchmark,
            "init": _init,
            "login": _login,
        }[args.command](args)
    try:
        asyncio.run(runner)
    except ConfigError as e:
        raise SystemExit(f"Config error: {e}") from None
    except HttpAuthError as e:
        raise SystemExit(f"Error: {e}") from None
    except (FileNotFoundError, ValueError) as e:
        if args.verbose:
            raise
        raise SystemExit(f"Error: {e}") from None
    except KeyboardInterrupt:
        pass


def _version() -> str:
    from . import __version__

    return __version__


if __name__ == "__main__":
    main()
