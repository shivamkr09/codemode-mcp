"""The public ``CodeMode`` API: wrap MCP servers behind ``search_tools`` + ``run_code``."""

from __future__ import annotations

import base64
import fnmatch
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import mcp_types as types

from .catalog import Catalog, ToolSpec, estimate_tokens
from .config import Config, ServerConfig, Settings
from .sandbox import DenoSandbox, ExecResult
from .upstream import UpstreamError, Upstreams
from .usage import Tokenizer, UsageEvent, UsageStore, UsageTracker

SEARCH_TOOL = "search_tools"
RUN_TOOL = "run_code"

Approver = Callable[[str, str, dict[str, Any]], Awaitable[bool]]
"""``async (server, tool, args) -> bool``: return True to allow a call that needs approval."""


class CodeMode:
    """Expose any number of MCP servers to an LLM through two small tools.

    Example::

        async with CodeMode.from_config("mcp.json") as cm:
            tools = cm.tools(format="openai")
            ...  # give `tools` to your LLM, then for each tool call:
            output = await cm.call(name, arguments)
    """

    def __init__(
        self,
        config: Config | dict[str, Any] | str | os.PathLike[str],
        *,
        settings: Settings | None = None,
        approval_callback: Approver | None = None,
        usage_store: UsageStore | None = None,
    ):
        self.config = config if isinstance(config, Config) else Config.load(config)
        if settings is not None:
            self.config.settings = settings
        self.settings = self.config.settings
        self.upstreams = Upstreams(self.config.servers, tool_call_timeout=self.settings.tool_call_timeout)
        self.sandbox = DenoSandbox(deno_path=self.settings.deno_path, memory_mb=self.settings.memory_mb)
        self.approval_callback = approval_callback
        self.tokenizer = Tokenizer(self.settings.tokenizer)
        if usage_store is None and self.settings.usage_tracking:
            try:
                usage_store = UsageStore(self.settings.usage_db)
            except Exception as e:  # noqa: BLE001 - accounting must never block tool use
                logging.getLogger("codemode_mcp").warning("usage tracking disabled: %s", e)
        self.usage_store = usage_store
        self.tracker = UsageTracker(usage_store, self.tokenizer)
        self.last_run: ExecResult | None = None
        self.last_event: UsageEvent | None = None
        self._direct: dict[str, ToolSpec] = {}
        self._started = False

    @classmethod
    def from_config(
        cls,
        path: str | os.PathLike[str] | dict[str, Any],
        *,
        approval_callback: Approver | None = None,
        usage_store: UsageStore | None = None,
        **settings: Any,
    ) -> CodeMode:
        config = Config.load(path)
        if settings:
            config.settings = Settings.from_dict({**config.settings.__dict__, **settings})
        return cls(config, approval_callback=approval_callback, usage_store=usage_store)

    @classmethod
    def from_servers(
        cls,
        servers: dict[str, dict[str, Any]],
        *,
        approval_callback: Approver | None = None,
        usage_store: UsageStore | None = None,
        **settings: Any,
    ) -> CodeMode:
        """Build from an ``mcpServers``-style mapping without a config file."""
        config = Config([ServerConfig.from_dict(k, v) for k, v in servers.items()], Settings.from_dict(settings))
        return cls(config, approval_callback=approval_callback, usage_store=usage_store)

    # -- lifecycle -------------------------------------------------------------------

    async def start(self) -> CodeMode:
        if self._started:
            return self
        catalog = await self.upstreams.start(self.settings.max_description_chars)
        try:
            await self.sandbox.start(catalog.sandbox_specs())
        except BaseException:
            await self.upstreams.close()
            raise
        self._direct = {
            f"{t.py_server}__{t.py_name}"[:64]: t
            for t in catalog.tools
            if any(_matches(p, t) for p in self.settings.expose_tools)
        }
        self.tracker.set_definitions(self.classic_tool_definitions(), self.tool_definitions())
        self._started = True
        return self

    async def close(self) -> None:
        self._started = False
        try:
            await self.sandbox.close()
        finally:
            await self.upstreams.close()

    async def __aenter__(self) -> CodeMode:
        return await self.start()

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    @property
    def catalog(self) -> Catalog:
        return self.upstreams.catalog

    # -- what the LLM sees -----------------------------------------------------------

    @property
    def inline_catalog(self) -> bool:
        """True when all tool stubs are small enough to embed (search_tools not needed)."""
        return estimate_tokens(self.catalog.render()) <= self.settings.inline_catalog_tokens

    def _run_code_description(self) -> str:
        servers = ", ".join(self.catalog.servers) or "(none)"
        intro = (
            "Run Python code in a secure sandbox to accomplish a task with the available tools. "
            "Prefer ONE run_code call that does all the work (loops, filtering, joining data across tools) "
            "over many small calls.\n\n"
            f"Each MCP server is a global object ({servers}); its tools are async functions, e.g. "
            "`data = await server.tool_name(arg=value)`. Results are plain Python values (dict/list/str). "
            "Top-level `await` and `asyncio.gather` work. Only the standard library is available; there is no "
            "network or file access except via the tools. A failed tool call raises `ToolError`."
        )
        if self.upstreams.servers_with("resources"):
            intro += " MCP resources: `await resources.list()`, `await resources.read(uri)`."
        if self.settings.persistent_state:
            intro += " Variables persist between run_code calls."
        intro += (
            "\n\nReturn ONLY what you need: the value of the last expression is returned as JSON, and print() "
            "output is returned too. Don't print large raw tool results; extract the relevant fields in code."
        )
        if self.inline_catalog:
            return f"{intro}\n\nAvailable tools:\n```python\n{self.catalog.render()}\n```"
        names = self.catalog.render_names()
        if estimate_tokens(names) <= self.settings.inline_names_tokens:
            listing = f"Available tools (call `{SEARCH_TOOL}` to get exact signatures before use):\n{names}"
        else:
            listing = (
                f"Servers: {self.catalog.render_servers()}. "
                f"Call `{SEARCH_TOOL}` to discover tools and their exact signatures before use."
            )
        return f"{intro}\n\n{listing}"

    def tool_definitions(self) -> list[dict[str, Any]]:
        """Provider-neutral definitions: ``name``, ``description``, ``input_schema``."""
        defs = []
        if not self.inline_catalog:
            defs.append(
                {
                    "name": SEARCH_TOOL,
                    "description": (
                        "Search the available tools by keywords (e.g. 'create issue', 'list dns records') and get "
                        "their Python signatures and docs, for use inside run_code. Pass an exact name like "
                        "'server.tool' to fetch one tool."
                    ),
                    "input_schema": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string", "description": "Keywords describing the capability you need"},
                            "limit": {
                                "type": "integer",
                                "description": f"Max results (default {self.settings.max_search_results})",
                            },
                        },
                        "required": ["query"],
                    },
                }
            )
        defs.append(
            {
                "name": RUN_TOOL,
                "description": self._run_code_description(),
                "input_schema": {
                    "type": "object",
                    "properties": {"code": {"type": "string", "description": "Python source code to execute"}},
                    "required": ["code"],
                },
            }
        )
        for name, spec in self._direct.items():
            defs.append(
                {
                    "name": name,
                    "description": spec.description or spec.name,
                    "input_schema": spec.input_schema or {"type": "object", "properties": {}},
                }
            )
        return defs

    def classic_tool_definitions(self) -> list[dict[str, Any]]:
        """What a classic MCP client would send: every upstream tool, verbatim."""
        out = []
        for (server, name), tool in self.upstreams.raw_tools.items():
            if any(t.server == server and t.name == name for t in self.catalog.tools):
                out.append({"name": name, "description": tool.description or "", "inputSchema": tool.input_schema})
        return out

    def tools(self, format: str = "openai") -> list[dict[str, Any]]:
        """Tool definitions in a provider's format: ``openai``, ``openai-responses``, ``anthropic`` or ``mcp``."""
        defs = self.tool_definitions()
        if format == "openai":
            return [
                {
                    "type": "function",
                    "function": {"name": d["name"], "description": d["description"], "parameters": d["input_schema"]},
                }
                for d in defs
            ]
        if format == "openai-responses":
            return [
                {
                    "type": "function",
                    "name": d["name"],
                    "description": d["description"],
                    "parameters": d["input_schema"],
                }
                for d in defs
            ]
        if format == "anthropic":
            return defs
        if format == "mcp":
            return [
                {"name": d["name"], "description": d["description"], "inputSchema": d["input_schema"]} for d in defs
            ]
        raise ValueError(f"unknown tool format {format!r}")

    @property
    def direct_tools(self) -> dict[str, ToolSpec]:
        return dict(self._direct)

    @property
    def system_prompt(self) -> str:
        """Optional short system-prompt addendum that nudges models toward efficient use."""
        return (
            "You can use external tools by writing Python with the `run_code` tool. Plan the whole task, "
            "then write a single script that calls the tools, processes the data and returns only the final, "
            "compact answer. Use `search_tools` first if you don't yet know the exact tool signatures."
        )

    # -- tool execution --------------------------------------------------------------

    async def call(self, name: str, arguments: dict[str, Any] | str | None, *, approver: Approver | None = None) -> str:
        """Execute one of the exposed tools and return text for the LLM."""
        if isinstance(arguments, str):
            arguments = json.loads(arguments or "{}")
        arguments = arguments or {}
        if name == SEARCH_TOOL:
            return self.search_tools(str(arguments.get("query", "")), arguments.get("limit"))
        if name == RUN_TOOL:
            return await self.run_code(str(arguments.get("code", "")), approver=approver)
        if name in self._direct:
            try:
                result = await self.call_direct(name, arguments, approver=approver)
            except UpstreamError as e:
                return f"Error: {e}"
            return content_to_text(result)
        return f"Error: unknown tool {name!r}. Available: {', '.join(d['name'] for d in self.tool_definitions())}"

    def search_tools(self, query: str, limit: int | None = None) -> str:
        start = time.perf_counter()
        limit = int(limit or self.settings.max_search_results)
        hits = self.catalog.search(query, limit=max(1, min(limit, 50)))
        if not hits:
            names = self.catalog.render_names()[:2000]
            out = f"No tools matched {query!r}. Servers: {self.catalog.render_servers()}.\n{names}"
        else:
            out = "```python\n" + self.catalog.render(hits) + "\n```"
        self.last_event = self.tracker.record(
            UsageEvent(
                kind="search_tools",
                codemode_tokens=self.tracker.codemode_defs_tokens
                + self.tokenizer.count(query)
                + self.tokenizer.count(out),
                classic_tokens=0,
                details={"hits": len(hits)},
                duration_ms=int(1000 * (time.perf_counter() - start)),
            )
        )
        return out

    async def run_code(self, code: str, *, approver: Approver | None = None) -> str:
        if not self._started:
            raise RuntimeError("CodeMode is not started; use `async with CodeMode(...)` or `await cm.start()`")
        start = time.perf_counter()
        classic = 0

        async def handler(server: str, tool: str, args: dict[str, Any]) -> Any:
            nonlocal classic
            if server == "__codemode__":
                return await self._builtin(tool, args)
            value: Any = None
            try:
                await self._check_approval(server, tool, args, approver)
                value = await self.upstreams.call(server, tool, args)
                return value
            finally:
                classic += self.tracker.classic_call_cost(args, value)

        result = await self.sandbox.execute(
            code,
            handler,
            timeout=self.settings.timeout,
            max_calls=self.settings.max_tool_calls,
            persist=self.settings.persistent_state,
        )
        self.last_run = result
        output = self._format(result)
        upstream = [c for c in result.calls if c.server != "__codemode__"]
        duration = int(1000 * (time.perf_counter() - start))
        self.last_event = self.tracker.record(
            UsageEvent(
                kind="run_code",
                codemode_tokens=self.tracker.codemode_defs_tokens
                + self.tokenizer.count(code)
                + self.tokenizer.count(output),
                classic_tokens=classic,
                upstream_calls=len(upstream),
                tools=sorted({f"{c.server}.{c.tool}" for c in upstream}),
                ok=result.ok,
                duration_ms=duration,
            )
        )
        self._audit(code, result, output, duration)
        return output

    async def call_direct(
        self, name: str, arguments: dict[str, Any], *, approver: Approver | None = None
    ) -> types.CallToolResult:
        """Call a hybrid-mode (directly exposed) tool, returning the raw MCP result."""
        spec = self._direct[name]
        start = time.perf_counter()
        await self._check_approval(spec.server, spec.name, arguments, approver)
        result = await self.upstreams.call_raw(spec.server, spec.name, arguments)
        payload = self.tokenizer.count_json(arguments) + self.tokenizer.count(content_to_text(result))
        self.last_event = self.tracker.record(
            UsageEvent(
                kind="direct",
                codemode_tokens=self.tracker.codemode_defs_tokens + payload,
                classic_tokens=self.tracker.classic_defs_tokens + payload,
                upstream_calls=1,
                tools=[f"{spec.server}.{spec.name}"],
                ok=not result.is_error,
                duration_ms=int(1000 * (time.perf_counter() - start)),
            )
        )
        return result

    async def reset_state(self) -> None:
        """Forget variables kept by ``persistent_state``."""
        await self.sandbox.reset_state()

    def needs_approval(self, server: str, tool: str) -> bool:
        spec = next((t for t in self.catalog.tools if t.server == server and t.name == tool), None)
        names = [f"{server}.{tool}"] + ([spec.qualified_name] if spec else [])
        return any(fnmatch.fnmatchcase(n, p) for p in self.settings.require_approval for n in names)

    async def _check_approval(self, server: str, tool: str, args: dict[str, Any], approver: Approver | None) -> None:
        if not self.needs_approval(server, tool):
            return
        approver = approver or self.approval_callback
        if approver is None:
            raise UpstreamError(
                f"{server}.{tool} requires human approval, but no approver is available "
                "(the client does not support elicitation and no approval_callback is set)"
            )
        try:
            async with self.sandbox.paused():
                allowed = await approver(server, tool, args)
        except Exception as e:  # noqa: BLE001
            raise UpstreamError(f"approval for {server}.{tool} failed: {e}") from e
        if not allowed:
            raise UpstreamError(f"{server}.{tool} was denied by the user")

    async def _builtin(self, name: str, args: dict[str, Any]) -> Any:
        if name == "list_resources":
            items = await self.upstreams.list_resources(args.get("server"))
            return [
                {"server": s, "uri": str(r.uri), "name": r.name, "description": r.description, "mime_type": r.mime_type}
                for s, r in items
            ]
        if name == "read_resource":
            _, res = await self.upstreams.read_resource(str(args["uri"]), args.get("server"))
            parts = []
            for c in res.contents:
                if isinstance(c, types.TextResourceContents):
                    parts.append(c.text)
                else:
                    parts.append(
                        {
                            "uri": str(c.uri),
                            "mime_type": c.mime_type,
                            "blob": c.blob,
                            "size_bytes": len(base64.b64decode(c.blob or "")),
                        }
                    )
            return parts[0] if len(parts) == 1 else parts
        raise UpstreamError(f"unknown builtin {name!r}")

    def _format(self, r: ExecResult) -> str:
        parts = []
        if r.stdout.strip():
            parts.append(r.stdout.rstrip())
        if r.ok:
            if r.has_result:
                value = r.result if isinstance(r.result, str) else json.dumps(r.result, ensure_ascii=False, default=str)
                parts.append(value)
            if not parts:
                parts.append("(no output; end your code with an expression or print() to return data)")
        else:
            parts.append(f"Error: {r.error}")
        text = "\n".join(parts)
        limit = self.settings.max_output_chars
        if len(text) > limit:
            text = (
                text[:limit]
                + f"\n... [truncated {len(text) - limit} chars; return less data, e.g. filter or summarise in code]"
            )
        return text

    def _audit(self, code: str, r: ExecResult, output: str, duration_ms: int) -> None:
        if not self.settings.audit_log:
            return
        entry = {
            "ts": time.time(),
            "session": self.tracker.session,
            "ok": r.ok,
            "duration_ms": duration_ms,
            "code": code,
            "output": output[:5000],
            "calls": [
                {"server": c.server, "tool": c.tool, "args": c.args, "ok": c.ok, "error": c.error} for c in r.calls
            ],
        }
        try:
            path = Path(self.settings.audit_log).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        except OSError:
            pass

    # -- provider helpers ------------------------------------------------------------

    async def handle_openai_tool_call(self, tool_call: Any) -> dict[str, Any]:
        """Run an OpenAI Chat Completions ``tool_call`` and return the ``role=tool`` message."""
        fn = _get(tool_call, "function")
        output = await self.call(_get(fn, "name"), _get(fn, "arguments"))
        return {"role": "tool", "tool_call_id": _get(tool_call, "id"), "content": output}

    async def handle_anthropic_tool_use(self, block: Any) -> dict[str, Any]:
        """Run an Anthropic ``tool_use`` content block and return the ``tool_result`` block."""
        output = await self.call(_get(block, "name"), _get(block, "input"))
        return {
            "type": "tool_result",
            "tool_use_id": _get(block, "id"),
            "content": output,
            "is_error": output.startswith("Error:"),
        }

    # -- accounting ------------------------------------------------------------------

    def record_llm_usage(self, model: str, input_tokens: int, output_tokens: int, **details: Any) -> None:
        """Log provider-reported token usage of one LLM request (shown as measured data)."""
        self.tracker.record(
            UsageEvent(
                kind="llm",
                measured=True,
                codemode_tokens=input_tokens + output_tokens,
                details={"model": model, "input_tokens": input_tokens, "output_tokens": output_tokens, **details},
            )
        )

    def usage(self) -> dict[str, Any]:
        """Token accounting for this ``CodeMode`` instance (since start)."""
        return self.tracker.session_summary()

    def stats(self) -> dict[str, Any]:
        """Context cost of tool definitions per LLM request: classic MCP vs Code Mode."""
        classic = self.tokenizer.count_json(self.classic_tool_definitions())
        codemode = self.tokenizer.count_json(self.tool_definitions())
        return {
            "servers": len(self.catalog.servers),
            "tools": len(self.catalog),
            "classic_mcp_tokens": classic,
            "codemode_tokens": codemode,
            "mode": "inline" if self.inline_catalog else "search",
            "direct_tools": len(self._direct),
            "saved_pct": round(100 * (1 - codemode / classic), 1) if classic else 0.0,
            "tokenizer": self.tokenizer.name,
        }


def _matches(pattern: str, spec: ToolSpec) -> bool:
    return fnmatch.fnmatchcase(f"{spec.server}.{spec.name}", pattern) or fnmatch.fnmatchcase(
        spec.qualified_name, pattern
    )


def content_to_text(result: types.CallToolResult) -> str:
    if result.structured_content is not None and not result.is_error:
        sc = result.structured_content
        if isinstance(sc, dict) and list(sc) == ["result"]:
            sc = sc["result"]
        return sc if isinstance(sc, str) else json.dumps(sc, ensure_ascii=False, default=str)
    parts = []
    for c in result.content:
        if isinstance(c, types.TextContent):
            parts.append(c.text)
        else:
            parts.append(json.dumps(c.model_dump(mode="json", exclude_none=True))[:2000])
    text = "\n".join(parts)
    return ("Error: " + text) if result.is_error else text


def _get(obj: Any, key: str) -> Any:
    return obj.get(key) if isinstance(obj, dict) else getattr(obj, key)


def default_config_path() -> Path | None:
    for candidate in (Path("mcp.json"), Path(".mcp.json"), Path(".vscode/mcp.json")):
        if candidate.exists():
            return candidate
    return None
