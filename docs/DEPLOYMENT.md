# Deployment

This doc has two parts: **how the maintainer's reference instance is deployed** (private infra you can't replicate, described here for transparency/context only), and **how to self-host** (what you'd actually do to run your own instance).

## How the reference instance is deployed

This section describes `sbalbale/astraphe-ai-coach`'s own production deployment — not something a contributor needs to set up, and not required to run this project yourself. Skip to [Self-Hosting](#self-hosting) below if that's what you're after.

- Backend API: GitHub Actions -> GHCR container image -> `kubectl set image` against a private k3s cluster, reached over a Cloudflare Access SSH tunnel.
- MCP server: same GHCR/k3s pattern, separate image (`ghcr.io/sbalbale/astraphe-mcp`) and separate `astraphe-mcp` Deployment/Service — see [MCP_SERVER.md](./MCP_SERVER.md).
- Frontend: GitHub Actions -> Firebase Hosting, via a custom REST-API deploy script (`mobile/scripts/deploy-firebase-hosting-rest.mjs`).
- Database migrations: GitHub Actions SSHes in and runs `supabase db push` against the cluster's Postgres pod via `kubectl port-forward`.

This is entirely specific to the maintainer's private infrastructure (hostnames, k8s namespaces, service accounts) and isn't usable by anyone else — see `.github/workflows/deploy.yml` if you're curious about the mechanics, but there's nothing to reuse there for your own deployment.

## Self-Hosting

To run your own instance, you need: a Postgres 17 database (self-hosted Supabase via `supabase start`/`supabase db push`, or hosted Supabase), the backend container (`backend/Dockerfile`) running anywhere that can reach it (Docker Compose, a VM, any container platform, Cloud Run, Fly.io, etc.), and the mobile app built and served as a static SvelteKit site (`pnpm build` in `mobile/`) — Firebase Hosting, Vercel, Netlify, Cloudflare Pages, or any static host all work.

The backend is a stateless FastAPI service reading config entirely from environment variables (`backend/.env.example`) — no code changes needed to point it at your own Supabase project, Gemini API key, and OAuth app credentials for Strava/WHOOP/Garmin. See [SETUP.md](./SETUP.md) for the full local dev walkthrough as a starting point; adapt the same env vars to whatever hosting platform you use in production.

## Contributor CI

`.github/workflows/deploy.yml` also runs on every pull request (`backend` and `mobile` jobs run pytest / vitest+svelte-check, and `build` compiles the Docker image without pushing it) — so PRs get build+test coverage automatically, without needing any of the deploy secrets below. Only the `deploy`, `deploy-mcp`, `deploy-photon-bridge` and `migrate` jobs (gated to `push` events on `main`, and to the `production` environment) touch the maintainer's private infrastructure.

## Reference: the maintainer's production deploy in detail

## Backend Workflow

Source:

```text
.github/workflows/deploy.yml
```

Trigger:

- `backend`/`mcp-server`/`mobile`/`photon-bridge` test jobs and the image `build` jobs: every push and every pull request to `main`.
- `deploy`/`deploy-mcp`/`deploy-photon-bridge`/`migrate`: only on push to `main` (never on pull requests, and never for fork PRs). They run in the `production` GitHub environment, which holds the production secrets and only accepts `main`.
- Push runs share one concurrency group (`deploy-production`, `cancel-in-progress: false`), so two quick merges never migrate at the same time or roll out out of order. PR runs get a group per PR and cancel stale runs.

Jobs:

1. `backend` — runs `pytest` with an 80% coverage gate, installing `backend/requirements.lock` (the same pins as the image). No secrets needed (`config.py` defaults to test placeholders, external calls are mocked).
2. `mobile` — runs `pnpm test:coverage` (vitest, 80%/75% branch gate).
3. `build` — builds the backend Docker image; only pushes to GHCR (`ghcr.io/sbalbale/astraphe-api`) on an actual push to `main`, never on a PR.
4. `migrate` (push-to-main only) — syncs `supabase/` to a k3s node and runs `supabase db push` against the cluster's `supabase-db-0` pod through a `kubectl port-forward`. The DB password is sent over ssh stdin and reaches the CLI as `PGPASSWORD`, never on a command line.
5. `deploy` (push-to-main only, after `migrate`) — runs `kubectl set image deployment/astraphe-api` with the `ci-deployer` kubeconfig, then waits for the rollout.

Every remote action goes through one script, [`infrastructure/deploy/ci-dispatch.sh`](../infrastructure/deploy/ci-dispatch.sh). It accepts only `ping`, `deploy <astraphe-api|astraphe-mcp|photon-bridge> <40-hex sha>`, `sync-migrations` and `migrate`. CI logs in as `vars.DEPLOY_SSH_USER` (default `root`); once the nodes are set up as described in [Deploy key hardening](#deploy-key-hardening), that becomes a non-root `deploy` user whose key can run nothing but this script.

## Backend Required Secrets

GitHub Actions secrets. All of these belong in the `production` **environment**, not in repository secrets (see [Production environment](#production-environment-github)):

| Secret | Used by | Purpose |
|---|---|---|
| `CF_ACCESS_CLIENT_ID` | deploy, deploy-mcp, deploy-photon-bridge, migrate | Cloudflare Access service token ID. |
| `CF_ACCESS_CLIENT_SECRET` | same | Cloudflare Access service token secret. |
| `PROXMOX_SSH_KEY` | same | SSH private key for the k3s nodes (name is historical — the target moved from a Proxmox Docker host to k3s). Today it's authorized as root; after [Deploy key hardening](#deploy-key-hardening), only for the `deploy` user with a forced command. |
| `SUPABASE_DB_PASSWORD` | migrate | Postgres password for `supabase db push`, matching the cluster's Postgres pod. |
| `FIREBASE_SERVICE_ACCOUNT_ASTRAPHEAI` | firebase-hosting-merge `deploy_live` | Firebase Hosting deploy auth for the live site. |

`GITHUB_TOKEN` (GHCR push) is provided automatically and needs no setup.

Variables (Settings → Secrets and variables → Actions → Variables, or on the `production` environment):

| Variable | Default | Purpose |
|---|---|---|
| `DEPLOY_SSH_USER` | `root` | User CI logs in as on the k3s nodes. Set to `deploy` after the node-side setup. |

Runtime secrets are provided by the deployed environment (the `astraphe-env` k3s Secret, loaded with `envFrom`), not by the workflow. Keep these aligned with `backend/.env.example`:

- `SUPABASE_URL`
- `SUPABASE_KEY`
- `SUPABASE_SERVICE_ROLE_KEY`
- `GEMINI_API_KEY`
- `GEMINI_MODEL`
- `GEMINI_ANALYSIS_MODEL`
- `GEMINI_EMBEDDING_MODEL`
- `REDIS_URL`
- WHOOP/Garmin/Strava credentials
- Resend credentials
- Push credentials

## Frontend Workflow

Live deploy:

```text
.github/workflows/firebase-hosting-merge.yml
```

Preview deploy:

```text
.github/workflows/firebase-hosting-pull-request.yml
```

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

Hosting config:

```text
mobile/firebase.json
```

It serves `mobile/build`, sets security headers (including a Content-Security-Policy; see the file for the current directives), sets no-cache headers for service-worker/workbox assets and `/auth-email/`, caches immutable SvelteKit build assets, and rewrites all other paths to `/index.html`.

### PR previews

Firebase IAM can't limit a service account to preview channels: any account that can deploy a preview to a site can also release to that site's live channel. So the preview job only runs with a credential for a **separate Firebase project** that serves nothing real:

1. Create a Firebase project for previews (for example `astrapheai-preview`). Its default Hosting site gets the same name.
2. In Google Cloud IAM for **that project only**, create a service account (for example `gh-preview-deployer`) and grant it `Firebase Hosting Admin` (`roles/firebasehosting.admin`). Grant nothing on the production `astrapheai` project.
3. Create a JSON key for it and add it as the repository secret `FIREBASE_SERVICE_ACCOUNT_PREVIEW`.
4. Add the repository variable `FIREBASE_PREVIEW_PROJECT` (the preview project ID), and `FIREBASE_PREVIEW_SITE` if the site ID differs from the project ID.

Without `FIREBASE_PREVIEW_PROJECT` the preview job is skipped; without the secret it logs a notice and skips the deploy. The PR build still runs either way. The deploy script and `firebase.json` come from the PR's base commit, not the PR.

Preview origins (`*.web.app`) aren't in the backend's CORS allowlist, so previews can render the app shell but can't call the production API. That was already true of the old `pr-N--astrapheai.web.app` previews.

## Database Deployment

Migrations live in:

```text
supabase/migrations/
```

The `migrate` job port-forwards to the cluster's Postgres pod and runs `supabase db push`. Migration files should be idempotent/safe to re-run, since `db push` applies whatever hasn't been applied yet.

For local development:

```bash
npx supabase db push
```

For production, use the workflow or the operational process for the deployed Supabase/Postgres instance.

### Migration role

`migrate` still connects as `postgres`, the superuser. A dedicated role would limit what a leaked `SUPABASE_DB_PASSWORD` can do (read every table, `COPY ... TO PROGRAM`, change auth). Not done yet, because our migrations also touch Supabase-owned schemas and extensions, which need more than DDL rights on `public`. To move over:

1. Create a role that owns the app objects, for example `create role ci_migrator login nosuperuser nocreaterole password '<new password>';`, then transfer ownership of the `public` schema and its tables, functions and types to it (`alter ... owner to ci_migrator`), and grant it `usage, create` on `public` and all rights on `supabase_migrations.schema_migrations`.
2. Grant only what a recent migration needed outside `public` (for example `references` on `auth.users`). Migrations that create extensions or change `auth`/`storage` stay a manual step run as `postgres`.
3. Set `DB_USER` in `infrastructure/deploy/ci-dispatch.sh` to `ci_migrator` and replace `SUPABASE_DB_PASSWORD` in the `production` environment with its password.
4. Try a no-op deploy (merge something with no new migrations) to confirm `db push` still connects.

## Auth Email Templates

Production GoTrue (the k3s `auth` Deployment, namespace `supabase`) loads its email templates over HTTP from the web app:

- **Template HTML:** `supabase/templates/*.html` is copied into the site build under `/auth-email/` by the "Publish auth email templates" step of `.github/workflows/firebase-hosting-merge.yml`, so every merge to main publishes the current templates (served with `Cache-Control: no-cache`). GoTrue fetches and caches them, so edits reach emails shortly after the Firebase deploy, with no auth restart.
- **Template URLs and subjects:** `GOTRUE_MAILER_TEMPLATES_*` and `GOTRUE_MAILER_SUBJECTS_*` in the `supabase-env` Secret (loaded by the auth pod through `envFrom`). Set them with `scripts/apply-auth-email-templates.sh`, which reads the subjects from `supabase/config.toml`, checks each URL serves an actual template (not the SPA fallback page), patches the Secret and restarts auth. Re-run it only when a subject changes or a template is added. CI's `ci-deployer` account can't read or patch Secrets, so this step isn't in CI.

Templates in use: confirm (signup, includes the 6-digit `{{ .Token }}`), recovery, email_change, invite and magic_link (delete-account code, must keep `{{ .Token }}`). Locally, `npx supabase start` reads the same files through `config.toml`'s `[auth.email.template.*]` blocks.

## Production environment (GitHub)

Status (2026-12-08): optional while the maintainer is the repo's only writer, so the secrets stay at repo level for now. Done already: the unused `CF_TUNNEL_TOKEN` and `GHCR_PULL_TOKEN` secrets were deleted, and the default workflow token is read-only. Do the move below before adding collaborators.

The deploy jobs (`deploy`, `deploy-mcp`, `deploy-photon-bridge`, `migrate` in `deploy.yml`, and `deploy_live` in `firebase-hosting-merge.yml`) declare `environment: production`. Until the steps below are done, GitHub creates that environment on first use with no rules, and the jobs keep reading the repository-level secrets, so nothing breaks in between. The point of the environment is that secrets stored on it are only handed to jobs running from `main`: a workflow pushed on any other branch, or a same-repo PR, can't read them.

GitHub never shows a secret's value again, so moving one means pasting the value in again. If you no longer have a value, rotate it instead (new Cloudflare Access service token, new SSH key, new Firebase service account key; the DB password must match the pod or be changed there first).

1. **Create the environment.** Settings → Environments → New environment → name `production`.
2. **Restrict it to main.** In the environment, under "Deployment branches and tags", choose "Selected branches and tags" and add the branch rule `main`. Optional: add yourself under "Required reviewers" to approve each deploy by hand (every merge then waits for a click).
3. **Add the environment secrets.** Under "Environment secrets", add each of these with its current value:
   - `CF_ACCESS_CLIENT_ID`
   - `CF_ACCESS_CLIENT_SECRET`
   - `PROXMOX_SSH_KEY`
   - `SUPABASE_DB_PASSWORD`
   - `FIREBASE_SERVICE_ACCOUNT_ASTRAPHEAI`
4. **Run one deploy** (merge or push to `main`) and confirm `migrate`, `deploy`, `deploy-mcp`, `deploy-photon-bridge` and `deploy_live` all pass. They now read the environment copies, which take precedence over repository secrets of the same name.
5. **Delete the repository-level copies.** Settings → Secrets and variables → Actions → Repository secrets → delete each of the five secrets above. Keep `VITE_*` there (or, better, re-create them as repository variables and delete the secrets: they're public).
6. **Related settings** while you're there:
   - Settings → Actions → General → Workflow permissions: "Read repository contents and packages permissions". Every workflow now declares its own `permissions:` block, so nothing needs the write-all default.
   - Branch protection or a ruleset on `main` that requires a pull request. The environment only trusts `main`, so anyone who can push straight to `main` can still deploy.

## Deploy key hardening

Today `PROXMOX_SSH_KEY` logs in as **root** on all three k3s nodes. The `ci-deployer` ServiceAccount is narrow, but a root shell can read `/etc/rancher/k3s/k3s.yaml` (cluster-admin) and every Secret, so the key and the Cloudflare service token together are effectively cluster-admin. The fix is a non-root `deploy` user whose key can only run `infrastructure/deploy/ci-dispatch.sh`. The workflows already speak that script's protocol; the switch is the repository variable `DEPLOY_SSH_USER`.

Do steps 1–5 on **each** of the three k3s nodes (the tunnel lands on whichever node holds the VIP), as root:

1. **Create the user** (no password, no sudo):

   ```bash
   useradd --create-home --home-dir /home/deploy --shell /bin/bash deploy
   passwd -l deploy
   id deploy   # must not list sudo, wheel, docker or any k3s-related group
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
   - namespace `astraphe`: `get`, `patch` on `deployments` named `astraphe-api`, `astraphe-mcp`, `photon-bridge`; `get`, `list`, `watch` on `deployments`, `replicasets` and `pods` (for `rollout status` and `get pods`);
   - namespace `supabase`: `get` on `pods` named `supabase-db-0` and `create` on `pods/portforward` named `supabase-db-0` (for `migrate`).

   `kubectl auth can-i --list -n astraphe` and `-n supabase`, run as `deploy`, should show no `secrets` and no `*` verbs.

Then, from your machine (the key works the same over the LAN, without the tunnel):

6. **Test** on each node: `ssh -i astraphe-ci deploy@<node-ip> ping` should print `ok: deploy@<node>` and `yes`. `ssh -i astraphe-ci deploy@<node-ip> id` should fail with `command not allowed: id`.
7. **Switch CI**: in the `production` environment, replace `PROXMOX_SSH_KEY` with the contents of the new private key `astraphe-ci`, and add the variable `DEPLOY_SSH_USER` = `deploy`. Merge something to `main` and watch `migrate` and `deploy` pass.
8. **Remove the old root access** on all three nodes: delete the old CI key's line from `/root/.ssh/authorized_keys`, and `rm -rf /root/ci-migrate`. Keep your own admin key. Consider `PermitRootLogin prohibit-password` (or `no`, if you reach root through your own user and sudo).

Roll back by setting `DEPLOY_SSH_USER` back to `root` (with a root-authorized key in `PROXMOX_SSH_KEY`); the same dispatcher is then sent over the connection instead of being forced by the node.

## Dependency pinning

- **Backend Python packages:** `backend/requirements.txt` lists the top-level dependencies; `backend/requirements.lock` holds the exact `==` pins of the whole dependency closure for Linux / CPython 3.12. The image and CI's `backend` job install the lock. To update: change `requirements.txt`, install and run the tests, then regenerate the lock. Preferred, with hashes (`pip` then refuses anything whose hash differs):

  ```bash
  # Keep the current versions, add hashes:
  uv pip compile backend/requirements.lock --python-platform x86_64-manylinux_2_28 \
    --python-version 3.12 --generate-hashes -o backend/requirements.lock.new
  mv backend/requirements.lock.new backend/requirements.lock
  ```

- **Base images:** `backend/Dockerfile` and `mcp-server/Dockerfile` pin `python:3.12-slim` by digest, `docker-compose.yml` pins `redis:7-alpine` by digest. Refresh with `docker pull <image>:<tag>` and `docker image inspect <image>:<tag> --format '{{json .RepoDigests}}'`, then update both Python Dockerfiles together.

Still to do:

- [ ] Generate hashes for `backend/requirements.lock` (command above; `uv` wasn't available when the lock was made).
- [ ] Give the MCP server a lock too. `mcp-server/Dockerfile` and CI's `mcp-server` job still install `backend/requirements.txt` and `mcp-server/requirements.txt` with `>=` ranges. One combined lock (`uv pip compile backend/requirements.txt mcp-server/requirements.txt ...`) installed by both is simplest.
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

## Health And Verification

After backend deployment:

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

Verify:

- The backend pod/container is running and healthy.
- `/health` is reachable through the public API host.
- Supabase reports expected migration state.
- Redis is connected when `REDIS_URL` is configured.
- Firebase Hosting (or whatever you use) serves the latest build.
- Frontend `VITE_API_URL` points at the current public API host.

## Production Backend Behavior

When `APP_ENV=production`:

- FastAPI docs and Redoc are disabled.
- Debug router is not registered. (The check is `APP_ENV != "production"`, an exact match: any other value, including a typo, enables it.)
- The admin router is always registered; every route on it requires an admin account.
- Startup rejects `TEST_ATHLETE_ID`.
- Security headers are added to API responses: `X-Content-Type-Options`, `X-Frame-Options`, `Strict-Transport-Security`, `Referrer-Policy`. The API sets no Content-Security-Policy (it serves JSON); the web app's CSP comes from `mobile/firebase.json`.
- CORS uses the configured allowlist in `backend/app/main.py`.
