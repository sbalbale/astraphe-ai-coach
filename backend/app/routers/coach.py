from fastapi import APIRouter, HTTPException, Depends, UploadFile, BackgroundTasks, Request, Path as PathParam, Query
from fastapi.responses import StreamingResponse
from pathlib import Path
from pydantic import BaseModel, Field, field_validator
from typing import Any, Literal, Optional, List
from uuid import UUID
import asyncio
import json
import logging
from datetime import date, datetime, timezone

from app.services.ai_coach import (
    MAX_IMAGE_URL_LENGTH,
    MAX_IMAGES_PER_MESSAGE,
    build_initialization_message,
    parse_coach_upload_url,
    generate_coach_conversation_title,
    get_coach_response,
    _load_conversation_history,
    _strip_internal_reasoning,
)
from app.services.gemini_quota import GeminiQuotaExceededError
from app.services.memory import extract_and_save_memories
from app.services import coach_guard, coach_progress
from app.dependencies import (
    action_rate_limit,
    require_ai_consents,
    get_admin_db,
    get_current_athlete,
    get_user_config,
    get_user_db,
    require_ai_rate_limit,
    UserConfig,
)

_ALLOWED_DOC_EXTENSIONS = {".pdf", ".csv", ".xlsx", ".docx"}
# Text kept per attached document (parsers stop at the same size), and documents per message.
_MAX_DOC_CHARS = 30000
_MAX_DOCS_PER_MESSAGE = 3
_MAX_DOC_BYTES = 10 * 1024 * 1024  # 10 MB
_stream_bg_tasks: set[asyncio.Task] = set()

from app.services.background import spawn
from app.core.executors import run_llm_blocking

logger = logging.getLogger(__name__)


async def _run_memory_extraction(
    athlete_id: str,
    conversation_excerpt: list[dict],
    db,
    model_name: str | None,
) -> None:
    await run_llm_blocking(extract_and_save_memories, athlete_id, conversation_excerpt, db, model_name)


async def _run_conversation_title(
    db,
    athlete_id: str,
    conversation_id: str,
    model_name: str | None,
) -> None:
    try:
        new_title = await run_llm_blocking(
            generate_coach_conversation_title,
            db,
            athlete_id,
            conversation_id,
            model_name,
        )
        await asyncio.to_thread(_force_set_conversation_title, db, athlete_id, conversation_id, new_title)
    except Exception:
        logger.warning("[coach.title] title generation failed", extra={"conversation_id": conversation_id}, exc_info=True)


class ChatDocument(BaseModel):
    """A document the client parsed via /upload-document and attaches to a message."""
    name: str
    content: str

    @field_validator("name")
    @classmethod
    def clean_name(cls, v: str) -> str:
        return (v or "document").strip()[:200] or "document"

    @field_validator("content")
    @classmethod
    def cap_content(cls, v: str) -> str:
        return (v or "")[:_MAX_DOC_CHARS]


