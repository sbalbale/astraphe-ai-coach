# Redis password (astraphe/astraphe-redis)

Redis holds cached health data (body/zone caches), session-scoped auth fields, rate-limit counters and OAuth state. It used to accept any client that could reach it. It now requires a password, and the NetworkPolicies in [`../network-policies`](../network-policies/README.md) limit who can reach it.

The `astraphe-redis` Deployment was created by hand and isn't in this repo, so these are manual steps. Nothing here contains a secret value.

## Where the password lives

| Secret | Namespace | Key | Read by |
|---|---|---|---|
| `astraphe-redis-auth` | `astraphe` | `password` | The Redis Deployment (`REDIS_PASSWORD` env, passed as `--requirepass`) |
| `astraphe-env` | `astraphe` | `REDIS_URL` | `astraphe-api` and `astraphe-mcp` (through `envFrom`): `redis://default:<password>@astraphe-redis.astraphe.svc.cluster.local:6379/0` |
| `redis-exporter` | `observability` | `password` | `redis-exporter` (`REDIS_PASSWORD`, optional; see [`../observability/exporters.yaml`](../observability/exporters.yaml)) |

Secrets are per namespace, so the same password is stored three times. Rotate all three together (see below).

**Why `default:` in the URL.** With a username, clients send `AUTH default <password>`. Redis 6 and later accept that even while no password is set (the `default` user is `nopass`, which accepts any password), whereas the one-argument `AUTH <password>` is an error there. So the password can go into `REDIS_URL` *before* Redis starts requiring it, and nothing loses its connection during the rollout. The backend adds the `default` username itself when `REDIS_URL` has a password but no username (`backend/app/core/redis.py`, `redis_client_kwargs`), and redis-py falls back to one-argument `AUTH` on Redis 5. But write `default:` explicitly anyway: then even an image built before that change behaves the same way.

## Rollout (order matters)

Each step keeps everything working. Don't skip ahead: if Redis requires a password before the clients send it, the API loses its cache and rate limits, and OAuth connect callbacks return 503, until they do.

### 0. Check (read-only)

```sh
# Redis 6 or later. On 5.x, AUTH with a password fails while none is set, so step 2
# would break the clients: upgrade Redis first.
kubectl -n astraphe exec deploy/astraphe-redis -- redis-cli INFO server | grep redis_version
# Container name, image, command and args (step 4 appends to them).
kubectl -n astraphe get deploy astraphe-redis -o jsonpath='{range .spec.template.spec.containers[*]}{.name}{"\t"}{.image}{"\t"}{.command}{"\t"}{.args}{"\n"}{end}'
# The host, port and DB the apps use today (prints no password).
kubectl -n astraphe get secret astraphe-env -o jsonpath='{.data.REDIS_URL}' | base64 -d | sed -E 's#//[^@]*@#//#'; echo
# Nobody has set a password yet: should print an empty value.
kubectl -n astraphe exec deploy/astraphe-redis -- redis-cli CONFIG GET requirepass
```

### 1. Create the password and the Secrets

```sh
PW="$(openssl rand -hex 32)"   # hex: safe in a URL without escaping
kubectl -n astraphe create secret generic astraphe-redis-auth --from-literal=password="$PW" \
  --dry-run=client -o yaml | kubectl apply -f -
kubectl -n observability create secret generic redis-exporter --from-literal=password="$PW" \
  --dry-run=client -o yaml | kubectl apply -f -
```

Keep `$PW` in this shell until step 4 is done; don't paste it anywhere else.

### 2. Clients first: put the password in REDIS_URL, roll the apps and the exporter

Use the host, port and DB from step 0 (shown here with the defaults):

```sh
URL="redis://default:${PW}@astraphe-redis.astraphe.svc.cluster.local:6379/0"
kubectl -n astraphe patch secret astraphe-env --type=merge \
  -p "{\"data\":{\"REDIS_URL\":\"$(printf %s "$URL" | base64 -w0)\"}}"
kubectl -n astraphe rollout restart deploy/astraphe-api deploy/astraphe-mcp
kubectl -n astraphe rollout status deploy/astraphe-api deploy/astraphe-mcp --timeout=300s
kubectl -n observability rollout restart deploy/redis-exporter   # picks up the Secret
```

