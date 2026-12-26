#!/usr/bin/env bash
# Regenerate mcp-server/requirements.lock: the full, hashed dependency closure of
# backend/requirements.txt + mcp-server/requirements.txt for the MCP image
# (python:3.12-slim, linux/amd64) and CI's mcp-server job.
#
# Packages that backend/requirements.lock already pins are held to those exact versions
# (-c), so the MCP image runs the same library versions as the API. Re-run this whenever
# backend/requirements.lock or either requirements.txt changes.
#
# Usage (from anywhere): scripts/lock-mcp-requirements.sh
set -euo pipefail
cd "$(dirname "$0")/.."

uv pip compile backend/requirements.txt mcp-server/requirements.txt \
  -c backend/requirements.lock \
  --python-platform x86_64-manylinux_2_28 \
  --python-version 3.12 \
  --generate-hashes \
  --no-header \
  -o mcp-server/requirements.lock.new
{
  echo "# Exact, hashed pins for the MCP server image (mcp-server/Dockerfile) and CI's"
  echo "# mcp-server job: backend/requirements.txt + mcp-server/requirements.txt, held to the"
  echo "# versions in backend/requirements.lock where they overlap. Resolved for Linux x86_64 /"
  echo "# CPython 3.12. Do not edit by hand; regenerate with:"
  echo "#   scripts/lock-mcp-requirements.sh"
  cat mcp-server/requirements.lock.new
} > mcp-server/requirements.lock
rm mcp-server/requirements.lock.new
