# Network policies

Ingress NetworkPolicies for the `astraphe` and `observability` namespaces, the Prometheus server in `monitoring` and the Portainer agent, egress limits for Redis and the two exporters, and (as a separate step, in [`supabase/`](supabase)) ingress policies for the `supabase` namespace. k3s enforces them with its built-in NetworkPolicy controller (kube-router). Nothing in CI applies them; roll them out by hand.

> **A wrong policy cuts traffic.** If a flow that isn't listed below exists in the cluster, it stops working as soon as the policies land. Apply in a maintenance window and keep the rollback command ready.

## Allowed flows

Everything not listed here is denied at ingress in `astraphe` and `observability`, and to the `prometheus-server` pod, except traffic from the backend pod's own node (see below).

| Destination | Port | Allowed from | Why |
|---|---|---|---|
| any pod in `astraphe` except `astraphe-redis` | any | any pod in `astraphe` | photon-bridge ↔ API, tunnel → API/MCP |
| `astraphe-redis` | 6379 | `astraphe-api`, `astraphe-mcp`, `observability/redis-exporter` | Cache, rate limits, shared state; Redis metrics |
| `astraphe-api` | 8080 | anywhere | Public API (Cloudflare tunnel → Nginx Proxy Manager → Service) |
| `astraphe-mcp` | 8090 | anywhere | Public MCP endpoint |
| any pod in `astraphe` | 9464 | `monitoring/prometheus-server` | `/metrics` scrapes of the API and MCP |
| `grafana` | 3000 | anywhere | LAN NodePort 30300 and https://logs.astrapheai.com |
| `loki` | 3100 | `alloy`, `grafana` | Log push and queries |
| `tempo` | 3200 | `grafana` | Trace queries |
| `tempo` | 4317, 4318 | any pod in `astraphe` | OTLP traces from the API |
| `redis-exporter`, `postgres-exporter` | 9121, 9187 | `monitoring/prometheus-server` | Exporter scrapes |
| `monitoring/prometheus-server` | 9090 | `observability/grafana` | Grafana's Prometheus datasource |
| `monitoring/prometheus-server` | 9090 | `pvc-autoresizer/pvc-autoresizer` | PVC usage queries for Longhorn auto-resize (`--prometheus-url`) |

Egress limits (everything else these pods send is dropped):

| Pod | May reach | Why |
|---|---|---|
| `astraphe/astraphe-redis` | DNS (`kube-system`, 53) | Redis opens no connections of its own |
| `observability/redis-exporter` | `astraphe` pods on 6379, DNS | Redis only |
| `observability/postgres-exporter` | `supabase` pods on 5432, DNS | Postgres only |

Not affected:

- **Traffic from the backend pod's own node:** kube-router always allows it, so kubelet probes need no rule. The exemption also covers hostNetwork pods and node processes on that same node, and NodePort/LoadBalancer requests that happen to land on the node running the backend pod. It does **not** cover other nodes. A NodePort/LB request that arrives on node A for a pod on node B is SNATed by kube-proxy to node A's flannel address (`10.42.A.0`), which counts as an ordinary remote source and needs an allow rule. Today every NodePort/LB backend (Grafana 3000, API 8080, MCP 8090) is open to all sources, so nothing depends on the exemption. Don't narrow those rules to "node sources" without allowing the flannel range. The policies are a network layer, not a replacement for auth: Redis also requires a password (see [`../redis/README.md`](../redis/README.md)).
- **`kubectl port-forward`** (the way to reach the Prometheus and Alloy UIs): it enters the pod's network namespace directly.
- **Host node-exporters** (`10.1.1.200–203:9100`): they run on the VMs, outside the pod network. Prometheus's scrapes are egress, which isn't restricted.
- **The rest of `monitoring`** (kube-state-metrics and anything else there): no policies select them. The **`supabase`** namespace is only covered once [`supabase/`](#supabase) is applied.

**Egress from the API, MCP server, photon-bridge, tunnel, Grafana and Alloy is not restricted.** The API and MCP server call Supabase, the self-hosted LLM (`OPENAI_API_BASE_URL`, an https host), the embeddings server at `10.1.1.122:8090` (llama.cpp), SearXNG at `searxng.lan-services.svc.cluster.local:8888`, Garmin, WHOOP, push and email services, and Grafana sends alert mail. That set can't be listed reliably as IP blocks, so a default-deny egress policy on those pods would break things. Only Redis and the two exporters, which talk to one thing each, have egress limits. If you ever add an egress policy for the API or MCP pods, allow at least those three internal destinations, DNS, Tempo and 443 to the internet.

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

3a. **The Redis pod is labelled `app=astraphe-redis`, and only the API and MCP server use it.** `allow-redis-clients` and `redis-egress-dns-only` select that label. If the label is different, those two policies select nothing and `allow-same-namespace` still covers Redis (it fails open, but the exporter loses access): fix the label or the selectors first. Then list Redis's clients and map each address to a pod; anything other than `astraphe-api-*`, `astraphe-mcp-*` and `redis-exporter-*` needs a rule in `allow-redis-clients`, or it will be cut off:

   ```sh
   kubectl -n astraphe get pods -l app=astraphe-redis           # must list the Redis pod
   # Works before and after the Redis password rollout (../redis/README.md). It must
   # print at least the API, MCP and exporter addresses; empty output means redis-cli
   # failed (e.g. NOAUTH), not "no clients".
   PW="$(kubectl -n astraphe get secret astraphe-redis-auth -o jsonpath='{.data.password}' 2>/dev/null | base64 -d)"
   kubectl -n astraphe exec deploy/astraphe-redis -- redis-cli ${PW:+--user default --pass "$PW" --no-auth-warning} CLIENT LIST | grep -o 'addr=[0-9.]*' | sort -u
   unset PW
   kubectl get pods -A -o wide | grep -E '<each address from above>'
   ```

3b. **DNS runs in `kube-system`.** The egress policies for Redis and the exporters allow DNS only to `kube-system` on port 53. With k3s's bundled CoreDNS this is true; confirm:

   ```sh
   kubectl -n kube-system get pods -l k8s-app=kube-dns -o wide
   ```

3c. **Postgres listens on 5432 in its pod** (the postgres-exporter egress policy opens pod port 5432 in `supabase`):

   ```sh
   kubectl -n supabase get pod supabase-db-0 -o jsonpath='{.spec.containers[*].ports[*].containerPort}{"\n"}'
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

## Supabase

[`supabase/`](supabase) adds ingress policies for the `supabase` namespace. Supabase's manifests aren't in this repo; the pod labels (`app=kong`, `app=studio`, `app=supavisor`, `app=supabase-db`, ...) were checked live on 2027-01-01. Apply them separately, after the policies above have run cleanly.

| Destination | Port | Allowed from | Why |
|---|---|---|---|
| any Supabase pod | any | any pod in `supabase` | Kong → GoTrue/PostgREST/Storage/Realtime/Meta/Functions/Studio; everything → Postgres |
| `kong` | 8000, 8443 | anywhere | Public entry: supabase.astrapheai.com → NPM → `kong-lb:8001`; `astraphe-api`/`astraphe-mcp` via `kong.supabase.svc:8000` |
| `supabase-db` | 5432 | `observability/postgres-exporter` | `pg_up` and friends |
| `studio` | 3000 | `studio-lb` svclb pods, node IPs, node flannel/cni0 addresses | studio.astrapheai.com → NPM → `10.1.1.60:8012`; Uptime Kuma's `http://10.1.1.60:8012` monitor |
| `supavisor` | 5432, 6543 | `astraphe-api`, `astraphe-mcp`, `supavisor-lb` svclb pods, node addresses | `SUPABASE_DB_URL` in `astraphe-env` points at `supavisor.supabase.svc:5432`; the LAN pooler port |

Why the LoadBalancer rules list those sources: a request to a node's klipper-lb hostPort (NPM on the VIP node calling `10.1.1.60:8012`) is DNATed and masqueraded by the svclb pod in `kube-system`, so the backend sees the svclb pod's IP. A request to a LoadBalancer IP that kube-proxy handles (`10.1.1.200-203:<port>`) is masqueraded to the receiving node's `flannel.1` (`10.42.N.0`) or `cni0` (`10.42.N.1`) address. Who may reach those ports on the LAN is set by each Service's `loadBalancerSourceRanges` (enforced by the svclb pods and kube-proxy), not by these policies.

**LAN exposure of the LoadBalancers** (applied live 2027-01-01, not in this repo because the Services aren't): `studio-lb` (8012), `kong-lb` (8001) and `supavisor-lb` (5432) have `loadBalancerSourceRanges: [10.1.1.60/32, 10.1.1.200/32, 10.1.1.201/32, 10.1.1.202/32, 10.1.1.203/32]`, so only the nodes and the VIP reach them. NPM (hostNetwork on the VIP node) and Uptime Kuma (pod traffic to a LAN address leaves masqueraded as its node's IP) keep working; other LAN hosts are refused. Backups of the pre-change Services are in `/root/<name>.backup-<UTC>.yaml` on k3s-5h03. Changing the ranges re-rolls the svclb DaemonSet (`maxSurge: 0`), which drops that port on each node for about a second; for `kong-lb`, point NPM's supabase.astrapheai.com host at Kong's ClusterIP (`kong.supabase.svc`, `10.43.69.124:8000`) for the duration, then point it back.

Not affected: CI migrations (`kubectl port-forward` to `supabase-db-0` enters the pod's network namespace) and kubelet probes (own node). Egress (SMTP, OAuth, webhooks, `pg_net`) stays open.

Before applying (read-only):

1. **Labels and ports still match.** Each pod's labels and container ports; `kong` should be the only pod on 8000/8443:

   ```sh
   kubectl -n supabase get pods --show-labels
   kubectl -n supabase get pods -o jsonpath='{range .items[*]}{.metadata.name}{"\t"}{.spec.containers[*].ports[*].containerPort}{"\n"}{end}'
   kubectl -n supabase get svc -o wide
   ```

2. **No new callers from outside the namespace.** Any new `NodePort`/`LoadBalancer` Service, or a workload elsewhere whose env names a Supabase host other than Kong, needs a rule. List inbound peers per pod (pods' `/proc/net/tcp`, or `conntrack`/`/proc/net/nf_conntrack` on the nodes) and map the addresses to pods.

### Rolling out without a gap

A policy that selects a pod isolates it, so applying these one by one would cut traffic in between (e.g. `allow-studio-lb` alone blocks Kong → Studio until `allow-same-namespace` lands). Instead:

1. Apply a temporary allow-all per component (`podSelector: {matchLabels: {app: <name>}}`, `ingress: [{}]`, label `rollout=netpol-temp`). Nothing changes.
2. Apply the real policies (`kubectl apply -k infrastructure/network-policies/supabase`). Still no change while the allow-alls exist.
3. Delete the temporary policies one component at a time, least critical first (imgproxy, analytics, functions, meta, studio, storage, supavisor, realtime, rest, auth, supabase-db, kong), with a probe running against supabase.astrapheai.com, api.astrapheai.com and the LB ports. To undo any step, re-apply that component's allow-all.

Then: sign in to the app (GoTrue through Kong), load the dashboard (PostgREST), upload a chat photo (Storage), check MCP and `/health`, and confirm `pg_up` is 1 in Prometheus. Roll back with `kubectl delete -k infrastructure/network-policies/supabase`.

## Portainer agent

[`portainer.yaml`](portainer.yaml) limits ingress to the Portainer agent (cluster-admin) to node addresses and the Portainer server at `10.1.1.100`. The server calls the agent on NodePort `10.1.1.60:30778`; `externalTrafficPolicy: Cluster` SNATs that to the receiving node's flannel/cni0 address, so the policy can't single out `10.1.1.100`. What it does stop is any pod in the cluster calling the agent directly. LAN hosts can still reach the NodePort. To close that: set the same `AGENT_SECRET` on the agent and the server (the agent otherwise trusts the first server that connects after each restart), upgrade the agent to match the server, and/or drop port 30778 on the nodes for every source but `10.1.1.100`.

## Roll back

```sh
kubectl delete -k infrastructure/network-policies
# or, without the repo:
kubectl delete networkpolicy -A -l app.kubernetes.io/part-of=astraphe-network-policies
```

Deleting the policies restores the previous allow-all behaviour immediately.