class ChatMessage(BaseModel):
    conversation_id: Optional[str] = None
    message: str
    recent_tss: Optional[float] = 0.0
    image_urls: Optional[List[str]] = None
    documents: Optional[List[ChatDocument]] = None
    # Legacy: text only, no file names.
    document_contents: Optional[List[str]] = None
    timezone_offset_min: Optional[int] = None

    @field_validator("message")
    @classmethod
    def validate_message_length(cls, v: str) -> str:
        if len(v) > 8000:
            raise ValueError("Message too long (max 8000 characters)")
        return v

    @field_validator("image_urls")
    @classmethod
    def validate_image_urls(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        """Photos must be our own coach-uploads storage URLs (https, our host, a plain
        coach/<uid>/... path): they're stored, shown in the chat and sent to the model."""
        if v is None:
            return v
        if len(v) > MAX_IMAGES_PER_MESSAGE:
            raise ValueError(f"Attach up to {MAX_IMAGES_PER_MESSAGE} photos per message")
        for url in v:
            if not isinstance(url, str) or len(url) > MAX_IMAGE_URL_LENGTH or parse_coach_upload_url(url) is None:
                raise ValueError("Photo link isn't valid. Attach the photo again.")
        return v

    @field_validator("document_contents")
    @classmethod
    def validate_document_contents(cls, v: Optional[List[str]]) -> Optional[List[str]]:
        if v is None:
            return v
        if len(v) > _MAX_DOCS_PER_MESSAGE:
            raise ValueError("Max 3 documents per message")
        return [c[:_MAX_DOC_CHARS] for c in v]

    @field_validator("documents")
    @classmethod
    def validate_documents(cls, v: Optional[List["ChatDocument"]]) -> Optional[List["ChatDocument"]]:
        if v is not None and len(v) > _MAX_DOCS_PER_MESSAGE:
            raise ValueError("Max 3 documents per message")
        return v

    @field_validator("timezone_offset_min")
    @classmethod
    def validate_timezone_offset_min(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return v
        return max(-14 * 60, min(14 * 60, int(v)))


def _message_documents(payload: "ChatMessage") -> list[dict]:
    """Attached documents as [{name, kind, content}] (new `documents` plus legacy `document_contents`)."""
    docs: list[dict] = []
    for d in payload.documents or []:
        if d.content.strip():
            docs.append({"name": d.name, "kind": Path(d.name).suffix.lower().lstrip(".") or "file", "content": d.content})
    for i, content in enumerate(payload.document_contents or [], 1):
        if (content or "").strip():
            docs.append({"name": f"Document {i}", "kind": "file", "content": content})
    return docs[:_MAX_DOCS_PER_MESSAGE]


def _message_with_documents(message: str, docs: list[dict]) -> str:
    """What the model sees for this turn: each document's text as a delimited data block, then
    the athlete's message. Document text can't fake the [ATHLETE MESSAGE] marker (see
    coach_guard.document_block), so the part after the last marker is what the athlete typed."""
    if not docs:
        return message
    parts = [coach_guard.document_block(d["name"], d["content"]) for d in docs]
    return "\n\n".join(parts) + "\n\n" + coach_guard.ATHLETE_MESSAGE_MARKER + "\n" + message


class InitializeCoachRequest(BaseModel):
    timezone_offset_min: Optional[int] = None

    @field_validator("timezone_offset_min")
    @classmethod
    def validate_timezone_offset_min(cls, v: Optional[int]) -> Optional[int]:
        if v is None:
            return v
        return max(-14 * 60, min(14 * 60, int(v)))

class CreateConversation(BaseModel):
    title: Optional[str] = None

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

def _generate_conversation_title(message: str | None, image_urls: Optional[List[str]] = None) -> str:
    base = (message or "").strip()
    if not base and image_urls:
        return "Images"
    if not base:
        return "New chat"
    base = " ".join(base.replace("\n", " ").split())
    words = base.split(" ")
    title = " ".join(words[:8])
    if len(words) > 8:
        title += "…"
    return title[:60]

# A malformed id is a 422 here, not a 500 from Postgres.
_UUID_PATTERN = r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"


def _require_own_conversation(db, athlete_id: str, conversation_id: Optional[str]) -> None:
    """
    404 unless the conversation belongs to this athlete. RLS on coach_messages only
    checks athlete_id, so without this a user could attach messages to someone else's
    conversation id (and the FK error would reveal whether an id exists).
    """
    if not conversation_id:
        return
    try:
        UUID(str(conversation_id))
    except ValueError:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    res = (
        db.table("coach_conversations")
        .select("id")
        .eq("id", conversation_id)
        .eq("athlete_id", athlete_id)
        .limit(1)
        .execute()
    )
    if not (getattr(res, "data", None) or []):
        raise HTTPException(status_code=404, detail="Conversation not found")


def _require_own_images(image_urls: Optional[List[str]], user_id: str) -> None:
    """422 unless every photo is in the caller's own coach-uploads/coach/<uid>/ folder."""
    for url in image_urls or []:
        if parse_coach_upload_url(url, owner_uid=user_id) is None:
            raise HTTPException(status_code=422, detail="Photo link isn't valid. Attach the photo again.")


def _create_conversation(db, athlete_id: str, title: Optional[str]) -> str:
    res = db.table("coach_conversations").insert({
        "athlete_id": athlete_id,
        "title": title,
        "updated_at": _now_iso(),
    }).execute()
    if not res.data:
        raise RuntimeError("Failed to create conversation")
    return res.data[0]["id"]

def _touch_conversation(db, athlete_id: str, conversation_id: str, read: bool = False):
    update: dict[str, Any] = {"updated_at": _now_iso()}
    if read:
        update["unread"] = False  # the athlete replied, so they've seen it
    db.table("coach_conversations").update(update).eq("id", conversation_id).eq("athlete_id", athlete_id).execute()

def _maybe_set_conversation_title(db, athlete_id: str, conversation_id: str, title: str):
    try:
        res = (
            db.table("coach_conversations")
            .select("title")
            .eq("id", conversation_id)
            .eq("athlete_id", athlete_id)
            .maybe_single()
            .execute()
        )
        current = (res.data or {}).get("title") if res else None
        if current and str(current).strip():
            return
    except Exception:
        logger.warning("[coach.title] title read failed", extra={"conversation_id": conversation_id}, exc_info=True)
        return
    try:
        db.table("coach_conversations").update({"title": title, "updated_at": _now_iso()}).eq("id", conversation_id).eq("athlete_id", athlete_id).execute()
    except Exception:
        logger.warning("[coach.title] title write failed", extra={"conversation_id": conversation_id}, exc_info=True)
        return

def _force_set_conversation_title(db, athlete_id: str, conversation_id: str, title: str):
    t = (title or "").strip()[:80]
    if not t:
        return
    try:
        db.table("coach_conversations").update({"title": t, "updated_at": _now_iso()}).eq("id", conversation_id).eq("athlete_id", athlete_id).execute()
    except Exception:
        logger.warning("[coach.title] title write failed", extra={"conversation_id": conversation_id}, exc_info=True)
        return

def _ai_message_writer(db):
    """
    Client for coach/system turns: the service role. User sessions will only be
    allowed to insert role='user', so nobody can plant fake coach or system turns in
    their own prompt history. (Audit X-L9; the RLS check is a post-deploy migration.)
    """
    from app.dependencies import get_admin_db

    return get_admin_db()


def _insert_message(
    db,
    athlete_id: str,
    conversation_id: str,
    role: str,
    content: str,
    image_urls: Optional[List[str]] = None,
    documents: Optional[list[dict]] = None,
):
    writer = db if role == "user" else _ai_message_writer(db)
    row = {
        "athlete_id": athlete_id,
        "conversation_id": conversation_id,
        "role": role,
        "content": content,
        "image_urls": image_urls or [],
    }
    if documents:
        # Kept with the message so later turns (and the chat after a reload) still have them.
        row["attachments"] = documents
    writer.table("coach_messages").insert(row).execute()
    if role == "user":
        title_seed = content if (content or "").strip() or not documents else documents[0]["name"]
        _maybe_set_conversation_title(db, athlete_id, conversation_id, _generate_conversation_title(title_seed, image_urls=image_urls))
    _touch_conversation(db, athlete_id, conversation_id, read=(role == "user"))


def _start_user_turn(
    db,
    athlete_id: str,
    conversation_id: Optional[str],
    message: str,
    image_urls: Optional[List[str]],
    documents: Optional[list[dict]],
) -> str:
    """Ownership check, conversation create (when new) and the user's message insert: the
    blocking DB round trips before a send's reply, run together in one worker thread so
    the event loop never waits on them. Returns the conversation id."""
    _require_own_conversation(db, athlete_id, conversation_id)
    cid = conversation_id or _create_conversation(db, athlete_id, title=None)
    _insert_message(db, athlete_id, cid, role="user", content=message, image_urls=image_urls, documents=documents)
    return cid


async def _send_reply_push(db, athlete_id: str, conversation_id: str, coach_reply: str) -> None:
    """The "coach replied" push, off the event loop (token lookup, FCM / web push calls)."""
    from app.services.push import send_push_to_athlete_async
    from app.services.text_format import notification_preview

    await send_push_to_athlete_async(
        athlete_id=athlete_id,
        title="Astraphe AI Coach",
        body=notification_preview(coach_reply or ""),
        db=db,
        data={"url": f"/chat?conversation={conversation_id}", "conversation_id": conversation_id, "type": "reply"},
        notification_type="reply",
    )

from app.services.tiers import has_premium_access

router = APIRouter(prefix="/v1/coach", tags=["AI Coach"])

def _require_premium(config: UserConfig):
    """Creating chats, sending messages and editing memories need Premium (or a trial).
    Reading and deleting what's already stored never does: that's the person's own data
    (access and deletion rights), so a lapsed subscription or a withdrawn AI consent
    doesn't lock them out of it."""
    if not has_premium_access(config.tier):
        raise HTTPException(status_code=403, detail="Premium membership required for AI Coach.")


_CONVERSATION_LIST = 50
# Read a few more than are listed: empty ones are dropped after the query.
_CONVERSATION_SCAN = 80


@router.get("/conversations")
def list_conversations(
    offset: int = Query(0, ge=0),
    limit: int = Query(_CONVERSATION_LIST, ge=1, le=200),
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db),
):
    """
    The athlete's chats, newest first. Not Premium-gated: reading your own data.
    `next_offset` is where the next page starts (null on the last page); Privacy →
    Coach chats pages through all of them with it.
    """
    scan = limit + (_CONVERSATION_SCAN - _CONVERSATION_LIST)
    query = (
        db.table("coach_conversations")
        .select("id,title,created_at,updated_at,started_by,trigger,context,unread,coach_messages(count)")
        .eq("athlete_id", athlete_id)
        .order("updated_at", desc=True)
        .order("id", desc=True)
    )
    query = query.range(offset, offset + scan - 1) if offset else query.limit(scan)
    rows = query.execute().data or []
    more = len(rows) == scan  # a full scan: there may be rows past it
    kept: list[dict] = []
    next_offset: Optional[int] = offset + len(rows) if more else None
    for i, r in enumerate(rows):
        kept.extend(_with_messages([r]))
        if len(kept) == limit:
            # The page is full here; whatever follows (in this scan or after it) is next.
            next_offset = offset + i + 1 if (more or i + 1 < len(rows)) else None
            break
    return {"status": "success", "conversations": kept, "next_offset": next_offset}




def _with_messages(rows: list[dict]) -> list[dict]:
    """Conversations that have at least one message. A chat is created before its first
    message is sent (to upload photos into it), so an abandoned attempt leaves an empty
    "New chat" behind; those stay out of the history. The count comes from the embedded
    `coach_messages(count)`; a row without it is kept."""
    out = []
    for r in rows:
        r = dict(r)
        embedded = r.pop("coach_messages", None)
        count = embedded[0].get("count") if isinstance(embedded, list) and embedded and isinstance(embedded[0], dict) else None
        if count is None or count > 0:
            out.append(r)
    return out


@router.post("/conversations/{conversation_id}/read")
def mark_conversation_read(
    conversation_id: str = PathParam(..., pattern=_UUID_PATTERN),
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db),
):
    """Clear the unread dot on a coach-started thread (the chat calls this when it opens one).

    Only rows still unread are touched: a free account can read its old chats, but RLS
    (premium_only's WITH CHECK) refuses its writes, so an already-read thread must not
    turn into a failed update. A refused write is logged, not surfaced."""
    try:
        (
            db.table("coach_conversations")
            .update({"unread": False})
            .eq("id", conversation_id)
            .eq("athlete_id", athlete_id)
            .eq("unread", True)
            .execute()
        )
    except Exception as e:
        if getattr(e, "code", None) != "42501":  # only RLS's "new row violates policy"
            raise
        logger.info("coach: mark-read refused by RLS (no Premium) conversation_id=%s", conversation_id)
    return {"status": "success"}


