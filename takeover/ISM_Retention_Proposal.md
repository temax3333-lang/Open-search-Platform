# ISM Retention Fix — Proposal (✅ APPLIED 2026-11-30)

**Status:** APPLIED — span delete at **14d**, service-map delete at **30d**, dead policy removed. Logs remain covered by archive script (no ISM on prod-app-logs-*).
**Target cluster:** `acme-prod-logs` @ 192.0.2.10:8113 — OpenSearch 3.6.0
**Prepared:** 2026-11-28

---

## 1. Problem (verified)

| Index pattern | ISM policy attached? | Behavior today |
|---|---|---|
| `prod-app-logs-*` (daily, ~550 MB/day) | ❌ **NONE** — `acme-log-retention` targets `acme-*`/`logs-*` which match nothing | Grows forever |
| `otel-v1-apm-span-*` (~430 MB/index) | ✅ `raw-span-policy` | Rollover only — **never deletes** |
| `otel-v2-apm-service-map-*` | ✅ `otel-v2-apm-service-map-policy` | Rollover only — **never deletes** |
| `top_queries-*` | plugin-managed (`auto_expand_replicas`) | daily, self-managed |

Verified via `_plugins/_ism/explain/prod-app-logs-2026.11.25` → `policy_id: null`.

**Growth rate:** ~1.3 GB/day combined. Disk: 378 GB free → ~8–9 months headroom before pressure.

## 2. Proposed changes

Retention period `D` = **30 days — CONFIRMED by bank 2026-11-28**. Span retention `S` = **30 days** (aligned with bank answer; adjust if they prefer shorter for traces).

### Change A — New policy for app logs

```bash
OS="https://192.0.2.10:8113"; AUTH="admin:<password>"

curl -sk -u $AUTH -XPUT "$OS/_plugins/_ism/add/prod-app-logs-retention" \
  -H 'Content-Type: application/json' -d '{
  "policy": {
    "policy_id": "prod-app-logs-retention",
    "description": "Retention for prod-app-logs-* daily indices. DELETE after <D> days — retention period confirmed with bank on <DATE>.",
    "default_state": "hot",
    "states": [
      {
        "name": "hot",
        "actions": [],
        "transitions": [
          { "state_name": "delete", "conditions": { "min_index_age": "<D>d" } }
        ]
      },
      {
        "name": "delete",
        "actions": [
          { "retry": { "count": 3, "backoff": "exponential", "delay": "1m" }, "delete": {} }
        ],
        "transitions": []
      }
    ],
    "ism_template": [
      { "index_patterns": ["prod-app-logs-*"], "priority": 100 }
    ]
  }
}'
```

Then attach to existing indices:

```bash
# Attach to all existing prod-app-logs indices
curl -sk -u $AUTH -XPOST "$OS/_plugins/_ism/add/prod-app-logs-*" \
  -H 'Content-Type: application/json' \
  -d '{"policy_id": "prod-app-logs-retention"}'
```

### Change B — Add delete transition to `raw-span-policy`

Current policy only rolls over. Add a delete state:

```bash
curl -sk -u $AUTH -XPUT "$OS/_plugins/_ism/policies/raw-span-policy" \
  -H 'Content-Type: application/json' -d '{
  "policy": {
    "policy_id": "raw-span-policy",
    "description": "Managing raw spans for trace analytics — rollover + delete after <S>d",
    "default_state": "current_write_index",
    "states": [
      {
        "name": "current_write_index",
        "actions": [
          { "retry": { "count": 3, "backoff": "exponential", "delay": "1m" },
            "rollover": { "min_size": "50gb", "min_index_age": "24h", "copy_alias": false } }
        ],
        "transitions": [
          { "state_name": "delete", "conditions": { "min_index_age": "<S>d" } }
        ]
      },
      {
        "name": "delete",
        "actions": [
          { "retry": { "count": 3, "backoff": "exponential", "delay": "1m" }, "delete": {} }
        ],
        "transitions": []
      }
    ],
    "ism_template": [
      { "index_patterns": ["otel-v1-apm-span-*"], "priority": 0 }
    ]
  }
}'
```

### Change C — Same for `otel-v2-apm-service-map-policy`

Identical structure, keep its `min_size: "10gb"`, `min_index_age: "24h"` rollover settings, add same `<S>d` delete transition, pattern `otel-v2-apm-service-map-*`.

### Change D — Cleanup: fix or remove dead `acme-log-retention` policy

Options: (a) update its `ism_template` patterns to also cover `prod-app-logs-*` — redundant with Change A, not recommended; (b) **delete it** — it's orphaned and confusing:

```bash
curl -sk -u $AUTH -XDELETE "$OS/_plugins/_ism/policies/acme-log-retention"
```

## 3. What gets deleted / blast radius

- `prod-app-logs-*` indices older than `<D>` days → **permanently deleted**
- `otel-v1-apm-span-*` rollover indices older than `<S>` days → deleted
- `otel-v2-apm-service-map-*` older than `<S>` days → deleted
- Dashboards/index patterns unaffected; aliases (`logs-application`, `logs-platform`) resolve dynamically — no broken references
- **Rollback:** delete the policies (`DELETE _plugins/_ism/policies/<id>`) before delete transitions fire; once indices are deleted they are gone — snapshots (once configured) are the safety net

## 4. Verification steps (after apply)

```bash
# Policy attached?
curl -sk -u $AUTH "$OS/_plugins/_ism/explain/prod-app-logs-<latest>?pretty"
# → expect policy_id: prod-app-logs-retention, state: hot

# Explain a span index
curl -sk -u $AUTH "$OS/_plugins/_ism/explain/otel-v1-apm-span-<oldest>?pretty"

# ISM history shows managed indices
curl -sk -u $AUTH "$OS/_cat/indices/.opendistro-ism-managed-index-history-*?v"
```

First deletions occur `<D>`/`<S>` days after apply — nothing is deleted immediately on existing indices (ISM evaluates age from index creation).

## 5. Open parameter

| Parameter | Value | Source |
|---|---|---|
| `<D>` log retention days | **30 — CONFIRMED 2026-11-28** | bank |
| `<S>` trace retention days | **30 — set equal to logs** | bank answer applied to all index types |

## 6. Execution checklist (once approved)

- [x] Bank confirms retention — **30 days, 2026-11-28**
- [ ] Apply Change A policy + attach to existing indices
- [ ] Apply Change B (span policy update)
- [ ] Apply Change C (service-map policy update)
- [ ] Apply Change D (delete dead policy)
- [ ] Run §4 verification
- [ ] Log in `OpenSearch_Changes_Log.md`
- [ ] Update `OpenSearch_Runbook.md` §3.3 (ISM section no longer "no policy")
