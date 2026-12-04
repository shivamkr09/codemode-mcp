"""Benchmark: the same task via classic MCP tool calling vs Code Mode, on the demo server.

    python examples/benchmark.py                                   # deterministic replay, no LLM needed
    python examples/benchmark.py --live -m gpt-4.1-mini [--base-url URL --api-key-env VAR]

Replay mode executes the exact tool calls an agent would make in each style and counts the
tokens that would enter the model's context, including history re-sent on every turn.
``--live`` runs a real model in both styles (same as ``codemode-mcp benchmark``) and reports
the provider's measured token usage. For your own servers and prompts use
``codemode-mcp benchmark -c mcp.json -m MODEL "your task"``.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from codemode_mcp import CodeMode  # noqa: E402
from codemode_mcp.benchmark import format_result, run_benchmark  # noqa: E402

TASK = (
    "Find the 3 customers in India (country code IN) with the highest total spend on orders that were "
    "not refunded. Reply with their names and totals."
)
SERVERS = {"shop": {"command": sys.executable, "args": [str(Path(__file__).with_name("demo_server.py"))]}}

CODE = """\
custs = await shop.list_customers(country="IN")
spend = {}
for c in custs:
    orders = await shop.get_orders(c["id"])
    spend[c["name"]] = round(sum(o["total"] for o in orders if o["status"] != "refunded"), 2)
sorted(spend.items(), key=lambda kv: -kv[1])[:3]
"""


async def replay(cm: CodeMode) -> None:
    tok = cm.tokenizer
    prompt = tok.count(TASK) + 50
    # Classic: every turn re-sends all tool definitions plus the whole conversation so far.
    defs = tok.count_json(cm.classic_tool_definitions())
    context, total_in, turns = prompt, 0, 0
    customers = await cm.upstreams.call("shop", "list_customers", {"country": "IN"})
    total_in += defs + context
    turns += 1
    context += tok.count_json(customers) + 20
    # Assume a strong model batches all get_orders calls into a single turn.
    total_in += defs + context
    turns += 1
    for c in customers:
        context += tok.count_json(await cm.upstreams.call("shop", "get_orders", {"customer_id": c["id"]})) + 20
    total_in += defs + context  # final answer turn
    turns += 1

    cm_defs = tok.count_json(cm.tools("openai"))
    out = await cm.run_code(CODE)
    cm_total = (cm_defs + prompt) + (cm_defs + prompt + tok.count(CODE) + tok.count(out) + 40)

    print(f"Task: {TASK}\n")
    print(f"Code Mode result: {out}  ({len(cm.last_run.calls)} upstream tool calls inside one run_code)\n")
    print(f"{'':28}{'classic MCP':>14}{'Code Mode':>14}")
    print(f"{'LLM turns':28}{turns:>14}{2:>14}")
    print(f"{'tool-definition tokens':28}{defs:>14,}{cm_defs:>14,}")
    print(f"{'total input tokens':28}{total_in:>14,}{cm_total:>14,}")
    print(f"\nCode Mode used {100 * (1 - cm_total / total_in):.1f}% fewer input tokens ({cm.tokenizer.name}).")


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true")
    ap.add_argument("-m", "--model", default="gpt-4.1-mini")
    ap.add_argument("--provider", default="openai", choices=["openai", "anthropic"])
    ap.add_argument("--base-url")
    ap.add_argument("--api-key-env")
    a = ap.parse_args()
    async with CodeMode.from_servers(SERVERS, usage_tracking=a.live) as cm:
        if a.live:
            api_key = os.environ.get(a.api_key_env) if a.api_key_env else None
            result = await run_benchmark(
                cm, TASK, model=a.model, provider=a.provider, base_url=a.base_url, api_key=api_key
            )
            print(format_result(result))
        else:
            await replay(cm)


if __name__ == "__main__":
    asyncio.run(main())
