# SeatFlow — Concert Seat Booking Platform

> **Your seat. Your moment.**

A full-stack concert ticket booking platform built with **zero external runtime dependencies** to demonstrate atomic seat holds, automatic hold expiration, double-booking prevention, idempotent demo checkout, printable digital tickets, live SQLite-derived analytics, transactional activity logging, and session reconnection.

---

## Project Overview

**SeatFlow** showcases ticket booking for **The Grand Music Festival 2026** at **Ahmedabad Arena** (**Saturday, 26 December 2026 • 6:30 PM IST**) with a live, database-backed 12 × 16 seating map (192 seats across **VIP**, **Premium**, and **Standard** tiers). All seat availability, holds, expirations, analytics, and booking confirmations are enforced strictly by the backend and SQLite database — never by hardcoded frontend state.

---

## Problem Statement

When a popular concert opens for booking, hundreds of thousands of people arrive in the same minute, all competing for the best seats. A customer selects seats, holds them briefly while paying, and if payment does not complete in time, the seats automatically return to sale. **A seat can never be sold to two people, and nobody should pay for a seat they do not get.**

Required deliverables:
1. A design note with 5–6 bullet points describing how the system handles **50,000 seats** and **500,000 users in the first ten minutes**.
2. A working application where users can view free seats, hold seats atomically, pay safely (demo mode), experience automatic hold expiration, contend for the same seat concurrently, and guarantee at most one buyer per seat.

---

## Features

- **Modern Event-Ticketing UI**: Clean light theme, navy typography, purple/indigo accents, CSS concert hero artwork, responsive desktop & mobile layout.
- **Database-Driven Seat Map**: 12 rows (`A–L`) × 16 seats per row = 192 seats across **VIP** (`₹4,999`), **Premium** (`₹2,999`), and **Standard** (`₹1,499`), complete with center aisle, stage arc, section labels, live counters, and legend.
- **Dynamic Event Metadata**: Event name, venue, concert date (`Saturday, 26 December 2026`), and showtime are loaded from the backend everywhere (Hero, Payment Modal, My Bookings, and Digital Ticket).
- **Atomic Seat Holds**: `BEGIN IMMEDIATE` SQLite transaction ensures either *all* selected seats are held or *none* are. Overlapping requests return `HTTP 409 Conflict`.
- **Automatic Hold Expiration**: Authoritative UTC expiry timestamps (`held_until`) stored in SQLite (`120s` default TTL). Both a lightweight background cleanup thread and pre-operation sweeps release expired seats back to `AVAILABLE` even if the user closes their browser.
- **Safe Demo Checkout & Idempotency**: Validates hold existence, ownership, active state, and expiry before atomically transitioning seats `HELD → SOLD`. Duplicate checkout requests return the exact same booking (`HTTP 200`, `idempotent_replay: true`) without creating duplicates. Reusing an idempotency key for a different hold returns `HTTP 409`.
- **Digital Tickets (Demo)**: After checkout (and from **My Bookings**), customers can open a perforated digital ticket showing booking reference, concert date/time/venue, **Booked on** timestamp, seats/sections/prices, a deterministic **Demo QR representation** (clearly labelled *not a real admission credential*), **Print / Save PDF**, and standalone **Download Ticket (`.html`)**.
- **Live Analytics Panel**: Authoritative inventory counts (`total`, `available`, `held`, `sold`), occupancy percentage, section breakdown, and confirmed demo revenue computed directly from SQLite `seats`, `bookings`, and `booking_items` tables.
- **Transactional Booking Activity Feed**: Persistent SQLite log (`activity_logs`) capturing `HOLD_CREATED`, `HOLD_CANCELLED`, `HOLD_EXPIRED`, `PAYMENT_DEMO_COMPLETED`, and `BOOKING_CONFIRMED` inside the same transaction as the underlying mutation — rolled-back failures never produce phantom log rows.
- **Session Persistence & Reconnection**: Customer token stored in `localStorage` restores active holds, synced countdown timer, and booking history across page refreshes.
- **Built-in Multi-Session Tester**: **My Account** includes a quick switcher between **Customer A**, **Customer B**, and random guests so evaluators can test seat contention immediately (incognito windows also work identically).

---

## Tech Stack

