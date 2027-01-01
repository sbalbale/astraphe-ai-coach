# Encryption at rest

Two layers, both applied by hand (never by CI). Neither is on in the cluster until the steps below have been run.

| Layer | What it protects | Where |
|---|---|---|
| k3s secrets encryption | Kubernetes Secrets (Supabase keys, `astraphe-env`, the token key, backup credentials) in the k3s datastore and its snapshots | `k3s-secrets-encryption.config.yaml` on the server nodes |
| Longhorn volume encryption | Volume data on every replica's disk (Postgres, Redis, Loki, ...) and Longhorn backups taken from those volumes | `longhorn-encrypted-storageclass.yaml` + Secret `longhorn-system/longhorn-crypto` |

Off-site database backups are encrypted separately, by rclone, before they leave the cluster: see [`../backups`](../backups/README.md). Provider OAuth tokens are also encrypted by the app itself (Fernet, `backend/app/services/token_crypto.py`), see `docs/DEPLOYMENT.md` "Token key Secret".

**Keys you must keep off the cluster** (password manager, plus a printed or offline copy). Losing one loses the data it protects:

- `/var/lib/rancher/k3s/server/cred/encryption-config.json` from a server node (after enabling, and after every rotation).
- `CRYPTO_KEY_VALUE` of `longhorn-system/longhorn-crypto`. Without it, neither the encrypted volumes nor their Longhorn backups can be opened.
- The backup passwords in `supabase/pg-backup-offsite` (see `../backups/README.md`).
- `OAUTH_TOKEN_ENCRYPTION_KEY` (and any retired keys still listed).

All commands below run on a k3s node (`k3s kubectl ...`) or wherever a cluster-admin kubeconfig is available. Never from CI.

## k3s secrets encryption

Encrypts Secrets in the datastore with AES-CBC. Enabling it on an existing cluster needs k3s v1.33.10+k3s1, v1.34.6+k3s1, v1.35.3+k3s1 or newer (check `k3s --version`; upgrade first if older). Each step below restarts the k3s server, which briefly interrupts the API server; running pods keep running. Take a datastore snapshot first (`k3s etcd-snapshot save` on embedded etcd, or a copy of `/var/lib/rancher/k3s/server/db/` on SQLite) and do it outside the PBS backup window (about 05:00–05:45 UTC).

This cluster has three k3s servers with embedded etcd: `k3s-5h03`, `k3s-5082` and `k3s-vcv2`. `k3s-4ls2` is an agent (worker) node and needs nothing here. Restart the servers **one at a time**, waiting for each to be `Ready` before the next, so etcd keeps quorum. Enabled this way on 2027-01-01.

```sh
# on k3s-5h03
k3s etcd-snapshot save --name pre-secrets-encryption
# on every server (5h03, 5082, vcv2)
mkdir -p /etc/rancher/k3s/config.yaml.d
install -m 600 k3s-secrets-encryption.config.yaml /etc/rancher/k3s/config.yaml.d/50-secrets-encryption.yaml
# on k3s-5h03
k3s secrets-encrypt enable                # may print "secret-encrypt error ... missing annotation on node":
                                          # harmless before the first restart, the enable itself succeeded
# restart each server in turn: systemctl restart k3s, then wait for the node to be Ready
k3s secrets-encrypt status                # stage: start, Server Encryption Hashes: All hashes match
k3s secrets-encrypt rotate-keys           # writes a new key and re-encrypts every Secret
# restart each server in turn again
k3s secrets-encrypt status                # Encryption Status: Enabled, stage: reencrypt_finished, All hashes match
```

Right after `rotate-keys`, and until the second round of restarts, `status` reports that the hashes don't match between servers. That is expected.

On a single-server cluster, run the same steps on that server alone.

Then back up `/var/lib/rancher/k3s/server/cred/encryption-config.json` off the node (see above). To check a Secret really is encrypted, read it from the datastore: with embedded etcd, `ETCDCTL_API=3 etcdctl ... get /registry/secrets/astraphe/astraphe-env | hexdump -C | head` shows a `k8s:enc:aescbc:v1:` prefix instead of readable JSON.

**Rotating the k3s key** later: `k3s secrets-encrypt rotate-keys`, restart all servers, wait for `reencrypt_finished`, back up the new `encryption-config.json`. Per the k3s docs, not following the procedure can leave the cluster permanently corrupted: don't improvise.

