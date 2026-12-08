# Observability Platform — Troubleshooting Guide

**For:** non-developers. No AI needed — every step is copy-paste.
**Platform:** Acme Bank observability stack on VM `192.0.2.10` (`obs-server-01`)
**Last verified:** 2026-12-08

---

## 0. The 60-second health check (do this FIRST, always)

```bash
ssh user@192.0.2.10
bash /opt/observability-search/smoke-test.sh
```

It runs **18 automatic checks** and prints `PASS`/`FAIL` for each.

- **All PASS** → platform is healthy; the problem is in your specific search (see §3).
- **Any FAIL** → note which check failed and jump to the matching section in §2.

If you can't even SSH in, the whole VM may be down — go to §5 (VM-level checks).

---

## 1. What runs where (the map)

Everything lives on **one VM: `192.0.2.10`**. You reach it through **one address: `https://192.0.2.10`**.

| What you use | URL | Backed by |
|---|---|---|
| Search app (journey, waterfall, history…) | `https://192.0.2.10/` | service `observability-search-443` → port 443 |
| Same app, direct HTTP | `http://192.0.2.10:8088/` | service `observability-search` |
| Same app, direct HTTPS | `https://192.0.2.10:8443/` | service `observability-search-tls` |
| OpenSearch Dashboards (raw logs/traces) | `https://192.0.2.10/dashboards` or `:4510` | service `opensearch-dashboards` |
| OpenSearch engine (the database) | `https://192.0.2.10:8113` | service `opensearch` |
| Log pipeline (collects app logs) | — | service `data-prepper` |
| Metrics (CPU/disk graphs) | Grafana `:2111`, Prometheus `:8183` | `grafana-server`, `prometheus` |

**Rule of thumb:** if `https://192.0.2.10/` works but `/dashboards` doesn't → Dashboards problem. If nothing loads → VM or proxy problem. If pages load but searches return nothing → OpenSearch or data problem.

---

## 2. Symptom → fix

### 2.1 "Site can't be reached" / browser timeout on `https://192.0.2.10`

The VM or the front door is down.

```bash
ssh user@192.0.2.10
```

- **SSH works** → check the proxy service:
  ```bash
  systemctl status observability-search-443 --no-pager
  ```
  If `inactive`/`failed`:
  ```bash
  echo '<REDACTED>' | sudo -S systemctl restart observability-search-443
  systemctl status observability-search-443 --no-pager
  ```
- **SSH fails** → VM is down or network issue. Check with infra team / hypervisor. Nothing you can fix from here — escalate (§6).

### 2.2 Page loads but shows an error / blank

```bash
journalctl -u observability-search-443 -n 50 --no-pager
journalctl -u observability-search -n 50 --no-pager
journalctl -u observability-search-tls -n 50 --no-pager
```

Look for the last lines before the error — Python tracebacks name the exact failure. Common causes: OpenSearch unreachable (see 2.3) or bad config in `/etc/observability-search/observability-search.env`.

### 2.3 Search returns "Search failed" / errors everywhere

The app can't reach OpenSearch. Check OpenSearch first:

```bash
systemctl status opensearch --no-pager
curl -sk https://192.0.2.10:8113/_cluster/health?pretty
```

- `opensearch` inactive → restart it:
  ```bash
  echo '<REDACTED>' | sudo -S systemctl restart opensearch
  # wait ~60s for cluster to go green, then:
  curl -sk https://192.0.2.10:8113/_cluster/health?pretty
  ```
- Cluster health shows `red` or `yellow` → check disk (§4) before restarting anything else.

### 2.4 Dashboards won't load / "Application Not Found" / login loop

```bash
systemctl status opensearch-dashboards --no-pager
journalctl -u opensearch-dashboards -n 30 --no-pager
```

- Service dead → `echo '<REDACTED>' | sudo -S systemctl restart opensearch-dashboards`
- "Application Not Found" on a `/dashboards/...` URL → known proxy quirk; use `/app/dashboards/...` or just `/dashboards` (bare) instead.

### 2.5 Journey page shows "No transactions found"

Not necessarily broken — **traces are only kept 14 days**. Widen the time range (`now-7d`) or confirm the phone/account exists in logs (try `/failed-logs` or Log Search). If *everything* is empty for many customers → likely OpenSearch data issue, run smoke test.

### 2.6 Everything is slow

```bash
df -h            # disk usage
df -i            # inode usage (rare)
free -h          # memory
top -bn1 | head -15   # what's eating CPU
```

- Disk >85% → §4 (disk cleanup) — OpenSearch will refuse writes when full.
- Memory exhausted → restart the heaviest service or escalate.

