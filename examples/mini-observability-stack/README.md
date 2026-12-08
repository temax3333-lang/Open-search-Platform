# mini-observability-stack

A **self-contained observability demo** — OpenSearch for storage, a
zero-dependency Python ingest+search API, and a clean web UI. Everything
runs with one command; no external services, no accounts, no secrets.

Built as the "explain it simply" companion to a production observability
platform: same ideas (ingest → index → search → trace), 1/100th the size.

## Quick start

```bash
docker compose up -d --build     # ~1 min first run (image pull)
python3 scripts/seed.py          # insert ~400 realistic log lines
docker compose ps                # both services healthy
```

Open **http://localhost:8080** — search by message text, service, level,
or time range; click a trace ID to see all log lines for that request.

API endpoints:

| Endpoint | Purpose |
|---|---|
| `GET /` | Search UI |
| `GET /api/search?service=&level=&q=&time=now-1h` | JSON search |
| `GET /api/services` | Service facet list |
| `GET /trace?id=<trace_id>` | All logs for one trace |
| `POST /ingest` | Index a single log doc (JSON) |
| `POST /ingest/bulk` | Bulk index `[{...}, {...}]` |
| `GET /healthz` | Health check |

## Architecture

```
seed.py / your apps
      │  POST /ingest/bulk
      ▼
┌─────────────────┐        ┌──────────────────┐
│  app (Python)   │───────▶│   OpenSearch     │
│  stdlib http    │  HTTP  │  single-node     │
│  server :8080   │        │  app-logs index  │
│                 │◀───────│                  │
│  search UI +    │  query │                  │
│  ingest API     │        │                  │
└─────────────────┘        └──────────────────┘
```

- **`app/server.py`** — ~300 lines, Python stdlib only (`http.server` +
  `urllib`). No Flask/FastAPI/Django. Deliberate: the whole thing is
  auditable in one sitting.
- **Index mapping** — `service`/`level`/`trace_id` as keywords (fast
  filters + aggs), `message` as text (full-text search), `@timestamp` as
  date.
- **Query builder** — bool query: `match` on message + `term` filters +
  `range` on `@timestamp` parsed from `now-15m/1h/6h/24h/7d` presets.
- **OpenSearch** runs with the security plugin disabled — fine for a
  local demo, **never expose this compose file to a network**.

## Ingesting your own logs

```bash
curl -X POST localhost:8080/ingest -H 'Content-Type: application/json' -d '{
  "service": "my-service", "level": "ERROR",
  "message": "payment failed for order ord_123",
  "trace_id": "abc123", "endpoint": "/api/v1/payments"
}'
```

Or bulk — POST a JSON array to `/ingest/bulk` (used by `seed.py`).

## Layout

```
├── docker-compose.yml   # opensearch + app
├── Dockerfile           # python:3.12-slim, stdlib only
├── app/server.py        # ingest API + search UI + trace view
└── scripts/seed.py      # realistic demo data generator
```

## Design notes (interview talking points)

- **Why stdlib?** Zero dependencies = zero supply-chain surface, instant
  startup, and the code is short enough to review line-by-line.
- **Keyword vs text** — filtering on `level=ERROR` must be exact and fast
  (keyword); searching "payment failed" needs analysis (text).
- **Trace correlation** — every doc carries `trace_id`; the `/trace` page
  reconstructs one request's story across services.
- **Time-range parsing** — `now-24h` style presets map to OpenSearch
  date math, same UX pattern as production observability tools.

## License

MIT — see [LICENSE](LICENSE).
