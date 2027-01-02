#!/usr/bin/env bash
# CI deploy dispatcher for the k3s nodes.
#
# This is the only thing the CI deploy key can run. On each k3s node it's installed
# as /usr/local/sbin/astraphe-ci-dispatch and the key's authorized_keys entry for the
# non-root `deploy` user forces it:
#
#   restrict,no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-user-rc,command="/usr/local/sbin/astraphe-ci-dispatch" ssh-ed25519 AAAA... astraphe-ci
#
# sshd then ignores the command the client asked for and runs this script, with the
# request in SSH_ORIGINAL_COMMAND. Only these requests are accepted:
#
#   ping                                  check the key and the kubeconfig work
#   deploy <deployment> <40-hex git sha>  roll a Deployment in `astraphe` to that image tag
#   sync-migrations                       stdin: tar.gz of supabase/{migrations,templates,config.toml}
#   migrate                               stdin: first line is the Postgres password
#   flux-diff <stack>                     stdin: the stack's rendered YAML (kustomize build);
#                                         prints what merging it would change (dry run only)
#
# The deploy user needs no sudo: everything below runs as that user with the narrow
# ci-deployer kubeconfig. CI refuses to log in as root unless the emergency rollback
# variable ALLOW_ROOT_DEPLOY is 'true'; in that mode it runs this same script with
# `bash -c <script> ci-dispatch <args>`, so the request comes in as "$@" instead. Both
# paths run exactly the same checks.
#
# Nothing here uses eval, and every argument is checked against a fixed allowlist or
# regex before it reaches kubectl.
set -euo pipefail
umask 077

# sshd's default PATH for a forced command can leave out /usr/local/bin (Debian), where
# k3s installs kubectl. Don't depend on the login environment.
export PATH="/usr/local/bin:/usr/bin:/bin"

REGISTRY="ghcr.io/sbalbale"
NAMESPACE="astraphe"
DB_NAMESPACE="supabase"
DB_POD="supabase-db-0"
# Role used for `supabase db push`. postgres (superuser) today; see docs/DEPLOYMENT.md
# "Migration role" for moving to a dedicated role.
DB_USER="postgres"
SUPABASE_CLI_VERSION=2.122.1
SUPABASE_CLI_SHA256=3e54b98e5ead7be0a3b0753526833d4cc9a55304e4d57da0d72f1efc342738ea

# Readable only by the user this runs as (/home/deploy/.kube for `deploy`,
# /root/.kube only in the ALLOW_ROOT_DEPLOY rollback mode).
export KUBECONFIG="${HOME}/.kube/ci-deployer-config"
WORKDIR="${HOME}/ci-migrate"

die() {
  echo "ci-dispatch: $*" >&2
  exit 64
}

log() {
  if command -v logger >/dev/null 2>&1; then
    logger -t astraphe-ci-dispatch -- "$*" || true
  fi
}

if [ "$#" -eq 0 ]; then
  # Forced-command mode. This must never be a uid-0 account (root, toor, ...): the
  # whole point is that the key can't reach root. The emergency root rollback passes
  # its request as arguments, so it never gets here.
  [ "$(id -u)" -ne 0 ] || die "refusing to run as uid 0 in forced-command mode; authorize the key for the non-root deploy user"
  # Split on whitespace only; the words are validated below.
  read -r -a request <<< "${SSH_ORIGINAL_COMMAND:-}"
  if [ "${#request[@]}" -gt 0 ]; then
    set -- "${request[@]}"
  fi
fi

[ "$#" -ge 1 ] || die "no command (expected: ping | deploy | sync-migrations | migrate | flux-diff)"
cmd="$1"
shift
log "request: ${cmd} $*"

