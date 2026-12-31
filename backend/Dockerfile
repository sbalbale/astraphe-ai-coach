# Official Python 3.12 slim image, pinned by digest so a rebuild never silently picks up a
# different base. Bump the digest deliberately (docs/DEPLOYMENT.md "Dependency pinning").
#
# Two stages: the compiler toolchain (build-essential) lives only in the builder, where pip
# may need it for packages without a prebuilt wheel. The runtime stage copies the installed
# packages out of /usr/local and never has gcc/make in it.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS builder

WORKDIR /build

# Build-only system dependencies (needed to compile some Python math libraries)
RUN apt-get update && apt-get install -y \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Copy only requirements first to leverage Docker cache
COPY requirements.txt requirements.lock ./

# Install the exact, hashed pins (the full dependency closure of requirements.txt), not whatever
# PyPI has newest at build time. --require-hashes makes pip reject any download whose hash differs.
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

# --- runtime ---------------------------------------------------------------------------
# Same base and digest as the builder, so the copied /usr/local (interpreter + site-packages
# + console scripts like uvicorn) matches exactly.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

COPY --from=builder /usr/local /usr/local

WORKDIR /app

# Copy the rest of the application code
COPY . .

# Run as an unprivileged user (a compromise of the app no longer means root in the
# container).
RUN useradd --system --uid 10001 --no-create-home app && chown -R app /app
USER app

# Expose the port FastAPI will run on
EXPOSE 8000

# Command to run the application using uvicorn
# We use 0.0.0.0 to allow the container to accept external traffic
# Logging is configured in app/core/log_config.py (JSON to stdout); the request
# middleware writes the access line, so uvicorn's own access log is off.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--no-access-log"]