"""Run Code Mode as an MCP server that proxies other MCP servers.

Exposes ``search_tools`` (large catalogs) + ``run_code``, any hybrid ``expose_tools``, and
passes upstream prompts and resources straight through. Tool calls that match
``require_approval`` are confirmed with the user through MCP elicitation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sys
from typing import Any

import mcp_types as types
from mcp.server import Server, ServerRequestContext
from mcp.server.elicitation import elicit_with_validation
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, Field

from .core import Approver, CodeMode
from .upstream import UpstreamError

log = logging.getLogger("codemode_mcp")


class _Approval(BaseModel):
    approve: bool = Field(description="Allow this tool call?")


def _approval_message(server: str, tool: str, args: dict[str, Any]) -> str:
    return (
        f"The assistant wants to call {server}.{tool} with:\n"
        f"{json.dumps(args, indent=2, ensure_ascii=False, default=str)[:1500]}\n\nAllow it?"
    )


def elicitation_approver(ctx: ServerRequestContext[Any]) -> Approver:
    """Legacy (<= 2025-11-25) connections: ask mid-call over the back-channel."""

    async def approve(server: str, tool: str, args: dict[str, Any]) -> bool:
        result = await elicit_with_validation(
            session=ctx.session,
            message=_approval_message(server, tool, args),
            schema=_Approval,
            related_request_id=ctx.request_id,
        )
        return result.action == "accept" and bool(result.data.approve)  # type: ignore[union-attr]

    return approve


class _SuspendedRun:
    """A tool call whose sandbox execution is paused waiting for the user's approval.

    Modern (2026-07-28+) connections have no server->client back-channel: we answer the
    ``tools/call`` with ``InputRequiredResult`` and keep the run suspended (no re-execution,
    so no repeated side effects) until the client retries with the user's answer.
    """

    def __init__(self, timeout: float):
        self.timeout = timeout
        self.task: asyncio.Task[types.CallToolResult] | None = None
        self.answer: asyncio.Future[bool] | None = None
        self.question: str = ""
        self.asked = asyncio.Event()

    async def approve(self, server: str, tool: str, args: dict[str, Any]) -> bool:
        self.answer = asyncio.get_running_loop().create_future()
        self.question = _approval_message(server, tool, args)
        self.asked.set()
        try:
            return await asyncio.wait_for(self.answer, self.timeout)
        except TimeoutError:
            return False

    async def next_step(self, state_id: str) -> types.CallToolResult | types.InputRequiredResult:
        assert self.task is not None
        asked = asyncio.ensure_future(self.asked.wait())
        try:
            await asyncio.wait({self.task, asked}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            asked.cancel()
        if self.task.done():
            return self.task.result()
        self.asked.clear()
        return types.InputRequiredResult(
            input_requests={
                "approval": types.ElicitRequest(
                    params=types.ElicitRequestFormParams(
                        message=self.question, requested_schema=_Approval.model_json_schema()
                    )
                )
            },
            request_state=state_id,
        )


def _text(text: str, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=is_error)


def build_server(cm: CodeMode, name: str = "codemode", approval_timeout: float = 300.0) -> Server[Any]:
    """Create a low-level MCP server for a started ``CodeMode``."""
    suspended: dict[str, _SuspendedRun] = {}

    async def list_tools(
        ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(name=d["name"], description=d["description"], input_schema=d["input_schema"])
                for d in cm.tool_definitions()
            ]
        )

    async def execute(name: str, args: dict[str, Any], approver: Approver) -> types.CallToolResult:
        try:
            if name in cm.direct_tools:
                return await cm.call_direct(name, args, approver=approver)
            text = await cm.call(name, args, approver=approver)
        except UpstreamError as e:
            return _text(f"Error: {e}", True)
        return _text(text, text.startswith("Error:"))

    async def call_tool(
        ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> types.CallToolResult | types.InputRequiredResult:
        args = dict(params.arguments or {})
        if cm.approval_callback is not None or not cm.settings.require_approval:
            return await execute(params.name, args, cm.approval_callback or elicitation_approver(ctx))
        if ctx.protocol_version not in MODERN_PROTOCOL_VERSIONS:
            return await execute(params.name, args, elicitation_approver(ctx))

        run = suspended.get(params.request_state or "")
        if run is not None:
            reply = (params.input_responses or {}).get("approval")
            allowed = (
                isinstance(reply, types.ElicitResult)
                and reply.action == "accept"
                and bool((reply.content or {}).get("approve"))
            )
            if run.answer is not None and not run.answer.done():
                run.answer.set_result(allowed)
            state_id = params.request_state or ""
        else:
            run = _SuspendedRun(approval_timeout)
            run.task = asyncio.create_task(execute(params.name, args, run.approve))
            state_id = secrets.token_urlsafe(16)
            suspended[state_id] = run
            # Forget abandoned runs (client never retried) a while after they finish.
            run.task.add_done_callback(
                lambda _t, sid=state_id: asyncio.get_running_loop().call_later(600, suspended.pop, sid, None)
            )
        result = await run.next_step(state_id)
        if not isinstance(result, types.InputRequiredResult):
            suspended.pop(state_id, None)
        return result

    handlers: dict[str, Any] = {"on_list_tools": list_tools, "on_call_tool": call_tool}

    if cm.upstreams.servers_with("prompts"):

        async def _prompt_index() -> dict[str, tuple[str, types.Prompt]]:
            prompts = await cm.upstreams.list_prompts()
            counts: dict[str, int] = {}
            for _, p in prompts:
                counts[p.name] = counts.get(p.name, 0) + 1
            return {(p.name if counts[p.name] == 1 else f"{s}__{p.name}"): (s, p) for s, p in prompts}

        async def list_prompts(
            ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
        ) -> types.ListPromptsResult:
            index = await _prompt_index()
            return types.ListPromptsResult(prompts=[p.model_copy(update={"name": n}) for n, (_, p) in index.items()])

        async def get_prompt(
            ctx: ServerRequestContext[Any], params: types.GetPromptRequestParams
        ) -> types.GetPromptResult:
            index = await _prompt_index()
            if params.name not in index:
                raise ValueError(f"unknown prompt {params.name!r}")
            server, prompt = index[params.name]
            return await cm.upstreams.get_prompt(server, prompt.name, params.arguments)

        handlers.update(on_list_prompts=list_prompts, on_get_prompt=get_prompt)

    if cm.upstreams.servers_with("resources"):

        async def list_resources(
            ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
        ) -> types.ListResourcesResult:
            return types.ListResourcesResult(resources=[r for _, r in await cm.upstreams.list_resources()])

        async def list_templates(
            ctx: ServerRequestContext[Any], params: types.PaginatedRequestParams | None
        ) -> types.ListResourceTemplatesResult:
            return types.ListResourceTemplatesResult(
                resource_templates=[t for _, t in await cm.upstreams.list_resource_templates()]
            )

        async def read_resource(
            ctx: ServerRequestContext[Any], params: types.ReadResourceRequestParams
        ) -> types.ReadResourceResult:
            _, result = await cm.upstreams.read_resource(str(params.uri))
            return result

        handlers.update(
            on_list_resources=list_resources, on_list_resource_templates=list_templates, on_read_resource=read_resource
        )

    from . import __version__

    return Server(name, version=__version__, instructions=cm.system_prompt, **handlers)


async def serve(
    config: str,
    *,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
    dashboard_port: int | None = None,
) -> None:
    async with CodeMode.from_config(config) as cm:
        server = build_server(cm)
        dash: Any = None
        dash_task: asyncio.Task[None] | None = None
        if dashboard_port and cm.usage_store is not None:
            from .dashboard import dashboard_server

            dash = dashboard_server(cm.usage_store, host=host, port=dashboard_port)
            dash_task = asyncio.create_task(dash.serve())
            print(f"[codemode-mcp] dashboard: http://{host}:{dashboard_port}/", file=sys.stderr, flush=True)
        try:
            if transport == "stdio":
                from mcp.server.stdio import stdio_server

                async with stdio_server() as (read, write):
                    await server.run(read, write, server.create_initialization_options())
            elif transport == "http":
                import uvicorn

                routes: list[Any] = []
                if cm.usage_store is not None:
                    from .dashboard import dashboard_routes

                    routes = dashboard_routes(cm.usage_store, prefix="/dashboard")
                app = server.streamable_http_app(host=host, custom_starlette_routes=routes)
                print(
                    f"[codemode-mcp] MCP endpoint: http://{host}:{port}/mcp"
                    + (f"  dashboard: http://{host}:{port}/dashboard/" if routes else ""),
                    file=sys.stderr,
                    flush=True,
                )
                await uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning")).serve()
            else:
                raise ValueError(f"unknown transport {transport!r}")
        finally:
            if dash is not None and dash_task is not None:
                dash.should_exit = True
                try:
                    await asyncio.wait_for(dash_task, 5)
                except (TimeoutError, asyncio.CancelledError):
                    dash_task.cancel()