### 2.7 A service crashed / won't stay up

```bash
systemctl status <service-name> --no-pager
journalctl -u <service-name> -n 100 --no-pager
```

Service names: `observability-search`, `observability-search-tls`, `observability-search-443`, `opensearch`, `opensearch-dashboards`, `data-prepper`, `prometheus`, `grafana-server`.

To restart any of them:
```bash
echo '<REDACTED>' | sudo -S systemctl restart <service-name>
```

If it crash-loops, the journal shows why — send the last ~50 lines to the platform owner before restarting repeatedly.

---

## 3. "The search itself" problems (page works, results wrong)

These are **not outages** — check the data first:

| Symptom | Likely cause | What to do |
|---|---|---|
| Phone search finds nothing | Customer inactive >14 days, or wrong format | Try `now-7d`; phone accepts `09…`, `2519…`, `+251…` |
| Account search finds nothing | Account never appears in app logs | Try wider time range; accounts only resolve via log correlation |
| Endpoint "No matching endpoint" | Route names are short (`wallet-balance`), not URL paths (`/v3/private/balance`) | Use the dropdown suggestions, or search by phone/account instead |
| Journey shows no name | Customer hasn't logged in recently | Name comes from login-time logs only; phone number still works |
| USSD / Internet Banking missing from journey | Known gap — those channels don't emit phone/business attributes yet | Documented in `OpenSearch_Improvement_Plan.md` §7; needs dev-team instrumentation |

---

## 4. Disk full (the most common real outage)

```bash
df -h /
```

If `/` is above ~85%:

1. **Check what's big:**
   ```bash
   echo '<REDACTED>' | sudo -S du -xh --max-depth=1 / 2>/dev/null | sort -h | tail -10
   ```
2. **OpenSearch indices** grow daily. Old log indices auto-archive weekly via `opensearch-archive.timer` (Sundays 02:00) — check it ran:
   ```bash
   systemctl status opensearch-archive.service --no-pager
   tail -20 ~/opensearch-archive.log
   ```
3. **Do NOT delete index data manually.** If archive isn't running, that's an incident — escalate with the `df -h` output.

---

## 5. VM-level checks (when SSH itself fails)

From your own machine:

```bash
ping 192.0.2.10
```

- **Ping works, SSH doesn't** → VM is up but sshd/network broken → infra team.
- **Ping fails** → VM down or network down → infra team / hypervisor console.

There is **no remote hands-free fix** for a dead VM — escalate immediately with: what you tried, when it started, who noticed first.

---

## 6. Logs — where everything is written

### App logs (the search UI itself)

```bash
journalctl -u observability-search       -f   # live tail, HTTP :8088
journalctl -u observability-search-tls   -f   # live tail, HTTPS :8443
journalctl -u observability-search-443   -f   # live tail, proxy :443
```

`-n 100` instead of `-f` for last 100 lines then exit. Add `--since "1 hour ago"` to limit.

### OpenSearch logs

```bash
tail -f /var/log/opensearch/acme-prod-logs.log              # main log
tail -f /var/log/opensearch/acme-prod-logs_security_audit.log  # security
tail -f /var/log/opensearch/acme-prod-logs_index_search_slowlog.log  # slow queries
```

(All need `echo '<REDACTED>' | sudo -S tail -f ...` if permission denied.)

### Other services

```bash
journalctl -u opensearch-dashboards -n 50 --no-pager
journalctl -u data-prepper -n 50 --no-pager
journalctl -u prometheus -n 50 --no-pager
journalctl -u grafana-server -n 50 --no-pager
```

### Archive job

```bash
tail -50 ~/opensearch-archive.log
systemctl status opensearch-archive.timer --no-pager
```

---

## 7. Restore procedures

### 7.1 Restore the search app after a bad update (most common restore)

The app is a single file: `/opt/observability-search/app.py`.
Timestamped backups sit next to it: `app.py.before-<change>-<timestamp>`.

```bash
ssh user@192.0.2.10
echo '<REDACTED>' | sudo -S ls -la /opt/observability-search/app.py.before-*
```

Pick the backup from **before** the bad change, then:

```bash
echo '<REDACTED>' | sudo -S cp /opt/observability-search/app.py.before-XXXX-XXXXXXXX \
        /opt/observability-search/app.py
echo '<REDACTED>' | sudo -S systemctl restart observability-search \
        observability-search-tls observability-search-443
bash /opt/observability-search/smoke-test.sh
```

Known-good restore point (2026-12-08, all features working):
`app.py.before-activity-pages-20261208-130010`

### 7.2 Restore OpenSearch log/trace data from snapshot

