# Proposal: OpenSearch Snapshot Repository — Acme Bank

**To:** the vendor / Bank Management
**From:** Observability Lead
**Date:** 2026-11-27
**Re:** Backup and recovery setup for the OpenSearch platform

---

## 1. Current situation

OpenSearch (`acme-prod-logs`, 192.0.2.10) holds about 18.7 GB of production observability data: application logs, distributed traces, service maps, and the 17 monitoring dashboards.

During the handover audit (26–27 Nov) we checked the backup setup and found:

- No snapshot repository is registered (`GET _snapshot/_all` returns `{}`)
- No automated backups are running. The `backup-restore-procedures.md` runbook describes a process, but the repository it assumes was never created
- There is no retention policy on the application log indices either, so `prod-app-logs-*` grows ~550 MB/day without limit

If the VM fails or is rebuilt, all of this data and the dashboard setup is lost.

## 2. Decisions

### 2.1 Single node — accepted for the pilot

OpenSearch only handles logging and monitoring. If it goes down for a short period, the banking application keeps running; we just lose visibility until it is back. Fluent Bit buffers logs to disk (1 GB per node, retries indefinitely), so log collection survives an OpenSearch outage.

We are keeping the current single-node setup for the pilot phase.

### 2.2 Running OpenSearch on the Kubernetes workers/masters — rejected

We checked whether 3 OpenSearch nodes could run on the RKE2 cluster:

- **Masters (ms1–ms3):** only 4 vCPU / 8 GB RAM each, and they run etcd + the API server. OpenSearch indexing bursts could delay etcd heartbeats and cause control-plane instability. They also carry the `CriticalAddonsOnly` taint.
- **Workers (wo1–wo3):** 16 vCPU / 48 GB RAM looks good on paper, but CPU requests are already at 68–75% during the *pilot*. At go-live, application traffic will grow and OpenSearch will compete with transaction workloads for CPU during peak hours.

We are not deploying OpenSearch onto cluster nodes. If HA is needed at go-live, the right option is dedicated VMs or a dedicated/tained node pool, and we will size that against the go-live capacity model.

### 2.3 Snapshot repository — required before go-live

Backup is the one gap that pilot acceptance does not cover. We need a snapshot repository registered against the existing SeaweedFS/MinIO storage on 192.0.2.11, with scheduled snapshots and a tested restore.

## 3. What we need set up

### 3.1 Target storage (verified 2026-11-27)

Two S3-compatible endpoints are live on 192.0.2.11 (`internal-host`, backup server):

| Endpoint | Service | Port | Auth |
|---|---|---|---|
| MinIO S3 API | `minio server` | **8121** | AWS SigV4, root creds in systemd unit |
| MinIO Console | — | 8122 | web UI (minio_admin) |
| **SeaweedFS S3** | `weed server -s3` | **7222** | ⚠️ currently anonymous (no IAM config found) |
| SeaweedFS master/filer | — | 8222 / 7777 | — |

- **Recommended: MinIO S3 on :8121** — proper credential support, per-bucket policies, audit trail. Appropriate for a bank.
- SeaweedFS :7222 works without credentials but is **unauthenticated** — anyone on the internal network can read/write/delete objects. Acceptable only as a stopgap; should not hold backup snapshots without auth.
- Storage capacity: `/data` volume is **196 GB with ~186 GB free** (1% used) — ample for ~20 GB initial + ~16 GB/month growth.

- Repository type: `repository-s3` (built into OpenSearch 3.6.0)
- Bucket: `acme-os-snapshots` (to be created in MinIO)
- Path: `acme-prod-logs/` inside the bucket

### 3.2 S3 credentials needed from the storage team

A dedicated MinIO service account (or IAM user) with write access to the snapshot bucket only:

| Item | Notes |
|---|---|
| Access Key ID | to be issued via `mc admin user add` |
| Secret Access Key | to be issued |
| Endpoint | `http://192.0.2.11:8121` (MinIO S3 — confirmed live) |
| Region | `us-east-1` (MinIO default) |

The keys go into the OpenSearch keystore on the server — not into `opensearch.yml` and not into any repo or document.

### 3.3 Setup steps (exact commands)

```bash
OS="https://192.0.2.10:8113"
AUTH="admin:<password>"

# Register the repository (one-time)
curl -sk -u $AUTH -XPUT "$OS/_snapshot/acme-s3-repo" \
  -H 'Content-Type: application/json' \
  -d '{
    "type": "s3",
    "settings": {
      "bucket": "acme-os-snapshots",
      "base_path": "acme-prod-logs",
      "region": "us-east-1",
      "endpoint": "http://192.0.2.11:8121",
      "protocol": "http",
      "path_style_access": true,
      "storage_class": "standard",
      "compress": true
    }
  }'

# Confirm it registered
curl -sk -u $AUTH "$OS/_snapshot/acme-s3-repo?pretty"

# Add credentials to the keystore on 192.0.2.10
#   /opt/opensearch/opensearch-3.6.0/bin/opensearch-keystore create
#   .../opensearch-keystore add -x s3.client.default.access_key
#   .../opensearch-keystore add -x s3.client.default.secret_key
# then reference them in opensearch.yml:
#   s3.client.default.access_key: ${s3.client.default.access_key}
#   s3.client.default.secret_key: ${s3.client.default.secret_key}

# Take a test snapshot
curl -sk -u $AUTH -XPUT \
  "$OS/_snapshot/acme-s3-repo/snapshot-$(date +%Y%m%d-%H%M)?wait_for_completion=true&pretty"

# List snapshots
curl -sk -u $AUTH "$OS/_snapshot/acme-s3-repo/_all?pretty"
```

### 3.4 Schedule

Either ISM snapshot actions on a schedule, or a cron/systemd timer on 192.0.2.10 calling the snapshot API. Proposed retention: daily snapshots kept 7 days, weekly kept 4 weeks — to be confirmed against the bank's retention requirements.

### 3.5 Done means

- `GET _snapshot/_all` shows `acme-s3-repo`
- A manual snapshot finishes with `state: SUCCESS` and appears in the bucket
- A restore test passes (restore one old log index under a test name and check the document count)
- The schedule is running and `backup-restore-procedures.md` is updated with the real commands

## 4. Inputs we need

| Item | From |
|---|---|
| MinIO access key and secret for the snapshot bucket (`mc admin user add`) | Storage team / bank IT |
| Creation of bucket `acme-os-snapshots` on MinIO :8121 | Storage team |
| Retention period sign-off (30 days proposed for logs) | Bank ops/compliance |
| Confirmation SeaweedFS/MinIO has room for ~20 GB now, ~16 GB/month growth | Storage team |
| Go-live HA decision (dedicated VMs vs dedicated node pool) | Bank + vendor, after capacity model |

## 5. Effort

No new hardware — uses the storage already running on 192.0.2.11. Roughly half a day to a day of work: register the repo, store the keys, set the schedule, run the restore test, update the runbook.

---

*No changes will be made to the production cluster until this is approved.*
