# Observability: Loki + Grafana + Prometheus

Self-hosted logs, metrics, dashboards and alerts for the k3s cluster.

- **Logs:** every pod in the `astraphe`, `supabase` and `npm` namespaces, plus Kubernetes events from all namespaces, kept for **14 days** and searchable in Grafana.
- **Metrics:** the existing `monitoring/prometheus-server` (Helm, 15-day retention) is a Grafana datasource. It scrapes host node-exporter on all three nodes, cAdvisor, the kubelet, kube-state-metrics and the API server, plus the backend and MCP pods once they are annotated (see [Service metrics](#service-metrics)).
- **Dashboards:** the **Astraphe service** metrics dashboard and the **Astraphe backend** log dashboard, plus five vendored cluster/node dashboards in the **Infra** folder.
- **Alerts:** three log-based rules on the backend and seven metric rules on the cluster, all emailed.

| Component | What it does | Kind | Memory (request / limit) |
|---|---|---|---|
| Loki 3.5 | Stores and indexes logs on a 10 Gi Longhorn PVC | StatefulSet, 1 replica | 128 / 384 Mi |
| Grafana Alloy 1.9 | Streams pod logs through the Kubernetes API, parses the JSON and pushes it to Loki | Deployment, 1 replica | 64 / 256 Mi |
| Grafana 12 | UI, dashboards, and alerts | Deployment, 1 replica, 1 Gi PVC | 96 / 256 Mi |

In total it needs about 300–900 MB of RAM and a few percent of one CPU. Everything runs in its own `observability` namespace. A kustomize patch (`keep-off-x1c5.yaml`) keeps all three pods off `k3s-x1c5`, the memory-tight node.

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
kubectl apply --server-side -k infrastructure/observability
kubectl -n observability rollout status statefulset/loki deploy/alloy deploy/grafana
```

Use `--server-side`: the infra dashboards ConfigMap is bigger than the 256 KiB `last-applied-configuration` annotation that client-side apply writes.

### Applying changes

CI does not deploy this stack; apply it by hand. There is no kubeconfig on the dev machine, so render locally and pipe it to the k3s VM:

```sh
kubectl kustomize infrastructure/observability > obs.yaml
ssh root@10.1.1.20 'qm guest exec 200 --pass-stdin 1 -- k3s kubectl apply --server-side --force-conflicts -f -' < obs.yaml
```

- `--force-conflicts` is only needed while fields still belong to the original client-side apply (Loki's `volumeClaimTemplates`, which are unchanged).
- kustomize hash-suffixes every generated ConfigMap. After a change, delete the superseded ones (`kubectl -n observability get cm`).
- `.gitattributes` forces LF in this directory. A CRLF checkout would change every hash and roll every pod.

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

- **Astraphe → Astraphe service** (`grafana/astraphe-service.json`): Prometheus RED, background work, LLM, MCP and pod panels. See [Service metrics](#service-metrics).
- **Astraphe → Astraphe backend** (`grafana/astraphe-backend.json`): Loki-based request, error and log panels.
- **Infra** (`grafana/dashboards/`, sources and licenses in `NOTICE.md`): Node Exporter Full, and Kubernetes Global / Namespaces / Nodes / Pods. They use the `prometheus` datasource uid.

### Alerts

`grafana/alerts.yaml` provisions these rules, in two groups.

**Astraphe** (Loki):

- **Backend error spike:** more than 20 ERROR lines in 5 minutes.
- **API 5xx responses:** more than 10 in 5 minutes.
- **Background job errors:** 3 or more ERROR lines carrying a `job` in 15 minutes.

**Infra** (Prometheus, one alert per node, pod or volume):

| Rule | Fires when | For |
|---|---|---|
| Node memory above 90% | `1 - MemAvailable/MemTotal` > 0.9 (k3s-x1c5 normally sits around 70–76%) | 10m |
| Node disk above 85% | an ext4 filesystem (`/`, `/var/lib/longhorn`) is > 85% full | 15m |
| PVC above 85% | `kubelet_volume_stats_used_bytes / capacity` > 0.85 | 15m |
| Container crash looping | a container is waiting in `CrashLoopBackOff` | 5m |
| Container OOM killed | a container restarted in the last 10 minutes and its last termination was `OOMKilled` | – |
| Workload has unavailable replicas | a Deployment, StatefulSet or DaemonSet has unavailable replicas | 10m |
| Node exporter down | `up{job="host-node-exporter"}` is 0, or the series is missing | 5m |

Notifications go by email to the `astraphe-email` contact point, sent through Resend's SMTP relay. The recipient is the `alert-email` key of the `grafana-smtp` Secret, which keeps the address out of the repo. Alerts are grouped per rule, and a rule that keeps firing is re-sent every 4 hours. To change the recipient, update the Secret and restart Grafana (`kubectl -n observability rollout restart deploy/grafana`).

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

### Enabling the scrape (once, by hand)

The `kubernetes-pods` job only scrapes pods annotated with `prometheus.io/scrape`. The `astraphe-api` and `astraphe-mcp` Deployment manifests aren't in this repo, and CI only runs `kubectl set image`, so add the annotations to the live Deployments once. They then persist across deploys.

Do this only after an image that serves `/metrics` is deployed. Otherwise the target is just down. Each patch changes the pod template, so it rolls the pods:

```sh
ssh root@10.1.1.20 'qm guest exec 200 -- k3s kubectl -n astraphe patch deploy astraphe-api --type merge -p '"'"'{"spec":{"template":{"metadata":{"annotations":{"prometheus.io/scrape":"true","prometheus.io/port":"9464","prometheus.io/path":"/metrics"}}}}}'"'"''
ssh root@10.1.1.20 'qm guest exec 200 -- k3s kubectl -n astraphe patch deploy astraphe-mcp --type merge -p '"'"'{"spec":{"template":{"metadata":{"annotations":{"prometheus.io/scrape":"true","prometheus.io/port":"9464","prometheus.io/path":"/metrics"}}}}}'"'"''
```

The `'"'"'` sequences hand the JSON to the VM's shell in single quotes; on a machine with a kubeconfig it is just `kubectl -n astraphe patch deploy astraphe-api --type merge -p '{"spec":...}'`. The patch keeps the existing template annotations.

Within a couple of minutes, `up{job="kubernetes-pods", namespace="astraphe"}` should show three targets at 1 (Grafana → Explore → Prometheus, or http://10.1.1.60:30090/targets).

### Dashboard

**Astraphe → Astraphe service** (`grafana/astraphe-service.json`) is built on these metrics, plus cAdvisor and kube-state-metrics for the pods. Its rows:

- **Overview:** request rate, 5xx ratio, p95 latency, ready API replicas, restarts in the last 24h, LLM error rate.
- **HTTP:** rate, 5xx and p50/p95/p99 latency per route, and a per-route table. Filter with the `$route` and `$pod` variables.
- **Background work:** task runs, duration and concurrency; loop errors; time since each loop last succeeded (orange at 2h, red at 4h, because `garmin_poll` runs hourly).
- **LLM** and **MCP server:** calls by model, tool and outcome; latency; tokens per hour.
- **Pods:** CPU and memory working set (with the limit, if one is set), restarts, process RSS.
- **Logs:** errors by logger and the ERROR lines, with a link to the Astraphe backend dashboard.

Until the scrape is enabled, only the Pods row (apart from process RSS), the replica and restart stats, and the Logs row have data.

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

- **Retention:** set `limits_config.retention_period` in `loki-config.yaml` (336h = 14 days). The compactor deletes old chunks.
- **Disk:** both PVCs use `longhorn`, the same replicated storage as `monitoring/prometheus-server`, so the pods can reschedule to any node. The StorageClass is named explicitly because the cluster has two defaults (`local-path` and `longhorn`). Loki gets 10 Gi, which is far more than 14 days of this app needs. Longhorn volumes can be expanded in place.
- **Upgrades:** the image tags are pinned in `loki.yaml`, `alloy.yaml` and `grafana.yaml`. Bump them deliberately.
- **Other namespaces:** add them to `namespaces.names` in `config.alloy`. Lines that aren't JSON are kept as plain text. `npm` (nginx-proxy-manager) is collected but is mostly quiet, because it writes its access logs to files rather than stdout.
- **Events:** `loki.source.kubernetes_events` watches every namespace (the ClusterRole grants `events` get/list/watch) and writes JSON lines under `job="kubernetes-events"`. The API server only keeps events for about an hour; Loki keeps them for 14 days.
- **Local development:** the backend logs readable text when `APP_ENV=development`. Set `LOG_FORMAT=json` to see exactly what Loki receives.