| Layer | Technology |
| --- | --- |
| **Frontend** | HTML5, CSS3, Vanilla JavaScript (zero build step, zero CDN dependencies) |
| **Backend** | Python 3.11 standard library (`http.server.ThreadingHTTPServer`, `threading`, `json`) |
| **Database** | SQLite (`sqlite3`, WAL mode, `busy_timeout`, `BEGIN IMMEDIATE`, foreign keys enabled) |
| **Testing** | Python `unittest` + `concurrent.futures.ThreadPoolExecutor` HTTP race tests |

---

## Architecture

```mermaid
flowchart TD
    Browser["Browser SPA (HTML / CSS / Vanilla JS)\nlocalStorage customer_token • 5s polling • Print/Download Ticket"]
    Server["Python ThreadingHTTPServer (backend/server.py)\nREST API (/api/*) + Static Assets"]
    Service["Booking Service (backend/service.py)\nAtomic Hold • Cancel • Checkout • Analytics • Activity"]
    Worker["ExpiryWorker Daemon Thread\nRuns every 5s"]
    DB[("SQLite Database (data/seatflow.db)\nWAL Mode • busy_timeout=5000ms • BEGIN IMMEDIATE")]

    Browser -->|"HTTP JSON / Idempotency-Key"| Server
    Server --> Service
    Service -->|"Atomic Transactions"| DB
    Worker -->|"Pre-emptive Expiry Sweep"| DB
```

### Seat State Transition Diagram

```mermaid
stateDiagram-v2
    [*] --> AVAILABLE : Initialized on startup
    AVAILABLE --> HELD : POST /api/holds (atomic, UTC TTL = 120s)
    HELD --> AVAILABLE : TTL expired (ExpiryWorker / pre-op sweep)
    HELD --> AVAILABLE : POST /api/holds/cancel (owner only)
    HELD --> SOLD : POST /api/checkout (valid hold + idempotent demo pay)
    SOLD --> [*] : Terminal state (never reverts)
```

---

## Database Schema, Constraints & Transactions

Auto-initialized on first startup in `data/seatflow.db` (ignored by Git). Existing databases automatically gain new tables via `CREATE TABLE IF NOT EXISTS`.

1. **`seats`**
   - `id` (PK), `event_id`, `section`, `row_label`, `seat_number`, `price`, `status` (`CHECK IN ('AVAILABLE','HELD','SOLD')`), `hold_token`, `held_until`, `booking_id` (FK → `bookings.id`)
   - Constraints & Indexes: `UNIQUE(event_id, row_label, seat_number)`, `idx_seats_event_status`, `idx_seats_hold_token`, `idx_seats_status_held_until`
2. **`bookings`**
   - `id` (PK), `booking_reference` (`UNIQUE`), `hold_token` (`UNIQUE`), `customer_token`, `idempotency_key` (`UNIQUE`), `amount`, `status` (`CHECK IN ('PAID','CANCELLED','PENDING')`), `created_at`
   - Index: `idx_bookings_customer_token`
3. **`booking_items`**
   - `id` (PK), `booking_id` (FK → `bookings.id`), `seat_id` (`UNIQUE`, FK → `seats.id`), `price`
   - The `UNIQUE(seat_id)` constraint guarantees at the database engine level that no seat can ever belong to two bookings even if application logic were bypassed.
4. **`hold_records`** *(hold lifecycle tracking)*
   - `hold_token` (PK), `customer_token`, `expires_at`, `status` (`ACTIVE`/`PAYING`/`EXPIRED`/`CANCELLED`/`COMPLETED`), `payment_started_at`, `created_at`
   - Enables deterministic **`HTTP 410 Gone`** (expired/cancelled hold) vs **`HTTP 404 Not Found`** (unknown hold) responses even after background cleanup runs, and protects in-flight checkouts (`PAYING`) during a 30-second grace window.
5. **`activity_logs`** *(transactional audit feed)*
   - `id` (PK), `event_type` (`CHECK IN ('HOLD_CREATED','HOLD_CANCELLED','HOLD_EXPIRED','BOOKING_CONFIRMED','PAYMENT_DEMO_COMPLETED','CHECKOUT_EXPIRED_REJECTED')`), `message`, `reference_token`, `customer_label` (masked suffix), `created_at`
   - Index: `idx_activity_logs_created_at`