@router.get("/memories")
async def list_memories(
    memory_type: str | None = None,
    limit: int = 50,
    offset: int = Query(0, ge=0),
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db),
):
    """The coach's saved memories (no embeddings). Not Premium-gated: your own data."""
    from app.services.memory import list_coach_memories

    rows = await asyncio.to_thread(
        list_coach_memories,
        athlete_id,
        db=db,
        memory_type=memory_type,
        limit=limit,
        offset=offset,
        raise_errors=True,
    )
    return {"status": "success", "memories": rows}


class MemoryUpdatePayload(BaseModel):
    """PATCH /memories/{id}. memory_type matches coach_memories_memory_type_check."""

    content: Optional[str] = Field(None, max_length=2000)
    memory_type: Optional[Literal["note", "race"]] = None
    entity_key: Optional[str] = Field(None, max_length=200)
    event_date: Optional[date] = None

    @field_validator("content")
    @classmethod
    def _content_not_blank(cls, v: Optional[str]) -> str:
        # Explicit null is refused too: the column is NOT NULL.
        text = (v or "").strip()
        if not text:
            raise ValueError("content can't be empty")
        return text


# A content edit re-embeds the memory (a paid model call).
_memory_edit_limit = action_rate_limit("coach_memory_edit", 20, 60, "Too many memory edits. Try again in a minute.")


