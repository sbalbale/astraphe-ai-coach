# Network policies

Ingress NetworkPolicies for the `astraphe` and `observability` namespaces and for the Prometheus server in `monitoring`. k3s enforces them with its built-in NetworkPolicy controller (kube-router). Nothing in CI applies them; roll them out by hand.

> **A wrong policy cuts traffic.** If a flow that isn't listed below exists in the cluster, it stops working as soon as the policies land. Apply in a maintenance window and keep the rollback command ready.

## Allowed flows

Everything not listed here is denied at ingress in `astraphe` and `observability`, and to the `prometheus-server` pod, except traffic from the backend pod's own node (see below).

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
| `monitoring/prometheus-server` | 9090 | `pvc-autoresizer/pvc-autoresizer` | PVC usage queries for Longhorn auto-resize (`--prometheus-url`) |

Not affected:

- **Traffic from the backend pod's own node:** kube-router always allows it, so kubelet probes need no rule. The exemption also covers hostNetwork pods and node processes on that same node, and NodePort/LoadBalancer requests that happen to land on the node running the backend pod. It does **not** cover other nodes. A NodePort/LB request that arrives on node A for a pod on node B is SNATed by kube-proxy to node A's flannel address (`10.42.A.0`), which counts as an ordinary remote source and needs an allow rule. Today every NodePort/LB backend (Grafana 3000, API 8080, MCP 8090) is open to all sources, so nothing depends on the exemption. Don't narrow those rules to "node sources" without allowing the flannel range. The policies are a network layer, not a replacement for auth: Redis still has no password, and adding Redis AUTH is a separate follow-up.
- **`kubectl port-forward`** (the way to reach the Prometheus and Alloy UIs): it enters the pod's network namespace directly.
- **Host node-exporters** (`10.1.1.200–203:9100`): they run on the VMs, outside the pod network. Prometheus's scrapes are egress, which isn't restricted.
- **The rest of `monitoring`** (kube-state-metrics and anything else there) and the **`supabase`** namespace: no policies select them.

**Egress is not restricted.** The API and MCP server call Supabase, Gemini and other LLM providers, Garmin, Strava, push and email services and SearXNG, and Grafana sends alert mail. That set can't be listed reliably as IP blocks, so a default-deny egress policy would break things. Only ingress is locked down.

## Before applying

Every command here is read-only. Steps marked *(node)* run as root on a k3s node; the rest need only a kubeconfig.

1. **The policy controller is on.** k3s enforces NetworkPolicies only if no server was started with `--disable-network-policy`. Otherwise the policies are a silent no-op. Both commands should print nothing:

   ```sh
   kubectl get nodes -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.metadata.annotations.k3s\.io/node-args}{"\n"}{end}' | grep disable-network-policy
   grep -rs disable-network-policy /etc/rancher/k3s/config.yaml /etc/rancher/k3s/config.yaml.d/   # (node)
   ```

   On a node, kube-router's chains should exist: `iptables -S | grep -c KUBE-ROUTER` *(node)* prints a number above 0.

2. **Pod and namespace labels.** The API and MCP Deployments aren't in the repo, so the `app=astraphe-api` / `app=astraphe-mcp` labels these policies select on must be confirmed live. The first two commands must each list the running pods: two for the API, one for MCP. If either label is wrong, public 8080/8090 traffic and the 9464 scrapes are dropped.

   ```sh
   kubectl -n astraphe get pods -l app=astraphe-api
   kubectl -n astraphe get pods -l app=astraphe-mcp
   kubectl -n astraphe get pods --show-labels
   kubectl -n monitoring get pods -l app.kubernetes.io/name=prometheus,app.kubernetes.io/component=server,app.kubernetes.io/instance=prometheus
   kubectl get ns astraphe observability monitoring -L kubernetes.io/metadata.name
   ```

3. **Redis listens on 6379 in the pod.** `allow-redis-exporter` opens pod port 6379. The exporter dials the Service on 6379, so the Service's `targetPort` must also be 6379. If it is a named port, the container port behind it must be 6379.

   ```sh
   kubectl -n astraphe get svc astraphe-redis -o jsonpath='{range .spec.ports[*]}{.port}{" -> "}{.targetPort}{"\n"}{end}'
   kubectl -n astraphe get pods -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.containers[*].ports[*].containerPort}{"\n"}{end}'
   ```

4. **No other Prometheus scrapes into `astraphe`.** The only scrape rule there is for API and MCP on 9464. Any other Service or pod annotated `prometheus.io/scrape` (cloudflared metrics, a Redis Service) would stop being scraped. Only `astraphe-api` / `astraphe-mcp` pods should show `true`, and no Service should:

   ```sh
   kubectl -n astraphe get svc -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.metadata.annotations.prometheus\.io/scrape}{"\t"}{.metadata.annotations.prometheus\.io/port}{"\n"}{end}'
   kubectl -n astraphe get pods -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.metadata.annotations.prometheus\.io/scrape}{"\t"}{.metadata.annotations.prometheus\.io/port}{"\n"}{end}'
   ```

5. **No other consumers of Prometheus.** After this change only `observability/grafana` can query `prometheus-server`, and the LAN NodePort 30090 is gone. Look for Ingresses that point at it, and for live connections to the NodePort or the pod. conntrack shows a snapshot of current connections, so run it on every node, several times over a day.

   ```sh
   kubectl get ingress -A
   kubectl get ingressroutes.traefik.io -A 2>/dev/null
   kubectl get ingress,svc -A -o wide | grep -i prometheus
   conntrack -L -p tcp --orig-port-dst 30090 2>/dev/null   # (node) LAN clients of the old NodePort
   conntrack -L -p tcp --orig-port-dst 9090 2>/dev/null    # (node) in-cluster clients of the pod port
   ```

   Also check Nginx Proxy Manager's proxy hosts for any forward to `:30090`. Add any consumer you find under `from` in `monitoring.yaml` before applying, or move it to `kubectl port-forward`.

6. **No other listeners** the table doesn't cover (Services of type NodePort or LoadBalancer, or other namespaces that call into `astraphe`):

   ```sh
   kubectl -n astraphe get svc
   kubectl -n observability get svc
   ```

7. Switch Prometheus to ClusterIP (`prometheus-values.yaml`; see `infrastructure/observability/README.md`, "Metrics retention", for the `helm upgrade` command). Then confirm it took:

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
