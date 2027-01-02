# Observability: Loki + Tempo + Grafana + Prometheus

Self-hosted logs, traces, metrics, dashboards and alerts for the k3s cluster.

- **Logs:** every pod in the `astraphe` and `supabase` namespaces, plus Kubernetes events from those and `observability`, kept for **30 days** and searchable in Grafana. Security streams (the backend's `app.security` audit logger and the Supabase auth container) are kept for **1 year** (`retention_stream` in `loki-config.yaml`; see `docs/INCIDENT_RESPONSE.md`).
- **Scope:** this stack covers Astraphe only, not the rest of the homelab. Logs, events and the workload and volume alerts are limited to the `astraphe`, `supabase` and `observability` namespaces. Node, disk and Longhorn-capacity alerts stay cluster-wide, because Astraphe runs on that hardware.
- **Traces:** the backend's OpenTelemetry traces, kept for **7 days** in Tempo and linked both ways with the logs (see [Traces](#traces)).
- **Metrics:** the existing `monitoring/prometheus-server` (Helm, 30-day retention, capped at 18 GB on a 20 Gi volume) is a Grafana datasource. It scrapes host node-exporter on all three nodes, cAdvisor, the kubelet, kube-state-metrics and the API server, plus the backend and MCP pods once they are annotated (see [Service metrics](#service-metrics)), the Redis and Postgres exporters and Longhorn (see [Databases and storage](#databases-and-storage)).
- **Dashboards:** the **Astraphe service** metrics dashboard (with slow and failed traces) and the **Astraphe backend** log dashboard, plus seven vendored cluster, node and database dashboards in the **Infra** folder.
- **Alerts:** three log-based rules on the backend, three security rules, fourteen metric rules on the cluster, databases and storage, and one on Flux syncs, all emailed.

| Component | What it does | Kind | Memory (request / limit) |
|---|---|---|---|
| Loki 3.5 | Stores and indexes logs on a 10 Gi Longhorn PVC | StatefulSet, 1 replica | 128 / 384 Mi |
| Tempo 2.10 | Receives OTLP traces and stores them on a 10 Gi Longhorn PVC; TraceQL search | StatefulSet, 1 replica | 128 / 512 Mi |
| Grafana Alloy 1.9 | Streams pod logs through the Kubernetes API, parses the JSON and pushes it to Loki | Deployment, 1 replica, 1 Gi PVC | 64 / 256 Mi |
| Grafana 12 | UI, dashboards, and alerts | Deployment, 1 replica, 1 Gi PVC | 96 / 256 Mi |
| redis_exporter 1.100 | Redis metrics for `astraphe/astraphe-redis` | Deployment, 1 replica | 16 / 64 Mi |
| postgres_exporter 0.21 | Postgres metrics for `supabase/supabase-db` | Deployment, 1 replica | 32 / 128 Mi |

In total it needs about 0.5–1.6 GB of RAM and a few percent of one CPU. Everything runs in its own `observability` namespace. A kustomize patch (`keep-off-4ls2.yaml`) keeps all six pods off `k3s-4ls2`, the smallest node.

## What the app logs

- **Backend and MCP server:** one JSON object per line on stdout. The format is defined in `backend/app/core/log_config.py` and `mcp-server/astraphe_mcp/log_config.py`. Every line has `ts`, `level`, `logger` and `msg`, plus the following when they apply:
  - `request_id`: from the `X-Request-ID` header. The header is echoed back on every response, and every 500 body includes it.
  - `athlete_id` and `user_id`: set once auth resolves.
  - `route`: the route template, for example `/v1/workouts/{workout_id}`.
  - `job`: the background loop or task, for example `garmin_poll` or `coach.memory_extraction`.
  - `exc_type` and `exc`: the exception class and full traceback.
  - `trace_id` and `span_id`: the active OpenTelemetry span (backend only). See [Traces](#traces).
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
kubectl apply --server-side -k infrastructure/observability
kubectl -n observability rollout status statefulset/loki statefulset/tempo deploy/alloy deploy/grafana
```

Use `--server-side`: the infra dashboards ConfigMap is bigger than the 256 KiB `last-applied-configuration` annotation that client-side apply writes.

### Applying changes

Flux applies this stack from `main` (see [`clusters/README.md`](../../clusters/README.md)). Merge your change and Flux rolls it out within about a minute. It also deletes superseded hash-suffixed ConfigMaps. Don't `kubectl apply` it by hand: Flux reverts hand changes within 10 minutes. For an emergency fix, run `flux suspend kustomization observability` first.

- `.gitattributes` forces LF in this directory. A CRLF checkout would change every hash and roll every pod.

Until Flux is bootstrapped, apply by hand as before: render locally and pipe to a node with `kubectl kustomize infrastructure/observability | ssh root@k3s-5h03 'kubectl apply --server-side --force-conflicts -f -'`.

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

### Dashboards

- **Astraphe → Astraphe service** (`grafana/astraphe-service.json`): Prometheus RED, slow and failed traces, background work, LLM, MCP and pod panels. See [Service metrics](#service-metrics).
- **Astraphe → Astraphe backend** (`grafana/astraphe-backend.json`): Loki-based request, error and log panels.
- **Infra** (`grafana/dashboards/`, sources and licenses in `NOTICE.md`): Node Exporter Full; Kubernetes Global / Namespaces / Nodes / Pods; Redis and PostgreSQL (see [Databases and storage](#databases-and-storage)). They use the `prometheus` datasource uid.

### Alerts

`grafana/alerts.yaml` provisions these rules, in three groups.

**Astraphe** (Loki):

- **Backend error spike:** more than 20 ERROR lines in 5 minutes.
- **API 5xx responses:** more than 10 in 5 minutes.
- **Background job errors:** 3 or more ERROR lines carrying a `job` in 15 minutes.

**Astraphe security** (`astraphe-security` group, label `kind=security`; runbook in `docs/INCIDENT_RESPONSE.md`):

- **API 401/403 spike:** more than 50 refused requests in 10 minutes (Prometheus `astraphe_http_requests_total`).
- **Admin route used:** any `admin.*` event on the `app.security` logger in 5 minutes, including refusals of the admin account (no MFA, third-party token). Non-admins refused on admin routes don't count here; the 401/403 spike alert covers floods. Fires when you do admin work yourself.
- **MCP client registered:** any `POST .../oauth/clients/register` in the `supabase` namespace's logs in 15 minutes.

**Infra** (Prometheus, one alert per node, pod or volume):

| Rule | Fires when | For |
|---|---|---|
| Node memory above 90% | `1 - MemAvailable/MemTotal` > 0.9 (k3s-4ls2 is the smallest node) | 10m |
| Node disk above 85% | an ext4 filesystem (`/`, `/var/lib/longhorn`) is > 85% full | 15m |
| PVC above 85% | `kubelet_volume_stats_used_bytes / capacity` > 0.85 | 15m |
| Container crash looping | a container is waiting in `CrashLoopBackOff` | 5m |
| Container OOM killed | a container restarted in the last 10 minutes and its last termination was `OOMKilled` | – |
| Workload has unavailable replicas | a Deployment, StatefulSet or DaemonSet in `astraphe`, `supabase`, `observability` or `flux-system` has unavailable replicas | 10m |
| Flux sync failing | 3 or more `Warning` events on Flux's Kustomizations or GitRepository in 15 minutes (Loki, from Alloy's events source). Usually a sync that keeps failing, so the last merge may not be live; check `flux get all -A`. See `clusters/README.md` | – |
| Node exporter down | `up{job="host-node-exporter"}` is 0, or the series is missing (15m covers a planned reboot, about 10 minutes) | 15m |
| Redis down | `redis_up` is 0, the exporter target is down, or there is no data | 5m |
| Redis memory near maxmemory | `used_memory / maxmemory` > 0.9 (only when maxmemory is set) | 15m |
| Postgres down | `pg_up` is 0, the exporter target is down, or there is no data | 5m |
| Postgres connections above 80% | `sum(pg_stat_activity_count) / max_connections` > 0.8 | 5m |
| Postgres long-running transaction | a client backend's transaction has been active or idle in transaction for over 15 minutes | – |
| Longhorn volume not healthy | a volume is degraded or faulted, or attached with unknown robustness (detached volumes report unknown and are ignored). Longhorn waits 600 s before it rebuilds a replica lost to a reboot, then rebuilds | 30m |
| Longhorn node storage scheduling above 90% | estimated scheduled storage / (capacity − reserved) > 0.9 on a node (see below) | 15m |

Notifications go by email through Resend's SMTP relay. Astraphe alerts use the `astraphe-email` contact point, which also emails when an alert resolves. Infra alerts are routed (on `grafana_folder=Infra`) to `astraphe-infra-email`, the same email with resolved messages turned off, because most Infra alerts clear on their own. Both send to the same recipient, the `alert-email` key of the `grafana-smtp` Secret, which keeps the address out of the repo. Alerts are grouped per rule, and a rule that keeps firing is re-sent every 4 hours. To change the recipient, update the Secret and restart Grafana (`kubectl -n observability rollout restart deploy/grafana`).

## Service metrics

The backend and the MCP server each serve Prometheus metrics at `/metrics` on port **9464**, on a separate listener inside the pod. The port is in neither Service, so it can't be reached through the API, the MCP endpoint or the tunnel; only Prometheus scrapes it, by pod IP. The port defaults to 9464 outside development; `METRICS_PORT=0` turns it off.

| App | Metrics |
|---|---|
| Backend (`app=astraphe-api`) | `astraphe_http_requests_total{method,route,status}`, `astraphe_http_request_duration_seconds{method,route}`, `astraphe_http_requests_in_progress`. The route is the template, or `unmatched` for unknown paths. |
| | `astraphe_background_task_runs_total{task,outcome}`, `astraphe_background_task_duration_seconds{task}`, `astraphe_background_tasks_in_progress{task}` |
| | `astraphe_loop_iterations_total{loop,outcome}`, `astraphe_loop_last_success_timestamp_seconds{loop}` |
| | `astraphe_llm_requests_total{provider,model,outcome}`, `astraphe_llm_request_duration_seconds{provider,model}`, `astraphe_llm_tokens_total{provider,model,kind}` |
| | `process_*` and `python_gc_*` from prometheus_client |
| MCP (`app=astraphe-mcp`) | `astraphe_mcp_http_requests_total{method,status}`, `astraphe_mcp_http_request_duration_seconds{method}` |
| | `astraphe_mcp_tool_calls_total{tool,outcome}`, `astraphe_mcp_tool_call_duration_seconds{tool}` |

The `_duration_seconds` metrics are histograms. Prometheus's `kubernetes-pods` job adds `namespace`, `pod` and the pod labels, including `app`.

### Scrape annotations

The `kubernetes-pods` job only scrapes pods annotated with `prometheus.io/scrape`. The `astraphe-api` and `astraphe-mcp` Deployment manifests aren't in this repo, and CI only runs `kubectl set image`, so the annotations are part of the hand-applied patches in `infrastructure/app-deployments/` (with resources and probes). They were applied on 2026-12-15 and persist across deploys. Until an image that serves `/metrics` is running, the targets show as down.

Within a couple of minutes, `up{job="kubernetes-pods", namespace="astraphe"}` should show three targets at 1 (Grafana → Explore → Prometheus, or http://localhost:9090/targets after `kubectl -n monitoring port-forward svc/prometheus-server 9090:80`; Prometheus has no auth, so it is ClusterIP only and not on the LAN).

### Dashboard

**Astraphe → Astraphe service** (`grafana/astraphe-service.json`) is built on these metrics, plus cAdvisor and kube-state-metrics for the pods. Its rows:

- **Overview:** request rate, 5xx ratio, p95 latency, ready API replicas, restarts in the last 24h, LLM error rate.
- **HTTP:** rate, 5xx and p50/p95/p99 latency per route, and a per-route table. Filter with the `$route` and `$pod` variables.
- **Traces (Tempo):** the slowest API traces over 1 s and the traces with errors in the selected range. Click a trace ID to open the trace. See [Traces](#traces).
- **Background work:** task runs, duration and concurrency; loop errors; time since each loop last succeeded (orange at 2h, red at 4h, because `garmin_poll` runs hourly).
- **LLM** and **MCP server:** calls by model, tool and outcome; latency; tokens per hour.
- **Pods:** CPU and memory working set (with the limit, if one is set), restarts, process RSS.
- **Logs:** errors by logger and the ERROR lines, with a link to the Astraphe backend dashboard.

Until the scrape is enabled, only the Pods row (apart from process RSS), the replica and restart stats, and the Logs row have data.

## Databases and storage

Two exporters in `exporters.yaml` and a Longhorn scrape job give Prometheus the database and storage metrics. The exporters have no Service: the `kubernetes-pods` job scrapes them through their `prometheus.io/*` pod annotations, so their series carry `app="redis-exporter"` or `app="postgres-exporter"`.

| Source | Scraped from | Metrics |
|---|---|---|
| Redis (`astraphe/astraphe-redis`) | `redis-exporter` pod, port 9121 (`oliver006/redis_exporter`) | `redis_*`: `redis_up`, memory against `maxmemory`, clients, keyspace hits, evictions, commands |
| Supabase Postgres (`supabase/supabase-db`) | `postgres-exporter` pod, port 9187 (`prometheuscommunity/postgres-exporter`) | `pg_*` from the default collectors: `pg_up`, `pg_stat_activity_*`, `pg_stat_database_*`, `pg_settings_*`, locks, bgwriter, WAL, per-table stats |
| Longhorn 1.7 | `longhorn-manager` pods (`longhorn-backend:9500/metrics`), job `longhorn` | `longhorn_volume_*`, `longhorn_node_*`, `longhorn_disk_*`, `longhorn_instance_manager_*` |

- **Longhorn scrape job:** it lives in the Prometheus Helm values (`prometheus-values.yaml`), not here. Each manager reports only the volumes it owns, so a volume's series move between nodes as it moves.
- **Postgres collectors:** the defaults. `stat_statements` is off: it errors on every scrape when the extension isn't on the role's `search_path` (Supabase installs it in `extensions`). The exporter holds two connections (it hard-codes one pool for `pg_up` and one for the collectors).
- **Images:** pinned in `exporters.yaml`. postgres_exporter 0.22 drops the `DATA_SOURCE_URI` variable, which is why the URI is passed as `--datasource.uri`.

### Postgres role

The exporter logs in as `prometheus_exporter`, a login role with `pg_monitor` only (read access to the statistics views, no table data), `CONNECTION LIMIT 3` and `statement_timeout` 10s. Its password lives only in the `postgres-exporter` Secret in `observability`. To recreate it (run `psql` as `supabase_admin` or `postgres` in `supabase-db-0`):

```sh
PW="$(openssl rand -base64 24)"
kubectl -n supabase exec -i supabase-db-0 -- psql -U supabase_admin -d postgres -v ON_ERROR_STOP=1 -v pw="$PW" <<'SQL'
CREATE ROLE prometheus_exporter LOGIN PASSWORD :'pw' CONNECTION LIMIT 3;  -- or ALTER ROLE ... PASSWORD
GRANT pg_monitor TO prometheus_exporter;
ALTER ROLE prometheus_exporter SET statement_timeout = '10s';
SQL
kubectl -n observability create secret generic postgres-exporter \
  --from-literal=username=prometheus_exporter --from-literal=password="$PW" \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n observability rollout restart deploy/postgres-exporter
```

### TLS to Postgres

The exporter connects with `sslmode=disable`, because `supabase-db` runs with `ssl = off` (checked 2027-01-01). The connection stays on the in-cluster pod network, and the `postgres-exporter-egress` NetworkPolicy limits where the exporter can connect. To encrypt it, turn SSL on in Postgres first, then switch the exporter to `sslmode=require` (encrypted, server certificate not verified) or `verify-full` with the CA mounted. Switching while SSL is off stops the exporter from connecting, and **Postgres down** fires. Check with:

```sh
kubectl -n supabase exec supabase-db-0 -- psql -U supabase_admin -d postgres -Atc 'SHOW ssl'   # "on" before using require
```

If it prints `off`, turn SSL on first, or apply the rest of this kustomization and hold `exporters.yaml` at the previous revision until it is on. A self-signed certificate is enough for `require`. Postgres needs `ssl_cert_file` and `ssl_key_file` (`SHOW ssl_cert_file;`) to exist, be readable by the `postgres` user, and the key to be mode 0600; then `ALTER SYSTEM SET ssl = on; SELECT pg_reload_conf();`. Check `SHOW ssl` again before applying. Turning SSL on doesn't affect clients that don't ask for it (Supabase's own services connect without TLS inside the cluster).

Afterwards, `pg_stat_ssl` shows the exporter's connections with `ssl = t`:

```sh
kubectl -n supabase exec supabase-db-0 -- psql -U supabase_admin -d postgres -Atc \
  "select a.usename, s.ssl, s.version from pg_stat_ssl s join pg_stat_activity a using (pid) where a.usename = 'prometheus_exporter'"
```

### Redis password

The Redis exporter authenticates as `default` with the `password` key of the `redis-exporter` Secret in `observability`. The Secret is optional: without it the exporter connects without a password, so the manifest can be applied before the Redis password rollout. Create it as part of that rollout ([`../redis/README.md`](../redis/README.md)), then `kubectl -n observability rollout restart deploy/redis-exporter`.

### Dashboards

Both are in the **Infra** folder; sources and licenses are in `grafana/dashboards/NOTICE.md`.

- **Infra / Redis** (`redis.json`, grafana.com 763 by the redis_exporter author): memory against maxmemory, clients, commands, hit ratio, evictions, network.
- **Infra / PostgreSQL** (`postgres.json`, the postgres_exporter mixin dashboard): transactions, row activity, buffers, cache hit ratio, deadlocks, connections per database.
- **Longhorn** is not vendored: the dashboard linked from the Longhorn docs (grafana.com/dashboards/17626) has no license, so it can't be redistributed here. To use it, import it by ID in Grafana (**Dashboards → New → Import**, ID `17626`) and pick the `prometheus` datasource. The Longhorn alerts below don't depend on it.

### Alerts

Seven rules in the `infrastructure` group cover these (see the [alert table](#alerts)):

- **Redis down** and **Postgres down** also fire when the exporter isn't scraped or the series are missing (`noDataState: Alerting`), so a deleted exporter doesn't go quiet.
- **Redis memory** compares `used_memory` with `maxmemory` (256 MB, `volatile-lru`) and is silent when no maxmemory is set.
- **Postgres long-running transaction** uses `pg_stat_activity_max_tx_duration` for client backends (walsenders, pg_cron and other background workers are excluded) in `active` or `idle in transaction` state, over 900 s.
- **Longhorn node storage scheduling** is an estimate, because Longhorn 1.7 exports no "scheduled" metric. It divides the sum of all volume sizes by each node's capacity minus its reservation. That matches Longhorn's own check (Node → disk "Scheduled" against `(capacity − reserved) × over-provisioning 100%`) as long as every volume has a replica on every node, which holds with 3 replicas on 3 nodes. Volumes with fewer replicas make it overestimate. Past 100%, new replicas and expansions can't be scheduled; this is the limit that blocked a recent volume resize.

## Traces

The backend exports OpenTelemetry traces over OTLP/HTTP to `http://tempo.observability.svc.cluster.local:4318`, with `service.name` `astraphe-api`. The endpoint is set by `OTEL_EXPORTER_OTLP_ENDPOINT` in `infrastructure/app-deployments/astraphe-api.patch.yaml`. The MCP server doesn't send traces yet.

Tempo runs as a single binary (`tempo.yaml`, config in `tempo-config.yaml`) with local storage: the WAL and the blocks live on its 10 Gi Longhorn PVC. The compactor deletes blocks after **7 days** (`compactor.compaction.block_retention`). It listens for OTLP on 4317 (gRPC) and 4318 (HTTP), and Grafana queries it on 3200. Nothing outside the cluster can reach it.

Logs and traces link both ways:

- **Log → trace:** every backend line with a `trace_id` has a **View trace** link in Explore and in log panels (a derived field on the Loki datasource).
- **Trace → logs:** in the trace view, **Logs for this span** opens Loki at `{namespace="astraphe"} |= "<trace id>" | json | trace_id="<trace id>"`, with the span's time range widened by 5 minutes each way. It returns every line of the trace, not just that span.
- **Trace → metrics:** server spans that carry `http.route` also link to the route's request rate and p95 in Prometheus.

The **Traces (Tempo)** row on Astraphe → Astraphe service lists the slowest traces over 1 s and the traces with errors. Click a trace ID to open it.

### Queries (Explore → Tempo → TraceQL)

```traceql
# Slow requests
{resource.service.name="astraphe-api" && kind=server && duration > 1s}

# Requests that failed (any span with error status)
{resource.service.name="astraphe-api" && status=error}

# One route
{resource.service.name="astraphe-api" && span.http.route="/v1/workouts/{workout_id}"}

# One athlete's requests (enduser.id is the athlete_id, set on the server span)
{resource.service.name="astraphe-api" && span.enduser.id="<athlete_id>"}

# p95 latency by route, as a graph (TraceQL metrics, last hour or so only)
{resource.service.name="astraphe-api" && kind=server} | quantile_over_time(duration, .95) by (span.http.route)
```

TraceQL metrics (`rate()`, `quantile_over_time()` and Grafana's Traces Drilldown) come from Tempo's `local-blocks` processor, which only keeps recent data (about an hour). Use the Prometheus panels for anything longer. The span-metrics and service-graph processors are off because they would need remote write into Prometheus.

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

# Supabase auth (GoTrue) errors
{namespace="supabase", app="auth"} | json | level="error"

# Kubernetes warnings: failed probes, scheduling, OOM kills, evictions
{job="kubernetes-events"} | json | type="Warning"
{job="kubernetes-events", namespace="astraphe"} | json | line_format "{{.kind}}/{{.name}} {{.reason}}: {{.msg}}"
```

A user can report the request ID shown with an error, or you can find it in a `client` log line. Paste it into the dashboard's **Search** box to see the client error, the access line and the backend traceback together.

## Operations

- **Metrics retention:** `monitoring/prometheus-server` is a Helm release (chart `prometheus-community/prometheus` 29.37.0). Its complete values live in `prometheus-values.yaml`: 30 days with an 18 GB cap on a 20 Gi Longhorn volume, the host node-exporter targets and the Longhorn scrape job. Apply changes on the k3s VM with `KUBECONFIG=/etc/rancher/k3s/k3s.yaml helm upgrade prometheus prometheus --repo https://prometheus-community.github.io/helm-charts -n monitoring --version 29.37.0 -f - --wait < prometheus-values.yaml` (pipe it in through `qm guest exec 200 --pass-stdin 1`; `--repo` because the VM has no `prometheus-community` repo entry). Use the whole file, not `--reuse-values --set`, so the repo stays the source of truth. Keep the size cap below the volume size, or the disk fills before old blocks are deleted.
- **Network policies:** Prometheus is ClusterIP only (it has no auth); reach its UI with `kubectl -n monitoring port-forward svc/prometheus-server 9090:80`. Ingress to the `observability` and `astraphe` namespaces and to `prometheus-server` is limited by the NetworkPolicies in [`../network-policies`](../network-policies/README.md). A new flow into these pods (a new exporter, a new Grafana datasource) needs a rule there.
- **Planned maintenance:** before rebooting a k3s node, silence its alerts with `maintenance-silence.sh`, run on a k3s server node (for example `ssh root@10.1.1.200 'bash -s -- start k3s-5h03' < infrastructure/observability/maintenance-silence.sh`). `start <node> [minutes]` (default 45) creates three silences, for `node=<node>`, for `instance=<node IP>:9100` and for the Longhorn volume rule (its alerts are per volume, and a reboot degrades every volume with a replica on that node), and prints their ids. `end <id>...` expires them early; otherwise they lapse on their own. It reaches Grafana through `kubectl port-forward` and reads the admin login from the `grafana-admin` Secret at run time, without printing it.
- **Longhorn capacity:** Longhorn puts a replica of each volume on three of the four nodes, and it refuses to create or grow a replica once a disk's *promised* space (the sum of its replicas' full sizes) exceeds its size minus the reserved space, however little is actually written. Each node's Longhorn disk is the VM's `scsi1` (ext4 directly on the device, mounted at `/var/lib/longhorn`): 160 GiB on all four, with 10 GiB reserved on k3s-5082/k3s-5h03/k3s-vcv2 and 6 GiB on k3s-4ls2. To grow one: `qm resize <vmid> scsi1 +<n>G` on its Proxmox host, then in the VM rescan the device (`echo 1 > /sys/class/block/<sdX>/device/rescan`) and `resize2fs /dev/<sdX>`. Longhorn picks up the new size within a minute. The "Longhorn node storage scheduling above 90%" alert warns first.
- **Retention:** set `limits_config.retention_period` in `loki-config.yaml` (720h = 30 days). The compactor deletes old chunks. For traces, set `compactor.compaction.block_retention` in `tempo-config.yaml` (168h = 7 days).
- **Disk:** every PVC uses `longhorn`, the same replicated storage as `monitoring/prometheus-server`, so the pods can reschedule to any node. The StorageClass is named explicitly because the cluster has two defaults (`local-path` and `longhorn`). Loki and Tempo get 10 Gi each, which is far more than this app needs. Longhorn volumes can be expanded in place.
- **Alloy positions:** Alloy keeps its read position for each container in `--storage.path`, on the 1 Gi `alloy-data` PVC. A restart resumes where it stopped instead of re-reading whole container logs, which Loki would reject as "entry too far behind".
- **Upgrades:** the image tags are pinned in `loki.yaml`, `tempo.yaml`, `alloy.yaml` and `grafana.yaml`. Bump them deliberately. Tempo's config keys change between versions, so read its release notes first (3.x drops the ingester and compactor). Grafana 12.4+ runs a one-way storage migration on the `grafana-data` SQLite DB. Take a Longhorn snapshot of `grafana-data` before upgrading; roll back by restoring the snapshot, never by reverting the image tag.
- **Namespaces:** logs come from `namespaces.names` in `config.alloy`, events from `loki.source.kubernetes_events` `namespaces`, and the workload and volume alerts filter on `namespace=~"astraphe|supabase|observability"` (`pvc_namespace` for Longhorn). Keep the three in step if Astraphe gains a namespace. Lines that aren't JSON are kept as plain text.
- **Events:** `loki.source.kubernetes_events` watches the Astraphe namespaces (the ClusterRole grants `events` get/list/watch) and writes JSON lines under `job="kubernetes-events"`. The API server only keeps events for about an hour; Loki keeps them for 30 days.
- **Local development:** the backend logs readable text when `APP_ENV=development`. Set `LOG_FORMAT=json` to see exactly what Loki receives.