*(Existing SQLite databases are safely migrated in-place by `_migrate_schema_if_needed()` on startup without losing booking rows.)*

### Transaction Guarantees

- **`isolation_level=None`** with explicit `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` ensures write serialization in SQLite and prevents read-then-write races.
- **`PRAGMA busy_timeout = 5000`** lets concurrent threads wait cleanly instead of failing immediately with `database is locked`.
- **Conditional updates** (`WHERE status = 'AVAILABLE'` for holds, `WHERE status = 'HELD' AND hold_token = ?` for checkout) verify exact `rowcount` before committing.
- **Transactional activity logging** writes `activity_logs` rows inside the exact same transaction as seat mutations so rolled-back conflicts leave zero phantom records.
- **UTC ISO-8601 timestamps** make hold expiry server-authoritative regardless of client timezone or clock skew.

---

## API Endpoints & Examples

| Method | Endpoint | Description | Status Codes |
| --- | --- | --- | --- |
| `GET` | `/api/health` | Application health, DB status, total seats, hold TTL | `200` |
| `GET` | `/api/seats` | Full seating map, event metadata, section metadata, live summary | `200` |
| `POST` | `/api/holds` | Atomically hold `seat_ids` for `customer_token` (120s UTC TTL; 1 active hold/customer; rate limited 20/10s per customer & per IP) | `201`, `400`, `404`, `409`, `429` |
| `GET` | `/api/holds/current` | Retrieve active hold for the current customer (reconnect recovery) | `200`, `400` |
| `POST` | `/api/holds/cancel` | Cancel active hold (owner only) and release seats immediately | `200`, `400`, `404`, `409` |
| `POST` | `/api/checkout` | Confirm active hold → `PAID` demo booking (idempotent) | `201`, `200` (replay), `400`, `404`, `409`, `410` |
| `GET` | `/api/bookings` | Retrieve booking history + event metadata for `customer_token` | `200`, `400` |
| `GET` | `/api/analytics` | Authoritative seat counts, occupancy %, section stats, demo revenue | `200` |
| `GET` | `/api/activity` | Recent transactional hold/booking activity (`?limit=1..50`) | `200`, `400` |

### Example: Hold Seats (`POST /api/holds`)

Request:
```json
{
  "seat_ids": [1, 2],
  "customer_token": "custA-9f12ab34cd56"
}
```

Response (`201 Created`):
```json
{
  "hold_token": "hold-3f2b...",
  "customer_token": "custA-9f12ab34cd56",
  "held_until": "2026-12-19T07:32:00.123456Z",
  "ttl_seconds": 120,
  "seat_labels": ["A1", "A2"],
  "total_amount": 9998
}
```

### Example: Checkout (`POST /api/checkout`)

Request (with optional `Idempotency-Key` header):
```json
{
  "hold_token": "hold-3f2b...",
  "customer_token": "custA-9f12ab34cd56",
  "idempotency_key": "idem-a1b2c3d4"
}
```

Response (`201 Created` on first request, `200 OK` with `"idempotent_replay": true` on retry):
```json
{
  "booking": {
    "booking_reference": "SF-8A4C1E2B",
    "status": "PAID",
    "payment_mode": "DEMO",
    "amount": 9998,
    "seat_labels": ["A1", "A2"],
    "created_at": "2026-12-19T07:30:22.000000Z"
  },
  "idempotent_replay": false,
  "message": "Demo payment confirmed. Your seats are officially booked!"
}
```

### Example: Live Analytics (`GET /api/analytics`)

Response (`200 OK`):
```json
{
  "total_seats": 192,
  "available_seats": 180,
  "held_seats": 0,
  "sold_seats": 12,
  "occupancy_pct": 6.2,
  "held_pct": 0.0,
  "confirmed_bookings_count": 1,
  "total_revenue": 41988,
  "currency_symbol": "₹",
  "sections": [
    { "section": "VIP", "total": 48, "available": 42, "held": 0, "sold": 6, "revenue": 29994 }
  ]
}
```

---

## Installation and Setup

No external packages or build tools are required. Only **Python 3.10+** is needed.

