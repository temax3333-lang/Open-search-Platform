# Acme Bank — OpenSearch Operations Runbook

**Environment:** Production observability · **Cluster:** `acme-prod-logs` · **Version:** OpenSearch 3.6.0 + Dashboards 3.6.0 + Data Prepper 2.16.0
**Last verified:** 2026-11-28 · **Owner:** Observability team

---

## 1. System Map (all on 192.0.2.10 unless noted)

| Component | systemd service | Port | Purpose |
|---|---|---|---|
| OpenSearch | `opensearch.service` | 8113 (HTTPS API), 9300 (transport) | Search engine, single node `obs-server-01` |
| Dashboards | `opensearch-dashboards.service` | 4510 (HTTPS) | Web UI |
| Data Prepper | `data-prepper.service` | 2021 (log ingest), 21890 (OTLP traces) | Ingestion pipelines |
| observability-search | `observability-search.service` | 8088 | Custom trace↔log correlation UI |
| Prometheus | `prometheus.service` | 8183 | Metrics (separate stack) |
| Grafana | `grafana-server.service` | 2111 | Metrics UI |
| node_exporter | `node_exporter.service` | 8004 | Host metrics |
| Fluent Bit | `fluent-bit-prod` DaemonSet | — | k8s log shipper → DP :2021 |
| MinIO S3 | on 192.0.2.11 | 8121 | Snapshot target (pending setup) |

**Access:**
- SSH: `ssh user@192.0.2.10` (sudo with same password)
- API: `https://192.0.2.10:8113` — users `admin` / `user` (passwords in `documentation/important info`)
- Dashboards: `https://192.0.2.10:4510`

**Key paths on host:**
- OpenSearch: `/opt/opensearch/opensearch-3.6.0` — config `config/opensearch.yml`, data `/data/opensearch`, logs `/var/log/opensearch`
- Dashboards: `/opt/opensearch-dashboards/opensearch-dashboards-3.6.0`
- Data Prepper: `/opt/data-prepper` — pipelines `/opt/data-prepper/pipelines/pipelines.yaml`
- Custom app: `/opt/observability-search/app.py`, env `/etc/observability-search/observability-search.env`
- Deployment identity map: `/etc/opensearch-deployment/deployment.env`

---

## 2. Daily Health Checks (5 min)

```bash
# On 192.0.2.10 or any host with network access:
OS="https://192.0.2.10:8113"; AUTH="admin:<password>"

# Cluster health — expect GREEN (single node, rep=0)
curl -sk -u $AUTH "$OS/_cluster/health?pretty" | grep -E 'status|active_shards|unassigned'

# Node resource usage
curl -sk -u $AUTH "$OS/_cat/nodes?v&h=name,heap.percent,ram.percent,disk.used_percent,load_1m"

# Disk space on host
ssh user@192.0.2.10 'df -h /data /'

# All services up?
ssh user@192.0.2.10 'systemctl is-active opensearch opensearch-dashboards data-prepper observability-search prometheus grafana-server node_exporter'

# Ingestion alive? — latest docs should be < 5 min old
curl -sk -u $AUTH -XPOST "$OS/prod-app-logs-*/_search?size=1" \
  -H 'Content-Type: application/json' \
  -d '{"sort":[{"timestamp":"desc"}],"_source":["timestamp","serviceName"]}'
```

**Expected:** green cluster, heap < 80%, disk < 80%, all services `active`, fresh logs flowing.

---

## 3. Common Tasks

### 3.1 Search application logs

```bash
# Via API — last 100 ERRORs across all app namespaces
curl -sk -u $AUTH -XPOST "$OS/logs-application/_search?size=100" \
  -H 'Content-Type: application/json' \
  -d '{"query":{"bool":{"filter":[{"term":{"level.keyword":"ERROR"}}]}},"sort":[{"timestamp":"desc"}]}'

# By service (8 naming prefixes: ussd- mobile- ib- wallet- taf- inquiry- thub- backoffice-)
curl -sk -u $AUTH -XPOST "$OS/logs-application/_search" \
  -H 'Content-Type: application/json' \
  -d '{"size":50,"query":{"bool":{"filter":[
        {"term":{"serviceName.keyword":"ussd-gateway"}},
        {"range":{"timestamp":{"gte":"now-1h"}}}]}}}'
```

