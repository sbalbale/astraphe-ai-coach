# Deployment

This doc has three parts: **CI** (what runs on pull requests), **how the maintainer's reference instance is deployed** (private infrastructure, described for context only), and **how to self-host**.

## Contributor CI

`.github/workflows/deploy.yml` runs on every pull request into `main` (no `paths` filter, because its jobs are required status checks) and on pushes to `main` that touch `backend/`, `mobile/`, `supabase/`, `mcp-server/`, or the workflow itself. Only the `deploy`, `deploy-mcp` and `migrate` jobs (push to `main` only, in the `production` environment) touch the maintainer's infrastructure, so PRs need none of the deploy secrets.

On a pull request these jobs run, and none of them needs deploy secrets:

| Job | What it does |
|---|---|
| `backend` | `python -m pytest --cov=app` from the repo root with the 80% coverage gate in `.coveragerc`. `config.py` defaults to test placeholders and external calls are mocked. |
| `mcp-server` | pytest for `mcp-server/` with an 80% coverage gate. |
| `mobile` | `pnpm test:coverage` in `mobile/` (Vitest, 80% lines / 75% branches). It does not run `svelte-check`; run `pnpm run check` yourself. |
| `build`, `build-mcp` | Build the Docker images without pushing them. |

`.github/workflows/firebase-hosting-pull-request.yml` also builds the frontend with no credentials and, when a separate preview project is configured, deploys it to a Firebase Hosting preview channel (`pr-<number>`, 3-day expiry; `firebase-hosting-preview-cleanup.yml` deletes a PR's channel when it closes and sweeps weekly) for PRs from branches in this repo (not forks), then comments the preview URL on the PR. See [PR previews](#pr-previews).

## How the reference instance is deployed

This section describes `sbalbale/astraphe-ai-coach`'s own production deployment. It is specific to the maintainer's infrastructure (hostnames, namespaces, service accounts) and is not needed to run the project yourself; skip to [Self-Hosting](#self-hosting) for that.

- **API:** `astraphe-api` runs in a k3s cluster (namespace `astraphe`) as **two replicas** sharing a **Redis** instance. Redis carries state the replicas must share: rate limits, caches, Gemini quota counters, plan-import quotas, and in-progress Garmin MFA logins.
- **MCP server:** a separate `astraphe-mcp` Deployment in the same namespace, from its own image (`ghcr.io/sbalbale/astraphe-mcp`). See [MCP_SERVER.md](./MCP_SERVER.md).
- **Database:** self-hosted Supabase in the same cluster (namespace `supabase`, Postgres pod `supabase-db-0`).
- **Frontend:** the static SvelteKit build on Firebase Hosting (project and site `astrapheai`).

### Deploy jobs (push to `main` only)

The jobs below run only on a push to `main` (after a merge), never on pull requests. Each reaches the cluster by SSH through a Cloudflare Access tunnel (`ssh.astrapheai.com`, pinned host keys in `.github/ssh_known_hosts`) and runs `kubectl` with a narrowly scoped `ci-deployer` kubeconfig that can only patch images and read rollout status.

| Job | Needs | What it does |
|---|---|---|
| `build` / `build-mcp` | — | Push `:latest` and `:<commit sha>` tags to GHCR (`ghcr.io/sbalbale/astraphe-api`, `astraphe-mcp`). |
| `migrate` | `build`, `backend`, `mobile` | Copies `supabase/migrations`, `supabase/templates` and `supabase/config.toml` to a cluster node, port-forwards to `supabase-db-0`, and runs `supabase db push` (pinned Supabase CLI). |
| `deploy` | `build`, `backend`, `mobile`, `migrate` | `kubectl set image deployment/astraphe-api` to the commit-SHA image, then waits for the rollout. |
| `deploy-mcp` | `build-mcp`, `mcp-server` | Same for `deployment/astraphe-mcp`. |

Because `migrate` runs before `deploy` and a failed migration skips the deploy, new code never goes live against a schema that lacks its columns. The flip side: migrations must stay backward-compatible with the previous release (additive changes such as `ADD COLUMN IF NOT EXISTS`, not a `DROP`/`RENAME` in the same change as the code that stops using it).

`.github/workflows/firebase-hosting-merge.yml` builds `mobile/` and deploys it to the live Firebase Hosting site on every push to `main`.

`.github/workflows/release.yml` creates a GitHub release when a `v*` tag is pushed (or from a manual run with a tag name). It uses `docs/releases/<tag>.md` as the notes when that file exists, otherwise GitHub's generated notes, and marks tag-push releases as pre-releases.

Push runs share one concurrency group (`deploy-production`, `cancel-in-progress: false`), so two quick merges never migrate at the same time or roll out out of order. PR runs get a group per PR and cancel stale runs.

Every remote action goes through one script, [`infrastructure/deploy/ci-dispatch.sh`](../infrastructure/deploy/ci-dispatch.sh). It accepts only `ping`, `deploy <astraphe-api|astraphe-mcp> <40-hex sha>`, `sync-migrations`, `migrate` and `flux-diff observability` (see [Flux diff on pull requests](#flux-diff-on-pull-requests)). CI logs in as `vars.DEPLOY_SSH_USER`, which has no default and must be a non-root user (the `deploy` user from [Deploy key hardening](#deploy-key-hardening)) whose key can run nothing but this script. Every job that SSHes to the nodes starts with a "Check deploy SSH user" step that fails if the variable is unset or is `root`.

### GitHub Actions secrets

All deploy secrets belong in the `production` **environment**, not in repository secrets (see [Production environment](#production-environment-github)).

| Secret | Used by | Purpose |
|---|---|---|
| `GITHUB_TOKEN` | build jobs, release | GHCR push; creating releases. |
| `CF_ACCESS_CLIENT_ID` / `CF_ACCESS_CLIENT_SECRET` | deploy jobs, migrate | Cloudflare Access service token for the SSH tunnel. |
| `PROXMOX_SSH_KEY` | deploy jobs, migrate | SSH key for the k3s nodes (the name is historical: the target used to be a Proxmox Docker host). |
| `SUPABASE_DB_PASSWORD` | migrate | Postgres password for `supabase db push`. |
| `FIREBASE_SERVICE_ACCOUNT_ASTRAPHEAI` | Firebase workflows | Firebase Hosting deploy auth. |
| `VITE_API_URL`, `VITE_SUPABASE_URL`, `VITE_SUPABASE_KEY`, `VITE_VAPID_PUBLIC_KEY` | Firebase workflows | Build-time frontend config. |

Runtime settings for the API (Supabase URL and keys, `GEMINI_API_KEY`, `REDIS_URL`, provider credentials, push and email keys) are set on the cluster Deployments, not in the workflows: most in the `astraphe-env` Secret, the token encryption keys in their own `astraphe-token-key` Secret (see [Token key Secret](#token-key-secret)). See `backend/app/config.py` for the full list.

Variables. Set these on the `production` environment only (Settings → Environments → production → Environment variables, or `gh variable set NAME --env production`), never at repository level: a repository-level copy is used whenever the environment has none, so a stale one there could quietly bring root deploys back.

| Variable | Default | Purpose |
|---|---|---|
| `DEPLOY_SSH_USER` | none (required) | User CI logs in as on the k3s nodes: `deploy`. Deploy and migrate jobs fail if it's unset, `root` or `toor`. |
| `ALLOW_ROOT_DEPLOY` | unset | Emergency rollback only. `true` lets `DEPLOY_SSH_USER=root` through (with a root-authorized key in `PROXMOX_SSH_KEY`). Leave it unset; the jobs warn if it's set while deploying as a non-root user. |

### Frontend hosting

Both workflows split building from deploying:

- `build_web` runs `pnpm install && pnpm build` in `mobile/` with **no credentials**: build-time dependencies (vite plugins, workbox, tailwind, ...) are third-party code. On merges it also copies `supabase/templates/*.html` into `build/auth-email/` (failing if there are none) and uploads `mobile/build` as an artifact.
- The deploy job downloads that artifact, checks out only `mobile/firebase.json` and `mobile/scripts/deploy-firebase-hosting-rest.mjs` (Node builtins only), and runs the script. No install, no build, no third-party code runs next to the service account.
- The live deploy (`deploy_live`) runs in the `production` environment with its own concurrency group (`firebase-hosting-live`, `cancel-in-progress: false`).
- The PR preview (`build_and_preview`) never uses the production service account; see [PR previews](#pr-previews).

Frontend build config (public values; they end up in the shipped JS, so they don't need to be secrets). The workflows read repository **variables** first and fall back to repository secrets of the same name:

| Name | Purpose |
|---|---|
| `VITE_API_URL` | Public API base URL. |
| `VITE_SUPABASE_URL` | Supabase project URL. |
| `VITE_SUPABASE_KEY` | Supabase anon (publishable) key. |
| `VITE_VAPID_PUBLIC_KEY` | Web push public key. |

`mobile/firebase.json` serves `mobile/build`, sets security headers (including a Content-Security-Policy; see the file for the current directives), sets no-cache headers for service-worker/workbox assets and `/auth-email/`, caches immutable SvelteKit build assets, and rewrites all other paths to `/index.html`.

#### PR previews

Firebase IAM can't limit a service account to preview channels: any account that can deploy a preview to a site can also release to that site's live channel. So the preview job only runs with a credential for a **separate Firebase project** that serves nothing real:

1. Create a Firebase project for previews (for example `astrapheai-preview`). Its default Hosting site gets the same name.
2. In Google Cloud IAM for **that project only**, create a service account (for example `gh-preview-deployer`) and grant it `Firebase Hosting Admin` (`roles/firebasehosting.admin`). Grant nothing on the production `astrapheai` project.
3. Create a JSON key for it and add it as the repository secret `FIREBASE_SERVICE_ACCOUNT_PREVIEW`.
4. Add the repository variable `FIREBASE_PREVIEW_PROJECT` (the preview project ID), and `FIREBASE_PREVIEW_SITE` if the site ID differs from the project ID.

Without `FIREBASE_PREVIEW_PROJECT` the preview job is skipped; without the secret it logs a notice and skips the deploy. The PR build still runs either way. The deploy script and `firebase.json` come from the PR's base commit, not the PR.

Preview origins (`*.web.app`) aren't in the backend's CORS allowlist, so previews can render the app shell but can't call the production API. That was already true of the old `pr-N--astrapheai.web.app` previews.

### Auth email templates

Production GoTrue (the k3s `auth` Deployment, namespace `supabase`) loads its email templates over HTTP from the web app:

- **Template HTML:** `supabase/templates/*.html` is copied into the site build under `/auth-email/` by the "Publish auth email templates" step of `.github/workflows/firebase-hosting-merge.yml`, so every merge to main publishes the current templates (served with `Cache-Control: no-cache`). GoTrue fetches and caches them, so edits reach emails shortly after the Firebase deploy, with no auth restart.
- **Template URLs and subjects:** `GOTRUE_MAILER_TEMPLATES_*` and `GOTRUE_MAILER_SUBJECTS_*` in the `supabase-env` Secret (loaded by the auth pod through `envFrom`). Set them with `scripts/apply-auth-email-templates.sh`, which reads the subjects from `supabase/config.toml`, checks each URL serves an actual template (not the SPA fallback page), patches the Secret and restarts auth. Re-run it only when a subject changes or a template is added. CI's `ci-deployer` account can't read or patch Secrets, so this step isn't in CI.

Templates in use: confirm (signup, includes the 6-digit `{{ .Token }}`), recovery, email_change, invite and magic_link (delete-account code, must keep `{{ .Token }}`). Locally, `npx supabase start` reads the same files through `config.toml`'s `[auth.email.template.*]` blocks.

The `migrate` job port-forwards to the cluster's Postgres pod and runs `supabase db push`, which applies only migrations not yet recorded, so it never changes the auth pod's mailer settings.

### Migration role

`migrate` still connects as `postgres`, the superuser. A dedicated role would limit what a leaked `SUPABASE_DB_PASSWORD` can do (read every table, `COPY ... TO PROGRAM`, change auth). Not done yet, because our migrations also touch Supabase-owned schemas and extensions, which need more than DDL rights on `public`. To move over:

1. Create a role that owns the app objects, for example `create role ci_migrator login nosuperuser nocreaterole password '<new password>';`, then transfer ownership of the `public` schema and its tables, functions and types to it (`alter ... owner to ci_migrator`), and grant it `usage, create` on `public` and all rights on `supabase_migrations.schema_migrations`.
2. Grant only what a recent migration needed outside `public` (for example `references` on `auth.users`). Migrations that create extensions or change `auth`/`storage` stay a manual step run as `postgres`.
3. Set `DB_USER` in `infrastructure/deploy/ci-dispatch.sh` to `ci_migrator` and replace `SUPABASE_DB_PASSWORD` in the `production` environment with its password.
4. Try a no-op deploy (merge something with no new migrations) to confirm `db push` still connects.

## Production environment (GitHub)

Status (2026-12-08): optional while the maintainer is the repo's only writer, so most secrets stay at repo level for now. The exception is the deploy key: [Deploy key hardening](#deploy-key-hardening) step 7 creates the environment (steps 1–2 below) and puts `PROXMOX_SSH_KEY`, `DEPLOY_SSH_USER` and (only during a rollback) `ALLOW_ROOT_DEPLOY` on it, and removes their repository-level copies. Done already: the unused `CF_TUNNEL_TOKEN` and `GHCR_PULL_TOKEN` secrets were deleted, and the default workflow token is read-only. Do the move below before adding collaborators.

The deploy jobs (`deploy`, `deploy-mcp`, `migrate` in `deploy.yml`, and `deploy_live` in `firebase-hosting-merge.yml`) declare `environment: production`. Until the steps below are done, GitHub creates that environment on first use with no rules, and the jobs keep reading the repository-level secrets, so nothing breaks in between. The point of the environment is that secrets stored on it are only handed to jobs running from `main`: a workflow pushed on any other branch, or a same-repo PR, can't read them.

GitHub never shows a secret's value again, so moving one means pasting the value in again. If you no longer have a value, rotate it instead (new Cloudflare Access service token, new SSH key, new Firebase service account key; the DB password must match the pod or be changed there first).

1. **Create the environment.** Settings → Environments → New environment → name `production`.
2. **Restrict it to main.** In the environment, under "Deployment branches and tags", choose "Selected branches and tags" and add the branch rule `main`. Optional: add yourself under "Required reviewers" to approve each deploy by hand (every merge then waits for a click).
3. **Add the environment secrets.** Under "Environment secrets", add each of these with its current value:
   - `CF_ACCESS_CLIENT_ID`
   - `CF_ACCESS_CLIENT_SECRET`
   - `PROXMOX_SSH_KEY`
   - `SUPABASE_DB_PASSWORD`
   - `FIREBASE_SERVICE_ACCOUNT_ASTRAPHEAI`
4. **Run one deploy** (merge or push to `main`) and confirm `migrate`, `deploy`, `deploy-mcp` and `deploy_live` all pass. They now read the environment copies, which take precedence over repository secrets of the same name.
5. **Delete the repository-level copies.** Settings → Secrets and variables → Actions → Repository secrets → delete each of the five secrets above. Keep `VITE_*` there (or, better, re-create them as repository variables and delete the secrets: they're public).
6. **Related settings** while you're there:
   - Settings → Actions → General → Workflow permissions: "Read repository contents and packages permissions". Every workflow now declares its own `permissions:` block, so nothing needs the write-all default.
   - Branch protection or a ruleset on `main` that requires a pull request. The environment only trusts `main`, so anyone who can push straight to `main` can still deploy.

## Deploy key hardening

CI must not log in as root. The `ci-deployer` ServiceAccount is narrow, but a root shell can read `/etc/rancher/k3s/k3s.yaml` (cluster-admin) and every Secret, so a root-authorized key plus the Cloudflare service token would together be effectively cluster-admin. CI therefore logs in as a non-root `deploy` user whose key can only run `infrastructure/deploy/ci-dispatch.sh`, chosen by the `DEPLOY_SSH_USER` variable. The workflows have no default for that variable and refuse `root` (unless `ALLOW_ROOT_DEPLOY` is `true`, see the end of this section), so **deploys and migrations fail until steps 1–7 are done**.

The `deploy` user needs **no sudo**, so there is no sudoers drop-in. Every remote command (`kubectl set image`, `kubectl rollout status`, `kubectl get pods`, `kubectl port-forward`, `tar`, the pinned `supabase` CLI download into `~/.local/share`) runs as `deploy`, using its own copy of the ci-deployer kubeconfig and files under `/home/deploy`. Nothing reads `/etc/rancher/k3s/k3s.yaml` or anything under `/root`. If you ever find a step that seems to need root, change the dispatcher or the RBAC rather than adding sudo.

Do steps 1–5 on **each** of the four k3s nodes (k3s-5h03, k3s-5082, k3s-4ls2, k3s-vcv2) (the tunnel lands on whichever node holds the VIP), as root:

1. **Create the user** (no password, no sudo, and no file in `/etc/sudoers.d`):

   ```bash
   useradd --create-home --home-dir /home/deploy --shell /bin/bash deploy
   passwd -l deploy
   id deploy           # must not list sudo, wheel, docker or any k3s-related group
   sudo -l -U deploy   # must say deploy is not allowed to run sudo
   ```

2. **Install the dispatcher** (copy `infrastructure/deploy/ci-dispatch.sh` from a checkout of `main`):

   ```bash
   install -o root -g root -m 0755 ci-dispatch.sh /usr/local/sbin/astraphe-ci-dispatch
   ```

   It's owned by root, so the `deploy` user can't change it. Re-install it when the script changes in the repo.

3. **Give `deploy` its own copy of the ci-deployer kubeconfig**, readable only by that user, and make sure it can't read the admin one:

   ```bash
   install -d -o deploy -g deploy -m 0700 /home/deploy/.kube /home/deploy/.ssh
   install -o deploy -g deploy -m 0600 /root/.kube/ci-deployer-config /home/deploy/.kube/ci-deployer-config
   stat -c '%a %U:%G %n' /etc/rancher/k3s/k3s.yaml   # expect 600 root:root
   ```

   If `k3s.yaml` is wider than 600, set `write-kubeconfig-mode: "0600"` in `/etc/rancher/k3s/config.yaml` and restart k3s.

4. **Authorize a fresh key with a forced command.** Generate a new key pair on your machine (`ssh-keygen -t ed25519 -C astraphe-ci -f astraphe-ci -N ''`) rather than reusing the root-authorized one, then on the node:

   ```bash
   PUB='ssh-ed25519 AAAA... astraphe-ci'   # contents of astraphe-ci.pub
   printf 'restrict,no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-user-rc,command="/usr/local/sbin/astraphe-ci-dispatch" %s\n' "$PUB" \
     > /home/deploy/.ssh/authorized_keys
   chown deploy:deploy /home/deploy/.ssh/authorized_keys
   chmod 0600 /home/deploy/.ssh/authorized_keys
   ```

   `restrict` already implies the other `no-*` options on OpenSSH 7.2+; they're listed so an older sshd still applies them. If `sshd_config` has an `AllowUsers` or `AllowGroups` line, add `deploy` and reload sshd.

5. **Check the ci-deployer RBAC covers what the dispatcher does.** It needs, and should need nothing more than:
   - namespace `astraphe`: `get`, `patch` on `deployments` named `astraphe-api`, `astraphe-mcp`; `get`, `list`, `watch` on `deployments`, `replicasets` and `pods` (for `rollout status` and `get pods`);
   - namespace `supabase`: `get` on `pods` named `supabase-db-0` and `create` on `pods/portforward` named `supabase-db-0` (for `migrate`).

   `kubectl auth can-i --list -n astraphe` and `-n supabase`, run as `deploy`, should show no `secrets` and no `*` verbs.

Then, from your machine (the key works the same over the LAN, without the tunnel):

6. **Test** on each node: `ssh -i astraphe-ci deploy@<node-ip> ping` should print `ok: deploy@<node>` and `yes` twice (astraphe-api, astraphe-mcp). `ssh -i astraphe-ci deploy@<node-ip> id` should fail with `command not allowed: id`.
7. **Switch CI**: if the `production` environment doesn't exist yet, create it and restrict it to `main` ([Production environment](#production-environment-github), steps 1–2). Then put the new private key `astraphe-ci` in its `PROXMOX_SSH_KEY` secret, set its variable `DEPLOY_SSH_USER` = `deploy`, and remove the repository-level copies so nothing can fall back to them. With the GitHub CLI:

   ```bash
   gh secret set PROXMOX_SSH_KEY --env production < astraphe-ci
   gh variable set DEPLOY_SSH_USER --env production --body deploy
   # Repository-level copies would be used whenever the environment has none.
   gh secret delete PROXMOX_SSH_KEY || true     # the old root-authorized key
   gh variable delete DEPLOY_SSH_USER || true
   gh variable delete ALLOW_ROOT_DEPLOY || true
   gh variable delete ALLOW_ROOT_DEPLOY --env production || true
   gh variable list; gh variable list --env production   # ALLOW_ROOT_DEPLOY must not appear
   ```

   Merge something to `main` and watch `migrate` and `deploy` pass. Then shred the local `astraphe-ci` private key.
8. **Remove the old root access** on all four nodes: delete the old CI key's line from `/root/.ssh/authorized_keys`, and `rm -rf /root/ci-migrate`. Keep your own admin key. Consider `PermitRootLogin prohibit-password` (or `no`, if you reach root through your own user and sudo).

**Emergency rollback only:** on the `production` environment (never at repository level), set `DEPLOY_SSH_USER` to `root`, put a root-authorized key in `PROXMOX_SSH_KEY`, *and* set the variable `ALLOW_ROOT_DEPLOY` = `true` (`gh variable set ALLOW_ROOT_DEPLOY --env production --body true`); without that last variable the workflows refuse root. Only the name `root` works here; the dispatcher refuses to run as uid 0 when it's forced by the key. The same dispatcher is then sent over the connection instead of being forced by the node, and each job logs a warning. Undo all three as soon as the `deploy` user works again, and delete `ALLOW_ROOT_DEPLOY` (`gh variable delete ALLOW_ROOT_DEPLOY --env production`); until you do, every deploy logs a warning.

## Flux diff on pull requests

`.github/workflows/flux-diff.yml` comments on every PR that touches a Flux-managed path (`clusters/`, `infrastructure/observability/`) with what merging it would change in the cluster. It runs a server-side dry run as Flux's field manager, so it also reports errors a real sync would hit, such as a change to an immutable field.

How it stays inside the deploy key's limits:

- The PR's own `k8s-manifests` job renders the stack with no credentials and uploads it as an artifact.
- `flux-diff.yml` runs on `workflow_run`, so GitHub always runs `main`'s copy of it; fork PRs are skipped. It uses the `production` environment, sends the artifact to the dispatcher as `flux-diff observability`, and posts or updates one comment. It never checks out or runs PR code.
- The dispatcher accepts only ConfigMaps, Services, ServiceAccounts, PVCs, Deployments and StatefulSets in `observability`, refuses Secrets and malformed names, skips cluster-scoped objects, and runs `kubectl diff` with its own `ci-differ` kubeconfig.
- `ci-differ` (`infrastructure/deploy/ci-differ-rbac.yaml`) can get, create and patch those kinds in `observability` only: no Secrets, no deletes. A dry run needs the same verbs as a real write, so it could write there; only the dispatcher can use it, and Flux reverts anything that isn't in git.

Setup, as root (already done on 2027-01-01):

1. `kubectl apply -f infrastructure/deploy/ci-differ-rbac.yaml`
2. On each of the four nodes, build the kubeconfig from the `ci-differ-token` Secret, reusing the API server address and CA from the ci-deployer kubeconfig, and install it for `deploy`:

   ```bash
   install -o deploy -g deploy -m 0600 ci-differ-config /home/deploy/.kube/ci-differ-config
   ```

3. Re-install the dispatcher on each node from `main` ([Deploy key hardening](#deploy-key-hardening), step 2).
4. Check as `deploy`: `KUBECONFIG=~/.kube/ci-differ-config kubectl auth can-i get secrets -n observability` says `no`.

To add a stack later: add it to the dispatcher's `flux_diff` case with its namespace and kinds, to the Role, to the path filter and artifact in both workflows.

## Cloudflare edge header (client IP)

Both the API and the MCP server rate-limit per client IP. The production path is Cloudflare → cloudflared → nginx-proxy-manager (10.1.1.60:443) → the `astraphe-api-lb` / `astraphe-mcp` svclb LoadBalancer (10.1.1.60:8000 / :8090) → pod. Every request therefore reaches the pod from a 10.42.x address, and LAN requests that skip Cloudflare arrive from the same addresses, with any `CF-Connecting-IP` they choose. `TRUSTED_PROXY_CIDRS` (default loopback plus `10.42.0.0/16`) only rules out peers outside the cluster. Proof that a request really came through Cloudflare is a secret header that Cloudflare adds:

| Setting | Meaning |
|---|---|
| `CLOUDFLARE_EDGE_SECRET` | The value Cloudflare sends as `X-Astraphe-Edge`. Unset: no check. Lives in the `astraphe-env` Secret, which both Deployments load. |
| `CLOUDFLARE_EDGE_ENFORCE` | `false` (default): only count and log the check. `true`: trust `CF-Connecting-IP` / `X-Forwarded-For` only on requests with a valid header; others are keyed on their socket peer. |
| `CLOUDFLARE_EDGE_ENFORCE_REQUIRED` | API only. `false` (default): with `APP_ENV=production` and `CLOUDFLARE_EDGE_ENFORCE` off, startup logs a `SECURITY` error but starts. `true`: startup refuses instead. Set it once production enforces. |

The header is checked with a constant-time compare and stripped by the outermost middleware (`backend/app/core/edge.py`, `mcp-server/astraphe_mcp/edge.py`), so the secret never reaches handlers, logs, traces or error reports.

Roll out in two steps. Enforcing before Cloudflare sends the header would put every user in one rate-limit bucket (the svclb address) and cause mass 429s.

1. **Add the Cloudflare rule** (secret set, enforce off). Cloudflare dashboard → the `astrapheai.com` zone → Rules → Transform Rules → Modify Request Header → Create rule. Custom filter expression: `http.host in {"api.astrapheai.com" "mcp.astrapheai.com"}`. Then: Set static, header name `X-Astraphe-Edge`, value = the secret:

   ```sh
   kubectl -n astraphe get secret astraphe-env -o jsonpath='{.data.CLOUDFLARE_EDGE_SECRET}' | base64 -d
   ```

   cloudflared forwards request headers to the origin unchanged, and nginx-proxy-manager passes them through to the LoadBalancer.
2. **Check it works.** In Prometheus, `sum by (result) (rate(astraphe_edge_header_total[10m]))` (API) and `astraphe_mcp_edge_header_total` (MCP) should show nearly all traffic as `valid`. Each pod also logs an `[edge] Cloudflare edge header in the last 300s: valid=… missing=… invalid=…` line every 5 minutes. `missing` should only come from LAN or in-cluster callers (for example photon-bridge calling `astraphe-api-lb` directly), and `invalid` should be 0.
3. **Enforce.** Set `CLOUDFLARE_EDGE_ENFORCE=true` on both Deployments (or in `astraphe-env`) and restart them. Roll back by setting it to `false`.

To rotate the secret, set the new value in Cloudflare and in `astraphe-env` together, with enforce off for the changeover.

## Dependency pinning

- **Backend Python packages:** `backend/requirements.txt` lists the top-level dependencies; `backend/requirements.lock` holds the exact `==` pins, with sha256 hashes, of the whole dependency closure for Linux x86_64 / CPython 3.12. The image and CI's `backend` job install it with `pip install --require-hashes`, so pip refuses any download whose hash differs. To update: change `requirements.txt`, install and run the tests, then regenerate the lock with uv 0.14.0, letting only the packages you mean to change move:

  ```bash
  grep -v '^#' backend/requirements.lock > /tmp/body.txt     # current pins as preferences
  uv pip compile backend/requirements.txt --python-platform x86_64-manylinux_2_28 \
    --python-version 3.12 --generate-hashes --no-header --no-annotate \
    -o /tmp/body.txt -P <package>                             # one -P per package to move
  # then replace everything below the header comment in backend/requirements.lock with /tmp/body.txt
  scripts/lock-mcp-requirements.sh                            # keep the MCP lock in step
  ```

- **MCP server Python packages:** `mcp-server/requirements.lock` is the full, hashed closure of `backend/requirements.txt` + `mcp-server/requirements.txt`, held to `backend/requirements.lock`'s versions where they overlap. `mcp-server/Dockerfile` and CI's `mcp-server` job install it with `pip install --require-hashes`. Regenerate it whenever `backend/requirements.lock` or either `requirements.txt` changes:

  ```bash
  scripts/lock-mcp-requirements.sh          # needs uv 0.14.0 (pinned in the script)
  scripts/lock-mcp-requirements.sh --check  # what CI runs: fails if the committed lock is stale
  ```

- **Base images:** `backend/Dockerfile` and `mcp-server/Dockerfile` pin `python:3.12-slim` by digest, `docker-compose.yml` pins `redis:7-alpine` by digest. Refresh with `docker pull <image>:<tag>` and `docker image inspect <image>:<tag> --format '{{json .RepoDigests}}'`, then update both Python Dockerfiles together.

Still to do:

- [ ] Drop `build-essential`, `pytest` and `pytest-cov` from the runtime images with a multi-stage build (they're only needed to build wheels and run tests).

## Removing the WHOOP export from git history

Commit `3fed02d` (2026-04-27, "Add Supabase schema/seed and DB-backed APIs") added a personal WHOOP export; `87f6185` (2026-05-08) removed it from the tree, but the blobs are still in history and in every clone:

- `docs/whoop files/journal_entries.csv`
- `docs/whoop files/physiological_cycles.csv`
- `docs/whoop files/sleeps.csv`
- `docs/whoop files/workouts.csv`

The repo is private, so this only matters if it's ever made public or shared. Purging rewrites every commit since 2026-04-27: all those SHAs change (including the `v1.0.0`/`v2.0.0` tags), it needs a force-push, open PR branches and every existing clone must be thrown away and re-cloned, and any clone that pushes old history brings the files back. `.gitignore` now blocks `docs/**/*.csv` and `docs/whoop files/` so they can't be re-added by accident.

If you decide to do it:

```bash
pip install git-filter-repo

# Work on a fresh mirror, not your working clone.
git clone --mirror https://github.com/sbalbale/astraphe-ai-coach.git astraphe-purge.git
cd astraphe-purge.git

git filter-repo --path 'docs/whoop files/' --invert-paths

# Verify nothing is left (both should print nothing).
git log --all --oneline -- 'docs/whoop files/'
git rev-list --all --objects | grep -i 'whoop files'

# filter-repo removes the remote on purpose; add it back and force-push.
git remote add origin https://github.com/sbalbale/astraphe-ai-coach.git
git push --force --all origin
git push --force --tags origin
```

Then:

1. If branch protection or a ruleset blocks force-pushes to `main`, allow them for the push and turn the rule back on afterwards.
2. GitHub keeps `refs/pull/*` for every PR, pointing at the old commits, and you can't delete them. Ask GitHub Support to purge those refs and cached views (their "Removing sensitive data from a repository" guide covers the request).
3. Re-clone everywhere (every machine, any Codespaces or CI caches). Don't pull into an old clone.
4. Recreate the `v1.0.0`/`v2.0.0` releases if they now point at missing tags.

## Encryption at rest and backups

All applied by hand on the cluster, never by CI. Each has its own runbook:

| What | How | Runbook |
|---|---|---|
| Kubernetes Secrets in the k3s datastore | k3s `--secrets-encryption` (AES-CBC) | [`infrastructure/encryption`](../infrastructure/encryption/README.md#k3s-secrets-encryption) |
| Volume data (Postgres, Redis, Loki, ...) on node disks, and Longhorn backups of it | Longhorn LUKS volumes via the `longhorn-encrypted` StorageClass, plus a copy-based migration for existing volumes | [`infrastructure/encryption`](../infrastructure/encryption/README.md#encrypted-longhorn-storageclass) |
| Off-site database backups | Nightly `pg_dump`, encrypted in the pod with rclone `crypt`, uploaded to an S3-compatible bucket, 30-day retention (CronJob `supabase/pg-backup`) | [`infrastructure/backups`](../infrastructure/backups/README.md) |
| Provider OAuth tokens in `oauth_tokens` | Fernet in the app (`backend/app/services/token_crypto.py`), key in its own Secret | [Token key Secret](#token-key-secret) |

Suggested order, so nothing running breaks: off-site backups first (they're the safety net for the rest), then k3s secrets encryption, then the token key Secret, then the encrypted StorageClass, rehearsed on a small volume before the database is moved in a maintenance window.

### Supabase Storage xattrs

Self-hosted Storage uses the file backend (`STORAGE_BACKEND=file`, `/var/lib/storage` on PVC `supabase/supabase-storage-data`). The file's bytes are only half of an object: Storage keeps its Content-Type and Cache-Control in extended attributes on the file (`user.supabase.content-type`, `user.supabase.cache-control`) and answers 500 (`ENODATA` in its log) for any object without them. Any copy, restore or migration of that volume must keep xattrs (GNU `cp -a --preserve=xattr`, `rsync -aX`, `tar --xattrs`). BusyBox `cp -a` and checksum comparisons don't copy or check them.

On 2027-01-01 the volume was moved to `longhorn-encrypted` with the copy Job, which then used an Alpine image. All 465 objects (activity streams, coach photos) lost their xattrs and returned 500 for about 17 hours. No file was lost. The xattrs were rebuilt from `storage.objects.metadata`, where Storage records the same values at upload, with no restart:

```python
# run with python3 inside the storage pod; objs.jsonl = one JSON row per object, from
#   select json_build_object('b',bucket_id,'n',name,'v',version,'m',metadata) from storage.objects
import os, json
for line in open('/tmp/objs.jsonl'):
    r = json.loads(line)
    p = os.path.join('/var/lib/storage/stub/stub', r['b'], r['n'], r['v'])
    have = set(os.listxattr(p))
    for key, attr in (('mimetype', 'user.supabase.content-type'), ('cacheControl', 'user.supabase.cache-control')):
        if attr not in have and r['m'].get(key):
            os.setxattr(p, attr, r['m'][key].encode())
```

The copy Job now uses a Debian image and fails if it can't copy an xattr. See [Moving an existing volume](../infrastructure/encryption/README.md#volumes-whose-files-carry-extended-attributes) for the check to run after a move.

## Self-Hosting

To run your own instance you need:

- **Postgres with Supabase** (Auth, Storage, PostgREST): self-hosted Supabase or a hosted Supabase project. Apply `supabase/migrations/` with `supabase db push`. Local dev uses Postgres 17 (`supabase/config.toml`).
- **The API** from `backend/Dockerfile`, on any container platform that can reach Supabase. It reads all config from environment variables (`backend/app/config.py`, `backend/.env.example`). Set `APP_ENV=production` and a Fernet `OAUTH_TOKEN_ENCRYPTION_KEY`, or the API will not start in production mode.
- **Redis** if you run more than one API replica. Without `REDIS_URL` the API falls back to in-process rate limits and caches, which is fine for a single instance only.
- **The frontend** built with `pnpm build` in `mobile/` and served from any static host (Firebase Hosting, Vercel, Netlify, Cloudflare Pages, and so on). Set the `VITE_*` variables at build time.

`backend/app/main.py` hard-codes the production CORS allowlist (`ALLOWED_ORIGINS`) and `backend/app/routers/sync.py` hard-codes the allowed OAuth return hosts. Add your own domains there.

See [SETUP.md](./SETUP.md) for the local setup; the same environment variables apply in production.

## Health and Verification

```bash
curl https://api.astrapheai.com/health
```

Expected shape:

```json
{
  "status": "healthy",
  "service": "ASTRAPHE API",
  "version": "1.0.0",
  "redis": "connected",
  "supabase": "connected"
}
```

`status` is `degraded` when Supabase is unreachable, and `redis` is `unavailable` when Redis is not configured or down. `/health` is exempt from IP rate limiting.

### Logs

The backend and MCP server write one JSON object per log line. Each line carries a `request_id`, which is also returned as the `X-Request-ID` header and included in every 500 body, plus `athlete_id`, `route`, `job` and a traceback where there is one. [`infrastructure/observability`](../infrastructure/observability/README.md) deploys Loki, Grafana Alloy and Grafana into the cluster to search them, with a dashboard and alerts.

## Production Backend Behavior

When `APP_ENV=production` (also the default when `APP_ENV` is unset):

- `/docs` and `/redoc` are disabled.
- The debug router is not registered. (The check is `APP_ENV != "production"`, an exact match: any other value, including a typo, enables it.)
- The admin router is always registered; every route on it requires an admin account.
- Startup fails if `TEST_ATHLETE_ID` is set.
- Startup fails without a valid `OAUTH_TOKEN_ENCRYPTION_KEY`, or if any `OAUTH_TOKEN_ENCRYPTION_KEYS_OLD` entry is invalid.
- CORS allows only the fixed origins in `backend/app/main.py` (no localhost or LAN origins).
- OAuth connect callbacks need Redis (`REDIS_URL`) for the single-use state check: without it, or while Redis is down, WHOOP/Strava callbacks return 503 instead of skipping the check.
- A post-OAuth `web_return` may only point at a host in `OAUTH_RETURN_HOSTS` (default `astrapheai.com,app.astrapheai.com`; exact hosts, https only, no wildcard subdomains). Add a staging or preview web host there if it starts provider connects.

### Token key Secret

`OAUTH_TOKEN_ENCRYPTION_KEY` (and `OAUTH_TOKEN_ENCRYPTION_KEYS_OLD`, when set) live in their own Secret, `astraphe/astraphe-token-key`, so access to them can be granted, audited and rotated apart from the other settings in `astraphe-env`. Only `astraphe-api` reads them; the MCP server doesn't. Moving them there from `astraphe-env` changes no value, so no token stops decrypting:

```sh
# 1. Copy the current value(s) into the new Secret (from a node, as cluster admin).
KEY=$(kubectl -n astraphe get secret astraphe-env -o jsonpath='{.data.OAUTH_TOKEN_ENCRYPTION_KEY}' | base64 -d)
OLD=$(kubectl -n astraphe get secret astraphe-env -o jsonpath='{.data.OAUTH_TOKEN_ENCRYPTION_KEYS_OLD}' | base64 -d)
kubectl -n astraphe create secret generic astraphe-token-key \
  --from-literal=OAUTH_TOKEN_ENCRYPTION_KEY="$KEY" ${OLD:+--from-literal=OAUTH_TOKEN_ENCRYPTION_KEYS_OLD="$OLD"}
unset KEY OLD
# 2. Point the Deployment at it (env wins over envFrom, so this is safe while astraphe-env still has a copy).
kubectl -n astraphe patch deploy astraphe-api --patch-file=infrastructure/app-deployments/astraphe-api.token-key.patch.yaml
kubectl -n astraphe rollout status deploy/astraphe-api
# 3. Only after the rollout is healthy, remove both keys from astraphe-env (a key left there
#    would still apply whenever the new Secret lacks it), and restart once more.
kubectl -n astraphe patch secret astraphe-env --type json -p '[{"op":"remove","path":"/data/OAUTH_TOKEN_ENCRYPTION_KEY"}]'
kubectl -n astraphe patch secret astraphe-env --type json -p '[{"op":"remove","path":"/data/OAUTH_TOKEN_ENCRYPTION_KEYS_OLD"}]'   # only if it existed
kubectl -n astraphe rollout restart deploy/astraphe-api
```

`OAUTH_STATE_SECRET` and the coach guard fall back to `OAUTH_TOKEN_ENCRYPTION_KEY` when unset; they get the same value from the new Secret, so nothing changes for them. Keep an offline copy of every key that is still listed (see [`infrastructure/encryption`](../infrastructure/encryption/README.md)).

### Rotating the token key

`OAUTH_TOKEN_ENCRYPTION_KEY` encrypts every provider token in `oauth_tokens`. `OAUTH_TOKEN_ENCRYPTION_KEYS_OLD` (comma-separated, optional) lists retired keys that are still tried on decrypt (`MultiFernet`), so a rotation never disconnects anyone:

1. Generate a new key: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`.
2. **Teach every pod the new key first.** In `astraphe-token-key`, append the new key to `OAUTH_TOKEN_ENCRYPTION_KEYS_OLD` (create the entry if absent) and leave `OAUTH_TOKEN_ENCRYPTION_KEY` alone. `kubectl -n astraphe rollout restart deploy/astraphe-api` and wait for `kubectl -n astraphe rollout status deploy/astraphe-api`. Nothing is written with the new key yet.
3. **Then promote it.** Set `OAUTH_TOKEN_ENCRYPTION_KEY` to the new key and put the previous primary in `OAUTH_TOKEN_ENCRYPTION_KEYS_OLD` (the new key can stay listed there; it is ignored when it equals the primary). Restart and wait for `rollout status` again. During this rollout old and new pods each hold both keys, so whatever one writes, the other can read.
4. **Only after that rollout has finished**, re-encrypt the existing rows under the new key with `backend/scripts/reencrypt_tokens.py --apply`, then `--check` (below). Intervals.icu API keys and Garmin sessions are otherwise only rewritten on reconnect.
5. Once `--check` passes, drop the retired key from `OAUTH_TOKEN_ENCRYPTION_KEYS_OLD` and restart. Never remove a key before `--check` passes: a row still on a removed key reads as "not connected".

### Re-encrypting stored tokens

`backend/scripts/reencrypt_tokens.py` walks `oauth_tokens` and, for `access_token` and `refresh_token`, encrypts any plaintext value with the primary key and moves values still on a retired key to the primary key. Values already on the primary key are left alone, so it is idempotent; each write is compare-and-set on the value it read, so a token the API refreshes mid-run is never overwritten. It never prints token values. It needs the production environment: `SUPABASE_URL`, `SUPABASE_SERVICE_ROLE_KEY` and the same key settings as the API (for example `kubectl -n astraphe exec deploy/astraphe-api -- python scripts/reencrypt_tokens.py ...`, since the image contains `scripts/`).

```sh
python scripts/reencrypt_tokens.py           # dry run: counts and row ids, writes nothing
python scripts/reencrypt_tokens.py --apply   # rewrite; exits 1 if anything is left
python scripts/reencrypt_tokens.py --check   # exit 0 only when every token is on the primary key
```

Values that decrypt with no configured key are reported and left alone, and `--check` fails on them too, so a mistyped or missing retired key can't hide behind an "OK". If the right key really is gone, those tokens are unrecoverable: the users must reconnect (deleting their `oauth_tokens` row, or having them disconnect and reconnect, clears the count).

### Rejecting plaintext tokens

`OAUTH_TOKEN_REJECT_PLAINTEXT` (default `false`) controls legacy plaintext values. While it is `false`, a stored token without the Fernet prefix is used as is, which is how rows written before the key existed keep working. When `true` (and a key is configured), such a value reads as undecryptable: the provider shows as "not connected" and the user reconnects. Rollout order, so production never breaks:

1. Deploy this release with the flag unset (`false`). Behavior is unchanged.
2. Run `reencrypt_tokens.py` (dry run), then `--apply`, then `--check` against production until it exits 0.
3. Set `OAUTH_TOKEN_REJECT_PLAINTEXT=true` in `astraphe-env` and restart the API.
4. If anything misbehaves, set it back to `false` and restart; no data is changed by the flag.

If `OAUTH_STATE_SECRET` is unset, OAuth state signing falls back to `OAUTH_TOKEN_ENCRYPTION_KEY`, so a rotation also voids connect links started in the last 10 minutes. Set `OAUTH_STATE_SECRET` to avoid that.

Security headers are added to every response in all environments: `X-Content-Type-Options`, `X-Frame-Options`, `Strict-Transport-Security`, `Referrer-Policy`. The API sets no Content-Security-Policy (it serves JSON); the web app's CSP comes from `mobile/firebase.json`.

## Rotating the Supabase JWT secret and API keys

The self-hosted Supabase stack signs its legacy API keys (`ANON_KEY`, `SERVICE_ROLE_KEY`) with the HS256 `JWT_SECRET`. User sessions don't use it: GoTrue signs them with the ES256 key in `JWT_KEYS` (the one with `key_ops: ["sign"]`, published at `/auth/v1/.well-known/jwks.json`), and the API and MCP server verify that key. Rotating the HS256 secret therefore logs nobody out. Last rotation: 2027-01-01, after Studio was found reachable without a login on the home LAN.

**Where the secret and keys live (all must change together):**

- `supabase/supabase-env`: `JWT_SECRET`, `ANON_KEY`, `SERVICE_ROLE_KEY`, plus the HS256 key inside `JWT_KEYS` (GoTrue) and `JWT_JWKS` (PostgREST, storage, realtime), as a `kty: oct` entry whose `k` is base64url(secret). Every Supabase deployment loads this Secret with `envFrom`, so restart all of them, including `meta` and `analytics`.
- `supabase/supabase-db-creds` `JWT_SECRET` and the database setting `ALTER DATABASE postgres SET "app.settings.jwt_secret"`. Only the DB's init scripts read them; set them anyway, and don't restart the database for this.
- The realtime tenant row (`_realtime.tenants`). Realtime re-seeds it from env on every start, so a restart is enough.
- `astraphe/astraphe-env`: `SUPABASE_KEY` / `ANON_KEY` (anon) and `SUPABASE_SERVICE_ROLE_KEY` / `SERVICE_ROLE_KEY`, plus an unused `JWT_SECRET` copy.
- GitHub repo secret `VITE_SUPABASE_KEY` (the anon key baked into the web and iOS builds). Any push to `main` redeploys the web app with it.
- Storage signed URLs are JWTs signed with the secret. Chat photos store one-year signed URLs in `coach_messages.image_urls`, so re-sign those tokens (same payload, new key) or they stop loading.

**Zero-downtime order (what was done on 2027-01-01):**

1. Mint the new anon and service keys with a `kid` header (`{"alg":"HS256","typ":"JWT","kid":"<uuid>"}`). Storage and GoTrue then verify a token with a `kid` against the matching `oct` key in `JWT_JWKS` / `JWT_KEYS`, and one without a `kid` against `JWT_SECRET`, so old and new are accepted side by side.
2. **Verifiers accept both:** add the new `oct` key (with that `kid`) to `JWT_KEYS` and `JWT_JWKS`, placed before the old `oct` entry. Keep `JWT_SECRET` old. Restart `auth`, `rest` and `storage`. Test on throwaway copies of those deployments first (same spec, different name and labels, env pointed at a test Secret). PostgREST answers `PGRST301` for a key it can't use.
3. **Switch clients:** set the new `ANON_KEY` / `SERVICE_ROLE_KEY` in `supabase-env`. Give Kong the old values as extra key-auth credentials (`$SUPABASE_ANON_KEY_OLD` / `$SUPABASE_SERVICE_KEY_OLD` in `kong.yml`, from Secret `supabase/kong-legacy-keys`), then restart Kong. Update `astraphe-env` and restart `astraphe-api`, then `astraphe-mcp`. Update `VITE_SUPABASE_KEY`. Re-sign stored signed URLs with the new key and `kid`.
4. **Drop the old secret:** set `JWT_SECRET` to the new value and remove the old `oct` entries. Empty `kong-legacy-keys` `SERVICE_OLD`, restart Kong first, then every Supabase deployment one at a time. Set the DB setting and `supabase-db-creds`.

**Retired anon key.** The legacy anon key isn't secret (it ships in the web bundle), and cached web builds and installed apps keep sending it. So `kong-entrypoint.sh` rewrites it: when `SUPABASE_ANON_KEY_OLD` is set and a request's `apikey` is the old anon key (with no `Authorization` header, or the same key as a Bearer token), Kong forwards `Authorization: Bearer <current anon key>`. Realtime WebSocket `apikey` query parameters aren't rewritten; the app doesn't use Realtime. Once old builds are gone, empty `ANON_OLD` in `kong-legacy-keys` and restart Kong. `SERVICE_OLD` stays empty: the old service key must be refused.

**Restarting without gaps.** Each Supabase deployment now has `maxSurge: 1`, `maxUnavailable: 0`, `minReadySeconds: 5` and a TCP readiness probe on its port (`functions` uses `Recreate`, because its RWO volume can't attach on two nodes). `storage` uses surge too: its required pod affinity to `imgproxy` keeps the new pod on the node that already holds the RWO volume. Without a readiness probe, a surge pod gets traffic before it listens.

Kong is DB-less: edit `kong.yml` (Secret `supabase/kong-config`) and `kong-entrypoint.sh` (ConfigMap) as text, never by re-dumping YAML. Both are mounted with `subPath`, so nothing changes until Kong restarts. Before rolling Kong, render the config inside the running pod and run `kong config parse` on the result.