deploy() {
  [ "$#" -eq 2 ] || die "usage: deploy <deployment> <git sha>"
  local deployment="$1" tag="$2" image
  case "$deployment" in
    astraphe-api) image="astraphe-api" ;;
    astraphe-mcp) image="astraphe-mcp" ;;
    *) die "unknown deployment: ${deployment}" ;;
  esac
  [[ "$tag" =~ ^[0-9a-f]{40}$ ]] || die "image tag must be a 40-character commit sha"

  kubectl set image "deployment/${deployment}" -n "$NAMESPACE" \
    "${deployment}=${REGISTRY}/${image}:${tag}"
  kubectl rollout status "deployment/${deployment}" -n "$NAMESPACE" --timeout=180s
  kubectl get pods -n "$NAMESPACE" -l "app=${deployment}"
}

sync_migrations() {
  [ "$#" -eq 0 ] || die "usage: sync-migrations (tar.gz on stdin)"
  local stage
  stage="$(mktemp -d "${HOME}/.ci-migrate.XXXXXX")"
  # Extract only the three expected members. GNU tar already refuses absolute paths
  # and `..` components.
  if ! tar xzf - -C "$stage" --no-same-owner --no-same-permissions \
    supabase/migrations supabase/templates supabase/config.toml; then
    rm -rf "$stage"
    die "could not extract the migration bundle"
  fi
  if [ -n "$(find "$stage" -type l -print -quit)" ]; then
    rm -rf "$stage"
    die "the migration bundle contains symlinks"
  fi
  rm -rf "$WORKDIR"
  mv "$stage" "$WORKDIR"
  echo "migrations synced to ${WORKDIR}"
}

install_supabase_cli() {
  # The CLI ships as a `supabase` shim that forwards to a co-located `supabase-go`
  # binary, so both land in the same per-version directory. Pinned version and
  # checksum: v3.0.0 rejects our config.toml's [inbucket] section.
  SUPABASE_CLI_DIR="${HOME}/.local/share/supabase-${SUPABASE_CLI_VERSION}"
  if [ ! -x "${SUPABASE_CLI_DIR}/supabase" ]; then
    echo "Installing supabase CLI ${SUPABASE_CLI_VERSION}"
    local tarball
    tarball="$(mktemp)"
    mkdir -p "$SUPABASE_CLI_DIR"
    curl -fsSL -o "$tarball" \
      "https://github.com/supabase/cli/releases/download/v${SUPABASE_CLI_VERSION}/supabase_${SUPABASE_CLI_VERSION}_linux_amd64.tar.gz"
    echo "${SUPABASE_CLI_SHA256}  ${tarball}" | sha256sum -c -
    tar -xzf "$tarball" -C "$SUPABASE_CLI_DIR"
    rm -f "$tarball"
  fi
  export PATH="${SUPABASE_CLI_DIR}:${PATH}"
  supabase --version
}

migrate() {
  [ "$#" -eq 0 ] || die "usage: migrate (password on the first line of stdin)"
  [ -f "${WORKDIR}/supabase/config.toml" ] || die "run sync-migrations first"

  # The password arrives on stdin, never in argv, so it doesn't show up in the node's
  # process list. libpq/pgx read PGPASSWORD from the environment, which only this user
  # and root can see (/proc/<pid>/environ is mode 0400).
  local password=""
  IFS= read -r password || true
  [ -n "$password" ] || die "no database password on stdin"
  export PGPASSWORD="$password"
  unset password

  install_supabase_cli
  cd "$WORKDIR"

  local pf_log
  pf_log="$(mktemp)"
  kubectl port-forward -n "$DB_NAMESPACE" "pod/${DB_POD}" 15432:5432 >"$pf_log" 2>&1 &
  local pf_pid=$!
  # shellcheck disable=SC2064
  trap "kill ${pf_pid} 2>/dev/null || true; rm -f '${pf_log}'" EXIT

  for _ in $(seq 1 15); do
    if (exec 3<>/dev/tcp/127.0.0.1/15432) 2>/dev/null; then
      break
    fi
    sleep 1
  done

  echo "Running supabase db push against ${DB_NAMESPACE}/${DB_POD} (via port-forward)"
  PGSSLMODE=disable supabase db push \
    --db-url "postgresql://${DB_USER}@127.0.0.1:15432/postgres" \
    --yes
}