@router.patch("/memories/{memory_id}", dependencies=[Depends(_memory_edit_limit)])
async def update_memory(
    memory_id: UUID,
    payload: MemoryUpdatePayload,
    athlete_id: str = Depends(get_current_athlete),
    config: UserConfig = Depends(get_user_config),
    db = Depends(get_user_db),
):
    """
    Correct a memory. Not Premium-gated (correction right). Without Premium the new text
    is saved with its embedding cleared rather than re-embedded: the old vector must
    not keep matching the old text, and no model runs for an account without the coach.
    """
    update: dict = payload.model_dump(exclude_unset=True)
    if not update:
        raise HTTPException(status_code=400, detail="No fields provided")
    if update.get("event_date") is not None:
        update["event_date"] = update["event_date"].isoformat()
    if "content" in update:
        # Retrieval searches by embedding: the old one would keep matching the old text. With
        # the embedding endpoint unset or down the new text is saved with no embedding
        # (scripts/reembed_memories.py fills it in later), never with the stale one.
        from app.services.memory import _embedding_fields, _embedding_or_none

        embedding = (
            await asyncio.to_thread(_embedding_or_none, update["content"])
            if has_premium_access(config.tier)
            else None
        )
        update.update(_embedding_fields(embedding))
    update["updated_at"] = _now_iso()
    res = await asyncio.to_thread(
        db.table("coach_memories")
        .update(update)
        .eq("id", str(memory_id))
        .eq("athlete_id", athlete_id)
        .execute
    )
    row = (res.data or [None])[0] if res else None
    if row:
        row.pop("embedding", None)
    return {"status": "success", "memory": row}


@router.delete("/memories/{memory_id}")
async def delete_memory(
    memory_id: UUID,
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db),
):
    """Delete one memory. Not Premium- or consent-gated (deletion right)."""
    res = await asyncio.to_thread(
        db.table("coach_memories")
        .delete()
        .eq("id", str(memory_id))
        .eq("athlete_id", athlete_id)
        .execute
    )
    return {"status": "success", "deleted": len(res.data or []) if res else 0}

@router.post("/conversations", dependencies=[Depends(require_ai_consents)])
async def create_conversation(
    payload: CreateConversation,
    athlete_id: str = Depends(get_current_athlete),
    config: UserConfig = Depends(get_user_config),
    db = Depends(get_user_db),
):
    _require_premium(config)
    cid = await asyncio.to_thread(_create_conversation, db, athlete_id, payload.title)
    return {"status": "success", "conversation": {"id": cid, "title": payload.title}}

# The client only shows a chip per document (name + kind); the document text stays
# server-side. Selecting those two keys per slot through PostgREST JSON paths keeps the
# full text (up to _MAX_DOC_CHARS per document) out of the response from the database.
# (Every writer, _message_documents, stores a name; a slot with neither key reads as empty.)
_ATTACHMENT_CHIP_SELECT = ",".join(
    f"att{i}_name:attachments->{i}->>name,att{i}_kind:attachments->{i}->>kind"
    for i in range(_MAX_DOCS_PER_MESSAGE)
)


def _attachment_chips(m: dict) -> list[dict]:
    """[{name, kind}] for a message row, from the projected slots (or a raw `attachments`)."""
    raw = m.pop("attachments", None)
    if isinstance(raw, list):
        return [
            {"name": a.get("name") or "document", "kind": a.get("kind") or "file"}
            for a in raw
            if isinstance(a, dict)
        ]
    chips = []
    for i in range(_MAX_DOCS_PER_MESSAGE):
        name = m.pop(f"att{i}_name", None)
        kind = m.pop(f"att{i}_kind", None)
        if name is not None or kind is not None:
            chips.append({"name": name or "document", "kind": kind or "file"})
    return chips


@router.get("/conversations/{conversation_id}/messages")
def get_conversation_messages(
    conversation_id: str = PathParam(..., pattern=_UUID_PATTERN),
    after: Optional[datetime] = None,
    after_id: Optional[UUID] = None,
    athlete_id: str = Depends(get_current_athlete),
    db = Depends(get_user_db),
):
    """
    The conversation's messages, oldest first. Not Premium-gated (reading your own data). `after` (a message's created_at, ISO 8601)
    returns only rows created strictly later, so a client waiting on a reply fetches just
    the new rows instead of the whole thread. With `after_id` (that message's id) the
    cursor is inclusive of its timestamp, minus the message itself, so a row created in
    the same instant is never skipped.
    """
    _require_own_conversation(db, athlete_id, conversation_id)
    query = (
        db.table("coach_messages")
        .select(f"id,role,content,image_urls,{_ATTACHMENT_CHIP_SELECT},quick_replies,created_at")
        .eq("athlete_id", athlete_id)
        .eq("conversation_id", conversation_id)
    )
    if after is not None:
        if after.tzinfo is None:
            after = after.replace(tzinfo=timezone.utc)
        if after_id is not None:
            query = query.gte("created_at", after.isoformat()).neq("id", str(after_id))
        else:
            query = query.gt("created_at", after.isoformat())
    res = query.order("created_at").limit(500).execute()
    messages = res.data or []
    for m in messages:
        m["attachments"] = _attachment_chips(m)
        if m.get("role") == "ai":
            m["content"] = _strip_internal_reasoning(str(m.get("content") or ""))
    return {"status": "success", "messages": messages}

