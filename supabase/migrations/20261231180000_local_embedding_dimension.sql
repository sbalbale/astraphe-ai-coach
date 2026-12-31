-- Coach memory embeddings move off Gemini (gemini-embedding-*, 3072 dims) to a self-hosted
-- OpenAI-compatible /v1/embeddings endpoint (backend EMBEDDING_* settings). Vectors from
-- different models are not comparable, so every stored embedding is cleared here and
-- rebuilt with backend/scripts/reembed_memories.py. Memory text is untouched; until a row
-- is re-embedded it just isn't returned by match_coach_memories.
--
-- Dimension: 1024 (Qwen3-Embedding-0.6B) unless the session sets astraphe.embedding_dim,
-- e.g. for EmbeddingGemma (768):
--   SET astraphe.embedding_dim = '768';   -- then run this file
-- It must equal the backend's EMBEDDING_DIM. Re-running with the same dimension changes
-- nothing (stored embeddings are only cleared when the dimension actually changes).
--
-- Index: no vector index on purpose. match_coach_memories always filters to one athlete,
-- whose rows the (athlete_id, created_at) btree finds; an HNSW index would be searched
-- before that filter and can return fewer than match_count rows (or none) for an athlete
-- with few memories. Any old vector index is dropped.

CREATE EXTENSION IF NOT EXISTS vector;

-- Which model produced each row's embedding, so a later model swap at the same dimension
-- can be re-embedded too (reembed_memories.py picks rows whose model differs).
ALTER TABLE public.coach_memories ADD COLUMN IF NOT EXISTS embedding_model TEXT;

DROP INDEX IF EXISTS public.coach_memories_embedding_idx;

DO $$
DECLARE
  target_dim  integer := COALESCE(NULLIF(current_setting('astraphe.embedding_dim', true), '')::integer, 1024);
  current_dim integer;
  fn          regprocedure;
BEGIN
  IF target_dim < 1 OR target_dim > 16000 THEN
    RAISE EXCEPTION 'astraphe.embedding_dim must be between 1 and 16000, got %', target_dim;
  END IF;

  -- pgvector stores a vector column's dimension in atttypmod.
  SELECT a.atttypmod INTO current_dim
  FROM pg_attribute a
  WHERE a.attrelid = 'public.coach_memories'::regclass
    AND a.attname = 'embedding'
    AND NOT a.attisdropped;

  IF current_dim IS NULL THEN
    EXECUTE format('ALTER TABLE public.coach_memories ADD COLUMN embedding vector(%s)', target_dim);
  ELSIF current_dim <> target_dim THEN
    -- Old-model vectors can't be converted; clear them (and their model tag) for re-embedding.
    EXECUTE format(
      'ALTER TABLE public.coach_memories ALTER COLUMN embedding TYPE vector(%s) USING NULL',
      target_dim
    );
    UPDATE public.coach_memories SET embedding_model = NULL WHERE embedding_model IS NOT NULL;
  END IF;

  -- Rows embedded before this migration carry no model tag; they were Gemini vectors and,
  -- if the dimension didn't change, would still sit next to new-model vectors. Clear them.
  UPDATE public.coach_memories SET embedding = NULL
  WHERE embedding IS NOT NULL AND embedding_model IS NULL;

  -- Drop every overload: CREATE OR REPLACE with a new argument type would add a second
  -- match_coach_memories next to the vector(3072) one, and PostgREST can't choose between
  -- overloads with the same argument names.
  FOR fn IN
    SELECT p.oid::regprocedure
    FROM pg_proc p
    JOIN pg_namespace n ON n.oid = p.pronamespace
    WHERE n.nspname = 'public' AND p.proname = 'match_coach_memories'
  LOOP
    EXECUTE format('DROP FUNCTION %s', fn);
  END LOOP;

  EXECUTE format($fn$
    CREATE FUNCTION public.match_coach_memories(
        athlete_id      UUID,
        query_embedding vector(%s),
        match_threshold FLOAT DEFAULT 0.50,
        match_count     INT   DEFAULT 5,
        query_model     TEXT  DEFAULT NULL
    )
    RETURNS TABLE (
        id         UUID,
        content    TEXT,
        similarity FLOAT,
        created_at TIMESTAMPTZ
    )
    LANGUAGE sql STABLE
    SECURITY INVOKER
    SET search_path = public, extensions
    AS $body$
        SELECT
            m.id,
            m.content,
            1 - (m.embedding <=> query_embedding) AS similarity,
            m.created_at
        FROM public.coach_memories m
        WHERE m.athlete_id = match_coach_memories.athlete_id
          AND m.embedding IS NOT NULL
          -- Vectors from different models aren't comparable: with query_model set, rows
          -- embedded by another model (not yet re-embedded) are left out.
          AND (query_model IS NULL OR m.embedding_model = query_model)
          AND 1 - (m.embedding <=> query_embedding) > match_threshold
        ORDER BY m.embedding <=> query_embedding
        LIMIT match_count;
    $body$
  $fn$, target_dim);

  EXECUTE format(
    'REVOKE ALL ON FUNCTION public.match_coach_memories(uuid, vector(%s), float, int, text) FROM PUBLIC, anon',
    target_dim
  );
  EXECUTE format(
    'GRANT EXECUTE ON FUNCTION public.match_coach_memories(uuid, vector(%s), float, int, text) TO authenticated, service_role',
    target_dim
  );
END $$;

COMMENT ON COLUMN public.coach_memories.embedding_model IS
  'EMBEDDING_MODEL that produced embedding; NULL = not embedded yet (backend/scripts/reembed_memories.py)';
