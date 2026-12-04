# Using codemode-mcp with MCP clients

The easiest route is `codemode-mcp init --from <client> --install`: it copies your existing
servers into `mcp.json`, then replaces the client's server list with a single `codemode`
entry (a timestamped backup of the client config is kept).

To configure a client by hand, put your real servers in `mcp.json` (same format as the
client's own config) and give the client just this one server.

## Claude Desktop

`claude_desktop_config.json`:
- Windows: `%APPDATA%\Claude\`
- macOS: `~/Library/Application Support/Claude/`
- Linux: `~/.config/Claude/`

```json
{
  "mcpServers": {
    "codemode": {"command": "codemode-mcp", "args": ["serve", "-c", "/absolute/path/to/mcp.json"]}
  }
}
```

## VS Code (GitHub Copilot)

`.vscode/mcp.json` in a workspace, or the user-level `mcp.json`:

```json
{
  "servers": {
    "codemode": {"type": "stdio", "command": "codemode-mcp", "args": ["serve", "-c", "${workspaceFolder}/mcp.json"]}
  }
}
```

## Cursor

`~/.cursor/mcp.json` (global) or `.cursor/mcp.json` (project), using the same shape as Claude Desktop.

## Windsurf

`~/.codeium/windsurf/mcp_config.json`, using the same shape as Claude Desktop.

## Any client over HTTP

```bash
codemode-mcp serve -c mcp.json --transport http --port 8000
```

Connect the client to `http://127.0.0.1:8000/mcp`. The dashboard is served at
`http://127.0.0.1:8000/dashboard/`.

## Tips

- If the client can't find `codemode-mcp`, use the full path to the executable, or
  `"command": "python", "args": ["-m", "codemode_mcp", "serve", ...]`. `init` writes the
  latter form, using the Python it was installed with.
- `uvx codemode-mcp serve -c ...` works without a permanent install.
- To see what was saved while the client runs, add `--dashboard-port 8765` to the `args`
  and open `http://127.0.0.1:8765/`.
