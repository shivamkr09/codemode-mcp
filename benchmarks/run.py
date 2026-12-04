"""Measured benchmark: the same tasks through classic MCP tool calling and through Code Mode.

    python benchmarks/make_data.py
    export AI_GATEWAY_API_KEY=...          # or put it in .env.local (git-ignored)
    python benchmarks/run.py -m openai/gpt-4.1-mini

Both styles use the same model, the same five real MCP servers (``benchmarks/mcp.json``) and
the same prompts. Token counts are the provider's own usage numbers, cost is those tokens
at the model's listed prices (cached input priced separately), and every answer is checked
against a ground truth computed without the LLM. Raw results are written to
``benchmarks/results/`` after every run, so the numbers in the docs can be traced back to
individual runs and a run that is stopped early keeps what it measured.

Any OpenAI-compatible endpoint works; the default is the Vercel AI Gateway. For Google Cloud
Vertex AI, pass ``--vertex-project`` and sign in with ``gcloud`` instead of setting a key:

    python benchmarks/run.py --vertex-project MY_PROJECT -m google/gemini-3.5-flash-lite
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import asdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "benchmarks"))

from scenarios import SCENARIOS, Scenario  # noqa: E402

from codemode_mcp import CodeMode, __version__  # noqa: E402
from codemode_mcp.benchmark import RunStats, run_classic, run_codemode  # noqa: E402

DEFAULT_BASE_URL = "https://ai-gateway.vercel.sh/v1"
RESULTS = ROOT / "benchmarks" / "results"
MODES = ("classic", "codemode", "proxy", "proxy-state")
"""``classic``: every tool handed to the model. ``codemode``: the library's own agent loop.
``proxy``: through ``codemode-mcp serve``, as an MCP client app uses it. ``proxy-state``: the same
with ``persistent_state`` turned on."""


def load_env_files() -> None:
    """Read KEY=VALUE lines from .env.local / .env without overriding the real environment."""
    for name in (".env.local", ".env"):
        path = ROOT / name
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
            if m and not line.lstrip().startswith("#"):
                os.environ.setdefault(m.group(1), m.group(2).strip("'\""))


def fetch_pricing(base_url: str, model: str) -> dict[str, float] | None:
    """Per-token prices for ``model`` from the endpoint's public model list, if it has one."""
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/models", timeout=20) as resp:  # noqa: S310
            data = json.load(resp).get("data", [])
    except Exception:  # noqa: BLE001 - pricing is optional
        return None
    for entry in data:
        if entry.get("id") == model and entry.get("pricing"):
            p = entry["pricing"]
            try:
                price_in = float(p["input"])
                return {
                    "input": price_in,
                    "output": float(p["output"]),
                    "cached_input": float(p.get("input_cache_read") or price_in),
                }
            except (KeyError, TypeError, ValueError):
                return None
    return None


class GcloudToken:
    """A Google Cloud access token from the ``gcloud`` CLI, asked for again every minute.

    Tokens last an hour and ``gcloud`` hands back its cached one until shortly before it expires, so a
    token cannot be assumed fresh when it is fetched. The client calls this before every request."""

    def __init__(self, account: str | None = None, max_age: float = 60):
        self.account, self.max_age = account, max_age
        self._value, self._at = "", 0.0

    def get(self) -> str:
        if not self._value or time.monotonic() - self._at > self.max_age:
            cmd = ["gcloud", "auth", "print-access-token"] + ([f"--account={self.account}"] if self.account else [])
            out = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if out.returncode != 0 or not out.stdout.strip():
                raise RuntimeError("could not get a Google Cloud access token; run `gcloud auth login` first")
            self._value, self._at = out.stdout.strip(), time.monotonic()
        return self._value

    def reset(self) -> None:
        self._value = ""

    async def __call__(self) -> str:
        return await asyncio.to_thread(self.get)


def vertex_base_url(project: str, location: str) -> str:
    host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
    return f"https://{host}/v1/projects/{project}/locations/{location}/endpoints/openapi"


def cost_usd(stats: RunStats, pricing: dict[str, float] | None) -> float | None:
    if pricing is None:
        return None
    fresh = max(0, stats.input_tokens - stats.cached_tokens)
    return (
        fresh * pricing["input"]
        + stats.cached_tokens * pricing["cached_input"]
        + stats.output_tokens * pricing["output"]
    )


