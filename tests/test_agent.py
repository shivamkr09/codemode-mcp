import json
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from codemode_mcp import CodeMode
from codemode_mcp.agent import run_anthropic, run_openai

DEMO = str(Path(__file__).resolve().parents[1] / "examples" / "demo_server.py")
SERVERS = {"shop": {"command": sys.executable, "args": [DEMO]}}
CODE = "len(await shop.list_customers(tier='enterprise'))"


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


class FakeOpenAI:
    """Scripted Chat Completions client: first asks for run_code, then answers with the tool output."""

    def __init__(self):
        self.requests = []
        self.chat = NS(completions=NS(create=self._create))

    async def _create(self, *, model, messages, tools):
        self.requests.append({"messages": list(messages), "tools": tools})
        usage = NS(prompt_tokens=100, completion_tokens=10)
        if len(self.requests) == 1:
            call = NS(id="call_1", function=NS(name="run_code", arguments=json.dumps({"code": CODE})))
            msg = _Msg(content=None, tool_calls=[call])
        else:
            msg = _Msg(content=f"There are {messages[-1]['content']} enterprise customers.", tool_calls=None)
        return NS(usage=usage, choices=[NS(message=msg)])


class _Block(NS):
    def model_dump(self, **_):
        return dict(self.__dict__)


class FakeAnthropic:
    def __init__(self):
        self.requests = []
        self.messages = NS(create=self._create)

    async def _create(self, *, model, max_tokens, system, messages, tools):
        self.requests.append({"messages": list(messages), "tools": tools, "system": system})
        usage = NS(input_tokens=100, output_tokens=10)
        if len(self.requests) == 1:
            content = [_Block(type="tool_use", id="tu_1", name="run_code", input={"code": CODE})]
        else:
            result = messages[-1]["content"][0]["content"]
            content = [_Block(type="text", text=f"Answer: {result}")]
        return NS(usage=usage, content=content)


@pytest.fixture(scope="module")
async def cm():
    async with CodeMode.from_servers(SERVERS) as cm:
        yield cm


async def test_run_openai_loop(cm):
    client = FakeOpenAI()
    res = await run_openai(cm, "How many enterprise customers?", model="fake", client=client)
    assert res.turns == 2 and res.input_tokens == 200
    assert res.tool_calls[0]["output"].isdigit()
    assert res.text == f"There are {res.tool_calls[0]['output']} enterprise customers."
    assert [t["function"]["name"] for t in client.requests[0]["tools"]] == ["run_code"]
    tool_msg = client.requests[1]["messages"][-1]
    assert tool_msg["role"] == "tool" and tool_msg["tool_call_id"] == "call_1"


async def test_run_anthropic_loop(cm):
    client = FakeAnthropic()
    res = await run_anthropic(cm, "How many enterprise customers?", model="fake", client=client)
    assert res.turns == 2
    assert res.text == f"Answer: {res.tool_calls[0]['output']}"
    assert client.requests[0]["tools"][0]["name"] == "run_code"
    assert "run_code" in client.requests[0]["system"]
