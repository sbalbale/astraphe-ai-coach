"""
Direct-identifier scrub for text that leaves our servers for an AI model or a search engine.

This is data minimization, not anonymization: the scrubbed text still carries the athlete's
training and health details (by design, the coach needs them), and enough context may remain
to point at a person. What it removes are the direct identifiers a model never needs:

  email addresses          -> [email]
  US phone numbers         -> [phone]
  the athlete's own names  -> [athlete]
  GPS coordinates          -> [location]
  street addresses         -> [address]
  URLs with a query string, credentials or a token-like path -> https://host/[link]

The rules are conservative so coaching data survives: paces (4:05/km), heart rates, ranges
(120-140 bpm), durations, dates, times, UUIDs, activity ids and epoch timestamps don't match.

Used at the LLM provider boundary (llm_provider._MeteredModels, memory.embed_texts) and for
web-search queries (coach_tools.handle_web_search). The athlete's names come from
current_athlete_names(): an explicit use_athlete_names() block, else the athlete_id that auth
or the background job already bound in the log context, looked up once per athlete and cached.
"""
from __future__ import annotations

import contextvars
import functools
import inspect
import logging
import re
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)

EMAIL = "[email]"
PHONE = "[phone]"
ATHLETE = "[athlete]"
LOCATION = "[location]"
ADDRESS = "[address]"
LINK = "[link]"

_URL_RE = re.compile(r"\b(https?)://([^\s/?#<>\"'\\]+)([/?#][^\s<>\"'\\]*)?", re.IGNORECASE)
# Punctuation that ends a sentence, not the URL.
_URL_TRAILING = ".,;:!?)]}'\""
_EMAIL_RE = re.compile(
    r"(?<![\w.+%-])[\w.+%-]{1,64}@[A-Za-z0-9-]{1,63}(?:\.[A-Za-z0-9-]{1,63})*\.[A-Za-z]{2,24}\b"
)
_SEP = r"[ .-]"
_AREA = r"[2-9]\d{2}"  # NANP: area codes and exchanges never start with 0 or 1
# US numbers only. Without a +1 prefix or an (area code) the groups need matching "-" or "."
# separators, so a bare 10-digit run (an epoch timestamp, an activity id) or "400 800 1200"
# (an interval ladder) is never taken for a phone number.
_PHONE_RE = re.compile(
    r"(?<![\w+/.-])(?:"
    rf"\+1{_SEP}?(?:\({_AREA}\)|{_AREA}){_SEP}?{_AREA}{_SEP}?\d{{4}}"
    rf"|(?:1{_SEP})?\({_AREA}\){_SEP}?{_AREA}[.-]\d{{4}}"
    rf"|(?:1[.-])?{_AREA}([.-]){_AREA}\1\d{{4}}"
    r")(?![\w:-])"
)
# "call 617 555 0199": space-separated groups only right after a phone word.
_PHONE_SPACED_RE = re.compile(
    r"(?i)\b((?:phone|cell|mobile|tel|call|text)\w*(?:\W{1,3}(?:me|at|on|is|my|number|no))"
    rf"{{0,3}}\W{{1,3}})(?:1 )?{_AREA} {_AREA} \d{{4}}(?![\w-])"
)
# "42.36012, -71.05891" (4-8 decimals each, as GPS is written), with an optional degree sign.
# Not inside a longer list of numbers (a series of metrics), and never an unrounded float
# (45.333333333333336 has far more decimals than any coordinate).
_COORD_PAIR_RE = re.compile(
    r"(?<![\w.])(?<!,)(?<!,\s)([-+]?\d{1,2}\.\d{4,8})°?\s*,\s*([-+]?\d{1,3}\.\d{4,8})°?(?![\d.])(?!\s*,\s*[-+]?\d)"
)
# "42.3601° N, 71.0589° W" / "42.3601N 71.0589W"
_COORD_HEMI_RE = re.compile(
    r"(?<![\w.])\d{1,2}(?:\.\d+)?°?\s*[NS]\s*,?\s*\d{1,3}(?:\.\d+)?°?\s*[EW](?!\w)"
)
# "lat: 42.36012", "lng=-71.0589", "longitude 71.05"
_COORD_LABELLED_RE = re.compile(
    r"(?i)\b(lat(?:itude)?|lng|lon(?:gitude)?)(\"?\s*[:=]?\s*)[-+]?\d{1,3}\.\d{2,}\b"
)
# A lone decimal with 6-8 places in coordinate range (10-180): GPS precision. Unrounded float
# metrics (an HRV average of 52.285714285714285) have more places and are left alone.
_COORD_LONE_RE = re.compile(r"(?<![\w.])[-+]?(1[0-7]\d|[1-9]\d)\.\d{6,8}(?![\d.])")
# Way, Trail, Place, Square and Circle are left out on purpose: workout and route names use
# them ("4 Strides Each Way", "5 Mile Trail").
_STREET_SUFFIX = (
    r"(?:Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Drive|Dr|Lane|Ln|Court|Ct|"
    r"Terrace|Ter|Parkway|Pkwy|Highway|Hwy)"
)
# "123 Main St", "45 N. Elm Avenue Apt 4", "9 5th Ave". Street-name words must be capitalised.
_ADDRESS_RE = re.compile(
    r"\b\d{1,6}\s+(?:[NSEW]\.?\s+)?"
    r"(?:(?:\d{1,3}(?:st|nd|rd|th)|[A-Z][a-z]+)\.?\s+){1,4}"
    rf"{_STREET_SUFFIX}\b\.?"
    r"(?:,?\s+(?:Apt|Unit|Suite|Ste|#)\.?\s*\w{1,6}\b)?"
)

