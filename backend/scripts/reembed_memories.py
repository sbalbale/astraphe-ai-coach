"""
Re-embed coach memories with the configured embedding model (EMBEDDING_* settings).

Run after migration 20261231180000_local_embedding_dimension.sql (which clears the old
Gemini vectors) or after changing EMBEDDING_MODEL. A row needs work when its embedding is
NULL or its embedding_model differs from EMBEDDING_MODEL; everything else is left alone,
so the script is idempotent and can be stopped and re-run at any point (resumable).

Rows are read in id order, embedded in batches (one /v1/embeddings request per batch) and
written one by one. A write only lands if the row's content is unchanged since it was read,
so an edit made meanwhile is never paired with a stale vector. If the endpoint fails, the
script stops; re-run it once the endpoint is back.

Usage (from backend/):
  .venv/bin/python scripts/reembed_memories.py --dry-run
  .venv/bin/python scripts/reembed_memories.py
  .venv/bin/python scripts/reembed_memories.py --athlete-id <uuid> --batch-size 32

Uses the service-role DB client (no user JWT), so RLS doesn't apply.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import settings  # noqa: E402
from app.services import memory  # noqa: E402


def _quote(value: str) -> str:
    """A PostgREST filter value in double quotes (model ids contain '.' and '/')."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _pending_filter(model: str) -> str:
    return f"embedding.is.null,embedding_model.is.null,embedding_model.neq.{_quote(model)}"


def _pending_query(db, *, model: str, athlete_id: str | None, columns: str, count: str | None = None):
    q = db.table("coach_memories").select(columns, count=count) if count else db.table("coach_memories").select(columns)
    q = q.or_(_pending_filter(model))
    if athlete_id:
        q = q.eq("athlete_id", athlete_id)
    return q


def count_pending(db, *, model: str, athlete_id: str | None) -> int | None:
    res = _pending_query(db, model=model, athlete_id=athlete_id, columns="id", count="exact").limit(1).execute()
    return getattr(res, "count", None)


def reembed(
    db,
    *,
    athlete_id: str | None = None,
    batch_size: int = 32,
    max_rows: int = 0,
    sleep_s: float = 0.0,
    dry_run: bool = False,
    log: Callable[[str], None] = print,
) -> dict[str, Any]:
    model = settings.EMBEDDING_MODEL
    stats: dict[str, Any] = {"updated": 0, "skipped": 0, "changed_meanwhile": 0, "failed": 0, "pending": None, "error": None}

    if dry_run:
        stats["pending"] = count_pending(db, model=model, athlete_id=athlete_id)
        try:
            dim = len(memory._extract_embedding("dry-run probe"))
            log(f"  endpoint OK: {model} returned {dim} dims (EMBEDDING_DIM={settings.EMBEDDING_DIM})")
        except memory.EmbeddingUnavailable as e:
            stats["error"] = str(e)
            log(f"  endpoint NOT usable: {e}")
        log(f"  would re-embed {stats['pending']} memories; nothing written")
        return stats

    last_id: str | None = None
    while True:
        if max_rows > 0 and stats["updated"] >= max_rows:
            break
        limit = batch_size if max_rows <= 0 else min(batch_size, max_rows - stats["updated"])
        q = _pending_query(db, model=model, athlete_id=athlete_id, columns="id,content")
        if last_id is not None:
            q = q.gt("id", last_id)
        rows = q.order("id").limit(limit).execute().data or []
        if not rows:
            break
        last_id = str(rows[-1]["id"])

        todo = [r for r in rows if (r.get("content") or "").strip()]
        stats["skipped"] += len(rows) - len(todo)
        if not todo:
            continue
        try:
            pairs = list(zip(todo, memory.embed_texts([r["content"] for r in todo])))
        except memory.EmbeddingUnavailable as e:
            if memory.embedding_cooling_down():
                # Endpoint down (connection error, 5xx, wrong dimension): stop, resume later.
                stats["error"] = str(e)
                log(f"  STOPPED: {e} (re-run to resume)")
                break
            # Rejected input (4xx): one row may be the cause; try the rows one at a time.
            pairs = []
            for row in todo:
                try:
                    pairs.append((row, memory._extract_embedding(row["content"])))
                except memory.EmbeddingUnavailable as row_err:
                    if memory.embedding_cooling_down():
                        stats["error"] = str(row_err)
                        break
                    stats["failed"] += 1
                    log(f"  FAILED id={row['id']}: {row_err}")

        for row, vec in pairs:
            res = (
                db.table("coach_memories")
                .update({"embedding": vec, "embedding_model": model})
                .eq("id", row["id"])
                .eq("content", row["content"])
                .execute()
            )
            if res.data:
                stats["updated"] += 1
            else:
                # Edited (or deleted) since we read it; the next run picks it up if needed.
                stats["changed_meanwhile"] += 1
        if stats["error"]:
            log(f"  STOPPED: {stats['error']} (re-run to resume)")
            break
        log(f"  re-embedded {stats['updated']} so far (last id {last_id})")
        if sleep_s > 0:
            time.sleep(sleep_s)
    return stats


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Re-embed coach_memories with EMBEDDING_MODEL.")
    p.add_argument("--athlete-id", default=None, help="Only this athlete's memories.")
    p.add_argument("--batch-size", type=int, default=32, help="Texts per embeddings request (default 32).")
    p.add_argument("--max-rows", type=int, default=0, help="Stop after N updates (0 = all).")
    p.add_argument("--sleep", type=float, default=0.0, help="Seconds to pause between batches.")
    p.add_argument("--dry-run", action="store_true", help="Count pending rows and probe the endpoint; no writes.")
    return p.parse_args()


def main() -> int:
    args = _parse_args()
    from app.dependencies import get_admin_db

    print("=" * 72)
    print("reembed_memories.py")
    print(f"  provider: {settings.EMBEDDING_PROVIDER}  base_url: {settings.EMBEDDING_API_BASE_URL or '(unset)'}")
    print(f"  model: {settings.EMBEDDING_MODEL}  dim: {settings.EMBEDDING_DIM}")
    print(f"  athlete_id: {args.athlete_id or 'all'}  batch_size: {args.batch_size}  dry_run: {args.dry_run}")
    print("=" * 72)
    t0 = time.monotonic()
    stats = reembed(
        get_admin_db(),
        athlete_id=(args.athlete_id or "").strip() or None,
        batch_size=max(1, min(int(args.batch_size), 256)),
        max_rows=max(0, int(args.max_rows)),
        sleep_s=max(0.0, float(args.sleep)),
        dry_run=bool(args.dry_run),
    )
    print(f"Summary: {stats} in {time.monotonic() - t0:.1f}s")
    return 1 if stats["error"] or stats["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
