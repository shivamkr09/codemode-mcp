import asyncio
import json
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace as NS

import mcp_types
from mcp import Client
from mcp.client.stdio import StdioServerParameters

from codemode_mcp import CodeMode, UsageStore
from codemode_mcp.benchmark import run_benchmark
from codemode_mcp.upstream import result_to_value
from codemode_mcp.usage import Tokenizer, UsageTracker

ROOT = Path(__file__).resolve().parents[1]
DEMO = str(ROOT / "examples" / "demo_server.py")
SERVERS = {"shop": {"command": sys.executable, "args": [DEMO]}}

TOP3 = (
    "custs = await shop.list_customers(country='IN')\n"
    "spend = {}\n"
    "for c in custs:\n"
    "    spend[c['name']] = sum(o['total'] for o in await shop.get_orders(c['id']))\n"
    "sorted(spend.items(), key=lambda kv: -kv[1])[:3]"
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# -- instructions for the model ------------------------------------------------------


async def test_instructions_use_real_tool_names_and_forbid_local_io():
    async with CodeMode({"mcpServers": SERVERS, "codemode": {"usage_tracking": False}}) as cm:
        run_code = next(d for d in cm.tool_definitions() if d["name"] == "run_code")["description"]
        for text in (run_code, cm.system_prompt):
            assert "server.tool_name" not in text  # a placeholder that models copied literally
            assert "await shop." in text  # a call that really exists in this catalog
        assert "subprocess" in run_code and "sqlite3" in run_code


async def test_hint_when_a_script_ignores_the_tools():
    async with CodeMode({"mcpServers": SERVERS, "codemode": {"usage_tracking": False}}) as cm:
        # The mistake small models made in the benchmark: treating the sandbox as a normal machine.
        failed = await cm.run_code("import subprocess\nsubprocess.check_output(['git', 'log'])")
        assert failed.startswith("Error:") and "Hint: this script called no tools" in failed and "shop" in failed
        # The dangerous variant: no error, and a wrong conclusion about the real data.
        quiet = await cm.run_code("import os\nos.path.exists('shop.db')")
        assert quiet.startswith("false") and "Hint: this script called no tools" in quiet
        forgot_await = await cm.run_code("shop.list_customers(country='IN')")
        assert "Hint: a tool call was not awaited" in forgot_await
        assert "Hint:" not in await cm.run_code(TOP3)
        assert "Hint:" not in await cm.run_code("1 + 1")


async def test_search_fetches_several_tools_by_name():
    async with CodeMode({"mcpServers": SERVERS, "codemode": {"usage_tracking": False}}) as cm:
        hits = cm.catalog.search("shop.list_customers, shop.get_orders")
        assert [t.qualified_name for t in hits] == ["shop.list_customers", "shop.get_orders"]


def test_python_literal_results_become_values():
    # Servers written in Python often return str(rows), which is not JSON.
    result = mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text="[{'id': 1, 'name': 'Ada'}]")])
    assert result_to_value(result) == [{"id": 1, "name": "Ada"}]
    plain = mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text="[draft] not a literal")])
    assert result_to_value(plain) == "[draft] not a literal"
    code = mcp_types.CallToolResult(content=[mcp_types.TextContent(type="text", text="[__import__('os').getcwd()]")])
    assert result_to_value(code) == "[__import__('os').getcwd()]"  # never evaluated, only parsed


# -- usage tracking & dashboard ------------------------------------------------------


async def test_usage_tracking_records_estimates_and_summaries(tmp_path):
    store = UsageStore(tmp_path / "usage.db")
    async with CodeMode.from_servers(SERVERS, usage_store=store) as cm:
        await cm.run_code(TOP3)
        ev = cm.last_event
        assert ev.kind == "run_code" and ev.upstream_calls == len(cm.last_run.calls) > 5
        assert ev.classic_tokens > 3 * ev.codemode_tokens  # raw orders never reach the model
        # Definitions are charged once for the run, not once per upstream call.
        assert ev.classic_tokens < ev.upstream_calls * cm.tracker.classic_defs_tokens
        cm.search_tools("orders")
        cm.record_llm_usage("fake-model", 1000, 50)
        session = cm.usage()
    assert session["calls"] == 2 and session["saved_pct"] > 50

    s = store.summary()
    assert s["calls"] == 2 and s["upstream_calls"] == ev.upstream_calls
    assert s["classic_tokens_estimate"] - s["codemode_tokens"] == s["saved_tokens"] > 0
    assert {k["kind"] for k in s["by_kind"]} == {"run_code", "search_tools"}
    assert dict(s["top_tools"]) == {"shop.get_orders": 1, "shop.list_customers": 1}
    assert s["llm"] == {"requests_logged": 1, "input_tokens": 1000, "output_tokens": 50}
    assert len(s["by_day"]) == 1
    events = store.recent()
    assert len(events) == 3 and all("code" not in json.dumps(e["details"]) for e in events)