@router.get("/conversations/{conversation_id}/progress")
async def get_conversation_progress(
    conversation_id: str = PathParam(..., pattern=_UUID_PATTERN),
    visible: bool = False,
    athlete_id: str = Depends(get_current_athlete),
    config: UserConfig = Depends(get_user_config),
):
    """
    Live steps ("started", "context_ready", "thinking", "tool" + name, "done") for the
    reply being generated by POST /message/async. Keyed by athlete, so it only ever
    returns the caller's own progress. Empty once it expires (10 min).

    visible=1 means the chat is on screen, so the reply needs no push (see
    coach_progress.mark_watching).
    """
    _require_premium(config)
    if visible:
        await coach_progress.mark_watching(athlete_id, conversation_id)
    return {"events": await coach_progress.read(athlete_id, conversation_id)}


@router.delete("/conversations/{conversation_id}")
def delete_conversation(
    conversation_id: str = PathParam(..., pattern=_UUID_PATTERN),
    athlete_id: str = Depends(get_current_athlete),
    config: UserConfig = Depends(get_user_config),
    db = Depends(get_user_db),
    admin_db = Depends(get_admin_db),
):
    """
    Delete a chat: its messages and their reports go with it (ON DELETE CASCADE), and its
    photos are removed from storage (coach-uploads/coach/<uid>/<conversation>/ plus any
    of the caller's own photos its messages link to). Not Premium-gated (deletion right).
    Idempotent: an id that's already gone (or isn't the caller's) deletes nothing and
    still succeeds; every query is scoped to the caller, and storage to their own folder.
    """
    photo_paths = _conversation_upload_paths(db, athlete_id, conversation_id, config.user_id)
    db.table("coach_conversations").delete().eq("id", conversation_id).eq("athlete_id", athlete_id).execute()
    removed = _remove_conversation_uploads(admin_db, config.user_id, conversation_id, photo_paths)
    return {"status": "success", "removed_files": removed}


def _conversation_upload_paths(db, athlete_id: str, conversation_id: str, user_id: str) -> set[str]:
    """Object paths of the caller's own photos linked from this conversation's messages
    (a photo can sit outside the conversation's folder, e.g. one uploaded before the chat
    had an id). Best effort: an unreadable list returns what was found."""
    from app.services.ai_coach import _coach_upload_path

    paths: set[str] = set()
    try:
        res = (
            db.table("coach_messages")
            .select("image_urls")
            .eq("athlete_id", athlete_id)
            .eq("conversation_id", conversation_id)
            .limit(2000)
            .execute()
        )
        for row in res.data or []:
            for url in row.get("image_urls") or []:
                path = _coach_upload_path(url, owner_uid=user_id)
                if path:
                    paths.add(path)
    except Exception:  # noqa: BLE001
        logger.warning("coach: couldn't read photo links conversation_id=%s", conversation_id, exc_info=True)
    return paths


def _remove_conversation_uploads(admin_db, user_id: str, conversation_id: str, extra_paths: set[str]) -> int:
    """Remove coach-uploads/coach/<user_id>/<conversation_id>/** and extra_paths (already
    checked to be under coach/<user_id>/). Best effort; returns objects removed (-1 when
    storage failed). The rows are already gone, so a failure here is logged, not raised."""
    from app.services.account_deletion import UPLOADS_BUCKET, _REMOVE_CHUNK, _list_object_paths

    if not user_id or "/" in user_id or "/" in conversation_id:
        return 0
    try:
        bucket = admin_db.storage.from_(UPLOADS_BUCKET)
        paths = set(_list_object_paths(bucket, f"coach/{user_id}/{conversation_id}"))
        paths |= {p for p in extra_paths if p.startswith(f"coach/{user_id}/")}
        ordered = sorted(paths)
        for i in range(0, len(ordered), _REMOVE_CHUNK):
            bucket.remove(ordered[i : i + _REMOVE_CHUNK])
        return len(ordered)
    except Exception:  # noqa: BLE001
        logger.warning("coach: photo cleanup failed conversation_id=%s", conversation_id, exc_info=True)
        return -1

@router.post("/upload-document", dependencies=[Depends(require_ai_consents)])
async def upload_document(
    request: Request,
    file: UploadFile,
    athlete_id: str = Depends(get_current_athlete),
    config: UserConfig = Depends(get_user_config),
    _rl: None = Depends(require_ai_rate_limit),
    db = Depends(get_user_db),
):
    """
    Parse an uploaded PDF, Word (.docx), CSV or Excel file and return the extracted text.
    The client sends it back with the next message as `documents: [{name, content}]`.
    """
    _require_premium(config)
    filename = file.filename or "upload"
    ext = Path(filename).suffix.lower()
    if ext not in _ALLOWED_DOC_EXTENSIONS:
        if ext == ".doc":
            raise HTTPException(status_code=415, detail="Old Word (.doc) files aren't supported. Save it as .docx or PDF and try again.")
        if ext == ".xls":
            # The legacy binary format needed xlrd, an extra parser for untrusted files.
            raise HTTPException(status_code=415, detail="Old Excel (.xls) files aren't supported. Save it as .xlsx or CSV and try again.")
        raise HTTPException(status_code=415, detail=f"Unsupported file type '{ext}'. Use a PDF, Word (.docx), Excel or CSV file.")

    # Reject oversized uploads before buffering them: check the declared length, then
    # read at most one byte past the cap. This cap is independent of the transport-level
    # one in app/core/body_limit.py (settings.UPLOAD_MAX_BODY_BYTES, 11 MB), which stops
    # oversized bodies before they're spooled: raising _MAX_DOC_BYTES past that means
    # raising UPLOAD_MAX_BODY_BYTES too, and vice versa.
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:  # expected: malformed header, the read cap still applies
        declared = 0
    if declared > _MAX_DOC_BYTES + 64 * 1024:  # multipart overhead
        raise HTTPException(status_code=413, detail="File too large (max 10 MB)")
    file_bytes = await file.read(_MAX_DOC_BYTES + 1)
    if len(file_bytes) > _MAX_DOC_BYTES:
        raise HTTPException(status_code=413, detail="File too large (max 10 MB)")

    try:
        from app.services.file_parser import parse_document
        text = await asyncio.to_thread(parse_document, file_bytes, filename)
    except Exception:
        # File names can carry personal details: log only the extension and size.
        logger.warning("[coach.upload] parse failed ext=%s bytes=%d", ext or "none", len(file_bytes), exc_info=True)
        raise HTTPException(status_code=422, detail="Couldn't read this document. Try a PDF, Word (.docx), Excel or CSV file.")

    if not (text or "").strip():
        raise HTTPException(status_code=422, detail="No text could be read from this document. If it's a scanned PDF, try a photo of the page instead.")

    return {
        "status": "success",
        "filename": filename,
        "chars": len(text),
        "content": text,
    }


