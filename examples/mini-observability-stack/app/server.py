#!/usr/bin/env python3
"""mini-observability-stack — log ingest + search UI.

Single-file Python stdlib server (no frameworks). Two jobs:
  1. Ingest:  POST /ingest/bulk  -> bulk-index log docs into OpenSearch
  2. Search:  GET /              -> HTML UI; GET /api/search -> JSON

Env vars:
  OPENSEARCH_URL      default http://opensearch:9200
  OPENSEARCH_USER     default ""
  OPENSEARCH_PASSWORD default ""
  INDEX_NAME          default app-logs
  PORT                default 8080
"""
import json
import os
import re
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

OS_URL = os.environ.get("OPENSEARCH_URL", "http://opensearch:9200").rstrip("/")
OS_USER = os.environ.get("OPENSEARCH_USER", "")
OS_PASS = os.environ.get("OPENSEARCH_PASSWORD", "")
INDEX = os.environ.get("INDEX_NAME", "app-logs")
PORT = int(os.environ.get("PORT", "8080"))

LEVELS = ["TRACE", "DEBUG", "INFO", "WARN", "ERROR"]
SERVICES = ["auth-service", "payment-service", "order-service",
            "inventory-service", "notification-service", "gateway"]

INDEX_MAPPING = {
    "settings": {"number_of_shards": 1, "number_of_replicas": 0},
    "mappings": {"properties": {
        "@timestamp": {"type": "date"},
        "service":    {"type": "keyword"},
        "level":      {"type": "keyword"},
        "message":    {"type": "text"},
        "trace_id":   {"type": "keyword"},
        "span_id":    {"type": "keyword"},
        "duration_ms": {"type": "float"},
        "http_status": {"type": "integer"},
        "endpoint":   {"type": "keyword"},
    }},
}


def os_request(method, path, body=None, content_type="application/json"):
    url = f"{OS_URL}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", content_type)
    if OS_USER:
        import base64
        token = base64.b64encode(f"{OS_USER}:{OS_PASS}".encode()).decode()
        req.add_header("Authorization", f"Basic {token}")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        return e.code, {"error": e.read().decode()[:500]}
    except Exception as e:
        return 0, {"error": str(e)}


def ensure_index():
    status, _ = os_request("HEAD", f"/{INDEX}")
    if status == 404:
        os_request("PUT", f"/{INDEX}", INDEX_MAPPING)


def build_query(params):
    must, filters = [], []
    for field, pnames in (("service", ("service",)), ("level", ("level",)),
                          ("trace_id", ("trace", "trace_id")),
                          ("endpoint", ("endpoint",))):
        for pn in pnames:
            v = params.get(pn, [""])[0].strip()
            if v:
                filters.append({"term": {field: v}})
    q = params.get("q", [""])[0].strip()
    if q:
        must.append({"match": {"message": q}})
    tfr = params.get("time", ["1h"])[0].strip()
    m = re.fullmatch(r"now-(\d+)([smhd])", tfr)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        secs = n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        filters.append({"range": {"@timestamp": {"gte": f"now-{secs}s"}}})
    return {"bool": {"must": must or [{"match_all": {}}], "filter": filters}}


def search_logs(params, size=100):
    body = {
        "size": size,
        "sort": [{"@timestamp": {"order": "desc"}}],
        "query": build_query(params),
        "track_total_hits": True,
    }
    status, resp = os_request("POST", f"/{INDEX}/_search", body)
    if status != 200:
        return status, resp
    hits = resp.get("hits", {})
    total = hits.get("total", {})
    total = total.get("value", 0) if isinstance(total, dict) else total
    docs = [{"_id": h.get("_id"), **h.get("_source", {})}
            for h in hits.get("hits", [])]
    return 200, {"total": total, "logs": docs}


