import pytest

from codemode_mcp.catalog import Catalog, ToolSpec, type_hint
from codemode_mcp.config import Config, ConfigError


def _spec(name, description="", schema=None, server="srv", output=None):
    return ToolSpec.from_mcp(server, server, name.replace("-", "_"), name, description, schema or {}, output)


def test_type_hint_handles_common_schema_shapes():
    assert type_hint({"type": "string"}) == "str"
    assert type_hint({"type": ["string", "null"]}) == "str | None"
    assert type_hint({"enum": ["a", "b"]}) == "Literal['a', 'b']"
    assert type_hint({"type": "array", "items": {"type": "integer"}}) == "list[int]"
    assert type_hint({"anyOf": [{"type": "integer"}, {"type": "null"}]}) == "int | None"
    obj = {"type": "object", "properties": {"a": {"type": "integer"}, "b": {"type": "string"}}, "required": ["a"]}
    assert type_hint(obj) == "{a: int, b?: str}"
    with_ref = {
        "$defs": {"X": {"type": "boolean"}},
        "type": "object",
        "properties": {"x": {"$ref": "#/$defs/X"}},
        "required": ["x"],
    }
    assert type_hint(with_ref) == "{x: bool}"


def test_signature_orders_required_first_and_sanitizes_names():
    spec = _spec(
        "do-thing",
        "Does a thing.",
        {
            "type": "object",
            "properties": {
                "opt": {"type": "string"},
                "from": {"type": "integer", "description": "start"},
                "page": {"type": "integer", "default": 1},
            },
            "required": ["from"],
        },
        output={"type": "object", "properties": {"result": {"type": "integer"}}, "required": ["result"]},
    )
    assert spec.signature() == "async def do_thing(from_: int, *, opt: str | None = None, page: int = 1) -> int"
    rendered = spec.render()
    assert "from_: start" in rendered
    assert spec.sandbox_spec()["params"] == [["from_", "from", True], ["opt", "opt", False], ["page", "page", False]]


def test_search_ranks_by_name_and_description():
    cat = Catalog(
        [
            _spec("list_dns_records", "List DNS records for a zone"),
            _spec("create_issue", "Create a GitHub issue"),
            _spec("list_zones", "List all zones"),
            _spec("delete_repository", "Delete a repository"),
        ]
    )
    assert cat.search("dns records")[0].name == "list_dns_records"
    assert cat.search("create issues")[0].name == "create_issue"
    assert cat.search("repo")[0].name == "delete_repository"
    assert cat.search("srv.list_zones")[0].name == "list_zones"
    assert cat.search("zzzz") == []


def test_config_parses_servers_env_and_settings(monkeypatch):
    monkeypatch.setenv("TOKEN_X", "secret")
    cfg = Config.load(
        {
            "mcpServers": {
                "a": {"command": "node", "args": ["s.js"], "env": {"T": "${TOKEN_X}"}},
                "b": {"url": "https://x/mcp", "headers": {"Authorization": "Bearer ${MISSING:-none}"}},
                "c": {"type": "sse", "url": "https://x/sse"},
                "d": {"command": "x", "disabled": True},
            },
            "codemode": {"timeout": 5},
        }
    )
    assert [s.name for s in cfg.servers] == ["a", "b", "c"]
    assert cfg.servers[0].env == {"T": "secret"} and cfg.servers[0].transport == "stdio"
    assert cfg.servers[1].transport == "http" and cfg.servers[1].headers == {"Authorization": "Bearer none"}
    assert cfg.servers[2].transport == "sse"
    assert cfg.settings.timeout == 5
    with pytest.raises(ConfigError):
        Config.load({"mcpServers": {"a": {"command": "x", "env": {"T": "${NOPE_NOT_SET}"}}}})
    with pytest.raises(ConfigError):
        Config.load({"mcpServers": {}, "codemode": {"bogus": 1}})
