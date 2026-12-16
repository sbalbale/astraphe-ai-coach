# Log search: Loki + Grafana

A self-hosted, CloudWatch-style log search for the k3s cluster. Every pod in the `astraphe` namespace has its logs collected, kept for **14 days**, and made searchable in Grafana. The deployment includes a dashboard and three alert rules.

| Component | What it does | Kind | Memory (request / limit) |
|---|---|---|---|
| Loki 3.5 | Stores and indexes logs on a 10 Gi Longhorn PVC | StatefulSet, 1 replica | 128 / 384 Mi |
| Grafana Alloy 1.9 | Streams pod logs through the Kubernetes API, parses the JSON and pushes it to Loki | Deployment, 1 replica | 64 / 256 Mi |
| Grafana 12 | UI, the **Astraphe backend** dashboard, and alerts | Deployment, 1 replica, 1 Gi PVC | 96 / 256 Mi |

In total it needs about 300–900 MB of RAM and a few percent of one CPU. Everything runs in its own `observability` namespace.

## What the app logs

- **Backend and MCP server:** one JSON object per line on stdout. The format is defined in `backend/app/core/log_config.py` and `mcp-server/astraphe_mcp/log_config.py`. Every line has `ts`, `level`, `logger` and `msg`, plus the following when they apply:
  - `request_id`: from the `X-Request-ID` header. The header is echoed back on every response, and every 500 body includes it.
  - `athlete_id` and `user_id`: set once auth resolves.
  - `route`: the route template, for example `/v1/workouts/{workout_id}`.
  - `job`: the background loop or task, for example `garmin_poll` or `coach.memory_extraction`.
  - `exc_type` and `exc`: the exception class and full traceback.
  - Any `extra=` fields.
- **Values that are redacted** before they are written:
  - Any field whose key looks like a token, secret, password, authorization header, cookie or API key.
  - Bearer tokens and JWTs that appear in message text.
- **Access line:** one per request, on logger `app.access`. It records `method`, `path`, `route`, `status`, `duration_ms` and `client_ip`. The level depends on the status: 5xx is ERROR, 4xx other than 401/404 is WARNING, `/health` is DEBUG, and everything else is INFO.
- **App errors:** the web and mobile app report uncaught errors, unhandled promise rejections and API 5xx responses to `POST /v1/client-log`. The backend logs each report on logger `client` with the last `request_id` the app saw. The client side is `mobile/src/lib/clientLog.ts`.

Loki labels are limited to `namespace`, `app`, `container`, `level` and `logger`, which keeps them few and bounded. Everything else stays in the JSON line, so filter on those fields with `| json`.

## Install

```sh
kubectl create namespace observability
kubectl -n observability create secret generic grafana-admin \
  --from-literal=admin-user=admin \
  --from-literal=admin-password="$(openssl rand -base64 24)"
# Alert email: Resend SMTP, reusing the backend's key and sender (copied on-cluster)
kubectl -n observability create secret generic grafana-smtp \
  --from-literal=password="$(kubectl -n astraphe get secret astraphe-env -o jsonpath='{.data.RESEND_API_KEY}' | base64 -d)" \
  --from-literal=from="<bare address from RESEND_FROM_EMAIL>" \
  --from-literal=alert-email="<where alerts go>"
kubectl apply -k infrastructure/observability
kubectl -n observability rollout status statefulset/loki deploy/alloy deploy/grafana
```

Open Grafana at **https://logs.astrapheai.com**, which sits behind Cloudflare Access, or on the LAN at **http://10.1.1.60:30300** (the cluster VIP, which moves to a healthy node; NodePort 30300 also answers on each node IP). Then go to Dashboards → Astraphe → Astraphe backend. Sign in as `admin` with the password from the Secret:

```sh
kubectl -n observability get secret grafana-admin -o jsonpath='{.data.admin-password}' | base64 -d
```

The production backend must log JSON. `LOG_FORMAT` defaults to `json` whenever `APP_ENV` is not `development`, so nothing needs to change in the `astraphe-api` Deployment. To get more detail for a while, set `LOG_LEVEL=DEBUG`.

### Public route (Cloudflare Access)

`logs.astrapheai.com` is set up as follows; recreate it the same way if needed:

1. **Access application** "AstrapheAI Grafana (logs)" for `logs.astrapheai.com`. It uses the same reusable allow-list policy as Supabase Studio and has a 24h session. Create it first, so the hostname is never reachable unprotected.
2. **DNS:** a proxied CNAME `logs` pointing to `<tunnel id>.cfargotunnel.com` for the "Astraphe AI" tunnel.
3. **Tunnel public hostname:** `logs.astrapheai.com` pointing to `https://10.1.1.60:443` with `matchSNItoHost`, like the other astrapheai.com hosts. Nginx Proxy Manager at 10.1.1.60 holds the matching proxy host and certificate, and forwards to Grafana.
4. **Grafana:** `GF_SERVER_ROOT_URL` in `grafana.yaml` is set to the public URL.

Don't expose Grafana publicly without Access in front of it.

### Alerts

`grafana/alerts.yaml` provisions three rules:

- **Backend error spike:** more than 20 ERROR lines in 5 minutes.
- **API 5xx responses:** more than 10 in 5 minutes.
- **Background job errors:** 3 or more ERROR lines carrying a `job` in 15 minutes.

Notifications go by email to the `astraphe-email` contact point, sent through Resend's SMTP relay. The recipient is the `alert-email` key of the `grafana-smtp` Secret, which keeps the address out of the repo. Alerts are grouped per rule, and a rule that keeps firing is re-sent every 4 hours. To change the recipient, update the Secret and restart Grafana (`kubectl -n observability rollout restart deploy/grafana`).

## Queries (Explore → Loki)

```logql
# Everything one request did, across both API replicas
{namespace="astraphe"} |= "3f9c0a7e..."           # paste the request_id

# Errors with tracebacks in the last hour
{namespace="astraphe", level="ERROR"} | json | exc != ""

# One athlete's activity
{namespace="astraphe"} | json | athlete_id="<uuid>"

# A background loop
{namespace="astraphe"} | json | job="garmin_poll"

# Slow requests
{namespace="astraphe", logger="app.access"} | json | duration_ms > 2000

# p95 latency by route
quantile_over_time(0.95, {namespace="astraphe", logger="app.access"} | json | unwrap duration_ms [5m]) by (route)

# App-side errors, with the backend request they hit
{namespace="astraphe", logger="client"} | json | line_format "{{.msg}} rid={{.client_request_id}}"
```

A user can report the request ID shown with an error, or you can find it in a `client` log line. Paste it into the dashboard's **Search** box to see the client error, the access line and the backend traceback together.

## Operations

- **Retention:** set `limits_config.retention_period` in `loki-config.yaml` (336h = 14 days). The compactor deletes old chunks.
- **Disk:** both PVCs use `longhorn`, the same replicated storage as `monitoring/prometheus-server`, so the pods can reschedule to any node. The StorageClass is named explicitly because the cluster has two defaults (`local-path` and `longhorn`). Loki gets 10 Gi, which is far more than 14 days of this app needs. Longhorn volumes can be expanded in place.
- **Upgrades:** the image tags are pinned in `loki.yaml`, `alloy.yaml` and `grafana.yaml`. Bump them deliberately.
- **Other namespaces:** add them to `namespaces.names` in `config.alloy`, for example `supabase` for GoTrue and PostgREST. Lines that aren't JSON are kept as plain text.
- **Local development:** the backend logs readable text when `APP_ENV=development`. Set `LOG_FORMAT=json` to see exactly what Loki receives.
