"""Connections to the real (upstream) MCP servers."""

from __future__ import annotations

import ast
import asyncio
import base64
import contextlib
import json
import logging
import shutil
from contextlib import AsyncExitStack
from typing import Any

import mcp_types as types
from mcp import Client
from mcp.client.sse import sse_client
from mcp.client.stdio import StdioServerParameters
from mcp.client.streamable_http import streamable_http_client

from .catalog import Catalog, ToolSpec, is_wrapped_result, to_identifier
from .config import ServerConfig

log = logging.getLogger("codemode_mcp")


class UpstreamError(Exception):
    """An upstream tool call failed (the message is shown to the model)."""


def _http_client(headers: dict[str, str] | None, auth: Any = None):
    try:
        from mcp.shared._httpx_utils import create_mcp_http_client

        return create_mcp_http_client(headers=headers, auth=auth)
    except ImportError:  # pragma: no cover - private helper moved
        import httpx2

        return httpx2.AsyncClient(headers=headers, auth=auth, timeout=httpx2.Timeout(30, read=300))


def result_to_value(result: types.CallToolResult, wrapped: bool = False) -> Any:
    """Convert an MCP tool result into a plain JSON value for sandboxed code."""
    if result.is_error:
        texts = [c.text for c in result.content if isinstance(c, types.TextContent)]
        raise UpstreamError("\n".join(texts) or "tool returned an error")
    if result.structured_content is not None:
        sc = result.structured_content
        if wrapped and isinstance(sc, dict) and list(sc) == ["result"]:
            return sc["result"]
        return sc
    values: list[Any] = []
    for c in result.content:
        if isinstance(c, types.TextContent):
            text = c.text
            stripped = text.strip()
            if stripped[:1] in ("{", "[") or stripped in ("true", "false", "null") or _is_number(stripped):
                try:
                    values.append(json.loads(stripped))
                    continue
                except json.JSONDecodeError:
                    literal = _python_literal(stripped)
                    if literal is not None:
                        values.append(literal)
                        continue
            values.append(text)
        elif isinstance(c, (types.ImageContent, types.AudioContent)):
            values.append(
                {
                    "type": c.type,
                    "mime_type": c.mime_type,
                    "data": c.data,
                    "size_bytes": len(base64.b64decode(c.data, validate=False)) if c.data else 0,
                }
            )
        else:
            values.append(c.model_dump(mode="json", by_alias=True, exclude_none=True))
    if not values:
        return None
    return values[0] if len(values) == 1 else values


def _python_literal(text: str) -> Any:
    """Parse text such as ``[{'id': 1}]``. Servers written in Python often return ``str(rows)``,
    which is not JSON; without this a script receives a string where it expects a list."""
    if text[:1] not in ("{", "[") or len(text) > 2_000_000:
        return None
    try:
        value = ast.literal_eval(text)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return None
    return value if isinstance(value, (list, dict)) else None