# Name parts that are also common English words: matched only when capitalised ("May" the
# name, not "in may"), so "Will May" doesn't strip "will" and "may" from every sentence.
_COMMON_WORDS = frozenset(
    "will may june april august mark bill rose grace hope joy faith rich frank dawn sky lane "
    "page wade chase hunter summer autumn winter art guy hall long love king young white black "
    "brown green gray grey ray sun star max miles pace hill park ford price cash case drew gene "
    "glen jack kit reed ruby sage ward wolf bell bird field stone wood brook cliff dean "
    # training vocabulary, in case a display name is a nickname ("Tempo Tom", "Iron Mike")
    "tempo base rest easy iron speed power zone sprint recovery interval intervals race ride "
    "swim bike run runner coach fartlek marathon threshold steady strong fast slow lift core "
    "track trail road miler climb".split()
)


_TOKENISH_RE = re.compile(r"[A-Za-z0-9_\-.~%]{24,}")


def _clean_url(m: re.Match[str]) -> str:
    """Keep the host; drop path and query when the URL carries a query string, credentials, a
    fragment with parameters or a token-like path segment. Plain page links stay usable."""
    scheme, host, rest = m.group(1), m.group(2), m.group(3) or ""
    trail = ""
    while rest and rest[-1] in _URL_TRAILING:
        trail, rest = rest[-1] + trail, rest[:-1]
    creds = "@" in host
    host = host.rsplit("@", 1)[-1]  # drop any user:password@
    path, _, frag = rest.partition("#")
    risky = creds or "?" in path or "=" in frag or any(_TOKENISH_RE.fullmatch(seg) for seg in path.split("/") if seg)
    if not risky:
        return f"{scheme}://{host}{rest}{trail}"
    if not rest.strip("/"):
        return f"{scheme}://{host}{trail}"
    return f"{scheme}://{host}/{LINK}{trail}"


def _coord_pair(m: re.Match[str]) -> str:
    try:
        lat, lon = float(m.group(1)), float(m.group(2))
    except ValueError:  # pragma: no cover - the regex only matches numbers
        return m.group(0)
    # Both under 2 reads like a pair of ratios (IF, VI), not a place.
    return LOCATION if abs(lat) <= 90 and abs(lon) <= 180 and max(abs(lat), abs(lon)) >= 2 else m.group(0)


def name_terms(names: Iterable[str | None]) -> tuple[str, ...]:
    """The full names plus each of their words of 3+ letters, longest first."""
    terms: set[str] = set()
    for name in names:
        if not isinstance(name, str):
            continue
        name = " ".join(name.split())
        if len(name) < 2:
            continue
        terms.add(name)
        terms.update(w for w in re.split(r"[^\w'-]+", name) if len(w) >= 3 and not w.isdigit())
    return tuple(sorted(terms, key=lambda t: (-len(t), t)))


