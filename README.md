# SeatFlow — Concert Seat Booking Platform

> **Your seat. Your moment.**

A full-stack concert ticket booking platform built with **zero external runtime dependencies** to demonstrate atomic seat holds, automatic hold expiration, double-booking prevention, idempotent demo checkout, and session reconnection.

---

## Project Overview

**SeatFlow** showcases ticket booking for **The Grand Music Festival 2026** at **Ahmedabad Arena** with a live, database-backed 12 × 16 seating map (192 seats across **VIP**, **Premium**, and **Standard** tiers). All seat availability, holds, expirations, and booking confirmations are enforced strictly by the backend and SQLite database — never by frontend state alone.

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
- **Atomic Seat Holds**: `BEGIN IMMEDIATE` SQLite transaction ensures either *all* selected seats are held or *none* are. Overlapping requests return `HTTP 409 Conflict`.
- **Automatic Hold Expiration**: Authoritative UTC expiry timestamps (`held_until`) stored in SQLite (`120s` default TTL). Both a lightweight background cleanup thread and pre-operation sweeps release expired seats back to `AVAILABLE` even if the user closes their browser.
- **Safe Demo Checkout & Idempotency**: Validates hold existence, ownership, active state, and expiry before atomically transitioning seats `HELD → SOLD`. Duplicate checkout requests return the exact same booking (`HTTP 200`, `idempotent_replay: true`) without creating duplicates.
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

```
Browser (HTML/CSS/JS SPA)
   │  Polls live seat map every 5s
   │  Stores customer_token in localStorage
   │  Sends Idempotency-Key on checkout
   ▼
Python ThreadingHTTPServer (backend/server.py)
   ├── Static File Server (frontend/)
   ├── REST API (/api/*) ──► Booking Service (backend/service.py)
   └── Background ExpiryWorker (daemon thread, every 5s)
                                   │
                                   ▼
                     SQLite Database (data/seatflow.db)
                     • WAL mode + busy_timeout = 5000ms
                     • BEGIN IMMEDIATE write transactions
                     • UTC ISO-8601 timestamps
                     • UNIQUE & CHECK constraints
```

### Seat State Lifecycle

- `AVAILABLE` → `HELD` (atomic `POST /api/holds`, assigns `hold_token` + `held_until`)
- `HELD` → `AVAILABLE` (automatic expiration or `POST /api/holds/cancel`)
- `HELD` → `SOLD` (atomic `POST /api/checkout`, links `booking_id`)
- `SOLD` is **terminal** — a sold seat can never transition back to `AVAILABLE`.

---

## Database Schema

Auto-initialized on first startup in `data/seatflow.db` (ignored by Git):

1. **`seats`**
   - `id` (PK), `event_id`, `section`, `row_label`, `seat_number`, `price`, `status` (`CHECK IN ('AVAILABLE','HELD','SOLD')`), `hold_token`, `held_until`, `booking_id` (FK → `bookings.id`)
   - Constraints & Indexes: `UNIQUE(event_id, row_label, seat_number)`, `idx_seats_event_status`, `idx_seats_hold_token`, `idx_seats_status_held_until`
2. **`bookings`**
   - `id` (PK), `booking_reference` (`UNIQUE`), `hold_token` (`UNIQUE`), `customer_token`, `idempotency_key` (`UNIQUE`), `amount`, `status` (`CHECK IN ('PAID','CANCELLED','PENDING')`), `created_at`
   - Index: `idx_bookings_customer_token`
3. **`booking_items`**
   - `id` (PK), `booking_id` (FK → `bookings.id`), `seat_id` (`UNIQUE`, FK → `seats.id`), `price`
   - The `UNIQUE(seat_id)` constraint guarantees at the database engine level that no seat can ever belong to two bookings.
4. **`hold_records`** *(lightweight audit table)*
   - `hold_token` (PK), `customer_token`, `expires_at`, `status` (`ACTIVE`/`EXPIRED`/`CANCELLED`/`COMPLETED`), `created_at`
   - Allows the API to deterministically distinguish an **expired hold (`HTTP 410 Gone`)** from a **non-existent hold (`HTTP 404 Not Found`)** even after background cleanup runs.

---

## API Endpoints

| Method | Endpoint | Description | Status Codes |
| --- | --- | --- | --- |
| `GET` | `/api/health` | Application health, DB status, total seats, hold TTL | `200` |
| `GET` | `/api/seats` | Full seating map, section metadata, live summary (`?customer_token=` optional) | `200` |
| `POST` | `/api/holds` | Atomically hold `seat_ids` for `customer_token` (120s UTC TTL) | `201`, `400`, `404`, `409` |
| `GET` | `/api/holds/current` | Retrieve active hold for the current customer (reconnect recovery) | `200`, `400` |
| `POST` | `/api/holds/cancel` | Cancel active hold and release seats immediately | `200`, `400`, `404`, `409` |
| `POST` | `/api/checkout` | Confirm active hold → `PAID` demo booking (idempotent via `idempotency_key` / `Idempotency-Key` header) | `201`, `200` (replay), `400`, `404`, `409`, `410` |
| `GET` | `/api/bookings` | Retrieve booking history for `customer_token` | `200`, `400` |

