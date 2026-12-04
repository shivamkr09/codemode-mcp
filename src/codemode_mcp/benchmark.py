"""Head-to-head benchmark: the same prompt via classic MCP tool calling vs Code Mode.

Both runs use the same model and the same upstream servers; token counts come from the
LLM provider's usage reports, so the comparison is *measured*, not estimated. Results are
stored in the usage database and shown on the dashboard.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass
from typing import Any

from .agent import run_anthropic, run_openai
from .core import CodeMode
from .usage import UsageEvent


@dataclass
class RunStats:
    answer: str
    turns: int
    tool_calls: int
    input_tokens: int
    output_tokens: int
    seconds: float

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens


@dataclass
class BenchmarkResult:
    prompt: str
    model: str
    classic: RunStats
    codemode: RunStats

    @property
    def saved_pct(self) -> float:
        return round(100 * (1 - self.codemode.total / self.classic.total), 1) if self.classic.total else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt": self.prompt,
            "model": self.model,
            "saved_pct": self.saved_pct,
            "classic": asdict(self.classic),
            "codemode": asdict(self.codemode),
        }


def _classic_name(server: str, tool: str) -> str:
    return f"{server}__{tool}"[:64]


async def _classic_openai(cm: CodeMode, prompt: str, model: str, client: Any, max_turns: int) -> RunStats:
    specs = {_classic_name(t.py_server, t.py_name): t for t in cm.catalog.tools}
    tools = [
        {
            "type": "function",
            "function": {
                "name": n,
                "description": t.description or t.name,
                "parameters": t.input_schema or {"type": "object", "properties": {}},
            },
        }
        for n, t in specs.items()
    ]
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    stats = RunStats("", 0, 0, 0, 0, 0.0)
    start = time.perf_counter()
    for _ in range(max_turns):
        stats.turns += 1
        resp = await client.chat.completions.create(model=model, messages=messages, tools=tools)
        if resp.usage:
            stats.input_tokens += resp.usage.prompt_tokens or 0
            stats.output_tokens += resp.usage.completion_tokens or 0
        msg = resp.choices[0].message
        if not msg.tool_calls:
            stats.answer = msg.content or ""
            break
        messages.append(msg.model_dump(exclude_none=True))
        for tc in msg.tool_calls:
            stats.tool_calls += 1
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": await _classic_call(cm, specs, tc.function.name, tc.function.arguments),
                }
            )
    else:
        stats.answer = "(stopped: max_turns reached)"
    stats.seconds = round(time.perf_counter() - start, 2)
    return stats


async def _classic_anthropic(cm: CodeMode, prompt: str, model: str, client: Any, max_turns: int) -> RunStats:
    specs = {_classic_name(t.py_server, t.py_name): t for t in cm.catalog.tools}
    tools = [
        {
            "name": n,
            "description": t.description or t.name,
            "input_schema": t.input_schema or {"type": "object", "properties": {}},
        }
        for n, t in specs.items()
    ]
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    stats = RunStats("", 0, 0, 0, 0, 0.0)
    start = time.perf_counter()
    for _ in range(max_turns):
        stats.turns += 1
        resp = await client.messages.create(model=model, max_tokens=4096, messages=messages, tools=tools)
        stats.input_tokens += resp.usage.input_tokens
        stats.output_tokens += resp.usage.output_tokens
        uses = [b for b in resp.content if b.type == "tool_use"]
        if not uses:
            stats.answer = "".join(b.text for b in resp.content if b.type == "text")
            break
        messages.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in resp.content]})
        results = []
        for b in uses:
            stats.tool_calls += 1
            results.append(
                {"type": "tool_result", "tool_use_id": b.id, "content": await _classic_call(cm, specs, b.name, b.input)}
            )
        messages.append({"role": "user", "content": results})
    else:
        stats.answer = "(stopped: max_turns reached)"
    stats.seconds = round(time.perf_counter() - start, 2)
    return stats


async def _classic_call(cm: CodeMode, specs: dict[str, Any], name: str, arguments: Any) -> str:
    spec = specs.get(name)
    if spec is None:
        return f"Error: unknown tool {name!r}"
    try:
        args = json.loads(arguments or "{}") if isinstance(arguments, str) else dict(arguments or {})
        result = await cm.upstreams.call_raw(spec.server, spec.name, args)
    except Exception as e:  # noqa: BLE001
        return f"Error: {e}"
    from .core import content_to_text

    return content_to_text(result)


async def run_benchmark(
    cm: CodeMode,
    prompt: str,
    *,
    model: str,
    provider: str = "openai",
    client: Any = None,
    base_url: str | None = None,
    api_key: str | None = None,
    max_turns: int = 25,
) -> BenchmarkResult:
    if client is None:
        if provider == "anthropic":
            from anthropic import AsyncAnthropic

            client = AsyncAnthropic(api_key=api_key)
        else:
            from openai import AsyncOpenAI

            client = AsyncOpenAI(base_url=base_url, api_key=api_key)

    if provider == "anthropic":
        classic = await _classic_anthropic(cm, prompt, model, client, max_turns)
    else:
        classic = await _classic_openai(cm, prompt, model, client, max_turns)

    start = time.perf_counter()
    runner = run_anthropic if provider == "anthropic" else run_openai
    res = await runner(cm, prompt, model=model, client=client, max_turns=max_turns, record_usage=False)
    codemode = RunStats(
        res.text,
        res.turns,
        len(res.tool_calls),
        res.input_tokens,
        res.output_tokens,
        round(time.perf_counter() - start, 2),
    )

    result = BenchmarkResult(prompt, model, classic, codemode)
    cm.tracker.record(
        UsageEvent(
            kind="benchmark",
            measured=True,
            codemode_tokens=codemode.total,
            classic_tokens=classic.total,
            upstream_calls=classic.tool_calls,
            ok=True,
            duration_ms=int(1000 * (classic.seconds + codemode.seconds)),
            details={
                "prompt": prompt[:200],
                "model": model,
                "provider": provider,
                "classic_turns": classic.turns,
                "codemode_turns": codemode.turns,
                "classic_input": classic.input_tokens,
                "classic_output": classic.output_tokens,
                "codemode_input": codemode.input_tokens,
                "codemode_output": codemode.output_tokens,
            },
        )
    )
    return result


def format_result(r: BenchmarkResult) -> str:
    rows = [
        ("LLM turns", r.classic.turns, r.codemode.turns),
        ("tool calls seen by LLM", r.classic.tool_calls, r.codemode.tool_calls),
        ("input tokens", r.classic.input_tokens, r.codemode.input_tokens),
        ("output tokens", r.classic.output_tokens, r.codemode.output_tokens),
        ("total tokens", r.classic.total, r.codemode.total),
        ("seconds", r.classic.seconds, r.codemode.seconds),
    ]
    lines = [f"Model: {r.model}", f"{'':26}{'classic MCP':>14}{'Code Mode':>14}"]
    lines += [
        f"{label:26}{a:>14,}{b:>14,}" if isinstance(a, int) else f"{label:26}{a:>14}{b:>14}" for label, a, b in rows
    ]
    lines.append(f"\nCode Mode used {r.saved_pct}% {'fewer' if r.saved_pct >= 0 else 'MORE'} tokens (measured).")
    lines.append(f"\nClassic answer:\n{r.classic.answer.strip()}\n\nCode Mode answer:\n{r.codemode.answer.strip()}")
    return "\n".join(lines)
