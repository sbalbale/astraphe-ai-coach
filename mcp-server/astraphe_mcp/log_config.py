"""Structured logging for the MCP server.

Same line shape as backend/app/core/log_config.py (one JSON object per line: ts, level,
logger, msg, plus any ``extra=`` fields), so both services read the same way in Loki.
Stdlib only; the backend's request/job context plumbing is left out (the MCP server has
no request middleware of its own).

This server speaks Streamable HTTP under uvicorn (see asgi.py), never stdio, so stdout
is free for logs. Should a stdio transport ever be added, pass ``stream=sys.stderr``:
on stdio, stdout is the protocol channel.

Env: LOG_LEVEL (default INFO), LOG_FORMAT ``json`` (default) or ``text``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from typing import IO, Any

_SENSITIVE_KEY = re.compile(r"token|secret|password|passwd|authorization|cookie|api[_-]?key", re.I)
# Bearer tokens / JWTs that end up inside message text.
_SENSITIVE_TEXT = (
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1[redacted]"),
    (re.compile(r"eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"), "[redacted-jwt]"),
    (
        re.compile(r"(?i)\b((?:access|refresh|id)_token|client_secret|password|api_key)(['\"]?\s*[:=]\s*['\"]?)([^\s'\",&}]+)"),
        r"\1\2[redacted]",
    ),
)
REDACTED = "[redacted]"

# Attributes every LogRecord has; anything else on a record came from ``extra=``.
_RESERVED = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime", "taskName"}


def redact(value: Any, key: str | None = None) -> Any:
    if key is not None and _SENSITIVE_KEY.search(key):
        return REDACTED
    if isinstance(value, dict):
        return {k: redact(v, str(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


def redact_text(text: str) -> str:
    for pattern, repl in _SENSITIVE_TEXT:
        text = pattern.sub(repl, text)
    return text


def _extras(record: logging.LogRecord) -> dict[str, Any]:
    return {k: v for k, v in vars(record).items() if k not in _RESERVED and not k.startswith("_")}


def _message(record: logging.LogRecord) -> str:
    try:
        msg = record.getMessage()
    except Exception:  # expected: bad %-args must never kill the log line
        msg = f"{record.msg} {record.args!r}"
    return redact_text(msg)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": _message(record),
            "service": "mcp",
        }
        for k, v in _extras(record).items():
            out[k] = redact(v, k)
        if record.exc_info:
            out["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
            out["exc"] = redact_text(self.formatException(record.exc_info))
        elif record.exc_text:
            out["exc"] = redact_text(record.exc_text)
        if record.stack_info:
            out["stack"] = record.stack_info
        return json.dumps(out, default=str, ensure_ascii=False)


class TextFormatter(logging.Formatter):
    """Readable dev output: time LEVEL logger message [key=value...]."""

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
        extras = " ".join(f"{k}={redact(v, k)}" for k, v in _extras(record).items())
        line = f"{ts} {record.levelname:<7} {record.name}: {_message(record)}"
        if extras:
            line += f"  [{extras}]"
        if record.exc_info:
            line += "\n" + redact_text(self.formatException(record.exc_info))
        return line


def configure_logging(level: str | None = None, fmt: str | None = None, stream: IO[str] | None = None) -> None:
    """Install one handler on the root logger; uvicorn's loggers propagate to it.

    Idempotent: a second call replaces the handler it installed the first time.
    """
    level = (level or os.environ.get("LOG_LEVEL") or "INFO").upper()
    fmt = (fmt or os.environ.get("LOG_FORMAT") or "json").lower()

    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(TextFormatter() if fmt == "text" else JsonFormatter())
    handler._astraphe_mcp = True  # type: ignore[attr-defined]

    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_astraphe_mcp", False) or (
            isinstance(h, logging.StreamHandler) and not type(h).__module__.startswith("_pytest")
        ):
            root.removeHandler(h)
    root.addHandler(handler)
    root.setLevel(level)

    # uvicorn installs its own plain-text handlers before importing the app; route its
    # lines (startup, errors, access) through the JSON handler instead.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True

    # warnings.warn() (DeprecationWarning etc.) writes to stderr directly; route it through
    # logging ("py.warnings") so it comes out as one JSON line instead of raw text.
    logging.captureWarnings(True)

    numeric = logging.getLevelName(level)
    floor = numeric if isinstance(numeric, int) else logging.INFO
    for noisy in ("httpx", "httpcore", "hpack", "urllib3", "google_genai", "websockets"):
        logging.getLogger(noisy).setLevel(max(logging.WARNING, floor))
