"""A generated MCP server with many tools, to see Code Mode's savings on large APIs.

python examples/big_server.py [N]     (default 300 tools)
"""

from __future__ import annotations

import sys
from typing import Literal

from mcp.server.mcpserver import MCPServer

RESOURCES = [
    "zone",
    "dns_record",
    "worker",
    "kv_namespace",
    "bucket",
    "certificate",
    "firewall_rule",
    "page_rule",
    "load_balancer",
    "pool",
    "monitor",
    "tunnel",
    "access_app",
    "user",
    "token",
    "invoice",
    "log_job",
    "queue",
    "database",
    "stream_video",
    "image",
    "email_route",
    "waiting_room",
    "rate_limit",
    "ssl_setting",
]
ACTIONS = {
    "list": "List all {r}s in the account, with pagination and filtering by name, status and creation date.",
    "get": "Get the full details of a single {r} by its identifier, including metadata and timestamps.",
    "create": "Create a new {r}. Returns the created {r} object including its generated identifier.",
    "update": "Update an existing {r}. Only the provided fields are changed; others keep their values.",
    "delete": "Permanently delete a {r}. This action cannot be undone and removes all associated data.",
    "audit": "Fetch the audit log entries for a {r}, newest first, including actor and change details.",
    "export": "Export the configuration of a {r} as a portable JSON document for backup or migration.",
    "validate": "Validate a proposed {r} configuration without applying it and return any problems found.",
    "stats": "Return usage statistics for a {r} aggregated over the requested time window.",
    "tag": "Add or remove tags on a {r} to help organise and filter resources.",
    "clone": "Duplicate a {r} into a new resource with an optional new name.",
    "restore": "Restore a {r} from a previous configuration version.",
}


def make_tool(action: str, resource: str):
    def tool(
        account_id: str,
        resource_id: str | None = None,
        name: str | None = None,
        status: Literal["active", "paused", "disabled"] | None = None,
        page: int = 1,
        per_page: int = 50,
        settings: dict | None = None,
    ) -> dict:
        return {
            "action": action,
            "resource": resource,
            "account_id": account_id,
            "resource_id": resource_id,
            "name": name,
            "status": status or "active",
            "page": page,
            "per_page": per_page,
        }

    return tool


def build(n: int) -> MCPServer:
    server = MCPServer("cloud")
    count = 0
    for resource in RESOURCES:
        for action, doc in ACTIONS.items():
            if count >= n:
                return server
            server.add_tool(
                make_tool(action, resource),
                name=f"{action}_{resource}",
                description=doc.format(r=resource.replace("_", " ")),
            )
            count += 1
    return server


if __name__ == "__main__":
    build(int(sys.argv[1]) if len(sys.argv) > 1 else 300).run()
