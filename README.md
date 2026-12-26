# Tomato Delivery Backend

A modular Python/FastAPI delivery backend built for the Round 2 brief. PostgreSQL + PostGIS is the deployment database. SQLite is included so you can learn and test without any cloud account. No frontend or paid service is required for local development.

## 1. Run locally (Windows PowerShell)

Use Python 3.11+ for the simulator. Python 3.12 is recommended.

Open a terminal in the extracted project folder:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
python -m uvicorn app.main:app --reload
```

If PowerShell blocks activation, use `.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt` and `.\.venv\Scripts\python.exe -m uvicorn app.main:app --reload` instead.

Open **http://127.0.0.1:8000/docs** for Swagger. Health: http://127.0.0.1:8000/health. The first startup automatically creates tables and indexes. SQLite stores data in `tomato.db`. Never commit your `.env` or database.

## 2. API contract

All protected routes use `Authorization: Bearer <token>`. JSON errors are always `{"error":{"code":"...","message":"..."}}`, with validation details when relevant.

| Method and route | Authentication | Purpose |
|---|---|---|
| POST /api/eval/actors | Enabled with EVAL_ENABLED | Exact evaluation actor hook |
| POST /api/auth/register | Public | Customer, rider or restaurant registration |
| POST /api/auth/login | Public | Returns JWT |
| POST /api/orders | Customer | Requires Idempotency-Key |
| GET /api/orders/:id | Owner/participant/admin | Full order |
| POST /api/orders/:id/status | Authorized role | Legal status changes |
| POST /api/payments/webhook | Signed raw body | Record successful payment |
| POST /api/riders/:id/location | Same rider | GPS ping |
| GET /api/riders/:id/offers | Same rider | Pending unexpired offers |
| POST /api/riders/:id/offers/:offerId/accept | Same rider | Atomic acceptance |
| GET /api/orders/:id/track | Participant/admin | SSE snapshots |
| POST /api/support/ask | Participant/admin | Grounded support |
| GET /health | Public | Database health |

Create an admin locally using `python -m scripts.create_admin admin@example.com`. Public registration never creates admins. For a real production deployment, restaurant/rider onboarding must be verified rather than open.

### Manual walkthrough in Swagger

1. Call the eval hook with:
   ```json
   {"riders":2,"restaurants":1,"customers":1,"near":{"lat":17.4,"lng":78.5},"rider_capacity":2}
   ```
   Tokens are real JWTs. In Swagger use **Authorize** with the relevant actor's token (paste token only). Change tokens when switching roles.
2. Authorize customer; create order with Idempotency-Key `order-demo-01` and:
   ```json
   {"restaurant_id":"<restaurant id>","items":[{"name":"Rice","quantity":2,"price":50}],"pickup":{"lat":17.4,"lng":78.5},"dropoff":{"lat":17.41,"lng":78.51}}
   ```
   Total is calculated from item prices; alternatively pass a positive `total` without items for mock orders. The pickup/dropoff fields are optional when actor coordinates exist (eval actors have them). Supported aliases include `pickup_location`, `delivery_location`, `dropoff_location`, flat pickup_lat/pickup_lng and delivery_lat/delivery_lng, and item qty/unit_price.
3. Sign the payment using the script below. A restaurant cannot accept an unpaid order.
4. Authorize restaurant; POST status `{"status":"ACCEPTED"}` then `{"status":"READY"}`.
5. Authorize each rider and send `{"lat":17.4,"lng":78.5}` to their location endpoint. Pings must arrive within 60 seconds. Poll their offers endpoint. The queue creates an offer within seconds.
6. Use the offered rider's token and accept its offer_id. Only one rider may win.
7. Rider sets status PICKED_UP then DELIVERED; customer can read the current status and support answer.
8. To see live tracking in a terminal while an order is active:
   ```powershell
   curl.exe -N -H "Authorization: Bearer CUSTOMER_TOKEN" http://127.0.0.1:8000/api/orders/ORDER_ID/track
   ```
   SSE emits a JSON snapshot in each `data:` event, including status, rider_location, rider_online, eta_seconds and eta_minutes. The initial snapshot is immediate; changes appear within roughly one second. It sends a comment heartbeat every 15 seconds and closes after terminal state. Reconnect for latest data.

### Signed mock payment

Run this from the project directory:

```powershell
python scripts/sign_payment.py ORDER_ID 100
```

The script sends the exact webhook contract with a new UUID event ID, current Unix timestamp, and HMAC-SHA256 of `timestamp.raw_body`. Use the secret configured in the API. The test secret is `whsec_aiopen_r2_test`. The webhook has no JWT because the signature is its authentication. Invalid signatures, stale timestamps, wrong amounts and replayed event IDs are rejected. A paid order stays PLACED until the restaurant accepts.

### Support

```json
{"order_id":"<order id>","question":"Where is my order? Why is it late?"}
```

Set GEMINI_API_KEY in .env to activate Gemini function calling (use a model available in your account's free tier, configurable with GEMINI_MODEL). The model asks for get_order_status; the server validates the order ID and invokes the authorized tool. The final response is rendered from the actual tool output rather than generated facts. If there is no key, the API calls the same tool directly and returns a deterministic response, with mode local_grounded. That fallback is not an LLM. Gemini errors/quota failures also fall back safely. Each response contains the real state, ETA, tool_calls and a machine-readable delay_reason for ops.

## 3. Architecture and source map

```mermaid
flowchart LR
    Client[Customer / Rider / Restaurant] --> API[FastAPI + JWT]
    API --> PG[(Postgres + PostGIS)]
    API --> Q[(Dispatch jobs table)]
    Q --> Worker[Async dispatch worker]
    Worker --> PG
    PG --> SSE[SSE gateway]
    SSE --> Client
    API --> AI[Support tool + optional Gemini]
    AI --> PG