## Encrypted Longhorn StorageClass

Prerequisites on **every** node, agents included (Longhorn places replicas on any of the four):

```sh
modprobe dm_crypt && echo dm_crypt > /etc/modules-load.d/dm_crypt.conf
apt-get install -y cryptsetup      # or the distro's equivalent
```

Create the key Secret (once), then the StorageClass:

```sh
kubectl -n longhorn-system create secret generic longhorn-crypto \
  --from-literal=CRYPTO_KEY_VALUE="$(openssl rand -base64 48)" \
  --from-literal=CRYPTO_KEY_PROVIDER=secret \
  --from-literal=CRYPTO_KEY_CIPHER=aes-xts-plain64 \
  --from-literal=CRYPTO_KEY_HASH=sha256 \
  --from-literal=CRYPTO_KEY_SIZE=256 \
  --from-literal=CRYPTO_PBKDF=argon2i
kubectl -n longhorn-system get secret longhorn-crypto -o jsonpath='{.data.CRYPTO_KEY_VALUE}' | base64 -d
#   ^ store this value off the cluster now
kubectl apply -k infrastructure/encryption
```

Test it before trusting it: create a 1 Gi PVC on `longhorn-encrypted`, mount it in a throwaway pod, write a file, delete the pod, mount it again and read the file. Longhorn → Volume should show the volume as encrypted. Delete the test PVC and then its Released PV (the class uses `reclaimPolicy: Retain`).

Applying the class changes nothing that already exists. Only new PVCs that name `storageClassName: longhorn-encrypted` are encrypted.

### Growing an encrypted volume

Longhorn 1.7 expands encrypted volumes **offline only**, so `pvc-autoresizer` can't grow them (the class has no `resize.topolvm.io` annotation on purpose). Watch the "PVC above 85%" alert and grow by hand: scale the workload to 0, raise `spec.resources.requests.storage` on the PVC, wait for Longhorn to finish, scale back up. Size the DB volume with headroom when you move it.

## Moving an existing volume

Existing volumes can't be encrypted in place. Moving one means copying its files into a new encrypted volume, with the workload stopped. **Do the database last**, after rehearsing on a volume nobody depends on (for example `observability/alloy`'s 1 Gi PVC, or a test PVC with data in it).

The procedure keeps the old volume untouched (its PV is set to `Retain`), so rollback is always possible until you delete it. Plan a maintenance window: for the database, the API returns errors while Postgres is down (expect minutes per GiB).

### Before you start (database)

