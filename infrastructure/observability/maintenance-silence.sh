#!/usr/bin/env bash
# Silence Grafana alerts for a node during planned maintenance (a reboot, a BIOS update).
# Run it on a k3s server node, where kubectl can reach the cluster:
#
#   ./maintenance-silence.sh start <k3s node> [minutes]   # default 45; prints the silence ids
#   ./maintenance-silence.sh end <silence id>...          # expires them early
#
# `start` creates three silences in Grafana's Alertmanager, all ending after [minutes]:
#   - node=<node>: every per-node alert (node exporter down, memory, disk)
#   - instance=<node InternalIP>:9100: the host node-exporter target, by address
#   - __alert_rule_uid__=infra-longhorn-volume: Longhorn volume alerts are per volume, not
#     per node, and a reboot degrades every volume that had a replica on the node
#
# It reaches Grafana through `kubectl port-forward` and reads the admin login from the
# grafana-admin Secret at run time. The password is passed to curl on stdin, never on
# the command line, and never printed.
set -euo pipefail

NS=observability
LONGHORN_RULE=infra-longhorn-volume

if command -v kubectl >/dev/null 2>&1; then KUBECTL=(kubectl); else KUBECTL=(k3s kubectl); fi

usage() {
  echo "usage: $0 start <k3s node> [minutes] | $0 end <silence id>..." >&2
  exit 2
}

PF_PID=
cleanup() { [ -n "$PF_PID" ] && kill "$PF_PID" 2>/dev/null || true; }
trap cleanup EXIT

# Starts the port-forward and sets GRAFANA_URL and GRAFANA_USER / GRAFANA_PASSWORD.
connect() {
  # </dev/null throughout: when the script is piped in (`bash -s`), stdin is the script.
  GRAFANA_USER=$("${KUBECTL[@]}" -n "$NS" get secret grafana-admin -o jsonpath='{.data.admin-user}' </dev/null | base64 -d)
  GRAFANA_PASSWORD=$("${KUBECTL[@]}" -n "$NS" get secret grafana-admin -o jsonpath='{.data.admin-password}' </dev/null | base64 -d)
  local port=$((20000 + RANDOM % 10000))
  "${KUBECTL[@]}" -n "$NS" port-forward svc/grafana "$port:3000" </dev/null >/dev/null 2>&1 &
  PF_PID=$!
  GRAFANA_URL="http://127.0.0.1:$port"
  for _ in $(seq 1 30); do
    curl -fsS -o /dev/null "$GRAFANA_URL/api/health" </dev/null 2>/dev/null && return 0
    sleep 0.5
  done
  echo "Grafana did not answer on the port-forward" >&2
  exit 1
}

# grafana <method> <path> [json body]: prints the response body, fails on HTTP errors.
grafana() {
  local method=$1 path=$2 body=${3:-}
  local args=(-fsS -K - -X "$method" -H 'Content-Type: application/json' "$GRAFANA_URL$path")
  [ -n "$body" ] && args+=(--data-binary "$body")
  printf 'user = "%s:%s"\n' "$GRAFANA_USER" "$GRAFANA_PASSWORD" | curl "${args[@]}"
}

# silence <name> <value> <comment>: prints the new silence id.
silence() {
  local body
  body=$(printf '{"matchers":[{"name":"%s","value":"%s","isRegex":false,"isEqual":true}],"startsAt":"%s","endsAt":"%s","createdBy":"maintenance-silence.sh","comment":"%s"}' \
    "$1" "$2" "$STARTS" "$ENDS" "$3")
  grafana POST /api/alertmanager/grafana/api/v2/silences "$body" | sed -n 's/.*"silenceID":"\([^"]*\)".*/\1/p'
}

case "${1:-}" in
  start)
    node=${2:-}; minutes=${3:-45}
    [ -n "$node" ] || usage
    [[ "$minutes" =~ ^[0-9]+$ ]] || usage
    ip=$("${KUBECTL[@]}" get node "$node" -o jsonpath='{.status.addresses[?(@.type=="InternalIP")].address}' </dev/null)
    [ -n "$ip" ] || { echo "node $node not found" >&2; exit 1; }
    connect
    STARTS=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    ENDS=$(date -u -d "+$minutes minutes" +%Y-%m-%dT%H:%M:%SZ)
    comment="Planned maintenance on $node"
    ids=(
      "$(silence node "$node" "$comment")"
      "$(silence instance "$ip:9100" "$comment")"
      "$(silence __alert_rule_uid__ "$LONGHORN_RULE" "$comment (Longhorn volumes)")"
    )
    for id in "${ids[@]}"; do [ -n "$id" ] || { echo "creating a silence failed" >&2; exit 1; }; done
    echo "Silenced $node ($ip) and Longhorn volume alerts until $ENDS. To end early:" >&2
    echo "${ids[*]}"
    ;;
  end)
    shift
    [ $# -gt 0 ] || usage
    connect
    for id in "$@"; do
      grafana DELETE "/api/alertmanager/grafana/api/v2/silence/$id" >/dev/null
      echo "expired $id" >&2
    done
    ;;
  *) usage ;;
esac