# flux-diff: preview what Flux would change if a PR's version of a Flux-managed stack
# were merged (.github/workflows/flux-diff.yml). The YAML on stdin comes from a pull
# request, so it is untrusted: every object is checked against an allowlist of kinds in
# the stack's own namespace, Secrets are refused, and cluster-scoped objects are skipped.
# It then runs a server-side dry run as Flux's field manager (kustomize-controller),
# which also reports errors a real sync would hit, such as a change to an immutable
# field. Only "result: error" means the API server rejected the dry run; a policy
# rejection exits 64 with no result line. It uses its own ci-differ kubeconfig, limited to that namespace
# (infrastructure/deploy/ci-differ-rbac.yaml). Nothing is written to the cluster.
FLUX_DIFF_MAX_BYTES=$((8 * 1024 * 1024))

flux_diff() {
  [ "$#" -eq 1 ] || die "usage: flux-diff <stack> (rendered YAML on stdin)"
  local stack="$1" ns
  case "$stack" in
    observability) ns="observability" ;;
    *) die "unknown stack: ${stack}" ;;
  esac
  local kubeconfig="${HOME}/.kube/ci-differ-config"
  [ -r "$kubeconfig" ] || die "no ci-differ kubeconfig (see infrastructure/deploy/ci-differ-rbac.yaml)"

  local work
  work="$(mktemp -d "${HOME}/.ci-flux-diff.XXXXXX")"
  # shellcheck disable=SC2064
  trap "rm -rf '${work}'" EXIT

  # One byte over the limit is enough to know it's too big.
  head -c "$((FLUX_DIFF_MAX_BYTES + 1))" > "${work}/in.yaml"
  [ "$(stat -c %s "${work}/in.yaml")" -le "$FLUX_DIFF_MAX_BYTES" ] || die "input over ${FLUX_DIFF_MAX_BYTES} bytes"

  # Filter: keep allowed namespaced kinds in $ns, note skipped cluster-scoped objects,
  # refuse anything else. safe_load never constructs Python objects.
  python3 -I - "$ns" "${work}/in.yaml" "${work}/objects.yaml" <<'EOF' || die "input rejected"
import re, sys, yaml
ns, src, dst = sys.argv[1:4]
allowed = {
    ("v1", "ConfigMap"), ("v1", "Service"), ("v1", "ServiceAccount"),
    ("v1", "PersistentVolumeClaim"), ("apps/v1", "Deployment"), ("apps/v1", "StatefulSet"),
}
cluster_scoped = {"Namespace", "ClusterRole", "ClusterRoleBinding"}
keep, skipped = [], []
try:
    docs = [d for d in yaml.safe_load_all(open(src)) if d is not None]
except yaml.YAMLError as e:
    sys.exit(f"not valid YAML: {e}")
for d in docs:
    if not isinstance(d, dict) or not isinstance(d.get("metadata"), dict):
        sys.exit("every document must be a Kubernetes object")
    kind, api = str(d.get("kind")), str(d.get("apiVersion"))
    name = str(d["metadata"].get("name", ""))
    # Kubernetes object names (DNS-1123 subdomain); also keeps the output parseable.
    if not re.fullmatch(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?", name):
        sys.exit(f"invalid object name {name[:80]!r}")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,62}", kind):
        sys.exit(f"invalid kind {kind[:80]!r}")
    if kind == "Secret":
        sys.exit(f"Secret {name!r}: Secrets are never diffed")
    if kind in cluster_scoped and "namespace" not in d["metadata"]:
        skipped.append(f"{kind}/{name}")
        continue
    if (api, kind) not in allowed:
        sys.exit(f"{api!r} {kind!r}/{name!r}: kind not allowed for this stack")
    if d["metadata"].get("namespace", ns) != ns:
        sys.exit(f"{kind!r}/{name!r}: namespace must be {ns}")
    d["metadata"]["namespace"] = ns
    # kustomize-controller labels everything it applies; add them as it would, or the
    # dry run shows them being removed from every object.
    labels = d["metadata"].setdefault("labels", {}) or {}
    labels["kustomize.toolkit.fluxcd.io/name"] = ns
    labels["kustomize.toolkit.fluxcd.io/namespace"] = "flux-system"
    d["metadata"]["labels"] = labels
    keep.append(d)
