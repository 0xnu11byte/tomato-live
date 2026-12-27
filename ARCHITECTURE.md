# Tomato Live architecture

[![Open Swagger UI](https://img.shields.io/badge/Swagger_UI-Explore_API-087F5B?style=for-the-badge&logo=swagger&logoColor=white)](https://tomato-live-api-accio-ten.vercel.app/docs)
[![View OpenAPI schema](https://img.shields.io/badge/OpenAPI-View_JSON-2455A4?style=for-the-badge)](https://tomato-live-api-accio-ten.vercel.app/openapi.json)
[![Check service health](https://img.shields.io/badge/Service-Check_health-333942?style=for-the-badge)](https://tomato-live-api-accio-ten.vercel.app/health)

[Project overview](README.md) · [Deployment guide](DEPLOY.md)

Tomato Live coordinates restaurant preparation, payment, rider assignment and customer tracking for one city. Its central design decision is to keep orders, dispatch jobs and rider reservations in the same SQLite database. A single transaction can make an order ready and schedule its dispatch, so a crash between those operations cannot leave a committed ready order without a job.

## System boundaries

```mermaid
flowchart TD
    Clients["Customer, restaurant and rider clients"] --> Gateway["Vercel gateway"]
    Payments["Mock payment provider"] --> Gateway
    Gateway --> API["FastAPI on Render"]
    API -->|Orders and pings| DB[("SQLite in WAL mode")]
    API -->|Starts at application startup| Worker["Dispatch worker"]
    Worker -->|Claim jobs and reserve slots| DB
    DB -->|Read snapshots and events| Stream["SSE handler"]
    Stream -->|Stream through gateway| Clients
```

Vercel forwards requests to the Render origin. One Uvicorn process hosts the API, the streaming handler and an asynchronous worker. The worker runs database operations in a thread. The HTTP request that marks an order ready never searches for riders.

| Responsibility | Implementation |
|---|---|
| Application lifecycle, actor provisioning, rider API and health | [main.py](tomato/main.py) |
| JWT validation, role checks, rate limits and location writes | [auth.py](tomato/auth.py) |
| Order creation, transitions and payment verification | [orders.py](tomato/orders.py) |
| Transactions, schema, geographic distance and ETA | [store.py](tomato/store.py) |
| Queue processing, rider selection and acceptance | [dispatch.py](tomato/dispatch.py) |
| Route planning and live delivery updates | [routes.py](tomato/routes.py) and [tracking.py](tomato/tracking.py) |
| Support intent classification and authorized data retrieval | [support.py](tomato/support.py) |

## Order lifecycle

```mermaid
flowchart TD
    P["PLACED"] -->|Payment verified and restaurant accepts| A["ACCEPTED"]
    A -->|Restaurant marks ready| R["READY"]
    R -->|Assigned rider collects order| K["PICKED_UP"]
    K -->|Assigned rider completes delivery| D["DELIVERED"]
    P --> C["CANCELLED"]
    A --> C
    R -->|Restaurant or admin| C
```

Payment and assignment are separate from order status. A successful webhook sets `paid=true` while the order remains `PLACED`. Accepting an offer sets `rider_id` while the order remains `READY`. The customer can therefore distinguish food awaiting a rider from food awaiting pickup.

Customers may cancel while an order is placed or accepted. The restaurant may also cancel a ready order. Administrators can perform legal transitions. Cancellation closes outstanding offers and removes the queue entry in the same transaction. Pickup ends the cancellation window. Refunds are outside the mock payment flow.

### Idempotency and payment integrity

- **Order creation.** A unique key on `(customer_id, idem)` scopes retries to the customer. Repeating the same validated payload returns the current order snapshot. A different payload with the same key returns HTTP 409.
- **Webhook authentication.** The API verifies HMAC-SHA256 over the timestamp, a period and the original request bytes. It rejects timestamps more than five minutes from server time and uses constant-time signature comparison.
- **Payment recording.** The event ID and order ID are independently unique in `payments`. The amount must match the order total in minor units. The payment insert and paid flag commit together. Duplicate events return HTTP 409 without crediting the order again.

## Dispatch and concurrency

The queue stores one row per order. An index on `due` lets the worker select the earliest eligible job. When idle, it waits 150 ms between checks. A worker transaction removes the job, validates the order, expires any overdue offer and schedules the next action.

| Outcome | Next action |
|---|---|
| An eligible rider is available | Reserve a slot with a pending offer and schedule the job for its 30-second deadline. |
| No eligible rider is available | Retry in two seconds. |
| An offer expires | Prefer the nearest eligible rider who has not received the order. Once all have been tried, prefer the oldest previous attempt. |
| The rider accepts | Assign the order, mark the offer accepted, remove the job and record an event atomically. |
| The worker fails mid-transaction | Roll back the changes. The worker logs the error and retries after one second. |

### Why two riders cannot claim one order

SQLite `BEGIN IMMEDIATE` establishes the write transaction before checking eligibility. A partial unique index permits only one pending or accepted offer per order. Acceptance also checks the authenticated rider, deadline, location freshness and capacity before issuing this conditional update.

```sql
UPDATE orders
SET rider_id = ?, changed = ?
WHERE id = ? AND status = 'READY' AND rider_id IS NULL;
```

Exactly one row must change. Concurrent attempts serialize, so a repeated acceptance sees a closed offer and returns HTTP 409. If cancellation commits first, acceptance cannot restore the cancelled order.

### Why a rider cannot exceed capacity

**Reserved load** equals assigned orders in `READY` or `PICKED_UP` plus unexpired pending offers. The worker creates an offer only when this sum is below capacity. Acceptance converts an existing reservation into an assignment without consuming another slot.

For example, a rider with capacity two, one active delivery and one pending offer has no remaining slots. When the offer expires, its slot becomes available immediately. An acceptance at or after the deadline returns HTTP 409 even if the worker has yet to update the offer row. The server checks the time after obtaining the write transaction.

## Rider location and routing

Each location ping updates the current coordinates and server receipt time in `actors`, together with a point in the SQLite R*Tree table `geo`. A fleet of 100 riders sending one ping every five seconds averages 20 location writes per second. Storage for current positions grows with the fleet size, independently of ping history.

1. Search the spatial index using a bounding box around the restaurant. The default radius is 5 km.
2. Exclude riders whose last ping is at least 60 seconds old. Compute great-circle distance and discard points outside the radius.
3. Rank candidates by distance, then apply capacity and previous-offer checks. A rider who goes offline after assignment remains assigned. The customer sees a stale location and no live ETA.

The route planner can pair two orders from the same restaurant at the same stage when their destinations are within 2 km. It visits the nearer drop first. The ETA uses the remaining route, a distance multiplier of 1.25, a speed of 5 m/s, 75 seconds per pickup and 30 seconds per earlier delivery. It does not use traffic data.

## Tracking and customer support

The SSE handler verifies customer ownership or administrator access. It sends an initial snapshot and status history, then reads changes every 500 ms. Each update includes the latest rider position, online flag, ETA and intervening events. Rapid pings may collapse into a single position update. A heartbeat keeps idle streams active every 15 seconds.

The stream closes on delivery, cancellation or token expiry. Reconnecting returns the current snapshot and history. Clients can deduplicate status events by `seq`. Assignment produces another `READY` event, so clients should also inspect `rider_id`.

A local multinomial Naive Bayes classifier identifies tracking and delay questions. The support handler calls `get_tracking` and `classify_delay` in one authorized read transaction. Templates report the stored status and observable signals. A delay can indicate extended preparation, pickup or transit, but the service cannot infer an unobserved cause.

## Deployment limits and recovery

| Condition | Effect and response |
|---|---|
| Process restart with a persistent volume | Committed jobs remain in SQLite. The restarted worker processes overdue jobs. Clients reconnect to SSE. |
| Free instance sleeps or loses temporary storage | Dispatch pauses while asleep. Losing the database also loses orders, reservations and idempotency records. Use a persistent volume and an always-on instance when continuity matters. |
| High write contention | SQLite permits one writer at a time. Dense rider searches increase time inside the write transaction. Measure queue age and write latency before scaling. |
| Many simultaneous subscribers | Each stream polls independently. At 500 ms per poll, 1,000 streams generate roughly 2,000 snapshot reads per second. Shared event delivery would reduce repeated reads. |

Keep a single backend instance with one database file. Independent replicas with separate files cannot coordinate reservations. A future multi-host design should move order state, job claims and capacity reservations into a shared transactional database, then add geospatial indexing and event fan-out. Rate limits currently live in process memory and would also require shared coordination.

## Verification

Run these checks from the repository root after following the [local setup instructions](README.md#run-locally).

| Command | What it verifies |
|---|---|
| `python -m unittest -v` | Concurrent creation and acceptance, payment replay, ownership, cancellation, offline filtering, route batching and rate limits |
| `python smoke.py --expire` | A real 31-second wait, late acceptance rejection, reassignment and live SSE updates on a running test service |
| `sh benchmark.sh` | An isolated local run with 300 orders, 100 moving riders and competing acceptance requests |

Use a clean database for the smoke test. The [simulator](simulate.py) uses accelerated deliveries, so its completion time measures a synthetic workload rather than real delivery duration.
