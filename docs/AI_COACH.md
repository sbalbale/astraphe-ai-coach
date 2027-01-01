# AI Coach System

## Overview

The ASTRAPHE coach is implemented in `backend/app/services/ai_coach.py`, `backend/app/services/coach_tools.py`, `backend/app/services/memory.py`, `backend/app/services/plan_import.py`, `backend/app/services/llm_provider.py`, and `backend/app/routers/coach.py`.

All model calls go to a self-hosted, OpenAI-compatible endpoint (local-only AI; see below). The code builds its requests with the `google-genai` SDK's types, which `llm_provider.py` translates to OpenAI chat-completions requests, plus prompt-file instructions, structured athlete context, tool calls, web search, image/document inputs, and pgvector-backed long-term memory. The coach is open to `premium` and active `trial` accounts (`tiers.has_premium_access`).

## Model Configuration

### Local-only AI (default)

Every LLM call goes to the self-hosted OpenAI-compatible endpoint at `OPENAI_API_BASE_URL`. That covers the coach chat, analysis blurbs, memory extraction, conversation titles, post-workout and weekly debriefs, and plan import (including photos). Production runs a Qwen 3.5 35B-family model with vision; see `docs/legal/MODEL_LICENSES.md`. No LLM path (generate/chat calls) calls Gemini, and Google Search grounding is never used. The one exception still present is memory embeddings (`memory.py`, `GEMINI_EMBEDDING_MODEL`); unit U1b moves them to a local endpoint.

- `llm_provider.llm_provider_name()` returns `"gemini"` only when `LLM_PROVIDER=gemini`, `ALLOW_GEMINI=true` and `GEMINI_FREE_TIER=false`. In every other case the provider is the local endpoint, and no `genai.Client` is built for any LLM path.
- When the local model fails or isn't configured, the coach replies "The coach is busy right now. Please try again in a minute." (`ai_coach.COACH_BUSY_REPLY`). Nothing is passed to another provider. Analysis falls back to the deterministic text, titles to the heuristic title, and memory extraction skips that pass.
- If `OPENAI_API_BASE_URL` is unset, the app still starts (logging an error in production), but every model call fails as above (`llm_provider.LocalLLMUnavailableError`).
- A coach turn stays within `CHAT_TURN_DEADLINE_SEC`: with no fallback model, a turn that runs out of time ends with the busy reply rather than another full request timeout.
- Startup guard: with `APP_ENV=production`, the API refuses to start when `ALLOW_GEMINI=true` and `GEMINI_FREE_TIER=true` (`main.validate_production_config`, `llm_provider.ai_config_problems`). Outside production it logs a warning and keeps Gemini off.

Defaults are loaded from `backend/app/config.py`:

| Setting | Default | Purpose |
|---|---|---|
| `LLM_PROVIDER` | `openai` | `openai` means the OpenAI-compatible endpoint. `gemini` is honoured only with the opt-in below. |
| `OPENAI_API_BASE_URL` / `OPENAI_API_KEY` | unset | The local endpoint (llama.cpp/llama-swap, vLLM, LM Studio, ...). Required for any AI feature. |
| `LLM_MODEL` | unset | Model id for analysis, memory extraction, titles and plan import. Empty means `CHAT_MODEL`. |
| `CHAT_MODEL` | unset | Model id for the coach chat. Empty means `LLM_MODEL`. |
| `CHAT_REQUEST_TIMEOUT_SEC` / `CHAT_TURN_DEADLINE_SEC` | `120` / `240` | Per-request and whole-turn time budgets for the chat model |
| `ALLOW_GEMINI` | `false` | Self-hoster opt-in to Gemini. Also needs `GEMINI_FREE_TIER=false` (a paid key). |
| `GEMINI_FREE_TIER` | `true` | `true` keeps Gemini off even with `ALLOW_GEMINI`. It is also the RPM guardrail switch for the opt-in path. |
| `GEMINI_MODEL` / `GEMINI_FALLBACK_MODEL` / `GEMINI_ANALYSIS_MODEL` / `GEMINI_IMPORT_MODELS` / `GEMINI_REQUEST_TIMEOUT_SEC` | see `config.py` | Opt-in Gemini only. With the local provider and no `LLM_MODEL`/`CHAT_MODEL`, `GEMINI_MODEL`/`GEMINI_ANALYSIS_MODEL` are sent to the local endpoint as model ids (older self-hosted setups). |
| `EMBEDDING_PROVIDER` / `EMBEDDING_MODEL` / `EMBEDDING_DIM` | `openai` / `Qwen3-Embedding-0.6B` / `1024` | Coach memory embeddings on a self-hosted OpenAI-compatible endpoint (see [Embeddings](#embeddings)) |
| `GEMINI_EMBEDDING_MODEL` | `gemini-embedding-2` | Only with `EMBEDDING_PROVIDER=gemini` (opt-in) |

When `LLM_MODEL` or `CHAT_MODEL` is set, the local provider ignores the per-user model overrides in `auth.users.app_metadata` (`gemini_model`, `gemini_analysis_model`; `dependencies.get_user_config`), so a Gemini model name is never sent anywhere. The backend never reads user-editable `user_metadata` for model, tier, admin, or rate-limit decisions.

### Opt-in Gemini (self-hosters only)

To use Gemini, set `ALLOW_GEMINI=true`, `GEMINI_FREE_TIER=false` (a paid key) and `LLM_PROVIDER=gemini`. Then analysis, memory and titles use Gemini. `CHAT_LLM_PROVIDER=openai` with `CHAT_MODEL` keeps the chat on the local endpoint, and `GEMINI_FALLBACK_MODEL` covers its failures, with a reserve of the turn deadline kept for it. Plan import tries `GEMINI_IMPORT_MODELS`. Google Search grounding stays off even then.

### Plan import

`plan_import.py` sends one structured request (`response_schema`, which becomes an OpenAI `json_schema` `response_format`) to `LLM_MODEL`. Photos go to the vision model as `image_url` data URIs. Word, Excel, PDF and CSV documents reach it as text, extracted on upload by `services/file_parser.py`. If the request with photos fails and the conversation also has a plan document, the import is retried once from the document text alone.

### Data minimization

The model's profile context has no name, email or exact date of birth. It gets `age_band` (`"13-17"` or `"18+"`, from `date_of_birth` on the athlete's local date), gender and the physiology anchors (`ai_coach._summarize_athlete_profile`). `schedule_workout` no longer reads `display_name`.

### Identifier scrub before text leaves for a model

With `LLM_SCRUB_IDENTIFIERS=true` (the default), direct identifiers are stripped from everything sent to the chat/vision model and the embedding endpoint (`services/identifier_scrub.py`). This is data minimization ahead of any move to a hosted, third-party AI provider. It is not anonymization: the text the model gets still describes the athlete's training and health, and context may still point at a person.

What is replaced, with neutral placeholders:

| Identifier | Placeholder |
| --- | --- |
| Email addresses | `[email]` |
| US phone numbers (`617-555-0199`, `(617) 555-0199`, `+1 617 555 0199`, `tel:+16175550199`; space-only groups like `617 555 0199` only right after "call", "phone", "cell"...; a bare 10-digit run is never taken for one) | `[phone]` |
| The athlete's own names: `athletes.display_name` as a whole and each word of 3+ letters, whole words, any case (parts that are common English words or training terms, like "May" or "Tempo", only when capitalised) | `[athlete]` |
| Latitude/longitude pairs (4-8 decimals), `lat:`/`lng=` values, lone numbers with 6-8 decimals in coordinate range, and values under `lat`/`lng`/`start_latlng`-style keys in tool results | `[location]` |
| Street addresses (number + capitalised street name + St/Ave/Rd/Blvd/Dr/Ln/Ct/Ter/Pkwy/Hwy; not Way, Trail, Place, Square or Circle, which workout and route names use) | `[address]` |
| URLs with a query string, credentials, parameters in the fragment or a token-like path segment: path and query dropped, host kept. Plain page links (web-search sources) are left as they are | `https://host/[link]` |

Paces, heart rates, ranges, durations, dates, times, unrounded metric floats, zone and workout step names, UUIDs and activity ids are left alone (see `tests/test_identifier_scrub.py` for the false-positive cases).

Where it runs: `llm_provider._MeteredModels`, which every `generate_content` / `generate_content_stream` call goes through (chat, analysis, memory extraction, titles, debriefs, coach notifications, plan import), whichever provider serves it, and `memory.embed_texts` for embedding inputs. The text of system, user and model turns and of tool results is scrubbed. Tool calls the model emits (names and arguments) and our own parsed output are not changed. Only the outgoing copy is scrubbed: stored chat messages, stored memories, the safety guard and `coach_guard` checks all see the original text. Web-search queries (`coach_tools.handle_web_search`) use the same rules, removing the matches instead of replacing them.

The athlete's names are looked up once per athlete and cached in the process for 10 minutes (a minute when none is on file; dropped on a `display_name` change). Whose names: `identifier_scrub.use_athlete_names()` if set, else the athlete of the enclosing `for_athlete()` / `@scoped_to_athlete` scope (the coach turn, titles, the greeting, memory extraction, post-workout debriefs), else the `athlete_id` auth or the background job bound in the log context. When the flag is on, the coach prompt also says the athlete's name and contact details are withheld, so the coach doesn't address them by name, ask for them, or copy a placeholder into what it saves. `memory.sanitize_memory_text` drops memory facts that contain `[email]`, `[phone]`, `[address]`, `[location]` or `[link]` and turns `[athlete]` into "the athlete".

What is **not** stripped:

- Free-text health and training details (injuries, symptoms, medications, moods, race goals). The coach needs them; this is by design.
- Images sent to the vision model for plan import. They go as-is and may show names or other identifiers.
- Names of other people the athlete mentions, and identifiers in formats the rules don't cover (non-US phone numbers, addresses without a street suffix, place names).
- Names in the auth user's metadata: only `athletes.display_name` is used.

Self-hosters running the models on their own hardware can set `LLM_SCRUB_IDENTIFIERS=false`.

## Prompt Source

The coach instructions are read from:

```text
backend/app/prompts/coach_behavior.md
```

If that file is missing, the service falls back to a minimal "elite, data-driven performance coach" instruction.

The prompt tells the model to put private reasoning in the `internal_scratchpad` tool and wrap the athlete-facing reply in `<response>...</response>`. Only the last `<response>` block reaches the athlete. Without one, the backend strips `<scratchpad>` / `<think>` blocks and other reasoning scaffolding; text that is still only reasoning counts as a failed reply so the turn can ask again.

## Coach Endpoints

- `POST /v1/coach/message`: complete JSON response.
- `POST /v1/coach/message/async`: saves the user message and returns `status: "pending"`; the reply lands in `coach_messages` (with a push notification) when ready.
- `POST /v1/coach/stream`: Server-Sent Events streaming response.
- `POST /v1/coach/initialize`: warm coach context / opening message.
- `GET /v1/coach/conversations`: list threads.
- `POST /v1/coach/conversations`: create thread.
- `POST /v1/coach/conversations/{id}/read`: mark a thread read.
- `GET /v1/coach/conversations/{id}/messages`: read messages.
- `GET /v1/coach/conversations/{id}/progress`: progress steps of the reply being generated.
- `DELETE /v1/coach/conversations/{id}`: delete thread.
- `GET /v1/coach/memories`, `PATCH /v1/coach/memories/{id}`, `DELETE /v1/coach/memories/{id}`: view and edit long-term memories.
- `POST /v1/coach/upload-document`: upload a document attachment.

The mobile chat screen sends with `POST /v1/coach/message/async` and polls the messages and progress endpoints.

## Context Assembly

Before inference, the service builds a compact context from current athlete data:

- Profile: age band (13-17 / 18+), gender, units, timezone offset, HR/FTP/pace anchors. No name, email or date of birth.
- Biometrics: latest HRV, resting HR, sleep, recovery, readiness, strain, SpO2, skin temperature, and 7-day averages.
- Training load: latest `tss_history` row with CTL, ATL, TSB, and daily TSS.
- Conversation history: recent `coach_messages` in the active conversation.
- Memories: relevant `coach_memories` from pgvector similarity search.
- Attachments: uploaded document/image URLs when supplied.

Biometrics, profile and training-load parts are cached in process per athlete for 10 minutes, stamped with the athlete's Redis `body_version` (bumped by every data change, so a write on another replica retires the copy). Without Redis the cache lives 60 seconds.

## Tools

The coach exposes custom Python tools through Gemini function declarations:

| Tool | Purpose |
|---|---|
| `simulate_training_impact` | Project CTL, ATL, and TSB after a hypothetical TSS load. |
| `schedule_workout` | Create a structured planned workout in `training_plans`. |
| `schedule_workouts` | Schedule several planned sessions in one call. |
| `import_plan` | Read a plan the athlete shared (Word, Excel, PDF or photo) with the local model (vision for photos) and save it, replacing planned sessions on the dates it covers (up to 62 days). Limited to `PLAN_IMPORTS_PER_DAY` (default 5) per athlete per day. |
| `calculate_nutrition` | Estimate kJ, carb, fluid, and sodium targets for a planned effort. |
| `clear_training_plans` | Replace planned workouts in a date range; unless the athlete asked to clear, only days that then get new sessions are cleared. |
| `list_workouts` | List completed activities by athlete-local date range or sport. |
| `get_workout_summary` | Fetch TSS, zones, duration, and load metrics for one workout. |
| `get_workout_streams_window` | HR/power/pace through a segment or the whole session (averages of about 30 s past 15 min). |
| `log_workout` | Record a completed session the athlete reports in chat. |
| `update_workout` | Correct duration, power, or date on an existing workout. |
| `log_biometrics` | Save manual sleep, HRV, resting HR, or weight. |
| `get_athlete_zones` | HR zone boundaries plus FTP/threshold anchors. |
| `update_profile` | Change FTP, threshold pace/HR, max/resting HR, zone method, weight, height, units, time format or notification settings (same validation, anchor history and re-scoring as Settings). |
| `update_planned_workout` | Reschedule or edit one future planned workout. |
| `delete_planned_workout` | Remove one future planned workout. |
| `copy_planned_workout` | Copy a planned session (past, completed or upcoming) to another day, block for block. |
| `list_planned_workouts` | List planned workouts, past or future, with their blocks for a date range. |
| `get_training_load_series` | PMC history (daily TSS, CTL, ATL, TSB) for a date range. |
| `get_biometrics_for_dates` | Sleep/HRV/recovery for up to 7 specific dates. |
| `summarize_workouts` | Week/month or range rollup: TSS, hours, sport mix, hardest session. |
| `compare_workouts` | Side-by-side two completed workouts with numeric deltas. |
| `save_memory` | Persist an important athlete fact to `coach_memories`. |
| `update_memory` | Correct a saved memory by id. |
| `list_memories` | List recent memories (e.g. to pick the right race). |
| `internal_scratchpad` | Sink private model reasoning so it is never shown to the athlete. Dropped when every candidate model reasons natively (Gemini 3+ or `CHAT_MODEL`). |
| `web_search` | SearXNG search, the coach's only web search; added when `SEARXNG_URL` is set. Email addresses and the athlete's display name are stripped from the query before it leaves (`coach_tools.scrub_search_query`); a query that is only personal details is refused. |

Google Search grounding is never offered, on any model or key (`coach_tools.TOOLS` has no `google_search` tool, and `search_grounding_available` always returns `False`).

### Reading before answering

The prompt tells the coach to read a session before describing, judging or changing it, and the tool loop enforces it:

- A reply that quotes session figures (watts, sets, paces, splits, HR) when no session was read this turn is sent back once, and the next call can only be a read tool. A read that returned an error or nothing doesn't count. The forced call reaches the self-hosted model as OpenAI `tool_choice` (`llm_provider._gemini_tool_choice_to_openai`); before, it was only a request there.
- `update_planned_workout` with new blocks, before any planned session's blocks were read this turn (`list_planned_workouts`, or a copy or update result), saves nothing the first time and returns the current blocks to edit. Every such edit in the same round is held. A held edit doesn't count as a write, so a reply that says it was saved gets the usual "nothing was saved" check.
- Questions about sessions get at least 8 tool rounds.

### Matching an earlier session

When a message names a past day ("same as December 3rd", "12/3", "the 3rd", "last Thursday"), `session_reference.py` reads that day's planned sessions and recorded workouts and puts both in front of the model. The model copies them with `copy_planned_workout` instead of rebuilding them. If the message asks for a match and the model changed the calendar some other way, the backend compares the saved blocks (length, %FTP, HR zone) with the source: on a difference the model gets one chance to correct it, and a reply that still doesn't match carries a line saying so. If the athlete asked for the session with a change ("but 10 min shorter", "at 85%"), the check is reversed: a saved session still identical to the source means the change was never made.

`copy_planned_workout` only goes through onto a day the athlete named (in this message or one of their last two), or onto today when today has an open session of the same sport to replace. Otherwise the model is told to ask which day (`ai_coach._unnamed_copy_target`).

## Memory Pipeline

Long-term memory is stored in `coach_memories`:

- `athlete_id`
- `content`
- `memory_type` (`note` or `race`)
- `entity_key` (for upserts, e.g. one row per race)
- `event_date`
- `embedding vector(EMBEDDING_DIM)` (1024 by default; NULL until embedded)
- `embedding_model` (the `EMBEDDING_MODEL` that produced `embedding`)
- `created_at`, `updated_at`

The service embeds user queries and important facts with the configured embedding endpoint, retrieves the most relevant memories (top 5, cosine similarity above `EMBEDDING_MATCH_THRESHOLD`) through the `match_coach_memories` RPC, and stores new memories after replies (a separate extraction call) or through the `save_memory` / `update_memory` tools.

### Embeddings

Embeddings come from a self-hosted, OpenAI-compatible `POST {EMBEDDING_API_BASE_URL}/embeddings` endpoint (`services/memory.py`, `embed_texts`). Memory text is not sent to Google: Gemini embeddings are only used if a self-hoster explicitly sets `EMBEDDING_PROVIDER=gemini`.

| Setting | Default | Purpose |
|---|---|---|
| `EMBEDDING_PROVIDER` | `openai` | `openai` (any OpenAI-compatible `/v1/embeddings`), `gemini` (opt-in, uses `GEMINI_EMBEDDING_MODEL`), or `none` |
| `EMBEDDING_API_BASE_URL` | unset | Base URL including `/v1`, e.g. the cluster's QMD daemon container or a `llama-server --embedding` box |
| `EMBEDDING_API_KEY` | unset | Sent as `Authorization: Bearer ...` when set |
| `EMBEDDING_MODEL` | `Qwen3-Embedding-0.6B` | Model id the endpoint expects; also stored per row in `embedding_model` |
| `EMBEDDING_DIM` | `1024` | Vector length; must equal the `coach_memories.embedding` column |
| `EMBEDDING_REQUEST_TIMEOUT_SEC` | `10` | Per-request timeout |
| `EMBEDDING_QUERY_PREFIX` / `EMBEDDING_DOCUMENT_PREFIX` | empty | Optional text put in front of search queries / stored facts |
| `EMBEDDING_MATCH_THRESHOLD` | `0.50` | Minimum cosine similarity for retrieval |

**When the endpoint is unavailable** (unset, down, timing out, or returning vectors of the wrong length), nothing crashes and nothing falls back to another provider. Retrieval returns no memories, so the coach answers without them. New memories are still saved with `embedding` NULL, and `reembed_memories.py` fills them in later. After a connection error, timeout, 5xx/429 or wrong-length vector, the endpoint is skipped for 30 seconds, so an outage costs one timeout and not one per chat turn (a 4xx for one input doesn't start the pause). Editing a memory's text, in the app (`PATCH /v1/coach/memories/{id}`) or through the coach's `update_memory` tool, re-embeds it; if that fails, the new text is saved with no embedding rather than keeping the old vector.

**Model choice and licensing.** Pick one and record it in `MODEL_LICENSES.md`:

- **Qwen3-Embedding-0.6B** (recommended default): Apache-2.0, 1024 dimensions (it supports smaller sizes via MRL if the server truncates). Qwen recommends an instruction on queries only, e.g. `EMBEDDING_QUERY_PREFIX="Instruct: Given a question from an athlete, retrieve facts about the athlete that help answer it\nQuery: "` with no document prefix.
- **EmbeddingGemma-300M** (QMD's default model): 768 dimensions. It's under the Gemma Terms of Use: commercial use is allowed, but the Gemma Prohibited Use Policy has to be passed on to users (for example in the Terms of Service), and the Terms' notice has to ship with the model. Its recommended prefixes are `EMBEDDING_QUERY_PREFIX="task: search result | query: "` and `EMBEDDING_DOCUMENT_PREFIX="title: none | text: "`.

**Changing the model or dimension.** Vectors from different models can't be compared. Migration `20261231180000_local_embedding_dimension.sql` sets the column and the `match_coach_memories` RPC to 1024 dimensions, clears every existing (Gemini, 3072-dim) embedding and adds `embedding_model`. For another dimension, run it with `SET astraphe.embedding_dim = '768';` first, and set `EMBEDDING_DIM` to the same value. There's no vector index on purpose: the RPC always filters to one athlete, and an HNSW index would be searched before that filter, so it could return too few rows. Then rebuild the vectors:

```sh
cd backend
.venv/bin/python scripts/reembed_memories.py --dry-run   # counts pending rows, probes the endpoint
.venv/bin/python scripts/reembed_memories.py             # re-embeds in batches
```

The script re-embeds every row whose `embedding` is NULL or whose `embedding_model` differs from `EMBEDDING_MODEL`. It's idempotent and resumable: it stops when the endpoint fails, and running it again picks up where it left off. Changing `EMBEDDING_MODEL` at the same dimension needs only the script, not the migration. Retrieval passes `EMBEDDING_MODEL` to the RPC (`query_model`), which skips rows embedded by any other model, so until the script finishes those memories aren't retrieved rather than being compared with the wrong vectors.

## Message Persistence

Conversation state is stored in:

- `coach_conversations`
- `coach_messages`

Messages can include `image_urls` and document attachments. The app uploads coach images to the private `coach-uploads` Supabase Storage bucket and sends signed URLs with the message.

## Rate Limits And Access

AI rate limits are enforced per athlete with Redis-backed sliding windows when Redis is available (`dependencies.TIER_DEFAULTS`):

| Tier | Requests/min | Requests/hour | Requests/day |
|---|---:|---:|---:|
| `free` | 5 | 20 | 40 |
| `trial` | 6 | 60 | 150 |
| `premium` | 10 | 150 | 400 |

`rate_limit_rpm` and `rate_limit_rph` in `auth.users.app_metadata` override the minute/hour limits; an `rph` override above the daily limit also lifts the daily cap.

Tier gating uses `auth.users.app_metadata.tier`. A `trial` past `trial_ends_at` (default 14 days after signup) is treated as `free`, and the downgrade is written back to app metadata and `athletes.tier`.

Separately, `gemini_quota.py` has a requests-per-minute guardrail for Google's free tier. It only runs when Gemini is the provider. Gemini now needs a paid key (`GEMINI_FREE_TIER=false`), where the guardrail is also skipped, so with any allowed configuration it does nothing. Plan import's per-athlete daily count and its "model exhausted until Pacific midnight" flags are also shared through Redis.

## Screen-Level Analysis

Short analysis strings are implemented separately in `backend/app/routers/analysis.py` and `backend/app/services/analysis_cache.py`.

Routes include recovery, sleep, strain, training load, dashboard summary, workout, and time-in-zones analysis. Results are cached in `athlete_analyses` using a context fingerprint to avoid repeated model calls when data has not changed.

Free users receive deterministic fallback summaries; premium and trial users get model-generated analysis from the configured analysis model (with the deterministic text on errors or when the generation budget is used up).

## Operational Notes

- Synchronous SDK calls are run off the FastAPI event loop.
- The backend stores only the athlete-facing response in normal chat output.
- AI-generated training plan rows are normalized/sanitized before insertion.
- Garmin device push from generated workouts is stubbed in the `schedule_workout` tool response (`garmin_push.status = "stubbed"`).
- Google Search grounding is not used, so replies carry no grounding sources (`_extract_grounding_sources` returns `[]` for local responses).
- The billing kill switch (`infrastructure/billing-killswitch/`) disables the Generative Language API rather than unlinking billing, since unlinking would drop the project onto the free tier. With Gemini unused it has nothing to stop. It is no longer a hard stop for other Google Cloud spend, so keep the budget's email alerts on.