```

- app/main.py: HTTP routes and worker lifecycle.
- app/models.py: Pydantic request models.
- app/auth.py: JWT and role checks, scrypt password hashing.
- app/db.py: database adapter, connection pool, tables and indexes.
- app/orders.py: idempotency, state machine and queue outbox.
- app/dispatch.py: location UPSERT, dispatch worker lifecycle, timed offers and acceptance.
- app/pg_dispatch.py: PostgreSQL function for atomic dispatch in one database call.
- app/payments.py: HMAC verification and transactional replay protection.
- app/tracking.py: real-time SSE and approximate ETA.
- app/support.py: authorized tool calling and delay classification.
- tests/test_api.py: integration and race tests.
- scripts/simulator.py: concurrent load simulator.

## 4. State, consistency and scaling

PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED. Customer/restaurant/admin can cancel before pickup. Only the restaurant/admin can accept and mark ready, and only after payment. Only the assigned rider/admin can mark picked up and delivered. No refund system is specified; cancellation of a paid order does not automatically refund it.

The READY update and durable dispatch_jobs insert are in the same transaction (transactional outbox). The HTTP handler never selects a rider. Asyncio workers (configurable; four recommended during evaluation) use thread-backed database sessions. On PostgreSQL, each worker calls tomato_dispatch_one, a PL/pgSQL function that claims orders using FOR UPDATE SKIP LOCKED and performs spatial filtering, offer expiration and reservation in one database-side transaction. SQLite retains the Python transaction path. One job per order and a partial unique index permit only one PENDING offer per order. Each worker locks the order then the rider and recounts active assignments and unexpired reserved offers. An accept locks in the same order, rechecks both the expiry and capacity, then changes the offer and order in one transaction. If an accept reaches the lock after expiry it fails with HTTP 409. The worker expires the offer and prefers the next untried nearby rider, then may retry previously attempted riders after a cooldown. Pending offers reserve capacity as well as accepted orders. DELIVERED or CANCELLED releases it.

The location table stores only the latest GPS point (one row per rider), separate from actor rows so frequent pings don't lock the assignment row. PostgreSQL uses a GiST geography index and ST_DWithin radius filtering, then ranks by ST_Distance. The default radius is 15 km, configurable. Any rider whose last_seen is at least 60 seconds old is offline. No scheduled deletion is needed. SQLite uses Haversine scans only for local learning/testing. Keep POSTGIS_ENABLED=true on deployment. Connection pooling limits open database connections. Bulk actor inserts and RETURNING clauses reduce round trips; actor lookups are cached for up to 30 seconds while JWT validation happens on every request. Role changes/deletions may take up to 30 seconds to be reflected in this cache. At 100 riders and 5-second pings the location ingestion rate is about 20 writes/second. Real 50,000 orders/day capacity is a design goal, not a guarantee from local tests; benchmark the cloud setup.

SSE polls authorized snapshots once per second and emits changes, so clients see new rider locations and legal status transitions. ETA uses straight-line distance × 1.25 / 25 km/h, plus pickup allowance before pickup. No actual road routing or traffic provider is required; ETA is explicitly approximate. A route or last-known location is never fabricated. For large-scale tracking, shared pub/sub fanout would avoid per-subscriber polling.

## 5. Test

```powershell
python -m pytest -q
python scripts/simulator.py --orders 200 --riders 100
python scripts/simulator.py --orders 300 --riders 100 --timeout 120
```

Tests use isolated SQLite by default. To verify PostgreSQL transactions and real PostGIS, set TEST_DATABASE_URL to a **disposable test database** (not your deployed or production database: tests clear its tables). The simulator requires a running server, eval flag and webhook test secret. It spawns actors, creates paid orders concurrently, continuously pings riders, accepts offers and completes deliveries while asserting no assignment/capacity violation. Use `--url https://YOUR-DEPLOYMENT.onrender.com` for remote testing. Avoid simultaneous simulators on the same deployment; they share rider pool. Wait at least 60 seconds between runs for previous riders to become offline (or use a fresh database).

