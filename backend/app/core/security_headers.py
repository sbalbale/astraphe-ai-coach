"""Security response headers, shared by SecurityHeadersMiddleware (app/main.py) and any
middleware that answers outside it (app/core/body_limit.py's 413)."""

SECURITY_HEADERS: dict[str, str] = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Strict-Transport-Security": "max-age=31536000; includeSubDomains",
    "Referrer-Policy": "strict-origin-when-cross-origin",
}