def test_classic_estimate_charges_definitions_once_per_run():
    tracker = UsageTracker(None, Tokenizer("chars"))
    tracker.set_definitions([{"name": "tool", "description": "x" * 4000}], [])
    defs = tracker.classic_defs_tokens
    payload = sum(tracker.classic_payload_cost({"id": i}, {"ok": True}) for i in range(10))
    # Ten upstream calls in one run_code: definitions count once, not once per call.
    assert tracker.classic_run_cost(payload, 10) == defs + payload < 2 * defs
    # A run that made no upstream calls has no classic equivalent to compare against.
    assert tracker.classic_run_cost(0, 0) == 0
    # A single call that is its own classic turn still carries the definitions.
    assert tracker.classic_call_cost({"id": 1}, {"ok": True}) == defs + tracker.classic_payload_cost(
        {"id": 1}, {"ok": True}
    )


async def test_usage_tracking_can_be_disabled(tmp_path):
    async with CodeMode.from_servers(SERVERS, usage_tracking=False) as cm:
        assert cm.usage_store is None
        await cm.run_code("1")
        assert cm.usage()["calls"] == 1


async def test_dashboard_serves_page_and_api(tmp_path):
    from codemode_mcp.dashboard import serve_dashboard
    from codemode_mcp.usage import UsageEvent

    store = UsageStore(tmp_path / "u.db")
    store.record(
        UsageEvent(
            kind="run_code", codemode_tokens=100, classic_tokens=1000, upstream_calls=4, tools=["shop.get_orders"]
        )
    )
    store.record(
        UsageEvent(
            kind="benchmark",
            measured=True,
            codemode_tokens=500,
            classic_tokens=5000,
            details={"prompt": "top customers", "model": "m", "classic_turns": 5, "codemode_turns": 2},
        )
    )
    port = _free_port()
    task = asyncio.create_task(serve_dashboard(store, port=port))
    try:

        def get(path):
            for _ in range(50):
                try:
                    return urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=2).read().decode()
                except OSError:
                    time.sleep(0.1)
            raise AssertionError("dashboard did not start")

        page = await asyncio.to_thread(get, "/")
        assert "token savings" in page and "__PREFIX__" not in page
        summary = json.loads(await asyncio.to_thread(get, "/api/summary?range=all"))
        assert summary["saved_tokens"] == 900 and summary["saved_pct"] == 90.0
        assert summary["benchmarks"][0]["saved_pct"] == 90.0 and summary["benchmarks"][0]["model"] == "m"
        events = json.loads(await asyncio.to_thread(get, "/api/events"))
        assert len(events) == 2
    finally:
        task.cancel()


# -- hybrid tools, persistent state, approvals, resources, audit ---------------------


async def test_hybrid_mode_exposes_selected_tools_directly():
    async with CodeMode.from_servers(SERVERS, expose_tools=["shop.get_orders"]) as cm:
        names = [d["name"] for d in cm.tool_definitions()]
        assert names == ["run_code", "shop__get_orders"]
        direct = cm.tool_definitions()[1]
        assert direct["input_schema"]["required"] == ["customer_id"]
        out = await cm.call("shop__get_orders", {"customer_id": 1})
        assert json.loads(out)[0]["customer_id"] == 1
        assert cm.last_event.kind == "direct"


async def test_persistent_state_and_reset():
    async with CodeMode.from_servers(SERVERS, persistent_state=True) as cm:
        await cm.run_code("customers = await shop.list_customers()")
        assert await cm.run_code("len(customers)") == "40"
        await cm.reset_state()
        assert "NameError" in await cm.run_code("customers")


async def test_require_approval_blocks_allows_and_denies():
    async with CodeMode.from_servers(SERVERS, require_approval=["shop.delete_*"]) as cm:
        out = await cm.run_code("await shop.delete_customer(3)")
        assert "requires human approval" in out
        assert await cm.run_code("len(await shop.list_customers())") == "40"  # others unaffected

        seen = []

        async def yes(server, tool, args):
            seen.append((server, tool, args))
            return True

        async def no(server, tool, args):
            return False

        assert (
            await cm.call("run_code", {"code": "await shop.delete_customer(3)"}, approver=yes) == "customer 3 deleted"
        )
        assert seen == [("shop", "delete_customer", {"customer_id": 3})]
        assert "denied by the user" in await cm.call("run_code", {"code": "await shop.delete_customer(3)"}, approver=no)