---

## Installation and Setup

No external packages or build tools are required. Only **Python 3.10+** is needed.

```bash
git clone <YOUR_PUBLIC_REPO_URL>
cd tech_ahir_project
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

## Testing Scenarios

### Automated Test Suite

Run the end-to-end tests (includes a 12-thread concurrent seat-hold race, automatic expiry verification, idempotent checkout replays, rollback verification, and DB uniqueness enforcement):

```bash
python -m unittest discover -s tests -v
```

### Manual Evaluation Checklist

1. **TEST 1 — Availability**: Open `http://127.0.0.1:8000` and verify the 12 × 16 seat map loads from SQLite with free (green) and pre-seeded sold (grey) seats.
2. **TEST 2 — Atomic Hold**: Select 3 green seats and click **Hold Selected Seats**. Seats turn purple and the 2-minute countdown begins.
3. **TEST 3 — Conflict Rejection**: Open an incognito window (or switch to **Customer B** under **My Account**). Those 3 seats appear orange and cannot be held. Direct API calls overlapping them return `HTTP 409 Conflict`.
4. **TEST 4 — Auto Expiration**: Let the hold timer expire (or close the browser tab for 2 minutes). The background worker releases the seats back to `AVAILABLE` (green).
5. **TEST 5 — Checkout**: Hold seats, click **Continue to Payment**, and click **Confirm Demo Payment**. Seats become `SOLD` (grey) and a booking reference (`SF-...`) is issued.
6. **TEST 6 — Duplicate Checkout Protection**: Click **Test Duplicate Checkout** in the confirmation modal. The server returns `HTTP 200` with `idempotent_replay: true` and the exact same booking reference.
7. **TEST 7 — Reconnection**: Refresh the browser page. Active holds, countdown, and **My Bookings** history are restored directly from the backend database.

---

## Assumptions and Limitations

- **Demo Scope**: Payment is strictly simulated (**DEMO PAYMENT**) — no real money is charged and no external payment gateway is integrated.
- **No External Auth**: Customer identity uses a browser-stored `customer_token` UUID rather than OAuth/JWT login.
- **Pre-seeded Sold Seats**: 12 sample seats are marked `SOLD` on first startup (linked to demo booking `SF-DEMO-0001`) so evaluators can immediately see all seat states.
- **Single-Node SQLite**: SQLite with WAL mode and `BEGIN IMMEDIATE` is ideal for a single-node demo and handles local multi-threaded contention cleanly, **not** 500,000 concurrent internet users. See the production design note below.

---

## AI Tool Usage

Built with AI assistance (Antigravity) during a timed 60-minute full-stack development challenge to design the SQLite schema, atomic transaction logic, `ThreadingHTTPServer` backend, responsive SeatFlow UI, automated race-condition test suite, and documentation. All backend logic, endpoints, and concurrency tests were executed and verified locally against the running server.

---

## Design Note: Scaling to 50,000 Seats and 500,000 Users

> **Important:** The runnable demo in this repository uses **single-node SQLite** for portability and zero-dependency local evaluation. SQLite is **not** intended for 500,000 concurrent users. Below is the proposed production architecture for handling **50,000 seats** and **500,000 users arriving within the first ten minutes**:

- **1. TRAFFIC MANAGEMENT:** Use a virtual waiting room, rate limiting, admission control, and load-balanced stateless application servers to manage the initial burst of 500,000 users.
- **2. SEAT INVENTORY:** Use a partitioned, highly available PostgreSQL database with event and seat identifiers. Maintain an authoritative inventory rather than trusting cached seat availability.
- **3. ATOMIC SEAT HOLDS:** Use row-level locking or conditional atomic updates with short-lived database-backed holds. Ensure only one customer can acquire a seat.
- **4. HOLD EXPIRATION:** Use TTL-based expiration workers and Redis for fast notifications or temporary coordination, while keeping the persistent database authoritative.
- **5. SAFE PAYMENT PROCESSING:** Authorize payment while the hold is valid. Confirm the seat booking transactionally, use idempotency keys and an outbox for reliable payment capture, and never capture money for an unconfirmed booking.
- **6. SCALABILITY AND RECOVERY:** Partition traffic by event or seat section, use queues and backpressure, monitor contention and failures, and allow customers to recover their session and booking state after reconnecting.