Check: `https://api.astrapheai.com/health` reports `"redis": "connected"`, the API logs no `Redis ping failed`, and `redis_up` is 1 in Prometheus. Redis is still open at this point; the clients just authenticate.

### 3. Redis requires the password (live, no restart)

```sh
kubectl -n astraphe exec deploy/astraphe-redis -- redis-cli CONFIG SET requirepass "$PW"
```

Connections that are already open stay authenticated; new ones must send the password, which every client now does. Check again: `/health` shows Redis connected, `redis_up` is 1, and an unauthenticated client is refused:

```sh
kubectl -n astraphe exec deploy/astraphe-redis -- redis-cli PING   # NOAUTH Authentication required.
```

### 4. Make it survive a Redis restart

`CONFIG SET` is lost when the pod restarts. Add the password to the Deployment from the Secret. The commands below append to the existing `env` and `args` of the first container; use the step 0 output to check that index 0 is the Redis container, and use the `add .../args` form that matches it:

```sh
# env (if the container has no env list yet, use "path": ".../env", "value": [ {...} ])
kubectl -n astraphe patch deploy astraphe-redis --type=json -p '[
  {"op":"add","path":"/spec/template/spec/containers/0/env/-",
   "value":{"name":"REDIS_PASSWORD","valueFrom":{"secretKeyRef":{"name":"astraphe-redis-auth","key":"password"}}}}
]'
# args: if the container already has args, append; Kubernetes expands $(REDIS_PASSWORD).
kubectl -n astraphe patch deploy astraphe-redis --type=json -p '[
  {"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--requirepass"},
  {"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"$(REDIS_PASSWORD)"}
]'
# ...or, if it has no args (the image's default `redis-server`), set them:
#   -p '[{"op":"add","path":"/spec/template/spec/containers/0/args","value":["--requirepass","$(REDIS_PASSWORD)"]}]'
# If the image is started with an explicit `command` that includes config flags, append
# the two values to that command instead.
kubectl -n astraphe rollout status deploy/astraphe-redis --timeout=180s
```

The restart briefly drops the cache (the API falls back to process memory and recovers by itself). Afterwards repeat the checks from step 3: on the new pod, `redis-cli PING` must still answer `NOAUTH`, which shows the password came from the Deployment and not from the lost `CONFIG SET`.

Then `unset PW URL`.

The password is visible in the Redis process's argument list inside the pod (anyone who can `kubectl exec` into it can already read the Secret). The pod spec only shows `$(REDIS_PASSWORD)`.

### 5. Network policies

Apply [`../network-policies`](../network-policies/README.md) as described there (its "Before applying" checks include Redis's label and clients).

## Roll back

- After step 3 or 4, open Redis again at once. The pod only has `REDIS_PASSWORD` after step 4, so pass the password from the Secret explicitly:

  ```sh
  PW="$(kubectl -n astraphe get secret astraphe-redis-auth -o jsonpath='{.data.password}' | base64 -d)"
  kubectl -n astraphe exec deploy/astraphe-redis -- redis-cli --user default --pass "$PW" --no-auth-warning CONFIG SET requirepass ""
  unset PW
  ```

  After step 4, also revert the patch (`kubectl -n astraphe rollout undo deploy/astraphe-redis`) so a restart doesn't turn the password back on. Clients that still send `AUTH default <password>` keep working against the open Redis.
- Step 2 needs no rollback: the clients work with or without a Redis password.

## Rotate

Clients with the new password would be rejected by a Redis that only knows the old one, so a rotation without downtime lets Redis accept both for a while (Redis 6+ ACL):

```sh
NEW="$(openssl rand -hex 32)"
# 1. Redis accepts both passwords for the default user.
kubectl -n astraphe exec deploy/astraphe-redis -- sh -c 'redis-cli --user default --pass "$REDIS_PASSWORD" --no-auth-warning ACL SETUSER default ">'"$NEW"'"'
# 2. Update astraphe-redis-auth, astraphe-env REDIS_URL and observability/redis-exporter to $NEW (step 1 and 2 commands), roll the apps and the exporter.
# 3. Drop the old password and restart Redis so the Deployment's --requirepass matches.
kubectl -n astraphe exec deploy/astraphe-redis -- sh -c 'redis-cli --user default --pass "$REDIS_PASSWORD" --no-auth-warning ACL SETUSER default "<$REDIS_PASSWORD"'
kubectl -n astraphe rollout restart deploy/astraphe-redis
```