UI: Dashboards → index pattern `logs-application` / `logs-platform`, or the dev tool at `http://192.0.2.10:8088` for trace↔log correlation.

### 3.2 Trace investigation

```bash
# Find spans for a traceId
curl -sk -u $AUTH -XPOST "$OS/otel-v1-apm-span-*/_search" \
  -H 'Content-Type: application/json' \
  -d '{"size":100,"query":{"term":{"traceId":"<32-hex-trace-id>"}}}'
```

Or use the custom app: `http://192.0.2.10:8088` → paste traceId → span tree + correlated logs.

### 3.3 ISM / retention check

```bash
# Which policy applies to an index?
curl -sk -u $AUTH "$OS/_plugins/_ism/explain/prod-app-logs-2026.11.27?pretty"

# List policies
curl -sk -u $AUTH "$OS/_plugins/_ism/policies?pretty"
```

⚠️ `prod-app-logs-*` currently has **no ISM policy** (known gap — see Changes_Log / proposal docs).

### 3.4 Restart a service (order matters)

```bash
ssh user@192.0.2.10

# OpenSearch first (others depend on it)
sudo systemctl restart opensearch          # ~60-90s startup
sudo systemctl restart opensearch-dashboards
sudo systemctl restart data-prepper        # resumes :2021/:21890 ingest
sudo systemctl restart observability-search
# prometheus/grafana/node_exporter independent — restart anytime
```

**Never restart data-prepper before OpenSearch is healthy** — its buffer is memory-only; sustained sink failure drops events.

### 3.5 Check ingestion backlog

- Fluent Bit: `kubectl -n monitoring logs ds/fluent-bit-prod --tail=50` (on any master, RKE2 kubeconfig)
- Data Prepper: `journalctl -u data-prepper -f` on .38 — watch for sink errors/retries
- DP metrics endpoint: `http://192.0.2.10:4900` (Data Prepper metrics API)

---

## 4. Incident Procedures

### 4.1 Cluster RED or node down

```bash
curl -sk -u $AUTH "$OS/_cluster/health?pretty&level=indices"
curl -sk -u $AUTH "$OS/_cat/shards?v&h=index,shard,prirep,state,unassigned.reason" | grep -v STARTED
```

Single node → any primary shard failure = red. Check `journalctl -u opensearch -n 200` and `/var/log/opensearch/` logs. If disk full: `df -h /data` → oldest indices can be deleted manually (see 4.4).

### 4.2 OpenSearch won't start / OOM

```bash
ssh user@192.0.2.10
sudo journalctl -u opensearch -n 100 --no-pager
ls -lh /data/opensearch/*/index/*/  # check corrupt indices if crash-looping
free -h   # heap is 8g; host has 23GB total — ~15GB left for OS + Prometheus/Grafana/Data Prepper/page cache
```

