#!/usr/bin/env bash
# Regenerate mcp-server/requirements.lock: the full, hashed dependency closure of
# backend/requirements.txt + mcp-server/requirements.txt for the MCP image
# (python:3.12-slim, linux/amd64) and CI's mcp-server job.
#
# Packages that backend/requirements.lock already pins are held to those exact versions
# (-c), so the MCP image runs the same library versions as the API. Re-run this whenever
# backend/requirements.lock or either requirements.txt changes.
#
# Pinned to uv 0.14.0 (UV_VERSION below): other uv releases can resolve or format the lock differently.
# Install that version with `pip install uv==0.14.0` (or `uv self update 0.14.0`).
#
# Usage (from anywhere):
#   scripts/lock-mcp-requirements.sh          # rewrite mcp-server/requirements.lock
#   scripts/lock-mcp-requirements.sh --check  # exit 1 if the committed lock is stale (CI)
set -euo pipefail
cd "$(dirname "$0")/.."

UV_VERSION=0.14.0
LOCK=mcp-server/requirements.lock

check=0
case "${1:-}" in
  --check) check=1 ;;
  "") ;;
  *) echo "usage: $0 [--check]" >&2; exit 2 ;;
esac

have="$(uv --version | awk '{print $2}')"
if [[ "$have" != "$UV_VERSION" ]]; then
  echo "error: uv $UV_VERSION required, found uv $have (pip install uv==$UV_VERSION)" >&2
  exit 1
fi

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# Seed the output with the committed lock: uv treats an existing -o file as preferences,
# so pins only move when an input requires it (a new or changed requirement, or a
# backend/requirements.lock bump). Without this, --check would fail every time any
# unpinned transitive dependency published a release.
if [[ -f "$LOCK" ]]; then
  grep -v '^#' "$LOCK" > "$tmp/body" || true
fi

uv pip compile backend/requirements.txt mcp-server/requirements.txt \
  -c backend/requirements.lock \
  --python-platform x86_64-manylinux_2_28 \
  --python-version 3.12 \
  --generate-hashes \
  --no-header \
  --quiet \
  -o "$tmp/body"
{
  echo "# Exact, hashed pins for the MCP server image (mcp-server/Dockerfile) and CI's"
  echo "# mcp-server job: backend/requirements.txt + mcp-server/requirements.txt, held to the"
  echo "# versions in backend/requirements.lock where they overlap. Resolved for Linux x86_64 /"
  echo "# CPython 3.12 with uv $UV_VERSION. Do not edit by hand; regenerate with:"
  echo "#   scripts/lock-mcp-requirements.sh"
  cat "$tmp/body"
} > "$tmp/lock"

if (( check )); then
  if ! diff -u "$LOCK" "$tmp/lock"; then
    echo "error: $LOCK is out of date; run scripts/lock-mcp-requirements.sh and commit it" >&2
    exit 1
  fi
  echo "$LOCK is up to date"
else
  mv "$tmp/lock" "$LOCK"
fi
