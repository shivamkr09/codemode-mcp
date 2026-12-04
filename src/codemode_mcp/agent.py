"""Minimal agent loops wiring ``CodeMode`` to an LLM.

These are conveniences; ``CodeMode.tools()`` + ``CodeMode.call()`` work with any framework.
Install the provider SDK you need: ``pip install "codemode-mcp[openai]"`` or ``[anthropic]``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from .core import CodeMode


@dataclass
class AgentResult:
    text: str
    turns: int
    input_tokens: int = 0
    output_tokens: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


async def run_openai(
    cm: CodeMode,
    prompt: str,
    *,
    model: str,
    client: Any = None,
    base_url: str | None = None,
    api_key: str | None = None,
    system: str | None = None,
    max_turns: int = 12,
    on_event: Callable[[str, Any], None] | None = None,
    record_usage: bool = True,
) -> AgentResult:
    """Run a tool-calling loop against any OpenAI-compatible Chat Completions API
    (OpenAI, Azure, GitHub Models, OpenRouter, Ollama, vLLM, LM Studio, ...)."""
    if client is None:
        from openai import AsyncOpenAI

        client = AsyncOpenAI(base_url=base_url, api_key=api_key)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": (system + "\n\n" if system else "") + cm.system_prompt},
        {"role": "user", "content": prompt},
    ]
    tools = cm.tools("openai")
    result = AgentResult(text="", turns=0)
    for _ in range(max_turns):
        result.turns += 1
        resp = await client.chat.completions.create(model=model, messages=messages, tools=tools)
        if resp.usage:
            result.input_tokens += resp.usage.prompt_tokens or 0
            result.output_tokens += resp.usage.completion_tokens or 0
            if record_usage:
                cm.record_llm_usage(model, resp.usage.prompt_tokens or 0, resp.usage.completion_tokens or 0)
        msg = resp.choices[0].message
        if not msg.tool_calls:
            result.text = msg.content or ""
            return result
        messages.append(msg.model_dump(exclude_none=True))
        for tc in msg.tool_calls:
            if on_event:
                on_event("tool_call", {"name": tc.function.name, "arguments": tc.function.arguments})
            reply = await cm.handle_openai_tool_call(tc)
            result.tool_calls.append(
                {"name": tc.function.name, "arguments": tc.function.arguments, "output": reply["content"]}
            )
            if on_event:
                on_event("tool_result", reply["content"])
            messages.append(reply)
    result.text = "(stopped: max_turns reached)"
    return result


async def run_anthropic(
    cm: CodeMode,
    prompt: str,
    *,
    model: str,
    client: Any = None,
    api_key: str | None = None,
    system: str | None = None,
    max_turns: int = 12,
    max_tokens: int = 4096,
    on_event: Callable[[str, Any], None] | None = None,
    record_usage: bool = True,
) -> AgentResult:
    """Run a tool-calling loop against the Anthropic Messages API."""
    if client is None:
        from anthropic import AsyncAnthropic

        client = AsyncAnthropic(api_key=api_key)
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    tools = cm.tools("anthropic")
    result = AgentResult(text="", turns=0)
    for _ in range(max_turns):
        result.turns += 1
        resp = await client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=(system + "\n\n" if system else "") + cm.system_prompt,
            messages=messages,
            tools=tools,
        )
        result.input_tokens += resp.usage.input_tokens
        result.output_tokens += resp.usage.output_tokens
        if record_usage:
            cm.record_llm_usage(model, resp.usage.input_tokens, resp.usage.output_tokens)
        uses = [b for b in resp.content if b.type == "tool_use"]
        if not uses:
            result.text = "".join(b.text for b in resp.content if b.type == "text")
            return result
        messages.append({"role": "assistant", "content": [b.model_dump(exclude_none=True) for b in resp.content]})
        results = []
        for block in uses:
            if on_event:
                on_event("tool_call", {"name": block.name, "arguments": block.input})
            reply = await cm.handle_anthropic_tool_use(block)
            result.tool_calls.append({"name": block.name, "arguments": block.input, "output": reply["content"]})
            if on_event:
                on_event("tool_result", reply["content"])
            results.append(reply)
        messages.append({"role": "user", "content": results})
    result.text = "(stopped: max_turns reached)"
    return result
