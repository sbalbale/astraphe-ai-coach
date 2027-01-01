"""Structured logging for the backend.

Every record carries the current request/job context (``request_id``, ``athlete_id``,
``route``, ``job``) so one request's lines can be tied together in Loki, plus ``trace_id``
(32 hex) and ``span_id`` (16 hex) whenever an OpenTelemetry span is active (tracing on, see
app/core/tracing.py; Grafana links "trace_id" to Tempo). Production writes
one JSON object per line to stdout; development writes readable text.

Usage:

    logger = logging.getLogger(__name__)
    logger.warning("strava sync failed", extra={"activity_id": aid}, exc_info=True)

    with log_context(job="garmin_poll", athlete_id=aid):
        ...  # every line logged in here carries job + athlete_id
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import sys
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

CONTEXT_FIELDS = ("request_id", "athlete_id", "route", "job")

# One mutable dict per request/job. A dict (not one var per field) because a value set
# deep inside an endpoint or dependency runs in a copied context; mutating the shared
# dict lets the request middleware see the athlete_id when it writes the access line.
_context: contextvars.ContextVar[dict[str, Any] | None] = contextvars.ContextVar(
    "astraphe_log_context", default=None
)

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
# Query-string / form parameter names that carry a secret without matching _SENSITIVE_KEY
# (OAuth authorization codes and state, API keys, signatures). Used by tracing's URL redaction.
_SENSITIVE_PARAMS = frozenset({"code", "key", "sig", "signature", "state", "jwt", "auth", "otp", "assertion", "credential", "credentials"})

try:  # opentelemetry-api is a dependency; the guard only keeps logging alive without it
    from opentelemetry.trace import get_current_span as _otel_current_span
except ImportError:  # pragma: no cover
    _otel_current_span = None

# Attributes every LogRecord has; anything else on a record came from ``extra=``.
_RESERVED = set(vars(logging.LogRecord("", 0, "", 0, "", (), None))) | {"message", "asctime", "taskName"}


# URL path prefixes whose next segment is a secret (the Strava webhook callback secret,
# the Garmin lifecycle and data webhook path tokens). Checked in order and the first hit
# wins, so the generic Garmin data marker comes after the lifecycle ones.
SECRET_PATH_MARKERS = (
    "/sync/strava/webhook/",
    "/sync/garmin/webhook/deregistrations/",
    "/sync/garmin/webhook/user-permissions/",
    "/sync/garmin/webhook/",
)
# Fixed route segments after the generic Garmin marker that are not secrets (a lifecycle
# path without its token is left readable rather than redacted as the data token).
_GARMIN_DATA_MARKER = "/sync/garmin/webhook/"
_GARMIN_NON_SECRET_SEGMENTS = frozenset({"deregistrations", "user-permissions"})


def redact_secret_path(path: str) -> str:
    """``path`` (or a URL) with the secret segment after a SECRET_PATH_MARKERS prefix
    replaced by ``REDACTED``; anything after that segment (a query string) is kept."""
    if not path or not isinstance(path, str):
        return path
    for marker in SECRET_PATH_MARKERS:
        idx = path.find(marker)
        if idx == -1:
            continue
        start = idx + len(marker)
        end = len(path)
        for sep in ("/", "?", "#"):
            pos = path.find(sep, start)
            if pos != -1:
                end = min(end, pos)
        segment = path[start:end]
        if not segment or segment == "REDACTED":
            return path
        if marker == _GARMIN_DATA_MARKER and segment in _GARMIN_NON_SECRET_SEGMENTS:
            return path
        return path[:start] + "REDACTED" + path[end:]
    return path


def is_sensitive_key(name: str) -> bool:
    """True for a field / parameter name whose value must never be logged or traced."""
    return bool(_SENSITIVE_KEY.search(name)) or name.lower() in _SENSITIVE_PARAMS


def get_context() -> dict[str, Any]:
    """The current context dict (a copy)."""
    return dict(_context.get() or {})


def bind(**fields: Any) -> None:
    """Add fields to the current request/job context in place (e.g. athlete_id after auth)."""
    if fields.get("athlete_id") is not None:
        _tag_enduser(fields["athlete_id"])
    ctx = _context.get()
    if ctx is None:
        _context.set({k: v for k, v in fields.items() if v is not None})
        return
    for k, v in fields.items():
        if v is not None:
            ctx[k] = v


def _tag_enduser(athlete_id: Any) -> None:
    # Auth binds athlete_id here; the request's trace gets it as enduser.id.
    try:
        from app.core.tracing import set_enduser

        set_enduser(athlete_id)
    except Exception:  # expected: tracing must never break auth
        pass


@contextmanager
def log_context(**fields: Any) -> Iterator[dict[str, Any]]:
    """Run a block with extra context fields; nested blocks inherit the outer ones."""
    ctx = {**(_context.get() or {}), **{k: v for k, v in fields.items() if v is not None}}
    token = _context.set(ctx)
    try:
        yield ctx
    finally:
        _context.reset(token)


def context_with(**fields: Any) -> contextvars.Context:
    """A copy of the current context with extra fields, for asyncio.create_task(context=...)."""
    ctx = contextvars.copy_context()
    merged = {**(ctx.get(_context) or {}), **{k: v for k, v in fields.items() if v is not None}}
    ctx.run(_context.set, merged)
    return ctx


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


def trace_ids() -> tuple[str, str] | None:
    """(trace_id, span_id) of the current OpenTelemetry span as 32 / 16 hex chars, or None
    when no valid span is active (always the case with tracing off)."""
    if _otel_current_span is None:
        return None
    try:
        ctx = _otel_current_span().get_span_context()
    except Exception:  # expected: a tracing bug must never cost a log line
        return None
    if not ctx.is_valid:
        return None
    return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")


class ContextFilter(logging.Filter):
    """Copy the current context (and trace/span ids) onto each record, without overwriting
    explicit extras."""

    def filter(self, record: logging.LogRecord) -> bool:
        for k, v in (_context.get() or {}).items():
            if not hasattr(record, k):
                setattr(record, k, v)
        ids = trace_ids()
        if ids is not None and not hasattr(record, "trace_id"):
            record.trace_id, record.span_id = ids
        return True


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


_LEVEL_COLORS = {"DEBUG": "\033[36m", "INFO": "\033[32m", "WARNING": "\033[33m", "ERROR": "\033[31m", "CRITICAL": "\033[1;31m"}


class TextFormatter(logging.Formatter):
    """Readable dev output: time LEVEL logger message key=value..."""

    def __init__(self, use_colors: bool = False) -> None:
        super().__init__()
        self.use_colors = use_colors

    def format(self, record: logging.LogRecord) -> str:
        ts = datetime.fromtimestamp(record.created).strftime("%H:%M:%S")
        level = record.levelname
        if self.use_colors:
            level = f"{_LEVEL_COLORS.get(level, '')}{level:<7}\033[0m"
        else:
            level = f"{level:<7}"
        extras = " ".join(f"{k}={redact(v, k)}" for k, v in _extras(record).items())
        line = f"{ts} {level} {record.name}: {_message(record)}"
        if extras:
            line += f"  [{extras}]"
        if record.exc_info:
            line += "\n" + redact_text(self.formatException(record.exc_info))
        return line


def configure_logging(level: str | None = None, fmt: str | None = None) -> None:
    """Install one stdout handler on the root logger; uvicorn's loggers propagate to it."""
    from app.config import settings

    level = (level or settings.LOG_LEVEL or "INFO").upper()
    fmt = (fmt or settings.LOG_FORMAT or "").lower() or ("text" if settings.APP_ENV == "development" else "json")

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter(use_colors=sys.stdout.isatty()))
    handler.addFilter(ContextFilter())
    handler._astraphe = True  # type: ignore[attr-defined]

    root = logging.getLogger()
    for h in list(root.handlers):
        if getattr(h, "_astraphe", False) or isinstance(h, logging.StreamHandler) and not _is_pytest_handler(h):
            root.removeHandler(h)
    root.addHandler(handler)
    root.setLevel(level)

    # uvicorn's own handlers would print a second, unstructured copy.
    for name in ("uvicorn", "uvicorn.error"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
    # We write our own access line (with request_id/athlete_id) in RequestContextMiddleware.
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False
    access.disabled = True

    # warnings.warn() (DeprecationWarning etc.) writes to stderr directly; route it through
    # logging ("py.warnings") so it comes out as one JSON line instead of raw text.
    logging.captureWarnings(True)

    for noisy in ("httpx", "httpcore", "hpack", "urllib3", "google_genai", "websockets", "fitdecode"):
        logging.getLogger(noisy).setLevel(max(logging.WARNING, logging.getLevelName(level)))


def _is_pytest_handler(h: logging.Handler) -> bool:
    return type(h).__module__.startswith("_pytest")
