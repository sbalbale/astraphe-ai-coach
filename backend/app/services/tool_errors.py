"""What a failed tool call tells the model (and, through MCP, third-party clients).

Raw exception text from the database client, HTTP libraries or our own bugs can carry
SQL, table and column names, hostnames or other athletes' data. That text goes to the
server log with its traceback; the model gets a generic code. Errors our code raises on
purpose for the caller to read keep their message: ``ValueError`` (bad tool arguments,
e.g. "date must be YYYY-MM-DD"; not library subclasses that quote their input),
``HTTPException``/``PremiumRequestError`` detail (rate limits, "database temporarily
unavailable, please retry") and the Gemini RPM "retry in Ns" error.
"""
from __future__ import annotations

import json
from typing import Any

import pydantic
from fastapi import HTTPException

GENERIC_MESSAGE = "The tool failed on the server. Nothing more is known; try again or continue without it."


# ValueError subclasses raised by libraries, whose text quotes the input they choked on
# (a DB row, an upstream payload): not ours, so not passed on.
_LIBRARY_VALUE_ERRORS: tuple[type[BaseException], ...] = (UnicodeError, json.JSONDecodeError, pydantic.ValidationError)


def safe_error_message(exc: BaseException) -> str | None:
    """The exception's message if it is meant for the caller, else None."""
    from app.services.gemini_quota import GeminiQuotaExceededError
    from app.services.premium_requests import PremiumRequestError

    if isinstance(exc, (HTTPException, PremiumRequestError)):
        detail = exc.detail
        return detail if isinstance(detail, str) and detail else None
    if isinstance(exc, GeminiQuotaExceededError) or (
        isinstance(exc, ValueError) and not isinstance(exc, _LIBRARY_VALUE_ERRORS)
    ):
        msg = str(exc)
        return msg[:300] if msg else None
    return None


def tool_error(exc: BaseException, code: str = "tool_failed") -> dict[str, Any]:
    """A tool result for a failed call. Log the exception (with exc_info) before calling."""
    msg = safe_error_message(exc)
    if msg is not None:
        return {"error": msg}
    return {"error": code, "message": GENERIC_MESSAGE}
