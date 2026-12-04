#!/usr/bin/env bash
# Test, build, validate and publish codemode-mcp.
#   ./scripts/publish-pypi.sh testpypi   # rehearse first
#   ./scripts/publish-pypi.sh pypi
# Prompts for the API token (hidden). Create one at https://pypi.org/manage/account/token/
set -euo pipefail
cd "$(dirname "$0")/.."
TARGET="${1:-testpypi}"

uv run ruff check .
uv run pytest -q
rm -rf dist && uv build
uvx twine check --strict dist/*

read -r -s -p "Paste your $TARGET API token (input hidden): " UV_PUBLISH_TOKEN; echo
export UV_PUBLISH_TOKEN
if [ "$TARGET" = "testpypi" ]; then uv publish --index testpypi; else uv publish; fi
unset UV_PUBLISH_TOKEN