## 6. Deploy for the exam (free tiers)

1. Create a new public GitHub repository after the brief unlocks; upload the extracted project contents. Do not put .env or real secrets into the repo.
2. Create a free PostgreSQL project on https://neon.com. Choose a region near the backend. Copy the direct connection string (postgresql://... with sslmode=require). PostGIS tables/indexes are created on startup.
3. In https://render.com select New → Web Service, link your public repo, select Python and Free. Use build command `pip install -r requirements.txt` and start command `uvicorn app.main:app --host 0.0.0.0 --port $PORT`. Alternatively import the included render.yaml as a Blueprint.
4. Add environment variables in Render:
   - DATABASE_URL = Neon connection string
   - JWT_SECRET = a randomly generated long secret
   - PAYMENT_WEBHOOK_SECRET = whsec_aiopen_r2_test (exact for evaluation)
   - EVAL_ENABLED = true (exact hook enabled for evaluation)
   - GEMINI_API_KEY = your free-tier key (optional for fallback, necessary to demonstrate external model calls)
   - GEMINI_MODEL = a model supported by your key (default gemini-2.5-flash)
5. Deploy and confirm /health and /docs. Run the simulator against the deployed URL before submitting. Render free instances may sleep after inactivity: open /health before a demo and allow the cold start. Free-tier quotas and model availability are provider-dependent; don't enable billing if you need zero cost.
6. Submit the public repository URL and deployed base URL as the organizers require. Disable EVAL_ENABLED and rotate the test webhook secret after evaluation. Never expose unrelated personal details.

## 7. Walkthrough answers

- **What prevents two riders getting one order?** Unique pending offer index, order row lock, transaction checking order.rider_id is null before committing assignment. The transaction is atomic, and duplicate accepts of the same winning offer are harmless.
- **What prevents exceeding rider capacity?** Row lock on the rider serializes decisions affecting that rider. Count current assignments plus live offer reservations while holding that lock; accept converts a reservation into an assignment.
- **What if a rider accepts after 30 seconds?** The server uses its own timestamp after obtaining the locks, rejects it with 409, and the durable queue will offer the order to another eligible rider.
- **How do location writes scale?** UPSERT latest point only, separate location table, indexed spatial radius query, batched/concurrent traffic through connection pool. No historical GPS writes in the hot path.
- **Why PostgreSQL as the queue?** Durable scheduling and atomically enqueuing with READY without needing a second service. The worker runs independently of requests; it resumes due jobs on restart.
- **What is grounded AI?** It cannot guess the status. Tool calls check authorization and return data actually stored in the database. Response is deterministic after the tool call.
- **What are the tradeoffs?** Free hosting cold starts, polling SSE, approximate ETA, no route-optimized batching, no real payment refunds, no distributed infrastructure benchmark. For the evaluation, prioritize correctness of mandatory endpoints.


## 8. Performance and verification, version 3.0

PostgreSQL executes order creation, payment, successful status transitions and offer acceptance in a single database call each on the normal path. See `app/pg_actions.py`. The READY update and job insert use the same SQL statement. Payment records are unique by event ID. The accept function locks the order and rider before examining expiry, capacity and assignment. Invalid transitions still use the detailed checks in `orders.py`. The database role needs permission to create functions in the application schema. No database reset is required.

The HTTP simulator starts timing before creating the test actors, stops at the specified deadline and reports counts, connection retries and per-route p95 latency in milliseconds. It schedules five-second GPS pings independently of order actions. It limits simultaneous offer polls to seven, with roughly two seconds between polls per rider. All 300 orders use the public endpoints including signed payment and both restaurant and rider transitions. The two-second delivery delay remains. Results count only this run's IDs. Prior abandoned orders can still compete for slots. Use an isolated test database or a separate pickup area outside the dispatch radius for repeatable tests. The options `--lat 17.85 --lng 78.5` change the entire simulated area for this run without changing the workload.

Confirm `/health` reports version 3.0 and database postgresql. Keep PostGIS enabled on Neon. Use four dispatch workers for the benchmark. Run this on the updated client after deployment.

```powershell
python scripts/simulator.py --url https://YOUR-SERVICE.onrender.com --orders 300 --riders 100 --timeout 120 --lat 17.85 --lng 78.5
```

Development results on local PostgreSQL 16 with PostGIS disabled, four workers and the Haversine fallback. Seven integration tests passed on each of SQLite and PostgreSQL. The 300-order, 100-rider simulation took 12.37 seconds locally. A separate run with 150 ms of artificial wait per SQL execution through the adapter and 120 ms per HTTP request took 39.08 seconds. Both completed 300 deliveries with no observed double assignment or capacity violations. A forced 1-second timeout failed as expected. The artificial delays were applied in an external test harness. These runs do not verify actual cloud performance, the PostGIS path or the organizer's simulator.
