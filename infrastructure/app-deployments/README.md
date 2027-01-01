# App Deployment settings

The `astraphe-api` and `astraphe-mcp` Deployments were created by hand (Portainer and `kubectl`), and CI only runs `kubectl set image` on them. Settings that CI doesn't manage live here as strategic-merge patches, applied by hand. `kubectl set image` leaves them in place.

| Patch | What it sets |
|---|---|
| `astraphe-api.patch.yaml` | Prometheus scrape annotations (port 9464), `OTEL_EXPORTER_OTLP_ENDPOINT` pointing at Tempo, resource requests and a memory limit, TCP readiness and liveness probes on 8080, and a rule that keeps the API off `k3s-4ls2` |
| `astraphe-mcp.patch.yaml` | The same annotations, resources and probes, on port 8090 |
| `astraphe-api.token-key.patch.yaml` | Reads `OAUTH_TOKEN_ENCRYPTION_KEY` / `OAUTH_TOKEN_ENCRYPTION_KEYS_OLD` from the `astraphe-token-key` Secret. Applied on its own, only after that Secret exists: see `docs/DEPLOYMENT.md` "Token key Secret" |

## Apply

There is no kubeconfig on the dev machine, so pipe each patch to the k3s VM (the loop applies the two settings patches; the token-key patch is a separate step):

```sh
for d in astraphe-api astraphe-mcp; do
  ssh root@10.1.1.20 "qm guest exec 200 --pass-stdin 1 -- k3s kubectl -n astraphe patch deploy $d --patch-file=/dev/stdin" \
    < infrastructure/app-deployments/$d.patch.yaml
done
ssh root@10.1.1.20 'qm guest exec 200 --timeout 300 -- k3s kubectl -n astraphe rollout status deploy/astraphe-api deploy/astraphe-mcp --timeout=280s'
```

Each patch rolls its Deployment. The API has 2 replicas and surges one at a time, so it stays up. The MCP server has 1 replica, which now waits for readiness before the old pod stops.

## Why these values

- **Zero-downtime rollouts.** `maxUnavailable: 0` / `maxSurge: 1` and `minReadySeconds: 5` start a new pod and let it settle before an old one stops. Each container sleeps 15 s in `preStop` (the native sleep action, Kubernetes 1.30+) so it keeps serving while it's removed from the Service and the Cloudflare tunnel's pooled connections move off it; `terminationGracePeriodSeconds: 45` covers that plus uvicorn's shutdown. Before this, a rollout could return a 502 for a second or two. Measured 2027-01-01: 489 health checks during a full API + MCP rollout, 0 failures.
- **Probes are TCP, not `/health`.** `/health` pings Supabase with a 10 s timeout. An HTTP probe would pull every replica out of the Service, or restart them, during a Supabase slowdown. uvicorn binds its port only after startup finishes, so a TCP check still keeps traffic off a pod that isn't ready.
- **Memory limits** are about twice the 7-day peak working set: 528 Mi for the API, 130 Mi for MCP. A leak now OOM-kills one pod instead of starving the node. The Infra "Container OOM killed" alert reports it.
- **No CPU limits.** Throttling an async server only adds latency. The requests are there so the scheduler accounts for the pods.
- **Scrape annotations** point Prometheus at the internal metrics port. Until an image that serves `/metrics` is running, the targets show as down, which is harmless.
- **`OTEL_EXPORTER_OTLP_ENDPOINT`** sends the API's traces to Tempo (`infrastructure/observability`) over OTLP/HTTP on 4318. It is a plain `env` entry, which strategic merge combines by name with the container's other variables; the Secret stays in `envFrom`, and a key set in `env` wins over the same key there. An image without tracing ignores it. The MCP server has no tracing yet, so its patch doesn't set it.

Re-check the numbers on the Astraphe service dashboard (Pods row) after big changes.