def _name_pattern(terms: tuple[str, ...]) -> re.Pattern[str] | None:
    alts: list[str] = []
    for term in terms:
        esc = re.escape(term)
        if " " in term or term.lower() not in _COMMON_WORDS:
            alts.append(f"(?i:{esc})")
        else:
            # Common word: only "May" / "MAY", never "may".
            alts.append(f"(?:{re.escape(term[:1].upper() + term[1:].lower())}|{re.escape(term.upper())})")
    if not alts:
        return None
    return re.compile(rf"(?<!\w)(?:{'|'.join(alts)})(?!\w)")


_pattern_cache: dict[tuple[str, ...], re.Pattern[str] | None] = {}


def _cached_name_pattern(terms: tuple[str, ...]) -> re.Pattern[str] | None:
    pat = _pattern_cache.get(terms, False)
    if pat is False:
        if len(_pattern_cache) > 2048:
            _pattern_cache.clear()
        pat = _pattern_cache[terms] = _name_pattern(terms)
    return pat  # type: ignore[return-value]


def scrub_text(text: str, names: Iterable[str | None] = (), *, placeholders: bool = True) -> str:
    """`text` with direct identifiers replaced by placeholders (or removed, placeholders=False,
    for search queries). Non-strings come back unchanged."""
    return _scrub(text, name_terms(names), placeholders=placeholders)


def _scrub(text: Any, terms: tuple[str, ...], *, placeholders: bool = True) -> Any:
    if not isinstance(text, str) or not text:
        return text
    if placeholders:
        def tag(t: str) -> str:
            return t
        url, pair = _clean_url, _coord_pair
    else:
        def tag(t: str) -> str:
            return " "
        url = lambda m: " "  # noqa: E731
        pair = lambda m: " " if _coord_pair(m) == LOCATION else m.group(0)  # noqa: E731
    out = _URL_RE.sub(url, text)
    out = _EMAIL_RE.sub(tag(EMAIL), out)
    out = _COORD_PAIR_RE.sub(pair, out)
    out = _COORD_HEMI_RE.sub(tag(LOCATION), out)
    out = _COORD_LABELLED_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}{LOCATION}" if placeholders else " ", out)
    out = _COORD_LONE_RE.sub(tag(LOCATION), out)
    out = _PHONE_RE.sub(tag(PHONE), out)
    out = _PHONE_SPACED_RE.sub(lambda m: f"{m.group(1)}{PHONE}" if placeholders else " ", out)
    out = _ADDRESS_RE.sub(tag(ADDRESS), out)
    pat = _cached_name_pattern(terms) if terms else None
    if pat is not None:
        out = pat.sub(tag(ATHLETE), out)
    if not placeholders:
        out = re.sub(r"\s+", " ", out).strip()
    return out


_COORD_KEY_RE = re.compile(r"(?i)^(?:start_|end_)?(?:lat|lng|lon|latitude|longitude|latlng|lat_lng|coordinates)$")


def scrub_value(value: Any, names: Iterable[str | None] = ()) -> Any:
    """A copy of a JSON-like value (a tool result) with every string scrubbed. Keys are kept;
    values under coordinate keys (lat, lng, start_latlng...) become [location]. Numbers and
    other scalars are left alone."""
    return scrub_value_terms(value, name_terms(names))


def scrub_value_terms(value: Any, terms: tuple[str, ...]) -> Any:
    """scrub_value with name terms already built by name_terms()."""
    return _scrub_value(value, terms)


def _scrub_value(value: Any, terms: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return _scrub(value, terms)
    if isinstance(value, dict):
        return {
            k: (LOCATION if isinstance(k, str) and _COORD_KEY_RE.match(k) and value[k] not in (None, "", [])
                else _scrub_value(v, terms))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_scrub_value(v, terms) for v in value]
    return value


# ---------------------------------------------------------------------------
# Whose names: explicit block, else the athlete bound in the log context
# ---------------------------------------------------------------------------

_explicit_names: contextvars.ContextVar[tuple[str, ...] | None] = contextvars.ContextVar(
    "astraphe_scrub_names", default=None
)

_scoped_athlete: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "astraphe_scrub_athlete", default=None
)