@router.post("/initialize", dependencies=[Depends(require_ai_consents)])
async def initialize_coach(
    payload: InitializeCoachRequest | None = None,
    athlete_id: str = Depends(get_current_athlete),
    config: UserConfig = Depends(get_user_config),
    _rl: None = Depends(require_ai_rate_limit),
    db = Depends(get_user_db),
):
    """
    Called when the chat UI mounts. Returns a proactive warning if biometrics/load
    anomalies are severe; otherwise a short context-aware greeting.
    Also returns the athlete's top contextual memories for frontend suggestions.
    """
    _require_premium(config)
    try:
        from app.services.memory import _athlete_local_today, memory_event_date, retrieve_relevant_memories
        from app.services.ai_coach import build_initialization_message
        
        # Parallelize the slow Gemini-based tasks
        msg_task = run_llm_blocking(
            build_initialization_message,
            athlete_id,
            db,
            config.gemini_model,
            None if payload is None else payload.timezone_offset_min,
        )
        mem_task = asyncio.to_thread(retrieve_relevant_memories, athlete_id, "upcoming races, goals, trips, and injuries", db, top_k=10)
        
        [msg_res, memories] = await asyncio.gather(msg_task, mem_task)
        
        message, is_proactive = msg_res
        # Suggestion chips: nothing about an event that has already happened (a race months
        # past kept showing up as the athlete's goal).
        today = await asyncio.to_thread(_athlete_local_today, athlete_id, db)
        memory_strings = [
            m["content"]
            for m in memories
            if m.get("content") and not ((d := memory_event_date(m)) and d < today)
        ][:5]

        return {
            "status": "success", 
            "message": message, 
            "is_proactive": is_proactive,
            "memories": memory_strings
        }
    except Exception:
        # Log error but don't 500 if initialization fails; allow the chat to load with fallbacks
        logger.exception("[coach.initialize] Failed")
        return {
            "status": "partial_success",
            "message": None,
            "is_proactive": False,
            "memories": []
        }


async def _run_coach_response_and_notify(
    athlete_id: str,
    effective_message: str,
    recent_tss: float,
    db,
    conversation_id: str,
    model_name: str | None,
    analysis_model_name: str | None,
    timezone_offset_min: Optional[int],
    user_text: Optional[str] = None,
    has_documents: Optional[bool] = None,
) -> None:
    """
    The async counterpart of chat_with_coach()'s body, minus the parts that
    have to happen before the HTTP response goes out (creating the
    conversation, inserting the user's message). Runs as a BackgroundTask —
    the client already has its response and may not be connected anymore —
    so every step below is best-effort: a failure here must still leave the
    athlete with *something* in coach_messages and, if possible, a push
    notification, rather than a silently stuck "thinking" placeholder.
    """
    # Progress events ("thinking", "tool") come from the worker thread; hand each to the
    # event loop so GET /conversations/{id}/progress can show what the coach is doing.
    loop = asyncio.get_running_loop()
    progress_futures: list = []

    def _progress(event: dict) -> None:
        try:
            progress_futures.append(
                asyncio.run_coroutine_threadsafe(
                    coach_progress.append(athlete_id, conversation_id, event), loop
                )
            )
        except Exception:  # per event: debug only, progress is best-effort
            logger.debug("[coach.progress] could not queue progress event", exc_info=True)

    try:
        await coach_progress.reset(athlete_id, conversation_id)
        await coach_progress.append(athlete_id, conversation_id, {"status": "started"})
    except Exception:
        logger.warning("[coach.progress] progress reset failed", extra={"conversation_id": conversation_id}, exc_info=True)

    try:
        coach_reply, coach_sources = await run_llm_blocking(
            get_coach_response,
            athlete_id=athlete_id,
            message=effective_message,
            current_tss=recent_tss,
            db=db,
            conversation_id=conversation_id,
            model_name=model_name,
            timezone_offset_min=timezone_offset_min,
            progress_callback=_progress,
            user_text=user_text,
            has_documents=has_documents,
        )
    except GeminiQuotaExceededError as e:
        # Both the primary and fallback chat models' free-tier RPM budgets
        # were exhausted (gemini_quota.wait_for_slot already waited as long
        # as it reasonably could before giving up) — tell the athlete
        # something actionable instead of the generic error below.
        retry_min = max(1, round(e.retry_after_sec / 60))
        coach_reply = (
            f"I've hit the AI model's request limit for the moment — try again in "
            f"about {retry_min} minute{'s' if retry_min != 1 else ''}."
        )
        coach_sources = []
    except Exception:
        logger.exception("[coach.async] coach response failed", extra={"conversation_id": conversation_id})
        coach_reply = "Sorry, I ran into an error putting that response together. Please try asking again."
        coach_sources = []

    # Let queued progress writes land before marking the reply done, so "done" is last.
    if progress_futures:
        await asyncio.gather(*(asyncio.wrap_future(fut) for fut in progress_futures), return_exceptions=True)

    try:
        await asyncio.to_thread(
            _insert_message, db, athlete_id, conversation_id, role="ai", content=coach_reply, image_urls=None
        )
    except Exception:
        logger.exception("[coach.async] saving the coach reply failed", extra={"conversation_id": conversation_id})
        return  # Nothing to notify/extract from if the reply itself never landed.

    try:
        await coach_progress.append(athlete_id, conversation_id, {"status": "done"})
    except Exception:
        logger.warning("[coach.progress] progress done event failed", extra={"conversation_id": conversation_id}, exc_info=True)

    # Deliver the reply first. Memory extraction and title generation are each a model call
    # (~10-30s together) that the athlete shouldn't have to wait on before being notified.
    if not await coach_progress.is_watching(athlete_id, conversation_id):
        try:
            await _send_reply_push(db, athlete_id, conversation_id, coach_reply)
        except Exception:
            logger.warning("[coach.async] reply push failed", extra={"conversation_id": conversation_id}, exc_info=True)

    try:
        recent_history = await asyncio.to_thread(
            _load_conversation_history, db, athlete_id, conversation_id, 24  # same rows the coach replays
        )
        await _run_memory_extraction(athlete_id, recent_history, db, analysis_model_name)
    except Exception:
        logger.warning("[coach.async] memory extraction failed", extra={"conversation_id": conversation_id}, exc_info=True)

    await _run_conversation_title(db, athlete_id, conversation_id, model_name)