Heap is fixed `-Xms8g -Xmx8g` via systemd `OPENSEARCH_JAVA_OPTS` (~35% of the host's **23 GB** RAM — verified 2026-12-01; vendor doc incorrectly said 8 GB). ~12g would be a reasonable ceiling if heap pressure ever appears; do NOT set it higher without checking headroom.

### 4.3 Disk filling up (/data/opensearch)

```bash
df -h /data
curl -sk -u $AUTH "$OS/_cat/indices?v&s=store.size:desc" | head -20
```

Growth ~1.3 GB/day (logs+spans). Mitigations in order:
1. Confirm retention decision with bank → fix ISM (proposal pending)
2. Manually delete oldest daily index: `curl -XDELETE "$OS/prod-app-logs-2026.11.07"` (only with approval — destroys that day's logs)
3. Extend `/data` LV or mount more disk

### 4.4 Ingestion pipeline dead (no new logs/spans)

```
Check order:
1. Fluent Bit pods:  kubectl -n monitoring get pods -l app=fluent-bit  (via master kubeconfig)
2. Data Prepper:      systemctl status data-prepper; journalctl -u data-prepper -n 100
   → sink errors to :8113? cert issue? auth (dp_writer creds)?
3. OpenSearch API:    curl -sk https://192.0.2.10:8113/_cluster/health
4. Network:           curl -sk http://192.0.2.10:2021/  (should respond)
```

Buffer behavior: Fluent Bit disk-buffers up to 1 GB/node and retries forever — logs are NOT lost during short outages; they backfill when the pipeline recovers. Traces have weaker buffering (app SDK queues) — span gaps possible.

### 4.5 Dashboards / custom app down

```bash
sudo systemctl restart opensearch-dashboards   # ~30s
sudo systemctl restart observability-search    # instant
journalctl -u observability-search -n 50       # check app.py errors
```

---

## 5. Backup & Restore (✅ CONFIGURED 2026-11-28)

**Status:** Snapshot repo `acme-s3-repo` → MinIO `acme-os-snapshots` @ `192.0.2.11:8121` — verified end-to-end.

**Automation:** `opensearch-archive.timer` (systemd, weekly Sun 02:00) runs `/opt/opensearch-archive/monthly-archive.sh`:
- Finds `prod-app-logs-*` indices older than 30 days
- Snapshots them to MinIO as `acme-logs-YYYY-MM`
- Only deletes local indices **after** snapshot reports SUCCESS
- Log: `~/opensearch-archive.log` on 192.0.2.10
- Manual run: `/opt/opensearch-archive/monthly-archive.sh` or `sudo systemctl start opensearch-archive.service`

**Manual snapshot:**
```bash
curl -sk -u $AUTH -XPUT "$OS/_snapshot/acme-s3-repo/<name>?wait_for_completion=true" \
  -H 'Content-Type: application/json' -d '{"indices": "prod-app-logs-*", "include_global_state": false}'
```

**Restore an index** (archives restore under `archive-*` names, see `Monthly_Archive_Proposal.md` §5):
```bash
curl -sk -u $AUTH -XPOST "$OS/_snapshot/acme-s3-repo/<snapshot>/_restore?pretty" \
  -d '{"indices": "prod-app-logs-*", "rename_pattern": "prod-app-logs-(.+)", "rename_replacement": "archive-prod-app-logs-$1"}'
```

**Check archive status:**
```bash
systemctl list-timers opensearch-archive.timer
cat ~/opensearch-archive.log
curl -sk -u $AUTH "$OS/_snapshot/acme-s3-repo/_all?pretty"   # list snapshots
```

---

## 6. Security Notes

- FGAC enabled; TLS with proper CA (not demo certs)
- Users: `admin` (full), `user` (viewer/`logs_viewer` role), service accounts `kibanaserver`, `dp_writer`
- `admin` cannot `PUT /_all/_settings` — use per-index patterns
- Plaintext secrets exist in: `pipelines.yaml` (DP password), `documentation/` files — do not copy into new docs; migration to keystore/env planned
- SeaweedFS S3 (:7222) is unauthenticated — flagged to security team

## 7. Escalation

| Issue | Contact |
|---|---|
| OpenSearch host / services | Observability lead → infra team (SSH `user@192.0.2.10`) |
| Kubernetes / Fluent Bit | DevOps team (masters 192.0.2.21-23, `user` + sudo, RKE2 kubeconfig `/etc/rancher/rke2/rke2.yaml`) |
| Storage (MinIO/SeaweedFS) | Storage team (`user@192.0.2.11`) |
| App instrumentation (OTel) | Service dev teams — naming prefixes in §3.1 |

---

*This runbook reflects verified state as of 2026-11-28. Update it when changes are made — log them in `OpenSearch_Changes_Log.md`.*

> **Note:** Planned improvements and pending proposals are tracked separately in `OpenSearch_Improvement_Plan.md`.
