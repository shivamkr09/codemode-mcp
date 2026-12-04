#!/usr/bin/env bash
# Build the documentation and deploy it to Vercel.
#   ./scripts/deploy-docs.sh                 # production deploy to project "codemode-mcp" (logs in once)
#   ./scripts/deploy-docs.sh my-docs         # another project name
#   TEMPORARY=1 ./scripts/deploy-docs.sh     # no account: temporary deployment you can claim later
set -euo pipefail
cd "$(dirname "$0")/.."
PROJECT="${1:-codemode-mcp}"

echo "Building docs..."
NO_MKDOCS_2_WARNING=1 uv run --group docs mkdocs build --strict

STAGE=build/vercel-docs
rm -rf "$STAGE" && mkdir -p "$STAGE"
cp -R site/. "$STAGE/"
echo '{"trailingSlash": true}' > "$STAGE/vercel.json"

VERCEL="npx --yes vercel@latest"
if [ "${TEMPORARY:-0}" = "1" ]; then
  $VERCEL deploy "$STAGE" --temporary --yes
else
  $VERCEL whoami >/dev/null 2>&1 || $VERCEL login
  $VERCEL deploy "$STAGE" --prod --yes --project "$PROJECT" --create-if-missing
fi
