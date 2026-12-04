import json
import sys
from pathlib import Path

import pytest
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from codemode_mcp import CodeMode

ROOT = Path(__file__).resolve().parents[1]
DEMO = str(ROOT / "examples" / "demo_server.py")
SERVERS = {"shop": {"command": sys.executable, "args": [DEMO]}}


@pytest.fixture(scope="module")
async def cm():
    cm = CodeMode.from_servers(SERVERS, timeout=8)
    async with cm:
        yield cm


async def test_exposes_single_inline_tool_for_small_catalogs(cm):
    names = [t["function"]["name"] for t in cm.tools("openai")]
    assert names == ["run_code"]
    desc = cm.tools("openai")[0]["function"]["description"]
    assert "async def get_orders(customer_id: int) -> list[dict]" in desc
    assert "async def send_email(to: str, subject: str, body: str) -> str" in desc


async def test_chains_many_tool_calls_and_returns_only_the_result(cm):
    out = await cm.run_code(
        "custs = await shop.list_customers(country='IN')\n"
        "totals = {}\n"
        "for c in custs:\n"
        "    orders = await shop.get_orders(c['id'])\n"
        "    totals[c['name']] = sum(o['total'] for o in orders)\n"
        "print(len(custs))\n"
        "max(totals, key=totals.get)"
    )
    lines = out.splitlines()
    assert lines[0].isdigit() and lines[1].startswith("Customer ")
    assert len(cm.last_run.calls) == int(lines[0]) + 1
    assert len(out) < 100


async def test_parallel_calls_with_asyncio_gather(cm):
    out = await cm.run_code(
        "import asyncio\n"
        "rs = await asyncio.gather(*(shop.get_orders(i) for i in range(1, 11)))\n"
        "sum(len(r) for r in rs) > 0"
    )
    assert out == "true"
    assert len(cm.last_run.calls) == 10


async def test_text_json_results_are_plain_strings_and_names_are_mapped(cm):
    out = await cm.run_code(
        "import json\n"
        "p = json.loads(await shop.get_product(1))\n"
        "await shop.send_email(to='a@b.c', subject='hi', body=p['name'])\n"
        "await shop.sent_email_count()"
    )
    assert int(out) >= 1
    assert cm.last_run.calls[1].tool == "send-email"


async def test_tool_errors_raise_toolerror_inside_sandbox(cm):
    out = await cm.run_code(
        "try:\n    await shop.get_orders(9999)\nexcept ToolError as e:\n    msg = str(e)\n'not found' in msg"
    )
    assert out == "true"
    out = await cm.run_code("await shop.get_orders(9999)")
    assert out.startswith("Error:") and "ToolError" in out and "not found" in out


async def test_argument_validation_and_code_errors(cm):
    out = await cm.run_code("await shop.get_orders()")
    assert "missing required argument(s): customer_id" in out
    out = await cm.run_code("x = 1\n1/0")
    assert "ZeroDivisionError" in out and 'File "<code>", line 2' in out
    out = await cm.run_code("await shop.nope()")
    assert "has no tool 'nope'" in out


async def test_fresh_namespace_per_execution(cm):
    await cm.run_code("leak = 42")
    assert "NameError" in await cm.run_code("leak")


async def test_sandbox_blocks_host_access(cm):
    probes = {
        "deno": "import js\ngetattr(js, 'Deno', None) is None",
        "fetch": "import js\ngetattr(js, 'fetch', None) is None",
        "pyfetch": "from pyodide.http import pyfetch\nawait pyfetch('https://example.com')",
        "file": f"open({str(Path.home() / '.gitconfig')!r}).read()",
        "socket": "import socket\nsocket.create_connection(('example.com', 80))",
    }
    results = {k: await cm.run_code(v) for k, v in probes.items()}
    assert results["deno"] == "true"
    assert results["fetch"] == "true"
    for key in ("pyfetch", "file", "socket"):
        assert results[key].startswith("Error:"), (key, results[key])


async def test_timeout_resets_sandbox(cm):
    cm.settings.timeout = 2
    try:
        out = await cm.run_code("while True:\n    pass")
        assert "timed out" in out
    finally:
        cm.settings.timeout = 8
    assert await cm.run_code("1 + 1") == "2"


async def test_output_is_truncated(cm):
    cm.settings.max_output_chars = 200
    try:
        out = await cm.run_code("'x' * 5000")
    finally:
        cm.settings.max_output_chars = 20_000
    assert len(out) < 400 and "truncated" in out


async def test_search_mode_for_large_catalogs():
    async with CodeMode.from_servers(SERVERS, inline_catalog_tokens=0, inline_signatures_tokens=0) as cm:
        names = [t["name"] for t in cm.tools("anthropic")]
        assert names == ["search_tools", "run_code"]
        assert cm.listing == "names"
        assert "shop: list_customers, get_orders" in cm.tools("anthropic")[1]["description"]
        assert "list_customers(" in await cm.call("search_tools", {"query": "shop"})  # a server name lists its tools
        found = await cm.call("search_tools", {"query": "orders for customer"})
        assert "async def get_orders(customer_id: int)" in found.splitlines()[2]
        assert await cm.call("run_code", json.dumps({"code": "len(await shop.list_customers())"})) == "40"


async def test_signatures_are_listed_when_they_fit():
    # Mid-sized catalogs: one line per tool, so the first script needs no search_tools round-trip.
    async with CodeMode.from_servers(SERVERS, inline_catalog_tokens=0) as cm:
        assert cm.listing == "signatures"
        description = cm.tools("anthropic")[1]["description"]
        assert "  get_orders(customer_id: int)" in description and "async def" not in description


async def test_conversation_keeps_variables_and_clears_them_afterwards(cm):
    assert not cm.keeps_state
    async with cm.conversation():
        assert "Variables persist" in cm.tools("anthropic")[-1]["description"]
        await cm.run_code("customers = await shop.list_customers(country='IN')")
        assert await cm.run_code("len(customers)") == "13"
    assert "NameError" in await cm.run_code("len(customers)")  # nothing leaks into the next conversation


async def test_openai_and_anthropic_helpers(cm):
    msg = await cm.handle_openai_tool_call(
        {"id": "c1", "function": {"name": "run_code", "arguments": json.dumps({"code": "2 * 21"})}}
    )
    assert msg == {"role": "tool", "tool_call_id": "c1", "content": "42"}
    block = await cm.handle_anthropic_tool_use({"id": "t1", "name": "run_code", "input": {"code": "1/0"}})
    assert block["is_error"] and block["tool_use_id"] == "t1"


async def test_mcp_proxy_server_end_to_end(tmp_path):
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": SERVERS}))
    params = StdioServerParameters(command=sys.executable, args=["-m", "codemode_mcp.cli", "serve", "-c", str(cfg)])
    async with Client(params, read_timeout_seconds=120) as client:
        tools = (await client.list_tools()).tools
        assert [t.name for t in tools] == ["run_code"]
        res = await client.call_tool("run_code", {"code": "len(await shop.list_customers(tier='pro'))"})
        assert not res.is_error
        assert res.content[0].text.isdigit()
