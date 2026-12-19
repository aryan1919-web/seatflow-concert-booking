"""Concurrent load test for SeatFlow (Python standard library only).

Starts SeatFlow on a temporary SQLite database and fires 500 concurrent
POST /api/holds requests from 500 distinct customer tokens at the same 5 seats
(100 contenders per seat). Verifies strictly 1 winner per seat and prints
throughput and latency percentiles.

Usage:
    python tests/load_test.py
"""

from __future__ import annotations

import json
import logging
import math
import sys
import tempfile
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend import db
from backend.server import create_server


TOTAL_REQUESTS = 500
TARGET_SEAT_COUNT = 5
MAX_WORKERS = 50  # Realistic loopback burst concurrency on Windows sockets


def percentile(sorted_values: list[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    rank = max(0, min(len(sorted_values) - 1, math.ceil((pct / 100.0) * len(sorted_values)) - 1))
    return sorted_values[rank]


def post_hold(base_url: str, seat_id: int, customer_token: str) -> tuple[int, int, float, dict]:
    payload = json.dumps({"seat_ids": [seat_id], "customer_token": customer_token}).encode("utf-8")
    req = Request(
        f"{base_url}/api/holds",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    t0 = time.perf_counter()
    try:
        with urlopen(req, timeout=20) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return resp.status, seat_id, elapsed_ms, body
    except HTTPError as err:
        body = json.loads(err.read().decode("utf-8"))
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return err.code, seat_id, elapsed_ms, body


def main() -> int:
    # Keep output concise by silencing per-request INFO access logs during burst test
    logging.getLogger("seatflow").setLevel(logging.WARNING)

    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "load_test_seatflow.db"
        # Disable only per-IP limit because all 500 virtual clients share 127.0.0.1;
        # per-customer rate limiting remains active.
        server, worker = create_server(
            host="127.0.0.1",
            port=0,
            db_path=db_path,
            seed_demo_sold=True,
            cleanup_interval=5.0,
            rate_limit_customer_max=20,
            rate_limit_ip_max=0,
        )
        host, port = server.server_address[:2]
        base_url = f"http://{host}:{port}"
        srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
        srv_thread.start()

        try:
            with urlopen(f"{base_url}/api/seats", timeout=10) as resp:
                seats_data = json.loads(resp.read().decode("utf-8"))
            avail = [s for s in seats_data["seats"] if s["status"] == "AVAILABLE"][:TARGET_SEAT_COUNT]
            if len(avail) < TARGET_SEAT_COUNT:
                print(f"ERROR: Need {TARGET_SEAT_COUNT} available seats, found {len(avail)}.")
                return 2

            target_ids = [int(s["id"]) for s in avail]
            seat_labels = {int(s["id"]): s["label"] for s in avail}

            tasks = [
                (target_ids[i % TARGET_SEAT_COUNT], f"load-cust-{i:04d}")
                for i in range(TOTAL_REQUESTS)
            ]

            start_wall = time.perf_counter()
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
                results = list(pool.map(lambda args: post_hold(base_url, args[0], args[1]), tasks))
            total_elapsed_s = time.perf_counter() - start_wall

            status_counts = Counter()
            winners_by_seat: dict[int, list[str]] = defaultdict(list)
            latencies_ms: list[float] = []

            for code, seat_id, elapsed_ms, body in results:
                status_counts[code] += 1
                latencies_ms.append(elapsed_ms)
                if code == 201:
                    winners_by_seat[seat_id].append(body.get("customer_token", "unknown"))

            latencies_ms.sort()
            rps = TOTAL_REQUESTS / total_elapsed_s if total_elapsed_s > 0 else 0.0
            p50 = percentile(latencies_ms, 50)
            p95 = percentile(latencies_ms, 95)

            # Verify DB state directly
            conn = db.get_connection(db_path)
            try:
                placeholders = ",".join("?" for _ in target_ids)
                db_rows = conn.execute(
                    f"SELECT id, status, hold_token FROM seats WHERE id IN ({placeholders})",
                    target_ids,
                ).fetchall()
                db_held_count = sum(1 for r in db_rows if r["status"] == "HELD" and r["hold_token"])
                hold_created_logs = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM activity_logs WHERE event_type = 'HOLD_CREATED'"
                ).fetchone()["cnt"]
            finally:
                conn.close()

            print("=== SeatFlow Load Test Summary ===")
            print(f"Requests sent : {TOTAL_REQUESTS} ({TOTAL_REQUESTS // TARGET_SEAT_COUNT} contenders/seat, workers={MAX_WORKERS})")
            print(f"Target seats  : {', '.join(seat_labels[sid] for sid in target_ids)}")
            print(f"Total time    : {total_elapsed_s:.3f}s")
            print(f"Throughput    : {rps:.1f} req/s")
            print(f"Latency p50   : {p50:.2f} ms")
            print(f"Latency p95   : {p95:.2f} ms")
            print(f"HTTP 201      : {status_counts.get(201, 0)}")
            print(f"HTTP 409      : {status_counts.get(409, 0)}")
            other_statuses = {k: v for k, v in status_counts.items() if k not in (201, 409)}
            if other_statuses:
                print(f"Other statuses: {other_statuses}")
            print("Winners per seat:")
            failed = False
            for sid in target_ids:
                cnt = len(winners_by_seat[sid])
                marker = "OK" if cnt == 1 else "FAIL"
                print(f"  Seat {seat_labels[sid]} (id={sid}): {cnt} winner(s) [{marker}]")
                if cnt != 1:
                    failed = True

            print(f"DB HELD seats : {db_held_count}/{TARGET_SEAT_COUNT}")
            print(f"HOLD_CREATED  : {hold_created_logs} activity log row(s)")

            if other_statuses or db_held_count != TARGET_SEAT_COUNT or hold_created_logs != TARGET_SEAT_COUNT:
                failed = True

            if failed:
                print("RESULT: FAILED")
                return 1
            print("RESULT: PASSED (exactly 1 winner per seat, zero double holds)")
            return 0
        finally:
            worker.stop()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    raise SystemExit(main())
