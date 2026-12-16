$ErrorActionPreference = "Stop"

# Start backend. Logging comes from app/core/log_config.py (readable text in development);
# the app writes its own access line with request_id, so uvicorn's is off.
uvicorn app.main:app --reload --port 8000 --no-access-log