PAGE = """<!doctype html><html><head><meta charset=utf-8>
<title>mini-observability</title><style>
body{font-family:system-ui,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#1c2430}
h1{font-size:20px}form{display:flex;flex-wrap:wrap;gap:8px;margin:12px 0}
input,select,button{padding:7px 10px;border:1px solid #ccd;border-radius:6px;font-size:14px}
button{background:#2563eb;color:#fff;border:none;cursor:pointer}
table{width:100%%;border-collapse:collapse;font-size:13px;margin-top:12px}
td,th{border-bottom:1px solid #e3e6ea;padding:6px 8px;text-align:left;vertical-align:top}
th{background:#f4f6f8}.lv-ERROR{color:#dc2626;font-weight:600}.lv-WARN{color:#d97706;font-weight:600}
.msg{font-family:ui-monospace,monospace;font-size:12px;max-width:640px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
a{color:#2563eb}.mut{color:#889}.mono{font-family:ui-monospace,monospace;font-size:12px}
#stats{color:#556;margin:6px 0}
</style></head><body>
<h1>🔍 mini-observability <span class=mut>log search</span></h1>
<form method=get action=/>
 <input name=q placeholder="message contains…" value="%(q)s">
 <select name=service><option value="">service: any</option>%(services)s</select>
 <select name=level><option value="">level: any</option>%(levels)s</select>
 <select name=time>%(times)s</select>
 <button>Search</button></form>
<div id=stats>%(stats)s</div>
<table><tr><th>time</th><th>service</th><th>level</th><th>trace</th><th>message</th></tr>
%(rows)s</table>
<p class=mut>Powered by OpenSearch · <a href=/healthz>healthz</a></p>
</body></html>"""


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def render_page(params, total, logs):
    def opts(kind):
        vals = SERVICES if kind == "service" else LEVELS
        cur = params.get(kind, [""])[0]
        out = []
        for v in vals:
            sel = " selected" if v == cur else ""
            out.append(f'<option value="{v}"{sel}>{v}</option>')
        return "".join(out)

    times = ""
    for t, label in (("15m", "last 15m"), ("1h", "last 1h"), ("6h", "last 6h"),
                     ("24h", "last 24h"), ("7d", "last 7d")):
        cur = "now-" + {"15m": "15m", "1h": "1h", "6h": "6h",
                        "24h": "24h", "7d": "7d"}[t]
        # map preset back: params.time is like "now-1h"
    cur_time = params.get("time", ["now-1h"])[0]
    presets = [("now-15m", "last 15m"), ("now-1h", "last 1h"),
               ("now-6h", "last 6h"), ("now-24h", "last 24h"),
               ("now-7d", "last 7d")]
    for val, label in presets:
        sel = " selected" if val == cur_time else ""
        times += f'<option value="{val}"{sel}>{label}</option>'

    rows = ""
    for lg in logs:
        ts = esc(str(lg.get("@timestamp", ""))[11:23])
        svc = esc(lg.get("service", ""))
        lvl = esc(lg.get("level", ""))
        tr = lg.get("trace_id") or ""
        link = (f'<a class=mono href="/trace?id={esc(tr)}">{esc(tr[:12])}…</a>'
                if tr else '<span class=mut>—</span>')
        msg = esc(str(lg.get("message", ""))[:300])
        rows += (f"<tr><td class=mono>{ts}</td><td>{svc}</td>"
                 f"<td class='lv-{lvl}'>{lvl}</td><td>{link}</td>"
                 f"<td class=msg title='{msg}'>{msg}</td></tr>")
    stats = f"{total:,} matching log(s) · newest first · showing {len(logs)}"
    return PAGE % {
        "q": esc(params.get("q", [""])[0]),
        "services": opts("service"), "levels": opts("level"),
        "times": times, "stats": stats, "rows": rows or
        "<tr><td colspan=5 class=mut>No logs found — run <code>python scripts/seed.py</code></td></tr>",
    }


