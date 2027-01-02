# Supabase Deployment patches

Strategic-merge patches for Deployments in namespace `supabase`. The Supabase manifests
themselves aren't in this repo; these record changes made to the live objects so they
can be re-applied after a re-install.

| Patch | Change |
|---|---|
| `rest.patch.yaml` | PostgREST admin server on 3001; readiness = `GET /ready` (503 until the DB connection and schema cache are up) |
| `auth.patch.yaml` | GoTrue readiness = `GET /health` on 9999; `wait-for-db` init container (GoTrue exits on a failed first DB connection) |
| `storage.patch.yaml` | storage-api readiness = `GET /status` on 5000 |

All Supabase Deployments already use `maxSurge: 1`, `maxUnavailable: 0`,
`minReadySeconds: 5` (functions: `Recreate`), so a new pod only takes traffic once its
readiness probe passes and the old pod keeps serving until then.

Why: with the `supabase` NetworkPolicies enforced (`../network-policies/supabase`), a
brand-new pod's first connection to Postgres can be refused for about a second, until
kube-router adds the new pod IP to the allowed set (measured 2027-01-01: one failed
attempt, then success). The policies select by label, so this is controller lag, not a
missing rule. A DB-aware readiness probe keeps such a pod out of the Service until it
really works. Kubelet probes come from the pod's own node, which kube-router always
allows, so the probes themselves need no policy rule.

Apply one at a time and watch the rollout:

```sh
kubectl -n supabase patch deploy rest --patch-file infrastructure/supabase-deployments/rest.patch.yaml
kubectl -n supabase rollout status deploy/rest
```

Roll back with `kubectl -n supabase rollout undo deploy/<name>`.
