# Tomato Live

A single-city order API with a durable dispatch queue, rider offers, live SSE tracking, signed mock payments and grounded customer support. Python 3.12, FastAPI, SQLite WAL and R*Tree. No external model key or broker is required.

[Build, GitHub and Vercel deployment guide](DEPLOY.md)

## Quick start

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
sh local.sh
```

Open http://127.0.0.1:8000/docs for Swagger UI or /openapi.json for the schema. Use a fresh DB for each independent test. The local helper turns on the evaluation actor factory and uses the requested test webhook secret. It generates a temporary JWT_SECRET unless already exported. To retain valid tokens across restarts or mint an admin token, export a stable secret before starting the service, for example `export JWT_SECRET="$(openssl rand -hex 32)"`. In a shell with the same secret, run `python -m tomato.auth` to mint an admin token.

### Verification

| Command | What it exercises |
|---|---|
| `python -m unittest -v` | Six isolated integration tests covering concurrent creates and accepts, capacity, expiry, offline riders, radius, auth, support, payment replay, cancellation, tracking, batching and rate limits |
| `sh benchmark.sh` | Isolated server on port 8091, 100 moving riders, 300 orders and two concurrent accepts per offer. Requires curl |
| `python smoke.py --expire` | Running server, real 31-second timeout, rejection and reassignment, then live SSE, ETA, support and delivery |
| `python simulate.py` | Running server, 200 orders and 100 moving riders. Use --orders 300 --race for a larger run |

The last two scripts accept --url https://your-host and expect an isolated evaluation service with no other active riders near the test coordinates. They use the public API only. The simulator pings every five seconds, polls inboxes, checks assignment uniqueness and load, and simulates accelerated deliveries. It exits on failure or after 120 seconds by default. Leave Python assertions enabled. These are functional load checks, not a production latency guarantee.

## API walkthrough

Use JSON and `Authorization: Bearer <token>` for actor requests. Tokens expire after 24 hours. The public factory works only with ENABLE_EVAL=1. All seeded actors start at the supplied point, and riders start online. Example setup follows.

```sh
curl -sS http://127.0.0.1:8000/api/eval/actors \
  -H 'Content-Type: application/json' \
  -d '{"riders":2,"restaurants":1,"customers":1,"near":{"lat":12.97,"lng":77.59},"rider_capacity":2}'
