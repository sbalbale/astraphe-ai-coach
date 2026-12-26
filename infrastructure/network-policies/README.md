# Network policies

Ingress NetworkPolicies for the `astraphe` and `observability` namespaces and for the Prometheus server in `monitoring`. k3s enforces them with its built-in NetworkPolicy controller (kube-router). Nothing in CI applies them; roll them out by hand.

> **A wrong policy cuts traffic.** If a flow that isn't listed below exists in the cluster, it stops working as soon as the policies land. Apply in a maintenance window and keep the rollback command ready.

## Allowed flows

Everything not listed here is denied at ingress in `astraphe` and `observability`, and to the `prometheus-server` pod, except traffic from a pod's own node (see below).

| Destination | Port | Allowed from | Why |
|---|---|---|---|
| any pod in `astraphe` | any | any pod in `astraphe` | API ↔ Redis, MCP → Redis, photon-bridge ↔ API, tunnel → API/MCP |
| `astraphe-api` | 8080 | anywhere | Public API (Cloudflare tunnel → Nginx Proxy Manager → Service) |
| `astraphe-mcp` | 8090 | anywhere | Public MCP endpoint |
| any pod in `astraphe` | 9464 | `monitoring/prometheus-server` | `/metrics` scrapes of the API and MCP |
| any pod in `astraphe` | 6379 | `observability/redis-exporter` | Redis metrics |
| `grafana` | 3000 | anywhere | LAN NodePort 30300 and https://logs.astrapheai.com |
| `loki` | 3100 | `alloy`, `grafana` | Log push and queries |
| `tempo` | 3200 | `grafana` | Trace queries |
| `tempo` | 4317, 4318 | any pod in `astraphe` | OTLP traces from the API |
| `redis-exporter`, `postgres-exporter` | 9121, 9187 | `monitoring/prometheus-server` | Exporter scrapes |
| `monitoring/prometheus-server` | 9090 | `observability/grafana` | Grafana's Prometheus datasource |

Not affected:

- **Traffic from a pod's own node:** kube-router always allows it, so kubelet probes need no rule. The same exemption covers hostNetwork pods and node processes on that node, and NodePort/LoadBalancer traffic that kube-proxy SNATs to that node's IP. The policies are a network layer, not a replacement for auth: Redis still has no password, and adding Redis AUTH is a separate follow-up.
- **`kubectl port-forward`** (the way to reach the Prometheus and Alloy UIs): it enters the pod's network namespace directly.
- **Host node-exporters** (`10.1.1.200–203:9100`): they run on the VMs, outside the pod network. Prometheus's scrapes are egress, which isn't restricted.
- **The rest of `monitoring`** (kube-state-metrics and anything else there) and the **`supabase`** namespace: no policies select them.

**Egress is not restricted.** The API and MCP server call Supabase, Gemini and other LLM providers, Garmin, Strava, push and email services and SearXNG, and Grafana sends alert mail. That set can't be listed reliably as IP blocks, so a default-deny egress policy would break things. Only ingress is locked down.

## Before applying

1. Check the labels the policies rely on:

   ```sh
   kubectl -n astraphe get pods --show-labels         # app=astraphe-api, app=astraphe-mcp
   kubectl -n monitoring get pods -l app.kubernetes.io/name=prometheus,app.kubernetes.io/component=server,app.kubernetes.io/instance=prometheus
   kubectl get ns astraphe observability monitoring --show-labels   # kubernetes.io/metadata.name
   ```

2. **Find every client of Prometheus.** After this change only `observability/grafana` can query `prometheus-server`, and the LAN NodePort 30090 is gone. If anything else uses it (another Grafana, a script or bookmark on `10.1.1.60:30090`, a workload in `monitoring`), add it under `from` in `monitoring.yaml` before applying, or move it to `kubectl port-forward`.

3. Look for listeners the table doesn't cover (Services of type NodePort or LoadBalancer, or other namespaces that call into `astraphe`):

   ```sh
   kubectl -n astraphe get svc
   kubectl -n observability get svc
   ```

4. Switch Prometheus to ClusterIP (`prometheus-values.yaml`; see `infrastructure/observability/README.md`, "Metrics retention", for the `helm upgrade` command). Then confirm it took:

   ```sh
   kubectl -n monitoring get svc prometheus-server -o jsonpath='{.spec.type}{"\n"}'   # ClusterIP
   ```

   If the upgrade fails on `nodePort: Forbidden` (a live nodePort Helm didn't remove), patch the Service, then re-run the upgrade so the release matches:

   ```sh
   kubectl -n monitoring patch svc prometheus-server --type=json \
     -p '[{"op":"replace","path":"/spec/type","value":"ClusterIP"},{"op":"remove","path":"/spec/ports/0/nodePort"}]'
   ```

## Apply

```sh
kubectl apply --dry-run=server -k infrastructure/network-policies
kubectl apply -k infrastructure/network-policies
```

Then check, within a minute or two:

- `https://api.astrapheai.com/health` and the MCP endpoint answer; the app works.
- `/health` reports `"redis": "connected"`.
- Grafana loads at https://logs.astrapheai.com and on `http://10.1.1.60:30300`; the Astraphe dashboards show Prometheus, Loki and Tempo data.
- In Prometheus (`kubectl -n monitoring port-forward svc/prometheus-server 9090:80`, then http://localhost:9090/targets), the `kubernetes-pods` targets in `astraphe` and `observability` are up.

## Roll back

```sh
kubectl delete -k infrastructure/network-policies
# or, without the repo:
kubectl delete networkpolicy -A -l app.kubernetes.io/part-of=astraphe-network-policies
```

Deleting the policies restores the previous allow-all behaviour immediately.