Snapshots live in the `acme-s3-repo` repository on MinIO (`192.0.2.11`), taken weekly by `opensearch-archive.timer` for `prod-app-logs-*` indices older than 30 days.

**List available snapshots:**
```bash
source ~/.opensearch-archive.env   # provides OS_ADMIN_USER/OS_ADMIN_PASS
curl -sk -u "$OS_ADMIN_USER:$OS_ADMIN_PASS" \
  "https://192.0.2.10:8113/_snapshot/acme-s3-repo/_all?pretty"
```

**Restore one snapshot's indices** (rename pattern avoids colliding with live indices — REQUIRED):
```bash
curl -sk -u "$OS_ADMIN_USER:$OS_ADMIN_PASS" -XPOST \
  "https://192.0.2.10:8113/_snapshot/acme-s3-repo/<SNAPSHOT_NAME>/_restore?wait_for_completion=true" \
  -H 'Content-Type: application/json' \
  -d '{
    "indices": "prod-app-logs-*",
    "include_global_state": false,
    "rename_pattern": "prod-app-logs-(.+)",
    "rename_replacement": "restored-$1"
  }'
```

**Verify it worked:**
```bash
curl -sk -u "$OS_ADMIN_USER:$OS_ADMIN_PASS" \
  "https://192.0.2.10:8113/_cat/indices/restored-*?h=index,docs.count&s=index"
```

**To search restored data in Dashboards:** create/select an index pattern `restored-*` in Stack Management → Index Patterns.

> ⚠️ **Important:** restore brings data back under `restored-*` names — it does NOT overwrite or repair the live `prod-app-logs-*` indices. If live indices themselves are corrupt, that's a bigger incident — escalate.

**To delete restored test data when done:**
```bash
curl -sk -u "$OS_ADMIN_USER:$OS_ADMIN_PASS" -XDELETE \
  "https://192.0.2.10:8113/restored-*"
```

This restore chain was **tested end-to-end on 2026-11-30** (snapshot → restore → searchable → cleanup) — see `OpenSearch_Changes_Log.md`.

### 7.3 Full VM loss

If `192.0.2.10` is destroyed: OpenSearch data is recoverable from MinIO snapshots (`acme-s3-repo`) **but traces (`otel-v1-apm-span-*`) have no snapshot backup** — they are lost after 14-day retention anyway. Rebuild = infra team + platform owner. This is a known gap; see `Snapshot_Repository_Proposal.md`.

---

## 8. Quick command cheat sheet

```bash
# Connect
ssh user@192.0.2.10          # password: same as sudo

# Health
echo '<REDACTED>' | sudo -S systemctl status <service> --no-pager
bash /opt/observability-search/smoke-test.sh
curl -sk https://192.0.2.10:8113/_cluster/health?pretty

# Logs
journalctl -u <service> -n 100 --no-pager
journalctl -u <service> -f                    # live
tail -f /var/log/opensearch/acme-prod-logs.log

# Restart
echo '<REDACTED>' | sudo -S systemctl restart <service>

# Disk/memory
df -h ; free -h ; top -bn1 | head -15

# App files/config
ls /opt/observability-search/
cat /etc/observability-search/observability-search.env   # needs sudo
```

---

## 9. When to escalate (and what to send)

Escalate to the **platform owner / observability lead** when:

- Smoke test fails and §2 didn't fix it
- Cluster health is `red`
- Disk >90% and archive timer isn't running
- Any service crash-loops after one restart
- You restored data and it still doesn't appear
- VM unreachable (infra team)

**Always include:**
1. Output of `bash /opt/observability-search/smoke-test.sh`
2. `journalctl -u <broken-service> -n 50 --no-pager`
3. `df -h` and `free -h`
4. Exact time the problem started and what changed recently (deploy? restart?)

---

## 10. Documentation map (where the deep docs live)

| File | Contents |
|---|---|
| `acme--scripts/smoke-test.sh` | The 18-check health script — run it first |
| `opensearch /Reverse_Proxy_Setup.md` | How :443 proxy + all UI pages were built |
| `opensearch /Support_User_Guide.md` | End-user guide (what support clicks) |
| `opensearch /UI_Changes_Log.md` | Every UI change, newest first |
| `opensearch /OpenSearch_Changes_Log.md` | Every infra/cluster change, newest first |
| `opensearch /OpenSearch_Runbook.md` | Full ops runbook |
| `opensearch /OpenSearch_Improvement_Plan.md` | Known gaps + dev-team asks |
| `documentation/backup-restore-procedures.md` | Bank-wide backup/restore (DBs, MinIO, k8s) |
| `documentation/troubleshooting-guide.md` | Application-level troubleshooting |
