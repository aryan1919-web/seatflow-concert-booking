"""Automated test suite for SeatFlow backend, concurrency, expiry, and HTTP API."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from backend import config, db, service
from backend.server import create_server


def http_json(base_url: str, method: str, path: str, body: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = {"Content-Type": "application/json"}
    if headers:
        req_headers.update(headers)
    req = Request(f"{base_url}{path}", data=data, headers=req_headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class SeatFlowEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmpdir.name) / "test_seatflow.db"
        self.orig_ttl = config.HOLD_TTL_SECONDS
        config.HOLD_TTL_SECONDS = 2  # Fast expiry for automated tests

        self.server, self.worker = create_server(
            host="127.0.0.1",
            port=0,
            db_path=self.db_path,
            seed_demo_sold=True,
            cleanup_interval=0.25,
        )
        host, port = self.server.server_address[:2]
        self.base_url = f"http://{host}:{port}"

        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def tearDown(self) -> None:
        config.HOLD_TTL_SECONDS = self.orig_ttl
        self.worker.stop()
        self.server.shutdown()
        self.server.server_close()
        self._tmpdir.cleanup()

    def _get_available_seat_ids(self, count: int) -> list[int]:
        status, data = http_json(self.base_url, "GET", "/api/seats")
        self.assertEqual(status, 200)
        avail = [s["id"] for s in data["seats"] if s["status"] == "AVAILABLE"]
        self.assertGreaterEqual(len(avail), count)
        return avail[:count]

    def test_01_health_static_and_seats_loaded(self) -> None:
        status, health = http_json(self.base_url, "GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["total_seats"], 12 * 16)

        # Static index served
        with urlopen(f"{self.base_url}/", timeout=5) as resp:
            html = resp.read().decode("utf-8")
            self.assertEqual(resp.status, 200)
            self.assertIn("SeatFlow", html)
            self.assertIn("The Grand Music Festival 2026", html)

        status, seats_payload = http_json(self.base_url, "GET", "/api/seats")
        self.assertEqual(status, 200)
        self.assertEqual(len(seats_payload["seats"]), 192)
        self.assertGreater(seats_payload["summary"]["available"], 150)
        self.assertEqual(seats_payload["summary"]["sold"], len(config.SEED_SOLD_SEATS))

    def test_02_atomic_hold_and_conflict_rejection(self) -> None:
        s1, s2, s3, s4 = self._get_available_seat_ids(4)

        # Customer A holds 3 seats
        status, hold_a = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1, s2, s3], "customer_token": "customer-alpha-1"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(len(hold_a["seats"]), 3)

        # Customer B requests overlapping seat [s4, s2] -> ENTIRE request rejected atomically
        status, err = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s4, s2], "customer_token": "customer-beta-2"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(err["code"], "SEAT_UNAVAILABLE")

        # Verify s4 was NOT partially held (all-or-nothing)
        _, seats_after = http_json(self.base_url, "GET", "/api/seats")
        by_id = {s["id"]: s for s in seats_after["seats"]}
        self.assertEqual(by_id[s4]["status"], "AVAILABLE")
        self.assertEqual(by_id[s1]["status"], "HELD")

    def test_03_concurrent_race_only_one_wins(self) -> None:
        [target_seat] = self._get_available_seat_ids(1)

        def attempt_hold(idx: int) -> tuple[int, dict]:
            return http_json(
                self.base_url,
                "POST",
                "/api/holds",
                {"seat_ids": [target_seat], "customer_token": f"racer-user-{idx:02d}"},
            )

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(attempt_hold, range(12)))

        statuses = [code for code, _ in results]
        self.assertEqual(statuses.count(201), 1, f"Expected exactly 1 winner, got statuses: {statuses}")
        self.assertEqual(statuses.count(409), 11, f"Expected 11 conflicts, got statuses: {statuses}")

    def test_04_automatic_hold_expiration_by_background_worker(self) -> None:
        [s1, s2] = self._get_available_seat_ids(2)
        status, hold = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1, s2], "customer_token": "expiring-customer-1"},
        )
        self.assertEqual(status, 201)
        hold_token = hold["hold_token"]

        # Wait past TTL + background worker sweep
        time.sleep(2.7)

        # Seats automatically released back to AVAILABLE
        _, seats_payload = http_json(self.base_url, "GET", "/api/seats")
        by_id = {s["id"]: s for s in seats_payload["seats"]}
        self.assertEqual(by_id[s1]["status"], "AVAILABLE")
        self.assertEqual(by_id[s2]["status"], "AVAILABLE")

        # Attempting checkout on expired hold returns 410 Gone
        status, err = http_json(
            self.base_url,
            "POST",
            "/api/checkout",
            {
                "hold_token": hold_token,
                "customer_token": "expiring-customer-1",
                "idempotency_key": "idem-expired-1",
            },
        )
        self.assertEqual(status, 410)
        self.assertEqual(err["code"], "HOLD_EXPIRED")

    def test_05_checkout_idempotency_and_reconnection(self) -> None:
        [s1, s2] = self._get_available_seat_ids(2)
        customer = "reconnect-buyer-1"
        status, hold = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1, s2], "customer_token": customer},
        )
        self.assertEqual(status, 201)
        hold_token = hold["hold_token"]

        # Reconnection: retrieve active hold
        status, current = http_json(
            self.base_url,
            "GET",
            f"/api/holds/current?customer_token={customer}",
        )
        self.assertEqual(status, 200)
        self.assertIsNotNone(current["hold"])
        self.assertEqual(current["hold"]["hold_token"], hold_token)

        # Checkout with wrong customer fails (409)
        status, wrong_err = http_json(
            self.base_url,
            "POST",
            "/api/checkout",
            {
                "hold_token": hold_token,
                "customer_token": "intruder-user-99",
                "idempotency_key": "idem-intruder",
            },
        )
        self.assertEqual(status, 409)
        self.assertEqual(wrong_err["code"], "HOLD_NOT_OWNED")

        # First valid checkout succeeds (201)
        idem_key = "idem-valid-order-001"
        status, res1 = http_json(
            self.base_url,
            "POST",
            "/api/checkout",
            {
                "hold_token": hold_token,
                "customer_token": customer,
                "idempotency_key": idem_key,
            },
        )
        self.assertEqual(status, 201)
        self.assertFalse(res1["idempotent_replay"])
        ref1 = res1["booking"]["booking_reference"]

        # Duplicate checkout returns EXACT same booking (200)
        status, res2 = http_json(
            self.base_url,
            "POST",
            "/api/checkout",
            {
                "hold_token": hold_token,
                "customer_token": customer,
                "idempotency_key": idem_key,
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(res2["idempotent_replay"])
        self.assertEqual(res2["booking"]["booking_reference"], ref1)

        # Duplicate checkout even with a different idempotency key for same hold returns same booking
        status, res3 = http_json(
            self.base_url,
            "POST",
            "/api/checkout",
            {
                "hold_token": hold_token,
                "customer_token": customer,
                "idempotency_key": "idem-second-attempt-002",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(res3["idempotent_replay"])
        self.assertEqual(res3["booking"]["booking_reference"], ref1)

        # Bookings history contains exactly ONE booking
        status, history = http_json(
            self.base_url,
            "GET",
            f"/api/bookings?customer_token={customer}",
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(history["bookings"]), 1)
        self.assertEqual(history["bookings"][0]["booking_reference"], ref1)

        # Sold seats stay SOLD even after TTL expires and cleanup runs
        time.sleep(2.4)
        db.cleanup_expired_holds(self.db_path)
        _, seats_after = http_json(self.base_url, "GET", "/api/seats")
        by_id = {s["id"]: s for s in seats_after["seats"]}
        self.assertEqual(by_id[s1]["status"], "SOLD")
        self.assertEqual(by_id[s2]["status"], "SOLD")

        # Cannot cancel a paid hold
        status, cancel_err = http_json(
            self.base_url,
            "POST",
            "/api/holds/cancel",
            {"customer_token": customer, "hold_token": hold_token},
        )
        self.assertEqual(status, 409)

    def test_06_cancel_hold_and_validation_errors(self) -> None:
        [s1] = self._get_available_seat_ids(1)
        customer = "cancel-user-1"
        status, hold = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1], "customer_token": customer},
        )
        self.assertEqual(status, 201)

        # Cancel releases seat back to AVAILABLE
        status, cancel_res = http_json(
            self.base_url,
            "POST",
            "/api/holds/cancel",
            {"customer_token": customer, "hold_token": hold["hold_token"]},
        )
        self.assertEqual(status, 200)
        self.assertTrue(cancel_res["cancelled"])
        self.assertEqual(cancel_res["released_seats"], 1)

        # Now another user can hold s1 immediately
        status, hold2 = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1], "customer_token": "next-customer-2"},
        )
        self.assertEqual(status, 201)

        # Invalid request payloads
        status, _ = http_json(self.base_url, "POST", "/api/holds", {"seat_ids": [], "customer_token": customer})
        self.assertEqual(status, 400)

        status, _ = http_json(self.base_url, "POST", "/api/holds", {"seat_ids": [999999], "customer_token": customer})
        self.assertEqual(status, 404)

        status, _ = http_json(
            self.base_url,
            "POST",
            "/api/checkout",
            {"hold_token": "nonexistent-hold-token", "customer_token": customer},
        )
        self.assertEqual(status, 404)

    def test_07_database_uniqueness_prevents_double_booking(self) -> None:
        # Even if someone bypasses service code, SQLite UNIQUE(seat_id) blocks duplicate booking_items
        conn = db.get_connection(self.db_path)
        try:
            existing_item = conn.execute("SELECT booking_id, seat_id, price FROM booking_items LIMIT 1").fetchone()
            self.assertIsNotNone(existing_item)
            with self.assertRaises(Exception):
                conn.execute(
                    "INSERT INTO booking_items (booking_id, seat_id, price) VALUES (?, ?, ?)",
                    (existing_item["booking_id"], existing_item["seat_id"], existing_item["price"]),
                )
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