@router.post("/message/async", dependencies=[Depends(require_ai_consents)])
async def submit_coach_message(
    payload: ChatMessage,
    background_tasks: BackgroundTasks,
    athlete_id: str = Depends(get_current_athlete),
    config: UserConfig = Depends(get_user_config),
    _rl: None = Depends(require_ai_rate_limit),
    db = Depends(get_user_db),
):
    """
    Fire-and-forget counterpart to /message and /stream: inserts the user's
    message and returns immediately with `status: "pending"` rather than
    holding the connection open for the full (sometimes multi-hop) Gemini
    call. The reply lands in coach_messages and triggers the existing push
    notification (see _run_coach_response_and_notify) whenever it's ready —
    the client is expected to poll GET /conversations/{id}/messages (or just
    wait for the push) rather than block on this request.
    """
    _require_premium(config)
    _require_own_images(payload.image_urls, config.user_id)
    docs = _message_documents(payload)
    conversation_id = await asyncio.to_thread(
        _start_user_turn, db, athlete_id, payload.conversation_id, payload.message, payload.image_urls, docs
    )
    # Clear the previous reply's steps before returning, so the first progress poll
    # never shows them.
    await coach_progress.reset(athlete_id, conversation_id)

    effective_message = _message_with_documents(payload.message, docs)

    background_tasks.add_task(
        _run_coach_response_and_notify,
        athlete_id,
        effective_message,
        payload.recent_tss,
        db,
        conversation_id,
        config.gemini_model,
        config.gemini_analysis_model,
        payload.timezone_offset_min,
        user_text=payload.message,
        has_documents=bool(docs or payload.image_urls),  # photos can carry text too
    )

    return {
        "status": "pending",
        "conversation_id": conversation_id,
    }


@router.post("/message", dependencies=[Depends(require_ai_consents)])
async def chat_with_coach(
    payload: ChatMessage,
    background_tasks: BackgroundTasks,
    athlete_id: str = Depends(get_current_athlete),
    config: UserConfig = Depends(get_user_config),
    _rl: None = Depends(require_ai_rate_limit),
    db = Depends(get_user_db),
):
    _require_premium(config)
    _require_own_images(payload.image_urls, config.user_id)
    try:
        docs = _message_documents(payload)
        conversation_id = await asyncio.to_thread(
            _start_user_turn, db, athlete_id, payload.conversation_id, payload.message, payload.image_urls, docs
        )
    except HTTPException:
        raise  # the ownership check's 404
    except Exception as e:
        logger.exception("[coach.message] AI coach crash")
        raise HTTPException(status_code=500, detail="The coach couldn't reply. Please try again.") from e
    try:
        # Prepend any uploaded document content to the effective message for the AI.
        effective_message = _message_with_documents(payload.message, docs)

        coach_reply, coach_sources = await run_llm_blocking(
            get_coach_response,
            athlete_id=athlete_id,
            message=effective_message,
            current_tss=payload.recent_tss,
            db=db,
            conversation_id=conversation_id,
            model_name=config.gemini_model,
            timezone_offset_min=payload.timezone_offset_min,
            user_text=payload.message,
            has_documents=bool(docs or payload.image_urls),  # photos can carry text too
        )
        await asyncio.to_thread(
            _insert_message, db, athlete_id, conversation_id, role="ai", content=coach_reply, image_urls=None
        )

        # Extract and persist long-term memories from this exchange (background, non-blocking).
        recent_history = await asyncio.to_thread(
                    _load_conversation_history, db, athlete_id, conversation_id, 24  # same rows the coach replays
                )
        background_tasks.add_task(
            _run_memory_extraction,
            athlete_id,
            recent_history,
            db,
            config.gemini_analysis_model,
        )

        background_tasks.add_task(
            _run_conversation_title,
            db,
            athlete_id,
            conversation_id,
            config.gemini_model,
        )
        try:
            if not await coach_progress.is_watching(athlete_id, conversation_id):
                await _send_reply_push(db, athlete_id, conversation_id, coach_reply)
        except Exception:
            logger.warning("[coach.message] reply push failed", extra={"conversation_id": conversation_id}, exc_info=True)
        return {
            "status": "success",
            "conversation_id": conversation_id,
            "reply": coach_reply,
            "sources": coach_sources,
        }
    except GeminiQuotaExceededError as e:
        retry_min = max(1, round(e.retry_after_sec / 60))
        raise HTTPException(
            status_code=429,
            detail=f"AI model request limit reached — try again in about {retry_min} minute{'s' if retry_min != 1 else ''}.",
        )
    except Exception as e:
        logger.exception("[coach.message] AI coach crash")
        raise HTTPException(status_code=500, detail="The coach couldn't reply. Please try again.") from e