_NAME_TTL_SEC = 600.0
_NAME_FAIL_TTL_SEC = 60.0
_name_cache: dict[str, tuple[tuple[str, ...], float]] = {}
_name_lock = threading.Lock()


@contextmanager
def use_athlete_names(names: Iterable[str | None]) -> Iterator[None]:
    """Scrub these names (instead of looking up the bound athlete's) inside the block."""
    token = _explicit_names.set(name_terms(names))
    try:
        yield
    finally:
        _explicit_names.reset(token)


@contextmanager
def for_athlete(athlete_id: str | None) -> Iterator[None]:
    """Scrub this athlete's names inside the block (looked up lazily, on the first model call),
    for work that may run without athlete_id in the log context (background jobs)."""
    token = _scoped_athlete.set(str(athlete_id) if athlete_id else None)
    try:
        yield
    finally:
        _scoped_athlete.reset(token)


def scoped_to_athlete(fn: Any) -> Any:
    """Decorator: run `fn` inside for_athlete(<its athlete_id argument>). Sync or async."""
    sig = inspect.signature(fn)

    def _athlete(args: tuple, kwargs: dict) -> Any:
        try:
            return sig.bind_partial(*args, **kwargs).arguments.get("athlete_id")
        except TypeError:
            return None

    if inspect.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def async_wrapper(*args: Any, **kwargs: Any) -> Any:
            with for_athlete(_athlete(args, kwargs)):
                return await fn(*args, **kwargs)
        return async_wrapper

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        with for_athlete(_athlete(args, kwargs)):
            return fn(*args, **kwargs)
    return wrapper


def forget_athlete(athlete_id: str | None) -> None:
    """Drop a cached name lookup (after the athlete renames themselves)."""
    if athlete_id:
        with _name_lock:
            _name_cache.pop(str(athlete_id), None)


def _lookup_names(athlete_id: str) -> tuple[str, ...]:
    from app.dependencies import get_admin_db  # local: avoid an import cycle

    res = get_admin_db().table("athletes").select("display_name").eq("id", athlete_id).limit(1).execute()
    rows = getattr(res, "data", None)
    row = rows[0] if isinstance(rows, list) and rows and isinstance(rows[0], dict) else {}
    return name_terms([row.get("display_name")])


def athlete_names(athlete_id: str | None) -> tuple[str, ...]:
    """Name terms of an athlete, from a per-process cache (one query per athlete per 10 min).
    A failed lookup, or no name on file yet, is cached for a minute: the other rules still apply."""
    if not athlete_id:
        return ()
    key = str(athlete_id)
    now = time.monotonic()
    hit = _name_cache.get(key)
    if hit is not None and hit[1] > now:
        return hit[0]
    try:
        terms = _lookup_names(key)
        ttl = _NAME_TTL_SEC if terms else _NAME_FAIL_TTL_SEC
    except Exception:  # noqa: BLE001 - best effort, never block a model call
        logger.warning("[identifier_scrub] athlete name lookup failed", exc_info=True)
        terms, ttl = (), _NAME_FAIL_TTL_SEC
    with _name_lock:
        if len(_name_cache) > 10_000:
            _name_cache.clear()
        _name_cache[key] = (terms, now + ttl)
    return terms


def current_athlete_names() -> tuple[str, ...]:
    explicit = _explicit_names.get()
    if explicit is not None:
        return explicit
    scoped = _scoped_athlete.get()
    if scoped:
        return athlete_names(scoped)
    from app.core.log_config import get_context

    return athlete_names(get_context().get("athlete_id"))


def scrub_enabled() -> bool:
    from app.config import settings

    return bool(getattr(settings, "LLM_SCRUB_IDENTIFIERS", True))


def scrub_text_terms(text: Any, terms: tuple[str, ...]) -> Any:
    """scrub_text with name terms already built by name_terms()."""
    return _scrub(text, terms)
