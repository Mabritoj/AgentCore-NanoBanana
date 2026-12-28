#!/usr/bin/env bash
# Starts the container and checks that the MCP server answers and lists both tools. Needs no AWS or Gemini access.
# Usage: smoke_test_image.sh <image>
set -euo pipefail

IMAGE="$1"
CID="$(docker run -d -p 127.0.0.1::8000 -e GEMINI_API_KEY=unused -e OTEL_SDK_DISABLED=true "$IMAGE")"
trap 'docker rm -f "$CID" >/dev/null' EXIT
URL="http://$(docker port "$CID" 8000/tcp | head -n 1)"

for _ in $(seq 1 60); do
  if curl -fsS "$URL/ping" >/dev/null 2>&1; then
    TOOLS="$(curl -fsS "$URL/mcp" \
      -H 'Content-Type: application/json' \
      -H 'Accept: application/json, text/event-stream' \
      -H 'MCP-Protocol-Version: 2025-06-18' \
      -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}')"
    for tool in generate_image edit_image; do
      grep -q "\"$tool\"" <<<"$TOOLS" || { echo "!! $tool missing from tools/list: $TOOLS" >&2; exit 1; }
    done
    echo "Image OK: server is up and lists generate_image and edit_image"
    exit 0
  fi
  sleep 2
done
echo "!! Server did not start. Container log:" >&2
docker logs "$CID" >&2
exit 1