```

The response contains riders, restaurants and customers arrays with id and token for each actor, plus capacity for riders. Paste a token into Swagger's Authorize dialog. For a complete runnable example including the signature see smoke.py.

| Endpoint | Caller and request |
|---|---|
| POST /api/orders | Customer, Idempotency-Key header, `{"restaurant_id":"...","total":500,"delivery_location":{"lat":12.99,"lng":77.61}}` |
| POST /api/payments/webhook | Mock provider with X-Signature. See below |
| POST /api/orders/{id}/status | Owning restaurant, assigned rider or authorized customer, e.g. `{"status":"ACCEPTED"}` |
| GET /api/orders/{id} | Owning customer, restaurant, assigned rider or admin |
| POST /api/riders/{id}/location | Same rider, `{"lat":12.9716,"lng":77.5946}` |
| GET /api/riders/{id}/offers | Same rider, returns offers containing offer_id, order_id and expires (Unix seconds) |
| POST /api/riders/{id}/offers/{offerId}/accept | Offered rider, empty body |
| GET /api/riders/{id}/route | Same rider, suggested pickup and delivery stops |
| GET /api/orders/{id}/track | Owning customer or admin, text/event-stream |
| POST /api/support/ask | Owning customer or admin, `{"order_id":"...","question":"Why is it late?"}` |
| POST /api/admin/actors | Admin, `{"role":"rider","near":{"lat":12.97,"lng":77.59},"capacity":2}` |
| GET /health | Database and dispatch task check |

Amounts are positive integers in minor currency units. A customer may send items such as `[{"name":"Soup","quantity":2,"price":250}]` instead of total. When both are supplied they must agree. Missing delivery_location defaults to the customer's registered point. Creation returns 201. The same customer and key return the existing order's current snapshot. Changed payload with the same key returns 409. The mock checkout trusts submitted pricing. A production checkout must use a merchant catalog.

Sign the exact bytes of `{"id":"evt-1","type":"payment.succeeded","data":{"order_id":"...","amount":500}}`. The X-Signature value is `t=<unix seconds>,v1=<hex digest>`. Compute HMAC-SHA256 over the ASCII timestamp, one period and the unmodified body with WEBHOOK_SECRET. See simulate.sign. The server checks freshness within five minutes and compares signatures in constant time. A unique event ID and a unique payment per order prevent double credit. Valid payment marks paid=true and keeps PLACED until restaurant acceptance. Replays return 409.

### Transitions and access

| From | To | Authorized actor |
|---|---|---|
| PLACED, paid | ACCEPTED | Restaurant |
| ACCEPTED | READY | Restaurant |
| READY, assigned | PICKED_UP | Assigned rider |
| PICKED_UP | DELIVERED | Assigned rider |
| PLACED or ACCEPTED | CANCELLED | Customer or restaurant |
| READY | CANCELLED | Restaurant |

Admin can perform any legal transition. Cancellation closes offers and removes pending work. Delivered and cancelled orders are terminal. Refund processing is outside the payment mock. Errors use `{"error":{"code":409,"message":"Payment required"}}`. Missing or invalid credentials return 401, ownership violations 403, unknown resources 404, conflicts 409 and validation errors 422. An in-memory rolling window permits 1,200 authenticated requests per actor per minute and 60 factory calls globally per minute. Exceeding it returns 429.

## Walkthrough notes

**Dispatch and races.** READY and queue insertion commit together. No HTTP endpoint searches for a rider. A background task checks due work every 150 ms when idle. It searches a configurable radius (5 km by default), ranks eligible riders by great-circle distance and reserves one slot with a pending offer. The next queue deadline is the offer expiry or two seconds later if no rider qualifies. Pending offers use capacity alongside active assignments. The worker tries unoffered candidates first after expiry and rotates by oldest attempt when all have been tried.

SQLite BEGIN IMMEDIATE serializes writes before any read of eligibility, status or capacity. A partial unique index permits one pending or accepted offer per order. Acceptance checks ownership, online state, deadline and reserved load under the same write transaction, then updates only an unassigned READY row and deletes its queue job. Losing or late accepts get 409 even when the worker has not yet reaped the offer. Delivery and cancellation remove the order from active load. Committed jobs survive restarts. One database file on one persistent host is essential.

**Location and scale.** A ping overwrites the current point, updates the R*Tree in the same transaction and uses server receipt time. Storage for locations scales with riders, not with the number of pings. A bounding box narrows candidates before exact distance checks. At 60 seconds without a ping a rider is excluded from dispatch. An assigned rider who goes silent stays assigned and tracking marks the last location stale. For 100 riders at five-second intervals the average is 20 writes/s. Dense candidate sets, a single writer and per-subscriber polling are scaling limits. Before multi-host deployment migrate locking and storage together to a shared transactional database with geospatial indexing and use push fan-out for subscriptions.

**Tracking.** Use a streaming HTTP client capable of sending Authorization, e.g. `curl -N -H "Authorization: Bearer $TOKEN" "$BASE/api/orders/$ID/track"`. Each data frame is a JSON snapshot with status, rider_id, rider_location, rider_online, eta_seconds and changes. Initial connection returns history. Further frames include intervening status events and the latest location, polled every 500 ms. A repeated READY event can represent assignment. Reconnect for a fresh snapshot and deduplicate changes by seq. Heartbeats arrive every 15 seconds. The stream ends on terminal state or token expiry.

**Batching and ETA.** Two assigned orders at the same restaurant and stage with drop-offs within 2 km can share a pickup. The route visits the nearer drop first. The planner recomputes from current state and supplies the ETA path. Distance includes a 1.25 road factor at 5 m/s, 75 seconds per pickup and 30 seconds per preceding delivery. ETA is null before assignment or while offline, and zero after delivery. This is a heuristic with no live traffic feed. Dispatch prioritizes nearest eligible riders and does not implement surge pricing.

**Support.** A small local multinomial Naive Bayes model selects tracking or delay wording. The handler calls get_tracking and classify_delay against one authorized database snapshot. Templates render only returned facts. The response includes the tools used, order snapshot and a machine-readable delay_reason for operations. Long preparation, pickup and transit mean more than 20, 10 and 30 minutes in the respective stage. These are operational signals, not proof of causes such as weather or traffic. The model covers two English intents and defaults to tracking for unknown vocabulary.