async def test_resources_available_inside_sandbox():
    async with CodeMode.from_servers(SERVERS) as cm:
        assert "resources.list()" in cm.tool_definitions()[0]["description"]
        listed = json.loads(await cm.run_code("await resources.list()"))
        assert listed[0]["uri"] == "shop://policies/refunds" and listed[0]["server"] == "shop"
        assert (
            await cm.run_code("await resources.read('shop://policies/refunds')")
            == "Refunds are accepted within 30 days of delivery."
        )


async def test_audit_log_records_code_and_calls(tmp_path):
    log = tmp_path / "audit.jsonl"
    async with CodeMode.from_servers(SERVERS, audit_log=str(log)) as cm:
        await cm.run_code("await shop.get_orders(2)\n'done'")
    entry = json.loads(log.read_text().splitlines()[0])
    assert entry["code"].startswith("await shop.get_orders(2)") and entry["output"] == "done"
    assert entry["calls"] == [
        {"server": "shop", "tool": "get_orders", "args": {"customer_id": 2}, "ok": True, "error": None}
    ]


# -- MCP proxy: hybrid tools, approval via elicitation, prompts & resources ----------


async def test_proxy_passthrough_and_elicitation_approval(tmp_path):
    cfg = tmp_path / "mcp.json"
    cfg.write_text(
        json.dumps(
            {
                "mcpServers": SERVERS,
                "codemode": {"expose_tools": ["shop.sent_email_count"], "require_approval": ["shop.delete_customer"]},
            }
        )
    )
    answers = []

    async def elicitation_callback(context, params):
        import mcp_types as types

        answers.append(params.message)
        return types.ElicitResult(action="accept", content={"approve": len(answers) == 1})

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "codemode_mcp", "serve", "-c", str(cfg)],
        env={"CODEMODE_HOME": str(tmp_path)},
    )
    async with Client(params, read_timeout_seconds=120, elicitation_callback=elicitation_callback) as client:
        tools = [t.name for t in (await client.list_tools()).tools]
        assert tools == ["run_code", "shop__sent_email_count"]
        direct = await client.call_tool("shop__sent_email_count", {})
        assert direct.content[0].text == "0"

        ok = await client.call_tool("run_code", {"code": "await shop.delete_customer(7)"})
        assert ok.content[0].text == "customer 7 deleted" and "delete_customer" in answers[0]
        denied = await client.call_tool("run_code", {"code": "await shop.delete_customer(8)"})
        assert denied.is_error and "denied by the user" in denied.content[0].text

        prompts = (await client.list_prompts()).prompts
        assert [p.name for p in prompts] == ["customer_report"]
        rendered = await client.get_prompt("customer_report", {"country": "IN"})
        assert "customers in IN" in rendered.messages[0].content.text
        resources = (await client.list_resources()).resources
        assert str(resources[0].uri) == "shop://policies/refunds"
        read = await client.read_resource("shop://policies/refunds")
        assert "30 days" in read.contents[0].text

    summary = UsageStore(tmp_path / "usage.db").summary()
    assert summary["calls"] == 3 and {k["kind"] for k in summary["by_kind"]} == {"run_code", "direct"}


async def test_proxy_approval_on_legacy_protocol(tmp_path):
    cfg = tmp_path / "mcp.json"
    cfg.write_text(json.dumps({"mcpServers": SERVERS, "codemode": {"require_approval": ["shop.delete_customer"]}}))

    async def elicitation_callback(context, params):
        import mcp_types as types

        return types.ElicitResult(action="accept", content={"approve": True})

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "codemode_mcp", "serve", "-c", str(cfg)],
        env={"CODEMODE_HOME": str(tmp_path)},
    )
    async with Client(
        params, read_timeout_seconds=120, elicitation_callback=elicitation_callback, mode="legacy"
    ) as client:
        ok = await client.call_tool("run_code", {"code": "await shop.delete_customer(9)"})
        assert ok.content[0].text == "customer 9 deleted"


# -- benchmark (scripted LLM) --------------------------------------------------------


class _Msg(NS):
    def model_dump(self, **_):
        return {
            "role": "assistant",
            "content": self.content,
            "tool_calls": [
                {
                    "id": t.id,
                    "type": "function",
                    "function": {"name": t.function.name, "arguments": t.function.arguments},
                }
                for t in self.tool_calls or []
            ],
        }


