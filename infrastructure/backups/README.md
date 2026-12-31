# Off-site Postgres backups

`postgres-backup.yaml` is a CronJob, `supabase/pg-backup`, that runs every night at 03:30 UTC:

1. **Dump.** The `dump` init container uses the postgres 17 client tools. It runs `pg_dumpall --globals-only` for roles and `pg_dump --format=custom` for the `postgres` database: app tables, `auth`, `storage` metadata and the rest of Supabase's schemas. Output goes to a RAM-backed `emptyDir`, so the plaintext dump never touches a node disk. `pg_restore --list` then checks that the archive reads back.
2. **Encrypt and upload.** The `upload` container (rclone 1.76) copies that directory through an rclone [`crypt`](https://rclone.org/crypt/) remote into an S3-compatible bucket outside the cluster and outside the homelab, for example Backblaze B2, Cloudflare R2 or AWS S3. Encryption happens in the pod, before upload: NaCl secretbox (XSalsa20-Poly1305), with file and directory names encrypted too. The provider only ever stores ciphertext.
3. **Verify, then prune.** `rclone cryptcheck` compares the local files with the uploaded ciphertext. Only after that check passes are backups older than **30 days** deleted. If backups start failing, the last good ones are never pruned away.

The bucket holds one directory per run (`<UTC timestamp>/`), each with `globals.sql`, `postgres.dump` and `SHA256SUMS`.

This complements the nightly PBS backup of the k3s VMs; it does not replace it. It is also the only copy that is off-site, encrypted, and restorable without the cluster.

Not covered: Supabase Storage *objects*, meaning uploaded files on the storage API's volume rather than their metadata rows, and Redis, which is a cache. Add a second rclone job for the Storage volume if it holds anything that can't be recreated.

## Setup (once)

1. **Bucket.** Create a private bucket at the provider. Create an access key limited to that bucket with read, write, list and delete. Leave bucket-level lifecycle rules off, or set them to at least 35 days. An expiry rule that runs shorter than the job's own 30-day prune would delete backups even when nightly runs fail.
2. **Encryption passwords.** Generate two long random values. Store them **off the cluster** in a password manager. Without them the backups can't be decrypted.

   ```sh
   P1=$(openssl rand -base64 32); P2=$(openssl rand -base64 32)
   echo "$P1  $P2"   # save both now
   ```

3. **Secrets** in namespace `supabase`. `rclone obscure` turns each password into the form rclone reads from its config. Obscuring is not encryption, so the Secret still needs k3s secrets encryption (`../encryption`).

   ```sh
   OB() { docker run --rm rclone/rclone:1.76.1 obscure "$1"; }   # or a local rclone
   kubectl -n supabase create secret generic pg-backup-offsite \
     --from-literal=RCLONE_CONFIG_OFFSITE_PROVIDER=<Cloudflare|AWS|Other ...> \
     --from-literal=RCLONE_CONFIG_OFFSITE_ACCESS_KEY_ID=<key id> \
     --from-literal=RCLONE_CONFIG_OFFSITE_SECRET_ACCESS_KEY=<secret> \
     --from-literal=RCLONE_CONFIG_OFFSITE_ENDPOINT=<https://... endpoint> \
     --from-literal=RCLONE_CONFIG_OFFSITE_REGION=<region or auto> \
     --from-literal=RCLONE_CONFIG_BACKUP_REMOTE=offsite:<bucket>/astraphe-postgres \
     --from-literal=RCLONE_CONFIG_BACKUP_PASSWORD="$(OB "$P1")" \
     --from-literal=RCLONE_CONFIG_BACKUP_PASSWORD2="$(OB "$P2")"
   ```

   The dump needs a login that can read every schema and role. In Supabase that is `supabase_admin`, a superuser. Reuse its password from the Supabase deployment's Secret:

   ```sh
   kubectl -n supabase create secret generic pg-backup-db \
     --from-literal=PGUSER=supabase_admin --from-literal=PGPASSWORD='<supabase_admin password>'
   ```

4. **Apply and run once by hand:**

   ```sh
   kubectl apply -k infrastructure/backups
   kubectl -n supabase create job --from=cronjob/pg-backup pg-backup-manual
   kubectl -n supabase logs -f job/pg-backup-manual -c dump
   kubectl -n supabase logs -f job/pg-backup-manual -c upload   # ends with the list of backup dirs
   kubectl -n supabase delete job pg-backup-manual
   ```

   In the provider's console, check that the object names are unreadable. That confirms they were encrypted.

## Sizing

`/backup` is a RAM `emptyDir` with a `sizeLimit` of 2 Gi. Each container's memory limit is 3 Gi. A custom-format dump is compressed, usually several times smaller than `pg_database_size('postgres')` (Postgres dashboard). If the dump approaches 2 Gi, raise `sizeLimit` and both limits together. If the node can't spare the RAM, switch to a disk-backed `emptyDir` and accept that the plaintext dump sits on that node's disk until the pod is removed.

## Monitoring

A failed run leaves a failed Job: `kubectl -n supabase get jobs -l app=pg-backup`. The job logs go to Loki like every pod in `supabase` (`{namespace="supabase", container=~"dump|upload"}`). Follow-up: add a Grafana alert on `time() - kube_cronjob_status_last_successful_time{namespace="supabase", cronjob="pg-backup"} > 26*3600` to `infrastructure/observability/grafana/alerts.yaml`. It was left out of this change to avoid conflicting with concurrent alert work.

## Restore

Restore into a **scratch** database first, never straight over production:

```sh
# Anywhere with rclone + the same two passwords (env or `rclone config`):
rclone lsf backup: --dirs-only                       # pick a timestamp
rclone copy backup:<timestamp> ./restore && (cd restore && sha256sum -c SHA256SUMS)

# Into a fresh Postgres 17 (or a fresh Supabase instance, whose image creates the
# Supabase roles itself; "already exists" errors from globals.sql are expected there):
psql -d postgres -f restore/globals.sql
pg_restore --dbname=postgres --no-owner --role=postgres --jobs=4 restore/postgres.dump
```

Do a test restore at least once a quarter, and after any Postgres major upgrade. The off-site copy only counts if it restores. Delete the local `restore/` directory afterwards; it holds the plaintext.

## Rotating the backup encryption passwords

Create a new crypt remote with new passwords at a new path, for example `<bucket>/astraphe-postgres-2027`. Update `RCLONE_CONFIG_BACKUP_REMOTE` and both passwords in `pg-backup-offsite`. Keep the old passwords until the old path's backups age past 30 days, then delete that path. The job only prunes its current path, so delete the old one by hand. rclone can't re-key existing files in place.