_SSE_HEADERS = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

_COACH_STREAM_KEEPALIVE_SEC = 15.0


async def _stream_coach_agentic(
    *,
    athlete_id: str,
    effective_message: str,
    recent_tss: float,
    db,
    conversation_id: str,
    model_name: str | None,
    timezone_offset_min: int | None,
    user_text: str | None = None,
    has_documents: bool | None = None,
):
    """Run agentic coach in a worker thread; yield progress dicts and final result."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def progress(event: dict) -> None:
        loop.call_soon_threadsafe(queue.put_nowait, ("progress", event))

    def run() -> None:
        try:
            result = get_coach_response(
                athlete_id,
                effective_message,
                recent_tss,
                db,
                conversation_id,
                model_name,
                timezone_offset_min,
                progress_callback=progress,
                user_text=user_text,
                has_documents=has_documents,
            )
            loop.call_soon_threadsafe(queue.put_nowait, ("done", result))
        except Exception as exc:
            loop.call_soon_threadsafe(queue.put_nowait, ("error", exc))

    worker = asyncio.create_task(run_llm_blocking(run))

    def _worker_done(task: asyncio.Task) -> None:
        # run() reports its own errors; this covers a worker that never ran (cancelled),
        # which would otherwise leave the stream sending keepalives forever.
        if task.cancelled():
            queue.put_nowait(("error", RuntimeError("coach worker was cancelled")))
        elif task.exception() is not None:
            queue.put_nowait(("error", task.exception()))

    worker.add_done_callback(_worker_done)
    try:
        while True:
            try:
                kind, payload = await asyncio.wait_for(
                    queue.get(), timeout=_COACH_STREAM_KEEPALIVE_SEC
                )
            except asyncio.TimeoutError:
                yield {"_keepalive": True}
                continue
            if kind == "progress":
                yield payload
            elif kind == "done":
                yield {"_result": payload}
                return
            elif kind == "error":
                raise payload
    finally:
        if not worker.done():
            await worker


@router.post("/stream", dependencies=[Depends(require_ai_consents)])
async def stream_chat_with_coach(
    payload: ChatMessage,
    background_tasks: BackgroundTasks,
    request: Request,
    athlete_id: str = Depends(get_current_athlete),
    config: UserConfig = Depends(get_user_config),
    _rl: None = Depends(require_ai_rate_limit),
    db = Depends(get_user_db),
):
    _require_premium(config)
    _require_own_images(payload.image_urls, config.user_id)
    await asyncio.to_thread(_require_own_conversation, db, athlete_id, payload.conversation_id)

    async def event_generator():
        conversation_id = payload.conversation_id
        if not conversation_id:
            conversation_id = await asyncio.to_thread(_create_conversation, db, athlete_id, None)

        yield f"data: {json.dumps({'conversation_id': conversation_id, 'status': 'started'})}\n\n"

        docs = _message_documents(payload)
        await asyncio.to_thread(
            _insert_message,
            db,
            athlete_id,
            conversation_id,
            "user",
            payload.message,
            payload.image_urls,
            docs,
        )

        effective_message = _message_with_documents(payload.message, docs)

        ai_full = ""
        ai_sources: list = []
        try:
            async for event in _stream_coach_agentic(
                athlete_id=athlete_id,
                effective_message=effective_message,
                recent_tss=payload.recent_tss,
                db=db,
                conversation_id=conversation_id,
                model_name=config.gemini_model,
                timezone_offset_min=payload.timezone_offset_min,
                user_text=payload.message,
                has_documents=bool(docs or payload.image_urls),  # photos can carry text too
            ):
                if event.get("_keepalive"):
                    yield ": ping\n\n"
                    continue
                if "_result" in event:
                    ai_full, ai_sources = event["_result"]
                    break
                yield f"data: {json.dumps(event)}\n\n"

            ai_full = (ai_full or "").strip()
            if not ai_full:
                raise RuntimeError("Model returned an empty response.")

            await asyncio.to_thread(
                _insert_message,
                db,
                athlete_id,
                conversation_id,
                "ai",
                ai_full,
                None,
            )

            try:
                disconnected = await request.is_disconnected()
            except Exception:  # expected: treat an unreadable connection state as connected
                disconnected = False

            if not disconnected:
                chunk_size = 600
                for i in range(0, len(ai_full), chunk_size):
                    chunk = ai_full[i : i + chunk_size]
                    yield f"data: {json.dumps({'text': chunk})}\n\n"
                yield f"data: {json.dumps({'sources': ai_sources or []})}\n\n"
                recent_history = await asyncio.to_thread(_load_conversation_history, db, athlete_id, conversation_id, limit=24)
                # spawn(): a crash is logged with this request's context, not lost as
                # "Task exception was never retrieved".
                mem_task = spawn(
                    _run_memory_extraction(
                        athlete_id,
                        recent_history,
                        db,
                        config.gemini_analysis_model,
                    ),
                    job="coach.memory_extraction",
                )
                title_task = spawn(
                    _run_conversation_title(
                        db,
                        athlete_id,
                        conversation_id,
                        config.gemini_model,
                    ),
                    job="coach.conversation_title",
                )
                _stream_bg_tasks.update({mem_task, title_task})
                mem_task.add_done_callback(_stream_bg_tasks.discard)
                title_task.add_done_callback(_stream_bg_tasks.discard)
        except Exception:
            logger.exception("[coach.stream] failed")
            yield f"data: {json.dumps({'error': 'The coach could not reply. Please try again.'})}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers=_SSE_HEADERS,
    )