def _is_number(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False


class Upstreams:
    """Owns one MCP ``Client`` per configured server and builds the tool catalog.

    The connections live in a dedicated background task, so ``start()`` and ``close()``
    may be called from different tasks (anyio cancel scopes must exit where they entered).
    """

    def __init__(self, servers: list[ServerConfig], tool_call_timeout: float = 60.0):
        self.servers = servers
        self.tool_call_timeout = tool_call_timeout
        self._stack: AsyncExitStack | None = None
        self._clients: dict[str, Client] = {}
        self._configs = {s.name: s for s in servers}
        self._known: set[tuple[str, str]] = set()
        self._wrapped: set[tuple[str, str]] = set()
        self._task: asyncio.Task[None] | None = None
        self._stop: asyncio.Event | None = None
        self.raw_tools: dict[tuple[str, str], types.Tool] = {}
        self.catalog = Catalog([])

    async def start(self, max_description_chars: int = 600) -> Catalog:
        if self._task is not None:
            return self.catalog
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._stop = asyncio.Event()
        self._task = asyncio.create_task(self._own_connections(ready, max_description_chars))
        try:
            await ready
        except BaseException:
            task, self._task = self._task, None
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
            raise
        return self.catalog

    async def _own_connections(self, ready: asyncio.Future[None], max_description_chars: int) -> None:
        try:
            async with AsyncExitStack() as stack:
                self._stack = stack
                self.catalog = await self._connect_all(max_description_chars)
                ready.set_result(None)
                assert self._stop is not None
                await self._stop.wait()
        except BaseException as e:
            if not ready.done():
                if isinstance(e, asyncio.CancelledError):
                    ready.cancel()
                    raise
                ready.set_exception(e)
                return
            raise
        finally:
            self._stack = None
            self._clients.clear()

    async def _connect_all(self, max_description_chars: int) -> Catalog:
        specs: list[ToolSpec] = []
        used_servers: set[str] = set()
        for cfg in self.servers:
            client = await self._connect(cfg)
            self._clients[cfg.name] = client
            py_server = to_identifier(cfg.name)
            while py_server in used_servers:
                py_server += "_"
            used_servers.add(py_server)
            used_tools: set[str] = set()
            for tool in await self._list_tools(client):
                if not cfg.allows(tool.name):
                    continue
                py_name = to_identifier(tool.name)
                while py_name in used_tools:
                    py_name += "_"
                used_tools.add(py_name)
                if is_wrapped_result(tool.output_schema):
                    self._wrapped.add((cfg.name, tool.name))
                self.raw_tools[(cfg.name, tool.name)] = tool
                specs.append(
                    ToolSpec.from_mcp(
                        cfg.name,
                        py_server,
                        py_name,
                        tool.name,
                        tool.description,
                        tool.input_schema,
                        tool.output_schema,
                    )
                )
            log.info("connected to %s (%d tools)", cfg.name, sum(1 for s in specs if s.server == cfg.name))
        self._known = {(s.server, s.name) for s in specs}
        return Catalog(specs, max_description_chars)

    async def _connect(self, cfg: ServerConfig) -> Client:
        assert self._stack is not None
        if cfg.transport == "stdio":
            assert cfg.command
            bare = not any(sep in cfg.command for sep in ("/", "\\"))
            if bare and shutil.which(cfg.command, path=(cfg.env or {}).get("PATH")) is None:
                raise RuntimeError(
                    f"Failed to connect to MCP server {cfg.name!r}: the command {cfg.command!r} was not found. "
                    "Write its full path in the config. For a Python server that is often 'python3', or the "
                    "python inside your virtual environment."
                )
            target: Any = StdioServerParameters(command=cfg.command, args=cfg.args, env=cfg.env, cwd=cfg.cwd)
        else:
            auth = None
            if cfg.oauth is not None:
                from .oauth import build_oauth_provider

                auth = build_oauth_provider(cfg)
            if cfg.transport == "sse":
                target = sse_client(cfg.url, headers=cfg.headers, auth=auth)  # type: ignore[arg-type]
            else:
                http = await self._stack.enter_async_context(_http_client(cfg.headers, auth))
                target = streamable_http_client(cfg.url, http_client=http)  # type: ignore[arg-type]
        try:
            return await self._stack.enter_async_context(Client(target, read_timeout_seconds=self.tool_call_timeout))
        except Exception as e:
            cause: BaseException = e
            while isinstance(cause, BaseExceptionGroup) and cause.exceptions:
                cause = cause.exceptions[0]  # say what went wrong, not that "a task group failed"
            detail = str(cause) or type(cause).__name__
            if cfg.transport == "stdio" and "closed" in detail.lower():
                # The server's own error went to its stderr; the quickest way to see it is to run it.
                command = " ".join([cfg.command or "", *cfg.args])
                detail = f"the server process stopped before it answered. Run it yourself to see why: {command}"
            raise RuntimeError(f"Failed to connect to MCP server {cfg.name!r}: {detail}") from e

    @staticmethod
    async def _list_tools(client: Client) -> list[types.Tool]:
        tools: list[types.Tool] = []
        cursor = None
        for _ in range(100):
            page = await client.list_tools(cursor=cursor)
            tools.extend(page.tools)
            cursor = page.next_cursor
            if not cursor:
                break
        return tools

    def _client_for_tool(self, server: str, tool: str) -> Client:
        client = self._clients.get(server)
        if client is None:
            raise UpstreamError(f"unknown server {server!r}")
        cfg = self._configs[server]
        if (server, tool) not in self._known or not cfg.allows(tool):
            raise UpstreamError(f"tool {tool!r} is not available on server {server!r}")
        return client

    async def call_raw(self, server: str, tool: str, args: dict[str, Any]) -> types.CallToolResult:
        """Call a tool and return the untouched MCP result (used for hybrid pass-through)."""
        client = self._client_for_tool(server, tool)
        try:
            return await client.call_tool(tool, args)
        except Exception as e:
            raise UpstreamError(f"{type(e).__name__}: {e}") from e

    async def call(self, server: str, tool: str, args: dict[str, Any]) -> Any:
        result = await self.call_raw(server, tool, args)
        return result_to_value(result, wrapped=(server, tool) in self._wrapped)

    # -- resources & prompts ---------------------------------------------------------

    def _supports(self, server: str, capability: str) -> bool:
        client = self._clients.get(server)
        if client is None:
            return False
        try:
            return getattr(client.server_capabilities, capability, None) is not None
        except Exception:
            return False

    def servers_with(self, capability: str) -> list[str]:
        return [name for name in self._clients if self._supports(name, capability)]

    async def list_resources(self, server: str | None = None) -> list[tuple[str, types.Resource]]:
        out: list[tuple[str, types.Resource]] = []
        for name in [server] if server else self.servers_with("resources"):
            if not self._supports(name, "resources"):
                continue
            client = self._clients[name]
            cursor = None
            for _ in range(50):
                page = await client.list_resources(cursor=cursor)
                out.extend((name, r) for r in page.resources)
                cursor = page.next_cursor
                if not cursor:
                    break
        return out

    async def list_resource_templates(self) -> list[tuple[str, types.ResourceTemplate]]:
        out: list[tuple[str, types.ResourceTemplate]] = []
        for name in self.servers_with("resources"):
            with contextlib.suppress(Exception):
                page = await self._clients[name].list_resource_templates()
                out.extend((name, t) for t in page.resource_templates)
        return out

    async def read_resource(self, uri: str, server: str | None = None) -> tuple[str, types.ReadResourceResult]:
        candidates = [server] if server else self.servers_with("resources")
        if server is None:
            # Prefer the server that listed this exact URI.
            owners = [name for name, r in await self.list_resources() if str(r.uri) == uri]
            candidates = owners + [c for c in candidates if c not in owners]
        errors = []
        for name in candidates:
            client = self._clients.get(name)
            if client is None:
                continue
            try:
                return name, await client.read_resource(uri)
            except Exception as e:
                errors.append(f"{name}: {e}")
        raise UpstreamError(f"could not read resource {uri!r}" + (f" ({'; '.join(errors)})" if errors else ""))

    async def list_prompts(self) -> list[tuple[str, types.Prompt]]:
        out: list[tuple[str, types.Prompt]] = []
        for name in self.servers_with("prompts"):
            page = await self._clients[name].list_prompts()
            out.extend((name, p) for p in page.prompts)
        return out

    async def get_prompt(self, server: str, name: str, arguments: dict[str, str] | None) -> types.GetPromptResult:
        client = self._clients.get(server)
        if client is None:
            raise UpstreamError(f"unknown server {server!r}")
        return await client.get_prompt(name, arguments)

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        if self._stop is not None:
            self._stop.set()
        try:
            await asyncio.wait_for(task, 15)
        except (TimeoutError, asyncio.CancelledError):
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
