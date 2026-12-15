"""Structured performance logging for hot paths (streams, coach)."""

from __future__ import annotations

import json
import logging
import time
from contextlib import contextmanager
from typing import Any, Iterator

logger = logging.getLogger(__name__)


def payload_bytes(data: Any) -> int:
    try:
        return len(json.dumps(data, default=str).encode("utf-8"))
    except Exception:  # expected: unserializable payloads just report 0 bytes
        return 0


@contextmanager
def perf_span(name: str, **fields: Any) -> Iterator[dict[str, Any]]:
    """Log duration_ms and optional fields on exit, as structured fields."""
    start = time.perf_counter()
    extra = dict(fields)
    try:
        yield extra
    finally:
        extra["duration_ms"] = round((time.perf_counter() - start) * 1000, 1)
        # "[perf] <name>" stays in the message so existing greps still match; the fields
        # go on the record as perf_* (prefixed so they can't clash with LogRecord
        # attributes such as "name").
        logger.info(
            "[perf] %s duration_ms=%s",
            name,
            extra["duration_ms"],
            extra={"perf": name, **{f"perf_{k}": v for k, v in extra.items()}},
        )