TRACE_PAGE = """<!doctype html><html><head><meta charset=utf-8><title>trace %(tid)s</title>
<style>body{font-family:system-ui,sans-serif;max-width:1000px;margin:24px auto;padding:0 16px}
table{width:100%%;border-collapse:collapse;font-size:13px}td,th{border-bottom:1px solid #e3e6ea;padding:6px 8px;text-align:left}
.lv-ERROR{color:#dc2626;font-weight:600}.lv-WARN{color:#d97706;font-weight:600}
.msg{font-family:ui-monospace,monospace;font-size:12px}.mono{font-family:ui-monospace,monospace;font-size:12px}
.mut{color:#889}a{color:#2563eb}</style></head><body>
<h2>Trace <span class=mono>%(tid)s</span> <span class=mut>— %(n)d log line(s)</span></h2>
<p><a href=/>← back to search</a></p>
<table><tr><th>time</th><th>service</th><th>level</th><th>message</th></tr>%(rows)s</table>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, code, body, ctype="text/html; charset=utf-8"):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json")

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        if u.path == "/healthz":
            st, resp = os_request("GET", f"/{INDEX}/_count")
            return self._json(200 if st == 200 else 503,
                              {"opensearch": st == 200, "docs": resp.get("count")})
        if u.path == "/api/search":
            st, resp = search_logs(qs)
            return self._json(st if st else 502, resp)
        if u.path == "/api/services":
            body = {"size": 0, "aggs": {"s": {"terms": {"field": "service", "size": 100}}}}
            _, resp = os_request("POST", f"/{INDEX}/_search", body)
            svcs = [b["key"] for b in resp.get("aggregations", {})
                    .get("s", {}).get("buckets", [])]
            return self._json(200, {"services": sorted(svcs)})
        if u.path == "/trace":
            tid = qs.get("id", [""])[0].strip()
            if not tid:
                return self._send(400, "missing id")
            params = {"trace": [tid], "time": ["now-30d"]}
            _, resp = search_logs(params, size=500)
            rows = ""
            for lg in resp.get("logs", []):
                ts = esc(str(lg.get("@timestamp", ""))[11:23])
                rows += (f"<tr><td class=mono>{ts}</td><td>{esc(lg.get('service',''))}</td>"
                         f"<td class='lv-{esc(lg.get('level',''))}'>{esc(lg.get('level',''))}</td>"
                         f"<td class=msg>{esc(str(lg.get('message',''))[:400])}</td></tr>")
            return self._send(200, TRACE_PAGE % {
                "tid": esc(tid), "n": len(resp.get("logs", [])), "rows": rows})
        if u.path in ("/", "/index.html"):
            st, resp = search_logs(qs)
            if st != 200:
                return self._send(503, f"<h2>OpenSearch unavailable</h2><p>{esc(resp)}</p>")
            return self._send(200, render_page(qs, resp["total"], resp["logs"]))
        self._send(404, "not found")

    def do_POST(self):
        u = urlparse(self.path)
        if u.path == "/ingest":
            try:
                n = int(self.headers.get("Content-Length", 0))
                doc = json.loads(self.rfile.read(n) or b"{}")
            except Exception:
                return self._json(400, {"error": "bad json"})
            required = ("service", "level", "message")
            if any(not doc.get(k) for k in required):
                return self._json(400, {"error": f"need {required}"})
            doc.setdefault("@timestamp",
                           time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()))
            body = {"index": {"_index": INDEX}}
            st, resp = os_request("POST", f"/{INDEX}/_doc", body | {"doc": doc})
            return self._json(st if st in (200, 201) else 502, resp)
        if u.path == "/ingest/bulk":
            try:
                n = int(self.headers.get("Content-Length", 0))
                docs = json.loads(self.rfile.read(n) or b"[]")
            except Exception:
                return self._json(400, {"error": "bad json"})
            lines = []
            for d in docs:
                d.setdefault("@timestamp",
                             time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime()))
                lines.append(json.dumps({"index": {"_index": INDEX}}))
                lines.append(json.dumps(d))
            payload = "\n".join(lines) + "\n"
            req = urllib.request.Request(
                f"{OS_URL}/_bulk", data=payload.encode(), method="POST")
            req.add_header("Content-Type", "application/x-ndjson")
            if OS_USER:
                import base64
                tok = base64.b64encode(f"{OS_USER}:{OS_PASS}".encode()).decode()
                req.add_header("Authorization", f"Basic {tok}")
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    resp = json.loads(r.read())
                    indexed = sum(1 for i in resp.get("items", [])
                                  if i.get("index", {}).get("status") in (200, 201))
                    return self._json(200 if not resp.get("errors") else 207,
                                      {"indexed": indexed,
                                       "errors": resp.get("errors")})
            except Exception as e:
                return self._json(502, {"error": str(e)})
        self._json(404, {"error": "not found"})

    def log_message(self, fmt, *args):
        pass


def main():
    ensure_index()
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"mini-observability on :{PORT} -> {OS_URL}/{INDEX}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