```bash
git clone https://github.com/aryan1919-web/seatflow-concert-booking.git
cd seatflow-concert-booking
```

---

## How to Run

Start the SeatFlow server:

```bash
python -m backend.server
```

Then open in your browser:

```
http://127.0.0.1:8000
```

Optional environment variables:
- `SEATFLOW_HOST` (default: `127.0.0.1`)
- `SEATFLOW_PORT` (default: `8000`)
- `SEATFLOW_HOLD_TTL_SECONDS` (default: `120`)
- `SEATFLOW_CLEANUP_INTERVAL_SECONDS` (default: `5`)
- `SEATFLOW_DB_PATH` (default: `data/seatflow.db`)

---

### Payment Safety (`PAYING` State & Refund/Void Path)

To prevent a customer from being charged for a seat released mid-checkout:

1. **In-Flight Grace Window (`PAYING`)**: When `POST /api/checkout` validates an active hold, it transitions `hold_records.status` to `PAYING` and stamps `payment_started_at` (UTC). Both the background `ExpiryWorker` and pre-operation sweeps skip releasing any `PAYING` hold whose `payment_started_at` is within the last **30 seconds** (`SEATFLOW_PAYMENT_GRACE_SECONDS=30`). While `PAYING`, the hold cannot be cancelled (`HTTP 409 PAYMENT_IN_PROGRESS`).
2. **Stale Recovery**: If a `PAYING` hold exceeds the 30s grace window (e.g., crashed worker), the sweeper safely marks it `EXPIRED` and returns the seats to `AVAILABLE`.
3. **Late Checkout Rejection (`HTTP 410`)**: If checkout arrives after a hold has genuinely expired, the transaction releases nothing twice, records a **`CHECKOUT_EXPIRED_REJECTED`** row in `activity_logs` explicitly noting *customer must NOT be charged*, commits the audit row, and returns **`HTTP 410 Gone` (`HOLD_EXPIRED`)**.
4. **Production Refund / Void Path**: In production with a real gateway (two-phase **authorize → confirm seat → capture**), if a hold is lost before DB commit, the gateway authorization is **voided immediately** (no money leaves the customer's bank). If a late capture ever succeeds after a failed DB commit, a **transactional outbox** triggers an automatic idempotent refund and alerts operations for reconciliation.

---

## Testing Scenarios

### Automated Test Suite

Run all **18** end-to-end tests (temporary SQLite databases per test; covers 12-thread and 20-thread concurrent races, `PAYING` grace-window protection, checkout vs. expiry-sweep thread races, automatic expiration, direct expired-checkout rejection, anti-hoarding, per-customer and per-IP rate limiting, cross-customer cancel blocking, idempotency replay and key-reuse conflict, live analytics accuracy, transactional activity feed, reconnection, and raw SQL uniqueness enforcement):

```bash
python -m unittest discover -s tests -v
```

### Concurrent Load Test (Stdlib Only)

Fire 500 concurrent hold requests from 500 distinct customer tokens at the same 5 seats (100 contenders/seat):

```bash
python tests/load_test.py
```

### Frontend JavaScript Syntax Check

```bash
node --check frontend/app.js
```

---

## Proof of Correctness

Real output captured locally on Windows (Python 3.11.9, SQLite WAL mode):

### 1. Automated Test Suite (`python -m unittest discover -s tests -v`)

```text
test_01_health_static_and_seats_loaded ... ok
test_02_atomic_hold_and_conflict_rejection ... ok
test_03_concurrent_race_only_one_wins ... ok
test_04_automatic_hold_expiration_by_background_worker ... ok
test_05_checkout_idempotency_and_reconnection ... ok
test_06_cancel_hold_and_validation_errors ... ok
test_07_database_uniqueness_prevents_double_booking ... ok
test_08_reusing_idempotency_key_for_different_hold_rejected ... ok
test_09_other_customer_cannot_cancel_hold ... ok
test_10_twenty_concurrent_customers_one_winner ... ok
test_11_session_reconnection_and_event_date_consistency ... ok
test_12_expired_hold_rejected_even_before_worker_sweep ... ok
test_13_live_analytics_and_activity_feed_accuracy ... ok
test_14_paying_hold_protected_from_expiry_sweep ... ok
test_15_checkout_racing_with_expiry_sweep ... ok
test_16_one_active_hold_per_customer_anti_hoarding ... ok
test_17_rate_limit_per_customer_token ... ok
test_18_rate_limit_per_ip ... ok

----------------------------------------------------------------------
Ran 18 tests in 18.583s

OK
```

### 2. Concurrent Load Test (`python tests/load_test.py`)

```text
=== SeatFlow Load Test Summary ===
Requests sent : 500 (100 contenders/seat, workers=50)
Target seats  : A1, A2, A3, A4, A5
Total time    : 2.695s
Throughput    : 185.5 req/s
Latency p50   : 3.94 ms
Latency p95   : 1163.47 ms
HTTP 201      : 5
HTTP 409      : 495
Winners per seat:
  Seat A1 (id=1): 1 winner(s) [OK]
  Seat A2 (id=2): 1 winner(s) [OK]
  Seat A3 (id=3): 1 winner(s) [OK]
  Seat A4 (id=4): 1 winner(s) [OK]
  Seat A5 (id=5): 1 winner(s) [OK]
DB HELD seats : 5/5
HOLD_CREATED  : 5 activity log row(s)
RESULT: PASSED (exactly 1 winner per seat, zero double holds)
```

Notice the high p95 tail (`1163.47 ms`) even at 50 concurrent workers: SQLite serializes all writers behind a single database lock. Zero seats were double-held (5 × `201`, 495 × `409`), proving correctness — while illustrating why production must replace single-node SQLite with the distributed design below.

### Manual Evaluation Checklist

1. **Availability**: Open `http://127.0.0.1:8000` and verify the 12 × 16 seat map, concert date (`Saturday, 26 December 2026`), and Live Analytics load from SQLite.
2. **Atomic Hold**: Select 3 green seats and click **Hold Selected Seats**. Seats turn purple, countdown starts, and `HOLD_CREATED` appears in Recent Activity.
3. **Conflict Rejection**: Switch to **Customer B** under **My Account** (or open an incognito window). Those 3 seats appear orange and cannot be held (`HTTP 409`).
4. **Auto Expiration**: Let the hold timer expire (or close the tab for 2 minutes). The background worker releases seats to `AVAILABLE` and logs `HOLD_EXPIRED`.
5. **Checkout & Digital Ticket**: Hold seats, complete **Demo Payment**, then click **View Digital Ticket** to inspect the demo QR pass, print/save PDF, or download `.html`.
6. **Duplicate Checkout Protection**: Click **Test Duplicate Checkout** in the confirmation modal — server returns `HTTP 200` with `idempotent_replay: true` and the exact same booking reference.
7. **Reconnection**: Refresh the browser page — active holds, countdown, analytics, activity feed, and **My Bookings** (distinguishing **Concert Date** from **Booked on**) restore from the server.

---

## Assumptions and Limitations

- **Demo Scope**: Payment is strictly simulated (**DEMO PAYMENT**) — no real money is charged and no external payment gateway is integrated.
- **Demo Digital Ticket QR**: The SVG QR graphic is a deterministic visual representation generated locally from the booking reference and seats. It is **not** a real venue admission credential.
- **No External Auth**: Customer identity uses a browser-stored `customer_token` UUID rather than OAuth/JWT login.
- **Pre-seeded Sold Seats**: 12 sample seats are marked `SOLD` on first startup (linked to demo booking `SF-DEMO-0001`) so evaluators can immediately see all seat states and real DB-derived revenue.
- **Single-Node SQLite**: Ideal for a portable local demo, **not** for 500,000 concurrent internet users (see below).

---

## AI Tool Usage

Built and refined with AI assistance (Antigravity) during a timed full-stack development challenge to implement the SQLite schema, atomic transaction logic, `ThreadingHTTPServer` backend, responsive SeatFlow UI, digital ticket modal, live analytics, activity feed, automated race-condition tests, and documentation. All tests and live endpoints were executed and verified locally.

---

## Design Note: Scaling to 50,000 Seats and 500,000 Users

> **Local SQLite Demo vs. Proposed Production Architecture:**  
> This runnable demo uses **single-node SQLite** for zero-dependency portability. In the load test above, SQLite stayed 100% correct but serialized writes to `185.5 req/s` with a `1.16s` p95 tail at just 50 concurrent workers. Below is the concrete production architecture for **50,000 seats** and **500,000 users arriving within 10 minutes**.

### Back-of-Envelope Sizing

- **Arrival rate:** `500,000 users / 600s ≈ 833 users/s` average, with a realistic **10–50× opening burst (`~8,300–41,600 req/s`) in the first 30 seconds** as everyone hits refresh when doors open.
- **Hot dataset size:** `50,000 seats` is a **small hot set** (~tens of MB including indexes) — it easily fits in memory in PostgreSQL shared buffers and Redis, though write contention is heavily skewed toward the best sections (e.g., front-row VIP).
- **Read-amplification trap:** If 500,000 connected clients poll `GET /api/seats` every 5 seconds (like the local demo SPA does), that generates **`500,000 / 5 ≈ 100,000 req/s`** of read traffic *alone*. Production must **never** send those reads straight to the primary database: serve seat-map snapshots via a **CDN / edge cache with a 1–2s TTL** or **Server-Sent Events (SSE) / WebSocket fan-out** for delta updates, while keeping the database strictly authoritative for holds and bookings.

### Demo-to-Production Component Mapping

| Concern | Local Demo (This Repo) | Production Architecture |
| --- | --- | --- |
| **Atomic seat hold** | SQLite `BEGIN IMMEDIATE` + conditional `UPDATE` | PostgreSQL conditional `UPDATE ... WHERE status = 'AVAILABLE'` (row-level lock) optionally fronted by Redis `SET NX EX` |
| **Double-booking invariant** | `UNIQUE(seat_id)` on `booking_items` | **`UNIQUE(seat_id)` stays** in PostgreSQL as the final hard database guarantee |
| **Database topology** | Single-node SQLite WAL file | Partitioned, highly available PostgreSQL (partitioned by `event_id` / section) with read replicas |
| **Hold expiration** | `ExpiryWorker` daemon thread (5s loop) | Redis TTL / delay queue for fast release signals + idempotent DB sweeper |
| **Seat-map reads** | 5s client polling → `GET /api/seats` | CDN/edge cache (1–2s TTL) or SSE/WebSocket push (~100k req/s absorbed off DB) |
| **Traffic shaping & anti-hoarding** | In-memory `SlidingWindowRateLimiter` (20/10s per customer & IP) | Virtual waiting room (queue/token admission) + edge WAF + Redis sliding-window rate limiter |
| **Payment processing** | Simulated `DEMO` checkout + `PAYING` 30s grace window | Payment gateway auth while hold is valid → transactional DB confirm → outbox-driven capture (auto-void/refund on failure) |

### Six Core Architecture Pillars

- **1. TRAFFIC MANAGEMENT:** Put a virtual waiting room (admission token queue), edge WAF rate limiting, and load-balanced stateless API servers in front of the booking service to smooth the 10–50× opening burst into sustainable write throughput.
- **2. SEAT INVENTORY:** Store the 50,000-seat hot set in partitioned, highly available PostgreSQL keyed by `(event_id, seat_id)`. Serve seat-map reads from a 1–2s TTL CDN/cache or SSE stream so 500k clients don't generate ~100k req/s directly against the database.
- **3. ATOMIC SEAT HOLDS:** Acquire seats exclusively via conditional atomic `UPDATE` statements (`WHERE status = 'AVAILABLE'`) or short row-level locks with one active hold per customer (`UNIQUE` / partial index) and optional Redis `SET NX EX` pre-filtering.
- **4. HOLD EXPIRATION:** Pair TTL-based expiration workers (Redis / delay queues) with an idempotent DB sweeper that respects the `PAYING` grace window and keeps the persistent database authoritative for seat release.
- **5. SAFE PAYMENT PROCESSING:** Authorize payment while the hold is valid (`PAYING` state). Confirm seats transactionally using idempotency keys and a transactional outbox to capture payment reliably; void authorizations immediately on expired holds and never capture money for an unconfirmed booking.
- **6. SCALABILITY AND RECOVERY:** Partition writes by event or seating section, apply backpressure and queue shedding under spike conditions, monitor lock wait times / p95 contention / 409 ratios, and let reconnecting clients restore active holds and bookings from the authoritative backend state.
