#!/usr/bin/env bash
# Points production GoTrue (k3s `auth` Deployment, namespace `supabase`) at the
# email templates the Firebase deploy publishes under <site>/auth-email/, and
# sets the subjects from supabase/config.toml.
#
# The template HTML itself ships with every merge to main (see the "Publish auth
# email templates" step in .github/workflows/firebase-hosting-merge.yml), so this
# only needs re-running when a subject changes or a template is added.
#
# Usage (from the repo root, on a machine that can ssh to a k3s node as root):
#   scripts/apply-auth-email-templates.sh [ssh-host] [site-url]
# Defaults: ssh-host root@10.1.1.200, site-url https://app.astrapheai.com
#
# Values go into the supabase-env Secret, which the auth Deployment loads with
# envFrom, so they survive edits to the Deployment spec. Restarts auth once.
set -euo pipefail

HOST="${1:-root@10.1.1.200}"
SITE="${2:-https://app.astrapheai.com}"
CONFIG="supabase/config.toml"

# section in config.toml -> GoTrue env suffix -> published file name
MAP="confirmation:CONFIRMATION:confirm.html
recovery:RECOVERY:recovery.html
email_change:EMAIL_CHANGE:email_change.html
invite:INVITE:invite.html
magic_link:MAGIC_LINK:magic_link.html"

subject_for() {
  awk -v sec="[auth.email.template.$1]" '
    $0 == sec { inside = 1; next }
    /^\[/ { inside = 0 }
    inside && /^subject *=/ { sub(/^subject *= *"/, ""); sub(/" *$/, ""); print; exit }
  ' "$CONFIG"
}

patch='{"stringData":{'
sep=''
while IFS=: read -r section suffix file; do
  url="${SITE}/auth-email/${file}"
  # Fail before touching prod if a template isn't published yet.
  # The site rewrites unknown paths to index.html with a 200, so check the body is a template.
  curl -fsS "$url" | grep -q '{{ *\.' || { echo "not a published template: $url (merge to main first)" >&2; exit 1; }
  subject="$(subject_for "$section")"
  [ -n "$subject" ] || { echo "no subject for $section in $CONFIG" >&2; exit 1; }
  subject_json="$(printf '%s' "$subject" | sed 's/\\/\\\\/g; s/"/\\"/g')"
  patch+="${sep}\"GOTRUE_MAILER_TEMPLATES_${suffix}\":\"${url}\",\"GOTRUE_MAILER_SUBJECTS_${suffix}\":\"${subject_json}\""
  sep=','
done <<< "$MAP"
patch+='}}'

echo "$patch"
# Sent over stdin: subjects can contain quotes ("You've been invited").
printf '%s' "$patch" | ssh -o BatchMode=yes "$HOST" 'p="$(cat)"; set -e
  k3s kubectl -n supabase patch secret supabase-env --type merge -p "$p"
  k3s kubectl -n supabase rollout restart deployment/auth
  k3s kubectl -n supabase rollout status deployment/auth --timeout=180s'