1. Run a manual off-site backup and check it finished (`../backups/README.md`), and make sure last night's PBS VM backup succeeded.
2. Record row counts to compare afterwards, e.g. `kubectl -n supabase exec supabase-db-0 -- psql -U supabase_admin -d postgres -Atc "select (select count(*) from athletes), (select count(*) from oauth_tokens), (select count(*) from workouts)"`.
3. Find the PVC and PV: `kubectl -n supabase get pvc` (the DB's is the one mounted by `supabase-db-0`; StatefulSet PVCs are named `<template>-supabase-db-0`), and note its size and access mode.

### Steps

Shown for the database (`NS=supabase`, StatefulSet `supabase-db`); for another workload swap the namespace and the scale command.

```sh
NS=supabase; PVC=<db pvc name>; SIZE=<same size or larger, e.g. 20Gi>
OLD_PV=$(kubectl -n $NS get pvc $PVC -o jsonpath='{.spec.volumeName}')

# 1. Keep the old volume no matter what happens to its PVC.
kubectl patch pv $OLD_PV -p '{"spec":{"persistentVolumeReclaimPolicy":"Retain"}}'

# 2. New, empty encrypted volume.
cat <<EOF | kubectl apply -f -
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: $PVC-enc, namespace: $NS }
spec:
  storageClassName: longhorn-encrypted
  accessModes: [ReadWriteOnce]
  resources: { requests: { storage: $SIZE } }
EOF
kubectl -n $NS wait --for=jsonpath='{.status.phase}'=Bound pvc/$PVC-enc --timeout=5m

# 3. Stop everything that writes to the DB, then the DB itself.
kubectl -n astraphe scale deploy/astraphe-api deploy/astraphe-mcp --replicas=0
kubectl -n $NS scale sts/supabase-db --replicas=0
kubectl -n $NS wait --for=delete pod/supabase-db-0 --timeout=5m

# 4. Copy and check (the Job refuses a non-empty destination, then compares entry counts and
#    the sha256 of every file).
NAMESPACE=$NS SRC_PVC=$PVC DST_PVC=$PVC-enc envsubst '$NAMESPACE $SRC_PVC $DST_PVC' \
  < infrastructure/encryption/copy-volume-job.template.yaml | kubectl apply -f -
kubectl -n $NS wait --for=condition=complete job/copy-volume --timeout=60m
kubectl -n $NS logs job/copy-volume          # "files verified: N" then "copy complete"
kubectl -n $NS delete job copy-volume

# 5. Give the new volume the old PVC's name (StatefulSets find their volume by PVC name).
NEW_PV=$(kubectl -n $NS get pvc $PVC-enc -o jsonpath='{.spec.volumeName}')
kubectl -n $NS delete pvc $PVC-enc            # NEW_PV -> Released (Retain keeps the data)
kubectl -n $NS delete pvc $PVC                # OLD_PV -> Released (kept for rollback)
kubectl patch pv $NEW_PV --type json -p '[{"op":"remove","path":"/spec/claimRef"}]'
cat <<EOF | kubectl apply -f -
apiVersion: v1
kind: PersistentVolumeClaim
metadata: { name: $PVC, namespace: $NS }
spec:
  storageClassName: longhorn-encrypted
  volumeName: $NEW_PV
  accessModes: [ReadWriteOnce]
  resources: { requests: { storage: $SIZE } }
EOF
kubectl -n $NS wait --for=jsonpath='{.status.phase}'=Bound pvc/$PVC --timeout=5m

# 6. Start the DB, check it, then the app.
kubectl -n $NS scale sts/supabase-db --replicas=1
kubectl -n $NS wait --for=condition=Ready pod/supabase-db-0 --timeout=10m
#    re-run the row counts from "Before you start" and compare
kubectl -n astraphe scale deploy/astraphe-api --replicas=2
kubectl -n astraphe scale deploy/astraphe-mcp --replicas=1
```

Check Longhorn → Volume shows `$NEW_PV` as encrypted and healthy (3 replicas), `/health` is `ok`, and a sign-in works. The StatefulSet's `volumeClaimTemplates` still name the old class; that only matters if the PVC is ever deleted. To change it, recreate the StatefulSet object with `kubectl delete sts supabase-db --cascade=orphan` and re-apply it with `storageClassName: longhorn-encrypted` (the pod and PVC are untouched).

Keep `$OLD_PV` for at least a week and until a nightly backup has run from the new volume, then delete it (Longhorn → Volume, or `kubectl delete pv $OLD_PV` and remove the Longhorn volume). Until then it is an unencrypted copy of the database: deleting it is part of finishing the job.

### Volumes whose files carry extended attributes

The copy Job must keep xattrs, not just file contents: its checksum check can't see them. Supabase Storage (`supabase-storage-data`, `STORAGE_BACKEND=file`) stores each object's Content-Type and Cache-Control as `user.supabase.content-type` / `user.supabase.cache-control` on the file, and returns HTTP 500 (`ENODATA`, "The extended attribute does not exist") for any object missing them. After moving that volume, check that every file has them, from the storage pod:

```sh
kubectl -n supabase exec deploy/storage -- python3 -c "import os,collections; print(collections.Counter(tuple(sorted(os.listxattr(os.path.join(d,f)))) for d,_,fs in os.walk('/var/lib/storage/stub') for f in fs))"
```

Every file should show both attributes. If they're missing, copy them back from the old volume, or rebuild them from `storage.objects.metadata` (`mimetype`, `cacheControl`), which Storage records at upload: see [Supabase Storage xattrs](../../docs/DEPLOYMENT.md#supabase-storage-xattrs).

### Rollback

While `$OLD_PV` still exists:

```sh
kubectl -n $NS scale sts/supabase-db --replicas=0
kubectl -n $NS delete pvc $PVC                                   # the encrypted one (Retain keeps it)
kubectl patch pv $OLD_PV --type json -p '[{"op":"remove","path":"/spec/claimRef"}]'
# recreate PVC $PVC as in step 5, with volumeName: $OLD_PV and the OLD storageClassName
kubectl -n $NS scale sts/supabase-db --replicas=1
```

Writes made after step 6 are lost on rollback; restore them from the encrypted volume or the off-site backup if needed.
