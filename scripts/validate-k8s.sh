#!/usr/bin/env bash
# Validate what Flux applies to the prod cluster, before it is merged (merging to main
# deploys it; see clusters/README.md). Run by .github/workflows/k8s-manifests.yml, and
# locally with kustomize and kubeconform on PATH:
#
#   scripts/validate-k8s.sh
#
# 1. Renders clusters/prod and every stack its Flux Kustomizations point at, plus the
#    hand-applied stacks listed in hand_applied (rendered for validation only).
# 2. Validates each rendered object against the Kubernetes (and Flux CRD) JSON schemas
#    in strict mode, so a typo'd or misplaced field fails here rather than in the cluster.
# 3. Policy: every Namespace and PersistentVolumeClaim in a Flux-managed stack carries
#    kustomize.toolkit.fluxcd.io/prune: disabled, so removing a file can't delete data.
set -euo pipefail

cd "$(dirname "$0")/.."
K8S_VERSION="${K8S_VERSION:-1.37.0}"   # the prod cluster's minor (k3s v1.37.4)
CRD_SCHEMAS='https://raw.githubusercontent.com/datreeio/CRDs-catalog/main/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json'
out="$(mktemp -d)"
trap 'rm -rf "$out"' EXIT

kustomize build clusters/prod > "$out/clusters-prod.yaml"

# The Flux Kustomizations in clusters/prod name the stacks to render.
mapfile -t paths < <(python3 - "$out/clusters-prod.yaml" <<'EOF'
import sys, yaml
for d in yaml.safe_load_all(open(sys.argv[1])):
    if d and d.get("kind") == "Kustomization" and d["apiVersion"].startswith("kustomize.toolkit.fluxcd.io/"):
        p = d["spec"]["path"].removeprefix("./")
        if p != "clusters/prod":
            print(p)
EOF
)
for p in "${paths[@]}"; do
  [ -d "$p" ] || { echo "::error::Flux Kustomization path $p does not exist"; exit 1; }
  echo "Rendering $p"
  kustomize build "$p" > "$out/$(echo "$p" | tr / -).yaml"
done

# Stacks applied by hand (never by Flux), schema-checked too. Not prune-checked: Flux
# doesn't manage them. The Secret template is checked as a file; it's not a kustomize
# resource, so `kubectl apply -k` can never apply its placeholders.
hand_applied=(infrastructure/staging)
for p in "${hand_applied[@]}"; do
  echo "Rendering $p (applied by hand)"
  kustomize build "$p" > "$out/hand-$(echo "$p" | tr / -).yaml"
done
cp infrastructure/staging/astraphe-staging-env.secret.example.yaml "$out/hand-staging-secret-example.yaml"

echo "Validating against Kubernetes $K8S_VERSION schemas"
# CustomResourceDefinitions have no schema in either location; the API server checks them.
kubeconform -strict -summary -kubernetes-version "$K8S_VERSION" \
  -skip CustomResourceDefinition \
  -schema-location default -schema-location "$CRD_SCHEMAS" \
  "$out"/*.yaml

echo "Checking prune protection"
python3 - "$out" "${paths[@]}" <<'EOF'
import sys, yaml
out, paths = sys.argv[1], sys.argv[2:]
bad = []
for p in paths:
    for d in yaml.safe_load_all(open(f"{out}/{p.replace('/', '-')}.yaml")):
        if not d or d.get("kind") not in ("Namespace", "PersistentVolumeClaim"):
            continue
        ann = (d["metadata"].get("annotations") or {})
        if ann.get("kustomize.toolkit.fluxcd.io/prune") != "disabled":
            bad.append(f"{p}: {d['kind']} {d['metadata']['name']}")
for b in bad:
    print(f"::error::{b} needs the annotation kustomize.toolkit.fluxcd.io/prune: disabled")
sys.exit(1 if bad else 0)
EOF
echo "OK"
