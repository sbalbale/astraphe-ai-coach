# Flux (GitOps) for the prod k3s cluster

[Flux](https://fluxcd.io) v2.10 (Apache 2.0, a CNCF project) runs in the cluster, polls `main` every minute and applies what's in git. If someone changes a managed object by hand, Flux sets it back to what git says within 10 minutes.

**Managed so far:** only the observability stack ([`infrastructure/observability`](../infrastructure/observability)). Everything else (the app, Supabase, Redis, NetworkPolicies, backups) is still applied by hand or by `deploy.yml` as before.

```
clusters/prod/
  kustomization.yaml        # list of stacks Flux applies
  observability.yaml        # Flux Kustomization -> ./infrastructure/observability
  flux-system/
    gotk-components.yaml    # Flux controllers + CRDs (generated, don't edit)
    gotk-sync.yaml          # GitRepository (this repo, main) + root Kustomization
    kustomization.yaml      # pins controller image digests
```

The `flux` CLI isn't installed on the nodes. Install it there (the same version, from the Flux GitHub release, checksum-verified), or use the `kubectl` equivalents given below.

Only source-controller, kustomize-controller and notification-controller are installed. Add helm-controller when a Helm-based stack, such as `monitoring/prometheus-server`, moves over.

## Bootstrap (once, after this is merged)

No kubeconfig exists on the dev machine, so render the manifests locally and pipe them to a k3s node. The first pass creates the namespace and CRDs. It fails on the `GitRepository` and `Kustomization` objects, because their CRDs aren't ready yet. The second pass creates those objects.

```sh
kubectl kustomize clusters/prod/flux-system > flux.yaml
ssh root@k3s-5h03 'kubectl apply --server-side -f -' < flux.yaml   # errors on GitRepository/Kustomization are expected
ssh root@k3s-5h03 'kubectl wait --for=condition=Established crd --all --timeout=60s && kubectl -n flux-system rollout status deploy --timeout=120s'
ssh root@k3s-5h03 'kubectl apply --server-side -f -' < flux.yaml
```

Flux then applies `clusters/prod`, which creates the `observability` Kustomization and takes over the existing objects. It takes ownership of fields set by earlier `kubectl apply` runs, so there are no conflicts.

The first sync also rolls out what `main` had that was never applied. Grafana, Loki and redis-exporter restart once.

Check:

```sh
ssh root@k3s-5h03 'flux get sources git; flux get kustomizations'   # or: kubectl -n flux-system get gitrepositories,kustomizations
```

Finally, delete the ConfigMaps left over from earlier hand applies. Flux only prunes objects it created or adopted, so these stay until removed. Compare the list with the names the running pods mount:

```sh
ssh root@k3s-5h03 'kubectl -n observability get cm'
```

## Day to day

- **Before merging:** the required `k8s-manifests` check (`scripts/validate-k8s.sh`) renders every stack, validates it in strict mode against the Kubernetes and Flux schemas, and checks that every Namespace and PVC is protected from pruning. Run the script locally with `kustomize` and `kubeconform` on PATH. It can't catch a value that is valid but wrong, such as `sslmode=require` against a Postgres with SSL off, or an immutable field that differs from the live object. For those, each PR that touches a Flux-managed path gets a **Flux diff** comment: a server-side dry run of the PR's version against the live cluster, as Flux would apply it (`.github/workflows/flux-diff.yml`; see docs/DEPLOYMENT.md, "Flux diff on pull requests"). A failed dry run there means the sync would fail too.
- **Change something:** merge to `main`. Flux applies it within about a minute. To apply it right away, run `flux reconcile kustomization observability --with-source`.
- **Emergency hand fix** (like the Tempo OOM on 2027-01-01): first run `flux suspend kustomization observability`, then fix the cluster by hand. Commit the same change, merge it, and `flux resume kustomization observability`. If you don't suspend first, Flux reverts the fix within 10 minutes.
- **Failed syncs alert:** the Grafana rule "Flux sync failing" emails when Flux logs 3 or more failures in 15 minutes.
- **See why a sync failed:** `flux get kustomizations` and `kubectl -n flux-system logs deploy/kustomize-controller`. A failed sync changes nothing: Flux dry-runs the whole stack before applying.
- **Secrets** (`grafana-admin`, `grafana-smtp`, `postgres-exporter`, `redis-exporter`) are still created by hand. Moving them to SOPS + age is a later step.
- **Upgrade Flux:** regenerate `gotk-components.yaml` with the command in `flux-system/kustomization.yaml`, update the pinned digests, and merge. Flux upgrades itself.

## Don'ts

- **Don't `kubectl delete kustomization observability`.** With `prune: true`, deleting the Kustomization deletes every object it manages. Only the namespace and the `alloy-data` and `grafana-data` PVCs are protected, by `kustomize.toolkit.fluxcd.io/prune: disabled`. To stop managing a stack, first set `prune: false` and merge, then remove it.
- **Don't remove Flux with `kubectl delete -k`.** That deletes the Kustomizations, and with them everything they manage. Run `flux uninstall`, which removes the finalizers first, so the workloads stay.
- **Loki and Tempo `volumeClaimTemplates` must stay `longhorn`.** The live StatefulSets were created that way, and the field is immutable (the PVCs were moved to `longhorn-encrypted` separately). Changing it would make every sync fail.
