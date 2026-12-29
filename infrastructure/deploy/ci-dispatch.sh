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

[ "$#" -ge 1 ] || die "no command (expected: ping | deploy | sync-migrations | migrate)"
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
  *) die "command not allowed: ${cmd}" ;;
esac
