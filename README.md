# Tomato Delivery API

[Live API](https://tomato-backend-rvaj.onrender.com/) · [Swagger UI](https://tomato-backend-rvaj.onrender.com/docs) · [OpenAPI JSON](https://tomato-backend-rvaj.onrender.com/openapi.json) · [Health check](https://tomato-backend-rvaj.onrender.com/health)

Tomato handles food orders, verifies signed payments, assigns nearby riders and streams delivery updates to customers. FastAPI serves the HTTP endpoints and runs asynchronous dispatch workers. PostgreSQL stores the queue and order state, and PostGIS supports nearby-rider searches.

## Deployed benchmark

**The deployed API completed 300 deliveries with 100 simulated riders in 72.17 seconds.** The project simulator recorded zero double assignments and zero capacity violations. The run finished 47.83 seconds before the 120-second deadline.

| Metric | Render run · v3.0 |
|---|---:|
| Orders created / paid and ready | 300 / 300 |
| Orders assigned / delivered | 300 / 300 |
| Riders / capacity per rider | 100 / 2 |
| All orders reached READY | 60.8 s |
| All deliveries completed | 72.17 s |
| Double assignments / capacity violations observed | 0 / 0 |
| Connection retries / expired offers / unrelated offers observed | 0 / 0 / 0 |

The timer includes actor creation, signed payment requests, restaurant actions, rider activity and delivery. These figures come from one run of this repository's HTTP simulator against Render. The organizer's simulator may use different request patterns. This run does not establish sustained daily throughput or measure SSE and Gemini performance.

<details>
<summary>Progress and request latency from the deployed run</summary>

| Elapsed | Created | Ready | Assigned | Delivered |
|---:|---:|---:|---:|---:|
| 13.7 s | 40 | 20 | 0 | 0 |
| 23.7 s | 92 | 79 | 24 | 7 |
| 33.7 s | 155 | 140 | 73 | 46 |
| 43.7 s | 212 | 199 | 132 | 100 |
| 53.7 s | 269 | 258 | 188 | 162 |
| 60.8 s | 300 | 300 | 230 | 201 |
| 63.7 s | 300 | 300 | 260 | 227 |
| 72.17 s | 300 | 300 | 300 | 300 |

The simulator measures client-side request duration. The 95th percentile (p95) is the time by which 95% of requests in that category completed. Actor setup was a single request. These measurements do not directly measure the time between READY and the first offer.

| Selected operation | p95 (ms) |
|---|---:|
| Create evaluation actors | 3,281 |
| Create order | 2,859 |
| Verify payment | 1,265 |
| Restaurant accepts | 1,844 |
| Restaurant marks ready | 1,250 |
| Send rider location | 1,985 |
| List offers | 2,125 |
| Accept offer | 1,171 |

</details>

## Reproduce the run

Use Python 3.11 or later. From the repository root, install dependencies in a virtual environment. The following commands use Windows PowerShell.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
```

For an authorized evaluation run, check that the service is available and reports version `3.0` and database `postgresql`. The simulator writes test data to the target database.

```powershell
$base = "https://tomato-backend-rvaj.onrender.com"
Invoke-RestMethod "$base/health"
python scripts/simulator.py --url $base --orders 300 --riders 100 --timeout 120 --lat 17.85 --lng 78.5
```

The simulator schedules GPS pings every five seconds, limits concurrent offer polls to seven, and waits two seconds after pickup before requesting delivery. It checks for conflicting assignments and capacity violations. It reports progress every ten seconds and exits with a failure if the deadline expires or an invariant fails.

Run one simulator at a time. Wait at least 60 seconds for previous riders to go offline between runs. Unfinished orders can still compete for riders. A disposable database or a separate test area outside the dispatch radius avoids this interference.

## Run locally

After installing dependencies, create a local configuration if one does not already exist.

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
python -m uvicorn app.main:app --reload
```

Open [local Swagger UI](http://127.0.0.1:8000/docs). SQLite creates `tomato.db` automatically and uses Haversine distances for local testing. To run the PostgreSQL path, set `DATABASE_URL` to a PostgreSQL connection string and restart the service. Keep credentials and local databases out of Git.

## HTTP API

Protected routes require `Authorization: Bearer <token>`. In Swagger, paste only the JWT into **Authorize**. Switch tokens when switching roles. Errors use a shared JSON format, for example `{"error":{"code":"PAYMENT_REQUIRED","message":"Order must be paid first"}}`. Validation errors also include field details.

| Method | Path | Access and behavior |
|---|---|---|
| POST | `/api/eval/actors` | Evaluation flag required. Creates test actors and returns JWTs. |
| POST | `/api/auth/register` | Register a customer, restaurant or rider. |
| POST | `/api/auth/login` | Exchange credentials for a JWT. |
| POST | `/api/orders` | Customer. Requires an `Idempotency-Key` header. |
| GET | `/api/orders/:id` | Order participant or admin. Includes `id`, `status` and `total`. |
| POST | `/api/orders/:id/status` | Role and current state determine allowed transitions. |
| POST | `/api/payments/webhook` | Requires a valid `X-Signature` over the raw request body. |
| POST | `/api/riders/:id/location` | Same rider. Updates the latest GPS point. |
| GET | `/api/riders/:id/offers` | Same rider. Lists pending, unexpired offers. |
| POST | `/api/riders/:id/offers/:offerId/accept` | Same rider. Accepts an offer atomically. |
| GET | `/api/orders/:id/track` | Order participant or admin. Streams SSE updates. |
| POST | `/api/support/ask` | Order participant or admin. Returns order facts and delay classification. |
| GET | `/health` | Checks database connectivity and reports version and database type. |

Public registration excludes admins. To create an admin against the configured database, run `python -m scripts.create_admin admin@example.com`.

## Try one delivery

### 1. Create test accounts

Send the following to `POST /api/eval/actors` with evaluation mode enabled.

```json
{"riders":2,"restaurants":1,"customers":1,"near":{"lat":17.4,"lng":78.5},"rider_capacity":2}
```

The response contains `riders`, `restaurants` and `customers`. Each entry contains an ID and a token. Rider entries also include capacity.

### 2. Create and pay for an order

Authorize as the customer. Send `POST /api/orders` with `Idempotency-Key: demo-order-001` and the restaurant ID from step 1.

```json
{
  "restaurant_id": "RESTAURANT_ID",
  "items": [
    {"name": "Chicken Biryani", "quantity": 2, "price": 250},
    {"name": "Coke", "quantity": 1, "price": 50}
  ],
  "total": 550,
  "pickup": {"lat": 17.4, "lng": 78.5},
  "dropoff": {"lat": 17.41, "lng": 78.51}
}
```

The server returns `201` for a new order. Repeating the same request and customer key returns `200` with the original ID. Changing the payload while reusing the key returns `409`. For priced items, the supplied total must equal the sum of quantity times price. Omitting the total lets the server calculate it.

Set `$base` to the deployment used to create the order. For local testing, use `http://127.0.0.1:8000`. Replace `ORDER_ID` with the new order ID.

```powershell
python scripts/sign_payment.py ORDER_ID 550 --url $base
```

The mock provider sends `{"id":"EVENT_ID","type":"payment.succeeded","data":{"order_id":"ORDER_ID","amount":550}}`. The header is `X-Signature: t=<unix-seconds>,v1=<hex-digest>`. The digest is HMAC-SHA256 over the timestamp, a period and the exact raw body bytes. The server checks the signature, five-minute timestamp window, amount and event ID. Replayed events return `409` without recording a second payment. Successful payment sets `payment_status` to `PAID`. The order stays `PLACED` until restaurant acceptance.

### 3. Dispatch and accept

1. Authorize as the order's restaurant. Post `{"status":"ACCEPTED"}` and then `{"status":"READY"}` to the order status endpoint.
2. Authorize as a nearby rider. Send `{"lat":17.4001,"lng":78.5001}` to that rider's location endpoint. Keep sending pings every five seconds.
3. Check the riders' offers using each rider's own token. A pending offer contains `offer_id` and `order_id`. The chosen rider has 30 seconds to accept using the offer acceptance endpoint.
4. The assigned rider posts `{"status":"PICKED_UP"}`. Keep the order active for the tracking check.

### 4. Verify live tracking and ETA

Open a terminal with the customer token and order ID substituted below. Keep the stream open.

```powershell
curl.exe -N -H "Authorization: Bearer CUSTOMER_TOKEN" "$base/api/orders/ORDER_ID/track"
```

As the assigned rider, send successive GPS pings at `17.403, 78.503`, `17.406, 78.506` and `17.409, 78.509`. Each point moves closer to the example drop-off. Check that `rider_location` changes, `rider_online` is true and `eta_seconds` decreases. Finish with `{"status":"DELIVERED"}`. Expect a final event with ETA zero and a closed stream.

The server emits an initial snapshot and polls for changes every second. It sends a heartbeat comment every 15 seconds. Reconnecting returns the latest snapshot. ETA uses straight-line distance multiplied by 1.25, an assumed speed of 25 km/h and a two-minute pickup allowance before pickup. A missing or stale rider location leaves the active delivery ETA unavailable.

### 5. Ask support

Send this request as the customer to `POST /api/support/ask`.

```json
{"order_id":"ORDER_ID","question":"Where is my order? Why is it late?"}
```

The server verifies access to the order. In `gemini_tool_call` mode, Gemini requests `get_order_status`. The server validates the requested ID and builds the answer from authorized database facts. In `local_grounded` mode, the server uses the same lookup directly when the model is unavailable. The response includes `status`, `eta_seconds`, `delay_reason` and `tool_calls`. Delay labels describe the observed delivery stage. They do not establish causes such as traffic.

## Architecture and concurrency

```mermaid
flowchart LR
    Client[Customer, restaurant, rider] --> API[FastAPI and JWT]
    API --> DB[(PostgreSQL and PostGIS)]
    DB --> Queue[Durable dispatch_jobs table]
    Queue --> Worker[Async dispatch workers]
    Worker --> DB
    DB --> SSE[SSE tracking]
    SSE --> Client
    API --> Tool[Authorized support tool]
    Tool --> DB
```

The normal state sequence is `PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED`. The customer, restaurant or admin can cancel before pickup. Cancellation releases capacity. The mock payment system does not issue refunds.

| Concern | Implementation |
|---|---|
| Durable dispatch | The READY transition and queue insertion commit together. Background workers resume due jobs after restart. The HTTP handler never chooses a rider. |
| Duplicate orders | A unique customer/key pair and request hash distinguish a retry from a conflicting payload. |
| Parallel workers | Workers claim orders with `FOR UPDATE SKIP LOCKED`. Partial unique indexes allow at most one pending offer and one accepted offer per order. |
| Rider capacity | Dispatch and acceptance lock the order first and the rider second. Active assignments and live reservations count toward capacity. Acceptance converts a reservation into an assignment. |
| Late acceptance | The server checks the clock after acquiring locks. An expired offer returns `409`. The worker prefers an untried nearby rider and can retry previous candidates after a cooldown. |
| Location writes | A separate table holds one latest point per rider. UPSERT avoids unbounded GPS history. At 100 riders pinging every five seconds, the expected rate is 20 writes per second. |
| Nearest rider | PostGIS uses a GiST index with `ST_DWithin` for radius filtering and `ST_Distance` for ranking. Riders silent for 60 seconds are excluded. |
| Network overhead | Bulk actor inserts and PostgreSQL functions reduce database round trips. JWTs are validated on every request. Cached actor details can take up to 30 seconds to reflect role changes. |

### Source map

| Files | Responsibility |
|---|---|
| `app/main.py`, `app/models.py`, `app/errors.py` | Routes, request validation and error responses |
| `app/auth.py`, `app/config.py` | JWTs, roles, password hashing and environment settings |
| `app/db.py`, `app/orders.py`, `app/payments.py` | Schema, connection pool, state machine, idempotency and webhook verification |
| `app/dispatch.py`, `app/pg_dispatch.py` | Worker lifecycle, spatial search, locks and timed offers |
| `app/pg_actions.py` | PostgreSQL order creation, payment, status transitions and offer acceptance |
| `app/tracking.py`, `app/support.py` | SSE, ETA, tool calls and delay classification |
| `tests/test_api.py`, `scripts/simulator.py` | Integration tests and concurrent HTTP simulation |

## Integration tests and local measurements

Run the test suite from the repository root. It uses a temporary SQLite database by default.

```powershell
python -m pytest -q
```

**Use a disposable database for PostgreSQL tests.** The suite clears application tables in `TEST_DATABASE_URL`. Never point that variable at the deployed database.

Seven integration tests passed on each of SQLite and local PostgreSQL 16. Coverage includes concurrent idempotency, payment replay, duplicate READY requests, late acceptance, capacity, unauthorized access, SSE updates and a mocked Gemini call.

| Local PostgreSQL run | Delivered | Time |
|---|---:|---:|
| 100 riders, standard local run | 300/300 | 12.37 s |
| Added 150 ms per database adapter execution and 120 ms per HTTP request | 300/300 | 39.08 s |

Both local runs used four workers and the Haversine fallback because the test server lacked PostGIS. Neither run recorded a double assignment or capacity violation. An external harness added the artificial delays. A separate one-second timeout test confirmed that the simulator stops at its deadline.

## Deploy on Render with Neon

Use the repository root as the working directory. Configure the build command as `pip install -r requirements.txt` and the start command as `uvicorn app.main:app --host 0.0.0.0 --port $PORT`. Select a region near the database. The database role needs permission to enable PostGIS and create tables, indexes and functions.

| Environment variable | Deployment setting |
|---|---|
| `DATABASE_URL` | Private Neon PostgreSQL connection string with TLS |
| `JWT_SECRET` | Strong, randomly generated signing secret |
| `EVAL_ENABLED` | `true` during evaluation |
| `PAYMENT_WEBHOOK_SECRET` | `whsec_aiopen_r2_test` for the assessment's mock provider only |
| `POSTGIS_ENABLED` | `true` |
| `DISPATCH_RADIUS_KM` | `15` |
| `DISPATCH_WORKERS` | `4` for the benchmark configuration |
| `GEMINI_API_KEY` | Private key for live model calls |
| `GEMINI_MODEL` | Function-calling model enabled for the account |

Verify `/health` and `/docs` after deployment. Free hosting can introduce cold starts. Disable evaluation account creation and replace the published mock webhook secret after assessment. Production use would also require verified rider and restaurant onboarding, trusted menu prices and a more scalable event fanout mechanism for many concurrent SSE subscribers.