async def run_proxy(
    config: str, prompt: str, *, model: str, client: Any, max_turns: int, persistent_state: bool
) -> tuple[RunStats, list[dict[str, Any]]]:
    """Run ``prompt`` the way an MCP client app does: against ``codemode-mcp serve`` over stdio.

    A new proxy is started for every run, so nothing carries over between runs. The model gets the
    proxy's tool definitions and nothing else: no system prompt, because not every client passes a
    server's instructions on to the model. That makes this the least favourable realistic setup.
    """
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    from codemode_mcp.agent import cached_input_tokens, first_message, output_tokens

    with tempfile.TemporaryDirectory() as tmp:
        if persistent_state:
            raw = json.loads(Path(config).read_text(encoding="utf-8"))
            raw.setdefault("codemode", {})["persistent_state"] = True
            config = str(Path(tmp) / "mcp.json")
            Path(config).write_text(json.dumps(raw), encoding="utf-8")
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "codemode_mcp", "serve", "-c", config],
            env={**os.environ, "CODEMODE_HOME": tmp},
        )
        async with Client(params, read_timeout_seconds=300) as proxy:
            tools = [
                {
                    "type": "function",
                    "function": {"name": t.name, "description": t.description or t.name, "parameters": t.input_schema},
                }
                for t in (await proxy.list_tools()).tools
            ]
            messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
            stats = RunStats("", 0, 0, 0, 0, 0.0)
            calls: list[dict[str, Any]] = []
            start = time.perf_counter()
            for _ in range(max_turns):
                stats.turns += 1
                resp = await client.chat.completions.create(model=model, messages=messages, tools=tools)
                if resp.usage:
                    stats.input_tokens += resp.usage.prompt_tokens or 0
                    stats.output_tokens += output_tokens(resp.usage)
                    stats.cached_tokens += cached_input_tokens(resp.usage)
                msg = first_message(resp)
                if msg is None:
                    continue  # an empty reply from the provider: ask again
                if not msg.tool_calls:
                    stats.answer = msg.content or ""
                    break
                messages.append(msg.model_dump(exclude_none=True))
                for tc in msg.tool_calls:
                    stats.tool_calls += 1
                    try:
                        result = await proxy.call_tool(tc.function.name, json.loads(tc.function.arguments or "{}"))
                        output = "\n".join(c.text for c in result.content if getattr(c, "text", None))
                    except Exception as e:  # noqa: BLE001 - the model sees the failure, as in a real client
                        output = f"Error: {e}"
                    calls.append({"name": tc.function.name, "arguments": tc.function.arguments, "output": output})
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": output})
            else:
                stats.answer = "(stopped: max_turns reached)"
            stats.seconds = round(time.perf_counter() - start, 2)
            return stats, calls


async def one_run(
    cm: CodeMode,
    scenario: Scenario,
    mode: str,
    *,
    model: str,
    client: Any,
    max_turns: int,
    pricing: Any,
    config: str = "",
) -> dict[str, Any]:
    record: dict[str, Any] = {"scenario": scenario.key, "mode": mode}
    start = time.perf_counter()
    try:
        steps: list[dict[str, Any]] = []
        if mode == "classic":
            stats = await asyncio.wait_for(
                run_classic(cm, scenario.prompt, model=model, client=client, max_turns=max_turns), 900
            )
        else:
            if mode == "codemode":
                job = run_codemode(cm, scenario.prompt, model=model, client=client, max_turns=max_turns)
            else:
                job = run_proxy(
                    config,
                    scenario.prompt,
                    model=model,
                    client=client,
                    max_turns=max_turns,
                    persistent_state=mode == "proxy-state",
                )
            stats, calls = await asyncio.wait_for(job, 900)
            for call in calls:
                args = call["arguments"]
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except ValueError:
                        args = {"raw": args}
                steps.append({"tool": call["name"], "arguments": args, "output": str(call["output"])[:1500]})
        truth = scenario.truth()
        record.update(asdict(stats))
        record.update(
            total_tokens=stats.total,
            cost_usd=cost_usd(stats, pricing),
            correct=bool(scenario.check(stats.answer, truth)),
            truth=truth,
            answer=stats.answer[:3000],
            error=None,
        )
        if steps:
            record["steps"] = steps
    except Exception as e:  # noqa: BLE001 - a failed run is a result, not a crash
        record.update(
            correct=False, error=f"{type(e).__name__}: {str(e)[:500]}", seconds=round(time.perf_counter() - start, 2)
        )
    return record


