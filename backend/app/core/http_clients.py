"""Shared, lazily created ``httpx.AsyncClient`` instances for outbound provider calls.

Building an ``httpx.AsyncClient`` loads the CA bundle (~150 ms) and every new client
starts with an empty pool, so each call paid a fresh TCP + TLS handshake. Providers
(Strava, WHOOP) now reuse one client per provider *per running event loop*: an
``AsyncClient``'s pool is bound to the loop it first ran on, and tests / the
``asyncio.to_thread(asyncio.run(...))`` paths run other loops.

Rules for callers (these keep the shared client behavior-identical to the old
per-call clients):

- Pass ``timeout=``, ``headers=``, ``params=`` / ``data=`` per request. Never set
  headers, auth, base_url or cookies on the shared client itself.
- The shared client never stores cookies (a per-call client threw them away), so one
  user's ``Set-Cookie`` can never ride along on another user's request.
- ``follow_redirects`` stays at httpx's default (False), as before.
"""

from __future__ import annotations

import asyncio
import http.cookiejar
import logging
import ssl
import threading
import weakref

import httpx

logger = logging.getLogger(__name__)


class _NoCookiesPolicy(http.cookiejar.DefaultCookiePolicy):
    """Never store a response cookie. Only ``set_ok`` matters: httpx copies the jar
    into a default-policy jar when building each request, so ``return_ok`` would never
    be consulted; with nothing stored there is nothing to send."""

    def set_ok(self, cookie, request):  # noqa: D401 - cookiejar API
        return False


_lock = threading.Lock()
# (name, id(loop)) -> (weakref to loop, client). The weakref guards against id reuse.
_clients: dict[tuple[str, int], tuple[weakref.ref, httpx.AsyncClient]] = {}
# id(loop) -> (weakref to loop, closer async generator). Strong refs: the loop only
# tracks async generators weakly.
_closers: dict[int, tuple[weakref.ref, object]] = {}
# The old per-call clients had no shared cap; keep it that way so a burst never waits
# on (or fails with PoolTimeout for) a free pooled connection.
_LIMITS = httpx.Limits(max_connections=None, max_keepalive_connections=20)
_ssl_context: ssl.SSLContext | None = None


def _shared_ssl_context() -> ssl.SSLContext:
    """One SSL context (CA bundle parsed once) for every client on every loop."""
    global _ssl_context
    if _ssl_context is None:
        _ssl_context = httpx.create_ssl_context()
    return _ssl_context


def _prune_locked() -> None:
    """Drop clients whose loop is gone or closed; their sockets die with the loop."""
    for key, (loop_ref, client) in list(_clients.items()):
        loop = loop_ref()
        if loop is None or loop.is_closed() or client.is_closed:
            del _clients[key]
    for lid, (loop_ref, _) in list(_closers.items()):
        loop = loop_ref()
        if loop is None or loop.is_closed():
            del _closers[lid]


async def _close_at_loop_shutdown():
    """Parked on each loop that has shared clients. ``asyncio.run`` (and uvicorn,
    pytest-asyncio) call ``loop.shutdown_asyncgens()`` before closing the loop, which
    runs this ``finally`` and closes that loop's clients, so the short-lived loops of
    ``asyncio.run`` in worker threads never leave keep-alive sockets open."""
    try:
        yield
    finally:
        loop = asyncio.get_running_loop()
        with _lock:
            entry = _closers.get(id(loop))
            if entry is not None and entry[0]() is loop:
                del _closers[id(loop)]
        await aclose_shared_clients()


def _ensure_closer_locked(loop: asyncio.AbstractEventLoop) -> None:
    entry = _closers.get(id(loop))
    if entry is not None and entry[0]() is loop:
        return
    agen = _close_at_loop_shutdown()
    _closers[id(loop)] = (weakref.ref(loop), agen)
    # Start it (so the loop registers it) and leave it parked at its ``yield``.
    loop.create_task(agen.__anext__())


def get_shared_async_client(name: str) -> httpx.AsyncClient:
    """The shared client for ``name`` on the running event loop (created on first use)."""
    loop = asyncio.get_running_loop()
    key = (name, id(loop))
    with _lock:
        entry = _clients.get(key)
        if entry is not None:
            loop_ref, client = entry
            if loop_ref() is loop and not client.is_closed:
                return client
        _prune_locked()
        client = httpx.AsyncClient(
            verify=_shared_ssl_context(),
            cookies=http.cookiejar.CookieJar(policy=_NoCookiesPolicy()),
            limits=_LIMITS,
        )
        _clients[key] = (weakref.ref(loop), client)
        _ensure_closer_locked(loop)
        return client


async def aclose_shared_clients() -> None:
    """Close the shared clients of the running loop (call from app shutdown)."""
    loop = asyncio.get_running_loop()
    with _lock:
        mine = [
            (key, client)
            for key, (loop_ref, client) in _clients.items()
            if loop_ref() is loop
        ]
        for key, _ in mine:
            del _clients[key]
        # Keep this loop's parked closer: dropping it would let its GC finalizer run
        # the ``finally`` later on this live loop and close the clients created since.
        # It removes its own entry when the loop really shuts down.
        _prune_locked()
    for key, client in mine:
        try:
            await client.aclose()
        except Exception:  # noqa: BLE001 - shutdown must not fail on a bad socket
            logger.warning("[http_clients] failed closing client %s", key[0], exc_info=True)
