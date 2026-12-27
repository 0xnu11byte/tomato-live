# Tomato Live

**Order dispatch and real-time delivery tracking for a single-city food delivery service**

<p align="left">
  <a href="https://tomato-live-api-accio-ten.vercel.app/docs">
    <img src="https://img.shields.io/badge/Swagger_UI-Explore_API-009688?logo=swagger&logoColor=white" alt="Swagger UI">
  </a>
  <a href="https://tomato-live-api-accio-ten.vercel.app/openapi.json">
    <img src="https://img.shields.io/badge/OpenAPI-View_JSON-2563EB?logo=openapiinitiative&logoColor=white" alt="OpenAPI">
  </a>
  <a href="https://tomato-live-api-accio-ten.vercel.app/health">
    <img src="https://img.shields.io/badge/Service-Health_Check-16A34A?logo=statuspage&logoColor=white" alt="Health Check">
  </a>
</p>

**API base URL** · [https://tomato-live-api-accio-ten.vercel.app](https://tomato-live-api-accio-ten.vercel.app)

Tomato Live accepts orders, verifies mock payments and offers ready orders to nearby riders. Customers can follow their rider over Server-Sent Events (SSE) and request an explanation of the current delivery stage. Restaurants, riders and customers use the same API with role-specific permissions.

[Run locally](#run-locally) · [API reference](#api-reference) · [Architecture](ARCHITECTURE.md) · [Tests](#testing-and-results) · [Deployment guide](DEPLOY.md)

## Explore the hosted API

1. Open the [health check](https://tomato-live-api-accio-ten.vercel.app/health). A healthy service returns `{"ok":true}`. The first request may take longer if the Render instance has been idle.
2. In [Swagger UI](https://tomato-live-api-accio-ten.vercel.app/docs), expand **POST /api/eval/actors** and select **Try it out**. With evaluation mode enabled, execute the sample request below.
3. Copy a customer token into **Authorize**. Swagger adds the bearer prefix. Use the restaurant ID from the same response to create an order with a unique `Idempotency-Key` header.
4. Read the order with **GET /api/orders/{oid}**. To exercise payment signing, rider acceptance and live tracking automatically, use the [smoke test](#testing-and-results) against a clean local instance.

```json
{
  "riders": 2,
  "restaurants": 1,
  "customers": 1,
  "near": { "lat": 12.97, "lng": 77.59 },
  "rider_capacity": 2
}
```

> [!NOTE]
> The hosted service is an evaluation environment. Use synthetic data only. A free Render instance can sleep, and a restart can erase data stored on its temporary filesystem.

## Run locally

Use Python 3.12 with SQLite R*Tree support. Run the commands from the repository root. The local configuration requires no external database, message broker or model API key.

### Windows Command Prompt

```bat
py -3.12 -m venv .venv
.venv\Scripts\activate
python -m pip install -r requirements.txt
for /f %i in ('python -c "import secrets; print(secrets.token_hex(32))"') do set "JWT_SECRET=%i"
set "WEBHOOK_SECRET=whsec_aiopen_r2_test"
set "ENABLE_EVAL=1"
python -m uvicorn tomato.main:app --host 127.0.0.1 --port 8000
```

### Linux, macOS or WSL

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
sh local.sh
```

Open [local Swagger UI](http://127.0.0.1:8000/docs). The shell script enables evaluation mode and generates a JWT signing key unless one is already set. To retain tokens across restarts, supply the same private `JWT_SECRET` each time. Run `python -m tomato.auth` in a shell with that key to issue an administrator token.

## Architecture

Vercel forwards public requests to a FastAPI service on Render. The API and dispatch worker run in one process. Both use the same SQLite database in write-ahead logging mode.

```mermaid
flowchart TD
    Clients["Customer, restaurant and rider clients"] --> Gateway["Vercel gateway"]
    Gateway --> API["FastAPI on Render"]
    API -->|Orders and payments| DB[("SQLite WAL")]
    API -->|Location updates| Geo["R*Tree spatial index"]
    DB -->|Due jobs| Worker["Dispatch worker"]
    Worker -->|Nearby riders| Geo
    Worker -->|Reserve offers| DB
    DB -->|Order and rider snapshots| SSE["SSE tracking"]
    SSE -->|Stream through gateway| Clients
```

### Dispatch guarantees

| Scenario | Behavior |
|---|---|
| A restaurant marks an order ready | The status change and queue insertion commit together. The worker polls every 150 ms when idle. |
| Several riders qualify | The worker filters by radius, freshness and available slots, then ranks candidates by great-circle distance. |
| Two requests compete for one order | A partial unique index limits each order to one pending or accepted offer. A conditional update assigns only an unassigned READY order. |
| Several orders compete for one rider | The worker counts both active deliveries and unexpired pending offers against capacity. SQLite serializes writes with `BEGIN IMMEDIATE`. |
| A rider accepts after 30 seconds | The API checks the deadline inside the transaction and returns `409` even if the worker has not processed expiry. The worker prioritizes riders who have not yet received the offer. |
| No rider qualifies | The queue schedules another attempt in two seconds. Committed jobs survive process restarts when the database file persists. |

## API reference

Use JSON and `Authorization: Bearer <token>` for authenticated requests. Tokens expire after 24 hours. The evaluation endpoint returns separate arrays for riders, restaurants and customers. Each actor receives an ID and token. Riders also receive a capacity.

| Endpoint | Caller and request |
|---|---|
| POST /api/eval/actors | Public when `ENABLE_EVAL=1`. Creates synthetic actors at the requested coordinates |
| POST /api/orders | Customer, Idempotency-Key header, `{"restaurant_id":"...","total":500,"delivery_location":{"lat":12.99,"lng":77.61}}` |
| POST /api/payments/webhook | Mock provider with X-Signature. See below |
| POST /api/orders/{oid}/status | Owning restaurant, assigned rider or authorized customer, e.g. `{"status":"ACCEPTED"}` |
| GET /api/orders/{oid} | Owning customer, restaurant, assigned rider or admin |
| POST /api/riders/{rid}/location | Same rider, `{"lat":12.9716,"lng":77.5946}` |
| GET /api/riders/{rid}/offers | Same rider, returns offers containing offer_id, order_id and expires (Unix seconds) |
| POST /api/riders/{rid}/offers/{offer_id}/accept | Offered rider, empty body |
| GET /api/riders/{rid}/route | Same rider, suggested pickup and delivery stops |
| GET /api/orders/{oid}/track | Owning customer or admin, text/event-stream |
| POST /api/support/ask | Owning customer or admin, `{"order_id":"...","question":"Why is it late?"}` |
| POST /api/admin/actors | Admin, `{"role":"rider","near":{"lat":12.97,"lng":77.59},"capacity":2}` |
| GET /health | Database and dispatch task check |

### Order creation and payment

Amounts are positive integers in minor currency units. A customer may send items such as `[{"name":"Soup","quantity":2,"price":250}]` instead of total. When both are supplied they must agree. Missing delivery_location defaults to the customer's registered point. Creation returns 201. The same customer and key return the existing order's current snapshot. Changed payload with the same key returns 409. The mock checkout trusts submitted pricing. A production checkout must use a merchant catalog.

Sign the exact bytes of `{"id":"evt-1","type":"payment.succeeded","data":{"order_id":"...","amount":500}}`. The X-Signature value is `t=<unix seconds>,v1=<hex digest>`. Compute HMAC-SHA256 over the ASCII timestamp, one period and the unmodified body with WEBHOOK_SECRET. See [the signing example](simulate.py). The server checks freshness within five minutes and compares signatures in constant time. A unique event ID and a unique payment per order prevent double credit. Valid payment marks paid=true and keeps PLACED until restaurant acceptance. Replays return 409.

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

## Tracking and support

### Rider location and storage

A ping overwrites the current point, updates the R*Tree in the same transaction and uses server receipt time. Storage for locations scales with riders, not with the number of pings. A bounding box narrows candidates before exact distance checks. At 60 seconds without a ping a rider is excluded from dispatch. An assigned rider who goes silent stays assigned and tracking marks the last location stale. For 100 riders at five-second intervals the average is 20 writes/s. Dense candidate sets, a single writer and per-subscriber polling are scaling limits. Before multi-host deployment migrate locking and storage together to a shared transactional database with geospatial indexing and use push fan-out for subscriptions.

### Live tracking

Use a streaming HTTP client capable of sending Authorization, e.g. `curl -N -H "Authorization: Bearer $TOKEN" "$BASE/api/orders/$ID/track"`. Each data frame is a JSON snapshot with status, rider_id, rider_location, rider_online, eta_seconds and changes. Initial connection returns history. Further frames include intervening status events and the latest location, polled every 500 ms. A repeated READY event can represent assignment. Reconnect for a fresh snapshot and deduplicate changes by seq. Heartbeats arrive every 15 seconds. The stream ends on terminal state or token expiry.

### Route batching and ETA

Two assigned orders at the same restaurant and stage with drop-offs within 2 km can share a pickup. The route visits the nearer drop first. The planner recomputes from current state and supplies the ETA path. Distance includes a 1.25 road factor at 5 m/s, 75 seconds per pickup and 30 seconds per preceding delivery. ETA is null before assignment or while offline, and zero after delivery. This is a heuristic with no live traffic feed. Dispatch prioritizes nearest eligible riders and does not implement surge pricing.

### Customer support

A small local multinomial Naive Bayes model selects tracking or delay wording. The handler calls get_tracking and classify_delay against one authorized database snapshot. Templates render only returned facts. The response includes the tools used, order snapshot and a machine-readable delay_reason for operations. Long preparation, pickup and transit mean more than 20, 10 and 30 minutes in the respective stage. These signals describe observed delays. The service cannot infer weather or traffic conditions. The model covers two English intents and defaults to tracking for unknown vocabulary.

## Testing and results

A local run completed **300 deliveries in 28.47 seconds** with 100 moving riders, 300 unique assignments and a maximum observed rider load of two. The simulator submitted two concurrent acceptance requests per offer and used accelerated deliveries. All six integration tests passed. Hosted performance depends on available resources.

Run the integration suite from the repository root with the virtual environment activated.

```sh
python -m unittest -v
```

For end-to-end tests, start a clean local service and open a second terminal with the same virtual environment activated. Run each scenario separately. Wait at least 60 seconds between scenarios so previous riders go offline.

| Command | Coverage |
|---|---|
| `python smoke.py --expire` | Signed payment, real offer expiry, reassignment, live SSE, ETA changes, support and delivery |
| `python simulate.py` | 200 orders, 100 riders and five-second location updates |
| `python simulate.py --orders 300 --race --timeout 120` | Concurrent acceptance, assignment uniqueness and rider capacity under load |
| `sh benchmark.sh` | Runs the 300-order scenario on an isolated server on port 8091. Requires a POSIX shell and curl |

The smoke test and simulator default to `http://127.0.0.1:8000`. They accept `--url` for an isolated remote environment. Both create test records. Use an isolated database to prevent unrelated riders from receiving test offers.

## Deployment and configuration

The [deployment guide](DEPLOY.md) covers Docker, Render and Vercel. Deploy the repository root to Render and select `gateway` as the Vercel root directory. Configure the origin in [gateway/vercel.json](gateway/vercel.json). Keep all signing keys on the backend.

| Variable | Purpose |
|---|---|
| `JWT_SECRET` | Private signing key of at least 32 characters. Generate a random value for each environment. |
| `WEBHOOK_SECRET` | Shared secret for mock payment signatures. The published evaluation value is for testing only. |
| `ENABLE_EVAL` | Set to `1` to enable the public actor factory. Disable it outside evaluation. |
| `DB_PATH` | SQLite file path. Defaults to `tomato.db` locally and `/var/data/tomato.db` in Docker. |
| `RADIUS_METERS` | Rider search radius in meters. Defaults to `5000`. |

For persistent operation, use one always-on backend instance with a writable volume mounted at `/var/data`. Separate SQLite files on multiple instances would allow conflicting assignments. Before scaling across hosts, move the queue, order state and capacity checks into a shared transactional store.
