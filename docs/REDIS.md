# Redis

Redis is optional in local development and **required in production** (self-hosted on Proxmox) so rate limits and activity stream caches are shared across API restarts.

## Uses

| Feature | Purpose |
|---|---|
| Global IP rate limit | Shared sliding-window request limit across API instances. |
| AI rate limits | Per-athlete minute/hour sliding windows for coach and analysis-heavy routes. |
| Activity stream cache | Cached Strava/activity stream payloads for workout detail views. |
| Workout zone cache | Cached zone distribution responses for repeated reads. |
| Body / start-up cache | `body:{athlete}:v{N}:{name}` for the Heart rate day, Weight, and the first page of workouts / biometrics; bumping `body_version:{athlete}` retires them all (who bumps: `app/core/body_cache.py`). TTLs 60 s to 30 min. |
| Coach context | Per-process cache stamped with `body_version`, so a write on either replica retires it. |
| Garmin MFA | `garmin_mfa:{state_token}`: encrypted pending login, 5 min, single use; the code can land on either replica. |
| Gemini RPM | `gemini_rpm:{model}`: one sliding window per model for all replicas (atomic Lua on Redis's clock). |
| Plan import quotas | `plan_import_exhausted:{model}` (expires at Google's daily reset) and `plan_imports:{athlete}:{day}`. |
| AI regeneration lock | `regen:{athlete}:{scope}`: SET NX, 120 s, released only by its holder; one replica regenerates an analysis. |

All of these fall back to process memory when Redis is unavailable (correct for one process, not shared across replicas).

Production Redis runs with `--maxmemory 256mb --maxmemory-policy volatile-lru`: under memory pressure only keys with a TTL are evicted (cache entries, rate-limit windows), never the TTL-less version counters (`zones_version:`, `body_version:`). Every cache key therefore needs a TTL.

Rate limiting falls back to an in-process dictionary if Redis is absent. That is fine for single-process local dev, but it is not shared across instances and resets on restart.

## Local Development

Start Redis from the repository root:

```bash
echo "REDIS_PASSWORD=$(openssl rand -hex 24)" >> .env   # once, in the repo root
docker compose up -d redis
```

Add this to `backend/.env`:

```env
REDIS_URL=redis://:<REDIS_PASSWORD>@127.0.0.1:6379
```

Stop Redis:

```bash
docker compose down
```

## Production (self-hosted)

Production runs on the Proxmox Docker host (`~/astraphe`), deployed via [`.github/workflows/deploy.yml`](../.github/workflows/deploy.yml). The API container must use the **Docker service hostname** for Redis on the shared `astraphe` network:

```env
REDIS_URL=redis://astraphe-redis:6379
```

| Container | Image | Role |
|-----------|-------|------|
| `astraphe-api` | GHCR `astraphe-api` | FastAPI |
| `astraphe-redis` | `redis:7-alpine` | Cache + rate limits |

Set `REDIS_URL` in the compose environment for `astraphe-api` on the server (not `localhost:6379` from inside the API container unless you intentionally bridge host networking).

See [DEPLOYMENT.md](./DEPLOYMENT.md) for the full deploy model.

## Health Check

`GET /health` reports Redis state:

```json
{
  "redis": "connected"
}
```

If Redis is unset or unreachable, the value is `unavailable` and the API continues with the in-memory fallback.

## Implementation

| File | Purpose |
|---|---|
| `backend/app/core/redis.py` | Async Redis client lifecycle and ping. |
| `backend/app/core/rate_limiter.py` | Redis sorted-set sliding window plus memory fallback. |
| `backend/app/services/analysis_cache.py` | Cache/fingerprint helpers for AI analysis. |
| `backend/app/routers/activity_detail.py` | Activity stream and zone cache use. |
| `docker-compose.yml` | Local Redis service. |