def _median(values: list[Any]) -> Any:
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def summarise(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per scenario: medians over the repetitions for each style."""
    rows = []
    for scenario in SCENARIOS:
        row: dict[str, Any] = {
            "scenario": scenario.key,
            "title": scenario.title,
            "shape": scenario.shape,
            "expectation": scenario.expectation,
        }
        for mode in MODES:
            mine = [r for r in runs if r["scenario"] == scenario.key and r["mode"] == mode]
            done = [r for r in mine if not r.get("error")]
            row[mode] = {
                "runs": len(mine),
                "failed": len(mine) - len(done),
                "correct": sum(1 for r in mine if r.get("correct")),
                "turns": _median([r.get("turns") for r in done]),
                "tool_calls": _median([r.get("tool_calls") for r in done]),
                "input_tokens": _median([r.get("input_tokens") for r in done]),
                "cached_tokens": _median([r.get("cached_tokens") for r in done]),
                "output_tokens": _median([r.get("output_tokens") for r in done]),
                "total_tokens": _median([r.get("total_tokens") for r in done]),
                "cost_usd": _median([r.get("cost_usd") for r in done]),
                "seconds": _median([r.get("seconds") for r in done]),
            }
        if any(row[m]["runs"] for m in MODES):
            rows.append(row)
    return rows


def print_summary(rows: list[dict[str, Any]]) -> None:
    print(f"\n{'scenario':22}{'style':13}{'tokens':>10}{'vs classic':>12}{'correct':>9}{'turns':>7}")
    for row in rows:
        classic = row["classic"]["total_tokens"]
        for mode in MODES:
            side = row[mode]
            if not side["runs"]:
                continue
            tokens = side["total_tokens"]
            change = f"{100 * (tokens / classic - 1):+.0f}%" if classic and tokens and mode != "classic" else ""
            print(
                f"{row['scenario']:22}{mode:13}{tokens or 0:>10,.0f}{change:>12}"
                f"{str(side['correct']) + '/' + str(side['runs']):>9}{side['turns'] or 0:>7}"
            )


def _commit() -> str:
    """Short commit id, marked when the working tree has changes that are not committed."""
    head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    dirty = subprocess.run(["git", "status", "--porcelain", "--", "src"], cwd=ROOT, capture_output=True, text=True)
    return head.stdout.strip() + ("+local changes" if dirty.stdout.strip() else "")


@functools.cache
def _local_identity() -> tuple[tuple[str, str], ...]:
    """The local git name and email. A model can read them from ``.git`` through the file tools."""
    found = []
    for key, mask in (("user.email", "<git email>"), ("user.name", "<git user>")):
        value = subprocess.run(["git", "config", key], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        if value:
            found.append((value, mask))
    return tuple(found)


def result_path(model: str) -> Path:
    return RESULTS / (re.sub(r"[^A-Za-z0-9.-]+", "-", model).strip("-") + ".json")


def write_result(path: Path, meta: dict[str, Any], runs: list[dict[str, Any]], planned: int) -> None:
    """Write everything measured so far, so a run that is stopped early keeps its data."""
    result = {
        **meta,
        "planned_runs": planned,
        "completed_runs": len(runs),
        "stopped_early": len(runs) < planned,
        "summary": summarise(runs),
        "runs": runs,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    text = json.dumps(result, indent=2, ensure_ascii=False, default=str) + "\n"
    # Answers and scripts mention where this checkout lives; that is nobody else's business.
    text = text.replace(str(ROOT), "<repo>").replace(str(Path.home()), "~")
    for value, mask in _local_identity():
        text = text.replace(value, mask)
    text = re.sub(r"/(Users|home)/[^/\s\"'\\\\,)]+", r"/\1/<user>", text)
    try:  # a model sometimes writes the path with another user name; the folders are still ours
        inside_home = ROOT.relative_to(Path.home()).as_posix()
        text = re.sub(r"/(Users|home)/<user>/" + re.escape(inside_home), "<repo>", text)
    except ValueError:
        pass
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-m", "--model", default="openai/gpt-4.1-mini")
    ap.add_argument("--base-url", default=DEFAULT_BASE_URL)
    ap.add_argument("--api-key-env", default="AI_GATEWAY_API_KEY")
    ap.add_argument("--vertex-project", help="use Google Cloud Vertex AI in this project (signs in through gcloud)")
    ap.add_argument("--vertex-location", default="global")
    ap.add_argument("--gcloud-account", help="gcloud account to take the Vertex AI token from (default: active)")
    ap.add_argument(
        "--price",
        nargs=3,
        type=float,
        metavar=("INPUT", "OUTPUT", "CACHED"),
        help="USD per million tokens, for endpoints that do not publish prices",
    )
    ap.add_argument("--label", default="", help="what state of the library this measures; groups the report")
    ap.add_argument("--tag", help="suffix for the result file, to run several processes for one model at once")
    ap.add_argument("--reps", type=int, default=3, help="repetitions per scenario and style (default 3)")
    ap.add_argument("--only", nargs="*", help="scenario keys to run (default: all)")
    ap.add_argument("--max-turns", type=int, default=25)
    ap.add_argument("--styles", nargs="+", choices=list(MODES), default=["classic", "codemode"])
    ap.add_argument("--group", choices=["original", "unseen"], help="run only this group of scenarios")
    ap.add_argument("--suite", default="main", help="which part of the report these runs belong to")
    ap.add_argument("--config", default=str(ROOT / "benchmarks" / "mcp.json"))
    ap.add_argument("--list", action="store_true", help="list the scenarios and exit")
    args = ap.parse_args()

    scenarios = [
        s for s in SCENARIOS if (not args.only or s.key in args.only) and (not args.group or s.group == args.group)
    ]
    if args.list:
        for s in scenarios:
            print(f"{s.key:20} expected saving: {s.expectation:6} {s.shape}")
        return 0

    load_env_files()
    token = None
    if args.vertex_project:
        token = GcloudToken(args.gcloud_account)
        args.base_url = vertex_base_url(args.vertex_project, args.vertex_location)
        api_key = await asyncio.to_thread(token.get)
    else:
        api_key = os.environ.get(args.api_key_env)
    if not api_key:
        print(
            f"{args.api_key_env} is not set. Export it, or put `{args.api_key_env}=...` in .env.local "
            "(git-ignored), then run this again.",
            file=sys.stderr,
        )
        return 2
    if not (ROOT / "benchmarks" / "data" / "shop.db").exists():
        print("benchmarks/data/shop.db is missing; run `python benchmarks/make_data.py` first.", file=sys.stderr)
        return 2

    from openai import AsyncOpenAI

    client = AsyncOpenAI(base_url=args.base_url, api_key=token or api_key, max_retries=4, timeout=180)
    if args.price:
        pricing = {"input": args.price[0] / 1e6, "output": args.price[1] / 1e6, "cached_input": args.price[2] / 1e6}
    else:
        pricing = None if args.vertex_project else fetch_pricing(args.base_url, args.model)
    os.chdir(ROOT)  # the server commands in mcp.json use paths relative to the repository root

    runs: list[dict[str, Any]] = []
    out = result_path(args.model + (f"-{args.tag}" if args.tag else ""))
    planned = args.reps * len(scenarios) * len(args.styles)
    commit = await asyncio.to_thread(_commit)
    async with CodeMode.from_config(args.config) as cm:
        definitions = cm.stats()
        meta = {
            "model": args.model,
            "endpoint": re.sub(r"^https?://([^/]+).*$", r"\1", args.base_url),
            "date": time.strftime("%Y-%m-%d"),
            "codemode_mcp_version": __version__,
            "commit": commit,
            "repetitions": args.reps,
            "pricing_per_token": pricing,
            "pricing_source": "command line" if args.price else "endpoint model list" if pricing else None,
            "label": args.label,
            "suite": args.suite,
            "definitions": definitions,
        }
        print(
            f"model {args.model} · {definitions['servers']} servers, {definitions['tools']} tools · "
            f"definitions per request: classic {definitions['classic_mcp_tokens']:,} tokens, "
            f"Code Mode {definitions['codemode_tokens']:,} ({definitions['mode']} mode)"
        )
        for rep in range(args.reps):
            for scenario in scenarios:
                # Alternate which style goes first so neither always benefits from a warm cache.
                order = MODES if rep % 2 == 0 else MODES[::-1]
                for mode in [m for m in order if m in args.styles]:
                    for _attempt in range(3):
                        record = await one_run(
                            cm,
                            scenario,
                            mode,
                            model=args.model,
                            client=client,
                            max_turns=args.max_turns,
                            pricing=pricing,
                            config=args.config,
                        )
                        if not str(record.get("error") or "").startswith(("AuthenticationError", "PermissionDenied")):
                            break
                        if token:
                            token.reset()  # a sign-in failure says nothing about either style: try again
                    else:
                        print(f"stopping: the endpoint keeps refusing the credentials ({record['error'][:120]})")
                        return 3
                    record["rep"] = rep + 1
                    runs.append(record)
                    await asyncio.to_thread(write_result, out, meta, runs, planned)
                    status = record["error"] or ("correct" if record["correct"] else "WRONG")
                    print(
                        f"  rep {rep + 1} {scenario.key:20} {mode:11} "
                        f"{record.get('total_tokens', 0):>9,} tok  {record.get('turns', 0):>2} turns  {status}",
                        flush=True,
                    )

    print_summary(summarise(runs))
    print(f"\nwrote {out.relative_to(ROOT)}; run `python benchmarks/report.py` to update docs/benchmarks.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
