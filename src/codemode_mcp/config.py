"""Configuration loading for codemode-mcp.

Accepts the de-facto standard ``mcp.json`` format used by Claude Desktop, VS Code,
Cursor and friends, plus an optional ``codemode`` block for settings::

    {
      "mcpServers": {
        "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"],
                   "env": {"GITHUB_TOKEN": "${GITHUB_TOKEN}"}},
        "docs":   {"url": "https://example.com/mcp", "headers": {"Authorization": "Bearer ${DOCS_TOKEN}"}}
      },
      "codemode": {"timeout": 30, "max_output_chars": 20000}
    }
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any, Literal

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env(value: Any) -> Any:
    """Recursively expand ``${VAR}`` / ``${VAR:-default}`` in strings."""
    if isinstance(value, str):

        def repl(m: re.Match[str]) -> str:
            name, default = m.group(1), m.group(2)
            env = os.environ.get(name)
            if env is not None:
                return env
            if default is not None:
                return default
            raise ConfigError(f"Environment variable {name!r} referenced in config is not set")

        return _ENV_PATTERN.sub(repl, value)
    if isinstance(value, list):
        return [expand_env(v) for v in value]
    if isinstance(value, dict):
        return {k: expand_env(v) for k, v in value.items()}
    return value


class ConfigError(ValueError):
    pass


@dataclass
class ServerConfig:
    """One upstream MCP server."""

    name: str
    command: str | None = None
    args: list[str] = field(default_factory=list)
    env: dict[str, str] | None = None
    cwd: str | None = None
    url: str | None = None
    headers: dict[str, str] | None = None
    transport: Literal["stdio", "http", "sse"] = "stdio"
    include_tools: list[str] | None = None
    exclude_tools: list[str] | None = None
    oauth: dict[str, Any] | None = None
    """OAuth 2.1 for remote servers: ``true`` or ``{"client_id", "client_secret", "scopes",
    "redirect_port", "client_name"}``. Tokens are cached under ``~/.codemode-mcp/oauth``."""

    @classmethod
    def from_dict(cls, name: str, raw: dict[str, Any]) -> ServerConfig:
        raw = expand_env(raw)
        transport = raw.get("transport") or raw.get("type")
        if transport in ("streamable-http", "streamable_http", "streamableHttp"):
            transport = "http"
        if transport is None:
            transport = "stdio" if raw.get("command") else "http"
        if transport not in ("stdio", "http", "sse"):
            raise ConfigError(f"Server {name!r}: unsupported transport {transport!r}")
        if transport == "stdio" and not raw.get("command"):
            raise ConfigError(f"Server {name!r}: 'command' is required for stdio servers")
        if transport in ("http", "sse") and not raw.get("url"):
            raise ConfigError(f"Server {name!r}: 'url' is required for {transport} servers")
        oauth = raw.get("oauth")
        if oauth is None and raw.get("auth") == "oauth":
            oauth = {}
        if oauth is True:
            oauth = {}
        if oauth is not None and not isinstance(oauth, dict):
            raise ConfigError(f"Server {name!r}: 'oauth' must be true or an object")
        if oauth is not None and transport == "stdio":
            raise ConfigError(f"Server {name!r}: OAuth is only supported for http/sse servers")
        return cls(
            name=name,
            command=raw.get("command"),
            args=list(raw.get("args") or []),
            env=raw.get("env"),
            cwd=raw.get("cwd"),
            url=raw.get("url"),
            headers=raw.get("headers"),
            transport=transport,
            include_tools=raw.get("include_tools") or raw.get("includeTools"),
            exclude_tools=raw.get("exclude_tools") or raw.get("excludeTools"),
            oauth=oauth,
        )

    def allows(self, tool_name: str) -> bool:
        if self.include_tools is not None and tool_name not in self.include_tools:
            return False
        return not (self.exclude_tools and tool_name in self.exclude_tools)


@dataclass
class Settings:
    """Tunables for the Code Mode layer."""

    timeout: float = 30.0
    """Wall-clock limit (seconds) for one ``run_code`` execution, including tool calls."""

    tool_call_timeout: float = 60.0
    """Limit (seconds) for a single upstream tool call."""

    max_output_chars: int = 20_000
    """Output of ``run_code`` returned to the LLM is truncated beyond this many characters."""

    max_tool_calls: int = 200
    """Upper bound on upstream tool calls per ``run_code`` execution."""

    inline_catalog_tokens: int = 1_500
    """If every tool signature fits in this many tokens, they are embedded directly in the
    ``run_code`` description and ``search_tools`` is not exposed (one round-trip saved)."""

    inline_signatures_tokens: int = 600
    """Otherwise, if one-line signatures of every tool fit in this budget they are embedded, so the
    model can write its first script without a ``search_tools`` round-trip. They are sent with every
    request, so this trades tokens for turns: in our benchmark (46 tools, about 1,150 tokens of
    signatures) embedding them cut turns by a fifth and raised tokens by a tenth. Raise it if
    latency matters more to you than tokens; set it to 0 to turn it off."""

    inline_names_tokens: int = 1_500
    """Otherwise, if the list of tool names fits in this budget it is embedded so the model
    knows what exists; full signatures come from ``search_tools``."""

    max_search_results: int = 8
    max_description_chars: int = 600
    memory_mb: int = 512
    """V8 heap limit for the sandbox process."""

    deno_path: str | None = None
    """Override the Deno executable (defaults to the one installed by the ``deno`` wheel)."""

    persistent_state: bool = False
    """Keep Python variables between ``run_code`` calls (reset on timeout or restart)."""

    expose_tools: list[str] = field(default_factory=list)
    """Hybrid mode: ``server.tool`` names (globs allowed) also exposed directly as regular tools."""

    require_approval: list[str] = field(default_factory=list)
    """``server.tool`` globs (e.g. ``"*.delete_*"``) that need human approval before each call.
    The entry ``"@destructive"`` covers every tool its own server marks as destructive.
    ``codemode-mcp init`` writes a starting list; the library default is empty because a program
    that embeds Code Mode has to supply the way to ask (``approval_callback``)."""

    usage_tracking: bool = True
    """Record token accounting (counts only, never content) for ``codemode-mcp usage`` / dashboard."""

    usage_db: str | None = None
    """SQLite path for usage data (default ``~/.codemode-mcp/usage.db``, or ``$CODEMODE_HOME``)."""

    tokenizer: Literal["auto", "tiktoken", "chars"] = "auto"
    """Token counting: tiktoken if installed (``auto``), or ~4 chars/token."""

    audit_log: str | None = None
    """Optional JSONL file recording every run: code, upstream calls (with args) and output."""

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> Settings:
        raw = dict(raw or {})
        known = {f.name for f in fields(cls)}
        unknown = set(raw) - known
        if unknown:
            raise ConfigError(f"Unknown codemode settings: {sorted(unknown)}")
        return cls(**raw)


@dataclass
class Config:
    servers: list[ServerConfig]
    settings: Settings = field(default_factory=Settings)

    @classmethod
    def load(cls, source: str | os.PathLike[str] | dict[str, Any]) -> Config:
        if isinstance(source, dict):
            raw = source
        else:
            path = Path(source)
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                raise ConfigError(f"Config file not found: {path}") from None
            except json.JSONDecodeError as e:
                raise ConfigError(f"Invalid JSON in {path}: {e}") from None
        servers_raw = raw.get("mcpServers") or raw.get("servers") or {}
        if not isinstance(servers_raw, dict):
            raise ConfigError("'mcpServers' must be an object mapping names to server configs")
        servers = [ServerConfig.from_dict(name, spec) for name, spec in servers_raw.items() if not spec.get("disabled")]
        return cls(servers=servers, settings=Settings.from_dict(raw.get("codemode")))
