"""Approval ordering, the sandbox memory limit and access control for the HTTP endpoints."""

import asyncio
import base64
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import mcp_types as types
import pytest

from codemode_mcp import CodeMode, UsageStore
from codemode_mcp.httpauth import HttpAuthError, resolve_token
from codemode_mcp.sandbox import DenoSandbox, process_memory_mb
from codemode_mcp.server import _SuspendedRun

DEMO = str(Path(__file__).parent.parent / "examples" / "demo_server.py")
SERVERS = {"shop": {"command": sys.executable, "args": [DEMO]}}


async def _no_tools(server, tool, args):
    return None


# -- approvals -----------------------------------------------------------------------


async def test_an_answer_only_counts_for_the_question_it_was_given_for():
    index: dict[str, _SuspendedRun] = {}
    run = _SuspendedRun(timeout=5, index=index)
    decisions = []

    async def script():
        decisions.append(await run.approve("shop", "list_customers", {}))
        decisions.append(await run.approve("shop", "delete_customer", {"customer_id": 3}))
        return types.CallToolResult(content=[types.TextContent(type="text", text="done")])

    run.task = asyncio.create_task(script())
    first = await run.next_step()
    assert isinstance(first, types.InputRequiredResult) and "list_customers" in str(first.input_requests)
    token_1 = first.request_state
    run.reply(token_1, True)

    second = await run.next_step()
    assert isinstance(second, types.InputRequiredResult) and "delete_customer" in str(second.input_requests)
    assert second.request_state != token_1

    # The first "yes" arrives again (a repeated or delayed retry). It must not approve the delete.
    run.reply(token_1, True)
    await asyncio.sleep(0.05)
    assert decisions == [True]
    again = await run.next_step()
    assert isinstance(again, types.InputRequiredResult) and again.request_state == second.request_state

    run.reply(second.request_state, False)
    result = await run.next_step()
    assert isinstance(result, types.CallToolResult) and decisions == [True, False]
    assert index[token_1] is run  # a late retry still finds the finished run instead of starting a new one
    run.forget()
    assert not index


async def test_calls_started_together_are_asked_about_one_at_a_time():
    run = _SuspendedRun(timeout=5, index={})
    decisions: dict[int, bool] = {}

    async def ask(n: int):
        decisions[n] = await run.approve("shop", "delete_customer", {"customer_id": n})

    async def script():
        await asyncio.gather(ask(1), ask(2))
        return types.CallToolResult(content=[])

    run.task = asyncio.create_task(script())
    answered = []
    for allow in (True, False):
        step = await run.next_step()
        assert isinstance(step, types.InputRequiredResult)
        answered.append(str(step.input_requests))
        run.reply(step.request_state, allow)
    assert isinstance(await run.next_step(), types.CallToolResult)
    assert sorted(decisions.values()) == [False, True] and answered[0] != answered[1]


async def test_tools_marked_destructive_by_their_server_can_require_approval():
    async with CodeMode.from_servers(SERVERS, require_approval=["@destructive"], usage_tracking=False) as cm:
        assert cm.destructive_tools() == ["shop.delete_customer"]
        assert cm.needs_approval("shop", "delete_customer") and not cm.needs_approval("shop", "list_customers")
        out = await cm.run_code("await shop.delete_customer(3)")
        assert "requires human approval" in out and "require_approval" in out


# -- memory --------------------------------------------------------------------------


async def test_python_cannot_allocate_past_the_memory_limit():
    sandbox = DenoSandbox(memory_mb=256)
    try:
        over = await sandbox.execute("x = b'a' * (400 << 20)\nlen(x)", _no_tools)
        assert not over.ok and "MemoryError" in (over.error or "")
        under = await sandbox.execute("x = b'a' * (64 << 20)\nlen(x)", _no_tools)
        assert under.ok and under.result == 64 << 20
    finally:
        await sandbox.close()


async def test_memory_taken_outside_python_gets_the_sandbox_reset():
    sandbox = DenoSandbox(memory_mb=128)
    sandbox.RUNTIME_OVERHEAD_MB = 256
    code = (
        "import asyncio, js\n"
        "held = []\n"
        "for i in range(40):\n"
        "    block = js.Uint8Array.new(64 << 20)\n"
        "    block.fill(1)\n"
        "    held.append(block)\n"
        "    await asyncio.sleep(0.1)\n"
        "len(held)"
    )
    try:
        await sandbox.start([])
        assert sandbox._proc is not None
        if process_memory_mb(sandbox._proc.pid) is None:
            pytest.skip("process memory cannot be read on this platform")
        result = await sandbox.execute(code, _no_tools, timeout=60)
        assert not result.ok and "128 MB of memory" in (result.error or "")
        after = await sandbox.execute("1 + 1", _no_tools)  # a fresh process took over
        assert after.ok and after.result == 2
    finally:
        await sandbox.close()


# -- HTTP access ---------------------------------------------------------------------


def test_listening_beyond_localhost_needs_a_token(monkeypatch):
    monkeypatch.delenv("CODEMODE_TOKEN", raising=False)
    assert resolve_token("127.0.0.1") is None
    with pytest.raises(HttpAuthError, match="without an access token"):
        resolve_token("0.0.0.0")
    monkeypatch.setenv("CODEMODE_TOKEN", "short")
    with pytest.raises(HttpAuthError, match="too short"):
        resolve_token("0.0.0.0")
    monkeypatch.setenv("CODEMODE_TOKEN", "t" * 32)
    assert resolve_token("0.0.0.0") == "t" * 32


async def test_token_is_checked_on_every_request(tmp_path):
    import socket

    from codemode_mcp.dashboard import serve_dashboard

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    token = "test-token-" + "x" * 24
    task = asyncio.create_task(serve_dashboard(UsageStore(tmp_path / "u.db"), port=port, token=token))

    def status(headers: dict[str, str]) -> int:
        request = urllib.request.Request(f"http://127.0.0.1:{port}/api/summary", headers=headers)
        for _ in range(50):
            try:
                return urllib.request.urlopen(request, timeout=2).status
            except urllib.error.HTTPError as e:
                return e.code
            except OSError:
                time.sleep(0.1)
        raise AssertionError("dashboard did not start")

    try:
        basic = base64.b64encode(f"me:{token}".encode()).decode()
        assert await asyncio.to_thread(status, {}) == 401
        assert await asyncio.to_thread(status, {"Authorization": "Bearer wrong"}) == 401
        assert await asyncio.to_thread(status, {"Authorization": f"Bearer {token}"}) == 200
        assert await asyncio.to_thread(status, {"Authorization": f"Basic {basic}"}) == 200
    finally:
        task.cancel()