class ScriptedLLM:
    """Plays a classic agent (one tool call per turn) or a Code Mode agent depending on the tools offered."""

    def __init__(self):
        self.chat = NS(completions=NS(create=self._create))

    async def _create(self, *, model, messages, tools):
        names = {t["function"]["name"] for t in tools}
        prompt_tokens = sum(len(json.dumps(m, default=str)) for m in messages) // 4 + len(json.dumps(tools)) // 4
        usage = NS(prompt_tokens=prompt_tokens, completion_tokens=20)
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        call = None
        if "run_code" in names:
            if not tool_msgs:
                call = NS(id="c1", function=NS(name="run_code", arguments=json.dumps({"code": TOP3})))
        else:
            if not tool_msgs:
                call = NS(id="c0", function=NS(name="shop__list_customers", arguments='{"country": "IN"}'))
            else:
                customers = json.loads(tool_msgs[0]["content"])
                if len(tool_msgs) <= len(customers):
                    cid = customers[len(tool_msgs) - 1]["id"]
                    call = NS(
                        id=f"c{cid}", function=NS(name="shop__get_orders", arguments=json.dumps({"customer_id": cid}))
                    )
        if call:
            return NS(usage=usage, choices=[NS(message=_Msg(content=None, tool_calls=[call]))])
        return NS(usage=usage, choices=[NS(message=_Msg(content="Top 3: ...", tool_calls=None))])


async def test_benchmark_measures_both_styles_and_records(tmp_path):
    store = UsageStore(tmp_path / "b.db")
    async with CodeMode.from_servers(SERVERS, usage_store=store) as cm:
        r = await run_benchmark(cm, "top 3 customers in India", model="scripted", client=ScriptedLLM())
    assert r.classic.tool_calls > 5 and r.classic.turns == r.classic.tool_calls + 1
    assert r.codemode.turns == 2 and r.codemode.tool_calls == 1
    assert r.saved_pct > 70
    bench = store.summary()["benchmarks"][0]
    assert bench["classic_tokens"] == r.classic.total and bench["codemode_tokens"] == r.codemode.total
    assert bench["classic_turns"] == r.classic.turns and bench["prompt"] == "top 3 customers in India"


# -- client config import / install -------------------------------------------------


def test_init_imports_and_installs_client_config(tmp_path):
    from codemode_mcp import clients

    claude = tmp_path / "claude_desktop_config.json"
    claude.write_text(
        json.dumps({"mcpServers": {"shop": SERVERS["shop"], "web": {"url": "https://x/mcp"}}, "other": 1})
    )
    kind, path = clients.resolve_client(str(claude))
    servers = clients.import_servers(kind, path)
    out = tmp_path / "mcp.json"
    clients.write_codemode_config(servers, out)
    written = json.loads(out.read_text())
    assert set(written["mcpServers"]) == {"shop", "web"}
    assert "@destructive" in written["codemode"]["require_approval"]  # new configs ask before destructive calls
    # ...but an existing codemode block is the user's and is left alone.
    out.write_text(json.dumps({"mcpServers": {}, "codemode": {"timeout": 5}}))
    assert clients.write_codemode_config(servers, out)["codemode"] == {"timeout": 5}

    backup = clients.install_into_client(kind, path, out)
    installed = json.loads(claude.read_text())
    assert installed["other"] == 1 and list(installed["mcpServers"]) == ["codemode"]
    assert installed["mcpServers"]["codemode"]["args"][-1] == str(out.resolve())
    assert json.loads(backup.read_text())["mcpServers"]["shop"]
    # Re-importing the installed config doesn't import codemode itself.
    assert clients.import_servers(kind, path) == {}


# -- OAuth ---------------------------------------------------------------------------


async def test_oauth_login_flow_and_token_reuse(tmp_path, monkeypatch):
    import webbrowser

    port, redirect_port = _free_port(), _free_port()
    srv = subprocess.Popen(
        [sys.executable, str(ROOT / "examples" / "oauth_server.py"), str(port)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    opened = []

    def fake_browser(url):  # follows the auto-approving authorize redirect to our callback
        opened.append(url)
        threading.Thread(target=lambda: urllib.request.urlopen(url, timeout=10).read(), daemon=True).start()
        return True

    monkeypatch.setattr(webbrowser, "open", fake_browser)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/.well-known/oauth-authorization-server", timeout=1)
                break
            except OSError:
                await asyncio.sleep(0.1)
        servers = {"secure": {"url": f"http://127.0.0.1:{port}/mcp", "oauth": {"redirect_port": redirect_port}}}
        for _ in range(2):
            async with CodeMode.from_servers(servers) as cm:
                assert await cm.run_code("await secure.secret_note()") == "the eagle lands at noon"
        assert len(opened) == 1  # second session reused the stored tokens
        from codemode_mcp.oauth import token_path

        stored = json.loads(token_path(cm.config.servers[0]).read_text())
        assert stored["tokens"]["access_token"] and stored["client_info"]["client_id"]
    finally:
        srv.kill()
