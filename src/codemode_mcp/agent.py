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
    cached_tokens: int = 0
    """Input tokens the provider served from its prompt cache (a subset of ``input_tokens``)."""


def cached_input_tokens(usage: Any) -> int:
    """Prompt-cache hits reported by an OpenAI-style ``usage`` object (0 if not reported)."""
    details = getattr(usage, "prompt_tokens_details", None)
    if isinstance(details, dict):
        return int(details.get("cached_tokens") or 0)
    return int(getattr(details, "cached_tokens", 0) or 0)


def first_message(response: Any) -> Any:
    """The assistant message of a Chat Completions response, or None if the provider sent none."""
    choices = getattr(response, "choices", None) or []
    return choices[0].message if choices else None


def output_tokens(usage: Any) -> int:
    """Output tokens the provider bills for. Some providers (Gemini's OpenAI-compatible API, for
    one) leave reasoning tokens out of ``completion_tokens`` and only include them in the total."""
    prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
    completion = int(getattr(usage, "completion_tokens", 0) or 0)
    total = int(getattr(usage, "total_tokens", 0) or 0)
    return max(completion, total - prompt)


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
    keep_state: bool = True,
) -> AgentResult:
    """Run a tool-calling loop against any OpenAI-compatible Chat Completions API
    (OpenAI, Azure, GitHub Models, OpenRouter, Ollama, vLLM, LM Studio, ...)."""
    if keep_state and not cm.keeps_state:
        # Variables live for this conversation, so a follow-up script can build on the last one.
        async with cm.conversation():
            return await run_openai(
                cm,
                prompt,
                model=model,
                client=client,
                base_url=base_url,
                api_key=api_key,
                system=system,
                max_turns=max_turns,
                on_event=on_event,
                record_usage=record_usage,
                keep_state=False,
            )
    if client is None:
        from openai import AsyncOpenAI

        client = AsyncOpenAI(base_url=base_url, api_key=api_key)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": (system + "\n\n" if system else "") + cm.system_prompt},
        {"role": "user", "content": prompt},
    ]
    tools = cm.tools("openai")
    result = AgentResult(text="", turns=0)
    empty_replies = 0
    for _ in range(max_turns):
        result.turns += 1
        resp = await client.chat.completions.create(model=model, messages=messages, tools=tools)
        if resp.usage:
            result.input_tokens += resp.usage.prompt_tokens or 0
            result.output_tokens += output_tokens(resp.usage)
            result.cached_tokens += cached_input_tokens(resp.usage)
            if record_usage:
                cm.record_llm_usage(model, resp.usage.prompt_tokens or 0, output_tokens(resp.usage))
        msg = first_message(resp)
        if msg is None:
            # Some providers now and then answer with no message at all. Ask again, twice at most.
            empty_replies += 1
            if empty_replies > 2:
                result.text = "(stopped: the model returned empty replies)"
                return result
            continue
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
    keep_state: bool = True,
) -> AgentResult:
    """Run a tool-calling loop against the Anthropic Messages API."""
    if keep_state and not cm.keeps_state:
        # Variables live for this conversation, so a follow-up script can build on the last one.
        async with cm.conversation():
            return await run_anthropic(
                cm,
                prompt,
                model=model,
                client=client,
                api_key=api_key,
                system=system,
                max_turns=max_turns,
                max_tokens=max_tokens,
                on_event=on_event,
                record_usage=record_usage,
                keep_state=False,
            )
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