if not keep:
    sys.exit("no objects to diff")
yaml.safe_dump_all(keep, open(dst, "w"))
print(f"objects: {len(keep)}")
if skipped:
    print("skipped (cluster-scoped, not diffed): " + ", ".join(skipped))
EOF

  # Exit status: 0 no changes, 1 changes, >1 error (printed, e.g. immutable field).
  local rc=0
  # Deadlines: 60 s per API request, 4 minutes overall (timeout exits 124).
  KUBECONFIG="$kubeconfig" timeout 240 kubectl diff --server-side --field-manager=kustomize-controller \
    --force-conflicts --request-timeout=60s -n "$ns" -f "${work}/objects.yaml" > "${work}/diff.txt" 2>&1 || rc=$?

  # Drop bookkeeping lines that aren't real changes (the old client-side apply
  # annotation, generation bumps), and objects left with no changed lines.
  python3 -I - "${work}/diff.txt" <<'EOF'
import re, sys
# kubectl diff runs `diff -u -N` per object: each starts with "--- /tmp/LIVE-.../<object>".
noise = re.compile(r"^[-+]\s*(kubectl\.kubernetes\.io/last-applied-configuration:|generation:|\{\"apiVersion\")")
head, objects = [], []          # objects: [name, lines, plus, minus]
for line in open(sys.argv[1], errors="replace").read().splitlines():
    if line.startswith("--- /"):
        objects.append([line.split()[1].rsplit("/", 1)[-1], [line], 0, 0])
        continue
    if not objects:
        # Anything before the first object: errors and warnings. k3s's kubectl warns that
        # a non-root user can't read its root-only config drop-ins; that's expected.
        if "level=warning" in line and "/etc/rancher/k3s/config.yaml" in line:
            continue
        head.append(line)
        continue
    if noise.match(line):
        continue
    o = objects[-1]
    o[1].append(line)
    if line[:1] == "+" and not line.startswith("+++"):
        o[2] += 1
    elif line[:1] == "-" and not line.startswith("---"):
        o[3] += 1
objects = [o for o in objects if o[2] or o[3]]
for name, _, plus, minus in objects:
    print(f"changed: {name} +{plus} -{minus}")
body = head + [l for o in objects for l in o[1]]
print("\n".join(body)[:200000])
EOF
  case "$rc" in
    0) echo "result: no changes" ;;
    1) echo "result: changes" ;;
    124) echo "result: timeout"; return 1 ;;
    *) echo "result: error (exit ${rc})"; return 1 ;;
  esac
}

case "$cmd" in
  ping)
    [ "$#" -eq 0 ] || die "usage: ping"
    echo "ok: $(id -un)@$(hostname)"
    # ci-deployer may patch only the named Deployments (resourceNames), so ask about those:
    # a bare "patch deployments" is always "no".
    kubectl auth can-i patch deployment/astraphe-api -n "$NAMESPACE"
    kubectl auth can-i patch deployment/astraphe-mcp -n "$NAMESPACE"
    ;;
  deploy) deploy "$@" ;;
  sync-migrations) sync_migrations "$@" ;;
  migrate) migrate "$@" ;;
  flux-diff) flux_diff "$@" ;;
  *) die "command not allowed: ${cmd}" ;;
esac
