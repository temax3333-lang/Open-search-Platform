#!/usr/bin/env python3
"""Seed the stack with realistic log data.

Generates ~400 log lines across 6 fake services over the last 24h,
weighted toward INFO with realistic ERROR/WARN bursts, embedded
trace IDs (some shared across services = one request's journey),
and occasional phone/account/endpoint patterns.

Usage:
  python3 scripts/seed.py                     # posts to localhost:8080
  python3 scripts/seed.py --url http://host:8080 --count 1000
"""
import argparse
import json
import random
import time
import urllib.request

random.seed(42)

SERVICES = {
    "auth-service": [
        "POST /v3/auth/login 200 (45ms)",
        "POST /v3/auth/refresh 200 (12ms)",
        "GET /v3/auth/check-migration-status 200 (8ms)",
        "POST /v3/auth/activate 200 (61ms)",
        "token validated for user_id={uid}",
        "session created for {phone}",
        "invalid credentials for {phone}",
        "rate limit exceeded for {phone}",
    ],
    "payment-service": [
        "POST /v1/payments 201 (182ms) amount={amt} {cur}",
        "GET /v1/payments/{pid} 200 (11ms)",
        "payment {pid} captured {amt} {cur}",
        "payment {pid} declined: insufficient funds",
        "idempotency key reused for {pid}",
        "fraud check passed for {phone}",
        "card tokenized for account ****{acct}",
    ],
    "order-service": [
        "POST /v1/orders 201 (96ms) items={n}",
        "GET /v1/orders/{oid} 200 (14ms)",
        "order {oid} confirmed, total={amt}",
        "inventory reserved for order {oid}",
        "order {oid} cancelled by user {uid}",
    ],
    "inventory-service": [
        "GET /v1/stock/{sku} 200 (7ms) qty={n}",
        "stock adjusted sku={sku} delta={n}",
        "low stock alert sku={sku} qty={n}",
        "reservation {rid} released for order {oid}",
    ],
    "notification-service": [
        "SMS queued to {phone}: your payment of {amt} {cur} succeeded",
        "email sent to user {uid}",
        "push notification delivered device={dev}",
        "SMS provider timeout, retrying (attempt {n})",
        "template rendered: payment_receipt v{n}",
    ],
    "gateway": [
        "GET /api/v1/health 200 (1ms)",
        "request routed service={svc} path={path}",
        "rate limit check passed for {phone}",
        "upstream {svc} slow: {ms}ms",
        "TLS handshake completed cipher=TLS_AES_256_GCM",
    ],
}

ERROR_TEMPLATES = [
    "ERROR connection refused svc={svc}:{port}",
    "ERROR timeout after {ms}ms calling {svc}",
    "ERROR NullPointerException in OrderProcessor.java:{line}",
    "ERROR deadlock detected in inventory lock sku={sku}",
    "ERROR payment gateway 503 for {pid}",
]
WARN_TEMPLATES = [
    "WARN retrying request attempt={n} svc={svc}",
    "WARN deprecated endpoint called path={path}",
    "WARN slow query detected {ms}ms",
    "WARN certificate expires in {n} days",
]

ENDPOINTS = ["/api/v1/orders", "/api/v1/payments", "/api/v1/auth/login",
             "/api/v1/stock", "/api/v1/users/profile", "/api/v1/notifications"]


def gen_phone():
    return "09" + "".join(random.choices("0123456789", k=8))


def gen_trace():
    return "".join(random.choices("0123456789abcdef", k=32))


def gen_doc():
    svc = random.choice(list(SERVICES))
    r = random.random()
    level = "INFO"
    if r < 0.06:
        level = "ERROR"
    elif r < 0.18:
        level = "WARN"
    elif r < 0.30:
        level = "DEBUG"

    tid = gen_trace()
    if random.random() < 0.35:
        tid = gen_trace()  # independent
    # 25% of docs share a trace with a "journey" group
    if random.random() < 0.25:
        tid = JOURNEYS[random.randrange(len(JOURNEYS))]

    tmpl = random.choice(SERVICES[svc] if level in ("INFO", "DEBUG")
                         else (ERROR_TEMPLATES if level == "ERROR" else WARN_TEMPLATES))
    msg = tmpl.format(
        uid=random.randint(1000, 99999),
        phone=gen_phone(),
        amt=f"{random.uniform(5, 5000):.2f}",
        cur=random.choice(["USD", "EUR", "ETB"]),
        pid="pay_" + "".join(random.choices("0123456789abcdef", k=10)),
        oid="ord_" + "".join(random.choices("0123456789abcdef", k=10)),
        rid="res_" + "".join(random.choices("0123456789abcdef", k=8)),
        sku="SKU-" + "".join(random.choices("0123456789", k=5)),
        acct="".join(random.choices("0123456789", k=4)),
        n=random.randint(1, 9), ms=random.randint(50, 3000),
        port=random.choice([8080, 8081, 5432, 6379, 9200]),
        line=random.randint(40, 400), dev="dev_" + "".join(random.choices("0123456789abcdef", k=8)),
        path=random.choice(ENDPOINTS), svc=random.choice(list(SERVICES)),
    )
    # timestamp: last 24h, biased to recent
    age = int(random.expovariate(1 / 7200))  # mean ~2h
    ts = time.strftime("%Y-%m-%dT%H:%M:%S.000Z",
                       time.gmtime(time.time() - min(age, 86000)))
    return {
        "@timestamp": ts, "service": svc, "level": level,
        "message": msg, "trace_id": tid,
        "span_id": "".join(random.choices("0123456789abcdef", k=16)),
        "duration_ms": round(random.uniform(1, 500), 1),
        "http_status": random.choice([200, 200, 200, 201, 400, 404, 500, 503]),
        "endpoint": random.choice(ENDPOINTS),
    }


# pre-generate shared "journey" trace IDs so some traces span services
JOURNEYS = [gen_trace() for _ in range(20)]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://localhost:8080")
    ap.add_argument("--count", type=int, default=400)
    ap.add_argument("--batch", type=int, default=200)
    args = ap.parse_args()

    docs = [gen_doc() for _ in range(args.count)]
    sent = 0
    for i in range(0, len(docs), args.batch):
        chunk = docs[i:i + args.batch]
        req = urllib.request.Request(
            f"{args.url}/ingest/bulk",
            data=json.dumps(chunk).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            resp = json.loads(r.read())
        sent += resp.get("indexed", 0)
        print(f"  batch {i//args.batch + 1}: +{resp.get('indexed', 0)}")
    print(f"Seeded {sent} log documents -> {args.url}")


if __name__ == "__main__":
    main()
