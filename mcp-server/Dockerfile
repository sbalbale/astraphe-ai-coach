# Build from the REPO ROOT, not this directory — this image needs both backend/app and
# mcp-server/astraphe_mcp (see docs/MCP_SERVER.md's reuse strategy):
#   docker build -f mcp-server/Dockerfile -t astraphe-mcp .
# Pinned by digest, same base as backend/Dockerfile; bump both together (both stages).
# Two stages: build-essential lives only in the builder; the runtime stage copies the
# installed packages out of /usr/local and never has gcc/make in it.
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 AS builder

WORKDIR /app

# Needed for some of backend/requirements.txt's math libraries (numpy/pandas), same as
# backend/Dockerfile.
RUN apt-get update && apt-get install -y \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Copy only the lock first to leverage Docker layer caching. requirements.lock is the full,
# hashed closure of backend/requirements.txt + mcp-server/requirements.txt (regenerate with
# scripts/lock-mcp-requirements.sh); --require-hashes makes pip refuse any file whose hash
# differs, and any package missing from the lock.
COPY mcp-server/requirements.lock requirements.lock
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

# --- runtime: same base and digest as the builder, so the copied /usr/local matches. ---
FROM python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
COPY --from=builder /usr/local /usr/local
WORKDIR /app

# Only the pieces this service actually needs from backend/ — not the FastAPI app itself.
COPY backend/app ./backend/app
COPY mcp-server/astraphe_mcp ./mcp-server/astraphe_mcp

ENV PYTHONPATH=/app/backend:/app/mcp-server

# Run as an unprivileged user (a compromise of the app no longer means root in the
# container).
RUN useradd --system --uid 10001 --no-create-home app && chown -R app /app
USER app

EXPOSE 8090
# Prometheus /metrics (astraphe_mcp/metrics.py, METRICS_PORT). prometheus-client comes in via
# requirements.lock above. Scraped in-cluster only; not part of the Service.
EXPOSE 9464

CMD ["uvicorn", "astraphe_mcp.asgi:app", "--host", "0.0.0.0", "--port", "8090"]
