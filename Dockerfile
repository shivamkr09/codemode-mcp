FROM python:3.12-slim

# Node is only needed if your upstream MCP servers are npm packages (npx ...).
ARG WITH_NODE=1
RUN if [ "$WITH_NODE" = "1" ]; then \
      apt-get update && apt-get install -y --no-install-recommends nodejs npm && rm -rf /var/lib/apt/lists/*; \
    fi

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install --no-cache-dir ".[tokens]" \
    && useradd --create-home codemode

USER codemode
ENV CODEMODE_HOME=/home/codemode/.codemode-mcp
# Pre-download Pyodide so containers start offline-ready; create the data dir as the
# non-root user so the volume below is writable.
RUN mkdir -p "$CODEMODE_HOME" && codemode-mcp setup

VOLUME ["/config", "/home/codemode/.codemode-mcp"]
EXPOSE 8000
# The default command listens on every interface of the container, so it will not start without an
# access token: run with  -e CODEMODE_TOKEN=<at least 16 random characters>.
ENTRYPOINT ["codemode-mcp"]
CMD ["serve", "--config", "/config/mcp.json", "--transport", "http", "--host", "0.0.0.0", "--port", "8000"]
