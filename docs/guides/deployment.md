# Docker & deployment

## Docker

The repository includes a `Dockerfile`. The image:

- is based on `python:3.12-slim` and includes Node.js, so `npx` servers work;
- runs as a non-root user;
- downloads Pyodide when the image is built, so containers start offline.

```bash
docker build -t codemode-mcp .
docker run -p 8000:8000 \
  -v "$PWD/mcp.json:/config/mcp.json:ro" \
  -v codemode-data:/home/codemode/.codemode-mcp \
  -e GITHUB_TOKEN \
  codemode-mcp
```

- MCP endpoint: `http://localhost:8000/mcp`
- Dashboard: `http://localhost:8000/dashboard/`
- Build with `--build-arg WITH_NODE=0` for a smaller image if you don't use npm-based
  servers.
- The `codemode-data` volume keeps usage statistics and OAuth tokens across restarts.

The default command is
`serve --config /config/mcp.json --transport http --host 0.0.0.0 --port 8000`. Override
it to run any other CLI command:

```bash
docker run --rm -v "$PWD/mcp.json:/config/mcp.json:ro" codemode-mcp stats -c /config/mcp.json
```

## Running as a shared HTTP service

```bash
codemode-mcp serve -c mcp.json --transport http --host 0.0.0.0 --port 8000
```

!!! warning "Put authentication in front of it"
    The HTTP endpoint has no authentication of its own, and every connected client can use
    every configured tool with *your* upstream credentials. Bind it to `127.0.0.1`, or put
    it behind a reverse proxy or gateway that authenticates users. DNS-rebinding
    protection is enabled automatically when the host is `127.0.0.1` or `localhost`.

Other things to know when several people share one instance:

- One sandbox process serves all clients, and runs execute one at a time.
- With `persistent_state`, all clients share the same variables.
- Usage statistics are combined in one database.

## systemd (Linux)

```ini title="/etc/systemd/system/codemode-mcp.service"
[Unit]
Description=codemode-mcp
After=network-online.target

[Service]
User=codemode
EnvironmentFile=/etc/codemode-mcp.env
ExecStart=/opt/codemode/venv/bin/codemode-mcp serve -c /etc/codemode-mcp/mcp.json --transport http --port 8000
Restart=on-failure

[Install]
WantedBy=multi-user.target
```
