"""Import MCP servers from popular clients and point those clients at codemode-mcp."""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

SERVER_NAME = "codemode"


def _appdata() -> Path:
    return Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")


def client_config_paths() -> dict[str, list[Path]]:
    home = Path.home()
    if sys.platform == "win32":
        claude = [_appdata() / "Claude" / "claude_desktop_config.json"]
        vscode_user = [_appdata() / "Code" / "User" / "mcp.json"]
    elif sys.platform == "darwin":
        claude = [home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"]
        vscode_user = [home / "Library" / "Application Support" / "Code" / "User" / "mcp.json"]
    else:
        claude = [home / ".config" / "Claude" / "claude_desktop_config.json"]
        vscode_user = [home / ".config" / "Code" / "User" / "mcp.json"]
    return {
        "claude": claude,
        "cursor": [Path(".cursor") / "mcp.json", home / ".cursor" / "mcp.json"],
        "vscode": [Path(".vscode") / "mcp.json", *vscode_user],
        "windsurf": [home / ".codeium" / "windsurf" / "mcp_config.json"],
    }


def _servers_key(client: str, data: dict[str, Any]) -> str:
    if "servers" in data and "mcpServers" not in data:
        return "servers"
    return "servers" if client == "vscode" and "mcpServers" not in data else "mcpServers"


def resolve_client(source: str) -> tuple[str, Path]:
    """Return (client kind, existing config path) for a client name or a file path."""
    candidate = Path(source).expanduser()
    if candidate.suffix == ".json" or candidate.exists():
        if not candidate.exists():
            raise FileNotFoundError(f"{candidate} does not exist")
        kind = "vscode" if candidate.parent.name == ".vscode" or candidate.parent.name == "User" else "generic"
        return kind, candidate
    paths = client_config_paths().get(source.lower())
    if paths is None:
        raise ValueError(f"unknown client {source!r}; use one of {', '.join(client_config_paths())} or a file path")
    for p in paths:
        if p.exists():
            return source.lower(), p
    raise FileNotFoundError(f"no {source} MCP config found (looked in: {', '.join(str(p) for p in paths)})")


def serve_entry(config_path: Path, client: str) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "command": sys.executable,
        "args": ["-m", "codemode_mcp", "serve", "-c", str(config_path.resolve())],
    }
    if client == "vscode":
        entry = {"type": "stdio", **entry}
    return entry


def import_servers(client: str, path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    servers = dict(data.get(_servers_key(client, data)) or {})
    # Don't import ourselves.
    return {
        name: spec
        for name, spec in servers.items()
        if not (isinstance(spec, dict) and "codemode_mcp" in " ".join(map(str, spec.get("args") or [])))
    }


DEFAULT_APPROVALS = ("@destructive", "*.delete*", "*.remove*", "*.drop*")
"""What ``init`` asks approval for: tools their server marks destructive, plus common names."""


def write_codemode_config(servers: dict[str, Any], out: Path) -> dict[str, Any]:
    existing: dict[str, Any] = {}
    if out.exists():
        existing = json.loads(out.read_text(encoding="utf-8"))
    merged = dict(existing.get("mcpServers") or {})
    for name, spec in servers.items():
        spec = {k: v for k, v in spec.items() if k != "type" or v in ("http", "sse", "streamable-http")}
        merged[name] = spec
    existing["mcpServers"] = merged
    # A new config asks before destructive calls; an existing "codemode" block is left as it is.
    existing.setdefault("codemode", {"require_approval": list(DEFAULT_APPROVALS)})
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(existing, indent=2) + "\n", encoding="utf-8")
    return existing


def install_into_client(client: str, path: Path, config_path: Path) -> Path:
    """Replace the client's servers with a single codemode entry. Returns the backup path."""
    data = json.loads(path.read_text(encoding="utf-8"))
    key = _servers_key(client, data)
    backup = path.with_name(f"{path.name}.bak-{time.strftime('%Y%m%d-%H%M%S')}")
    shutil.copy2(path, backup)
    data[key] = {SERVER_NAME: serve_entry(config_path, client)}
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return backup
