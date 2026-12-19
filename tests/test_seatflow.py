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

    def test_08_reusing_idempotency_key_for_different_hold_rejected(self) -> None:
        [s1, s2] = self._get_available_seat_ids(2)
        customer = "idem-reuse-buyer"
        shared_key = "idem-shared-key-001"

        # Hold and checkout seat 1 with shared_key
        status, hold1 = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1], "customer_token": customer},
        )
        self.assertEqual(status, 201)

        status, co1 = http_json(
            self.base_url,
            "POST",
            "/api/checkout",
            {"hold_token": hold1["hold_token"], "customer_token": customer, "idempotency_key": shared_key},
        )
        self.assertEqual(status, 201)
        self.assertEqual(co1["booking"]["status"], "PAID")

        # Hold seat 2 and attempt checkout reusing the exact same idempotency key
        status, hold2 = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s2], "customer_token": customer},
        )
        self.assertEqual(status, 201)

        status, conflict = http_json(
            self.base_url,
            "POST",
            "/api/checkout",
            {"hold_token": hold2["hold_token"], "customer_token": customer, "idempotency_key": shared_key},
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["code"], "IDEMPOTENCY_CONFLICT")

        # Seat 2 must still be HELD (not mistakenly SOLD or lost)
        _, seats_after = http_json(self.base_url, "GET", "/api/seats")
        by_id = {s["id"]: s for s in seats_after["seats"]}
        self.assertEqual(by_id[s2]["status"], "HELD")

    def test_09_other_customer_cannot_cancel_hold(self) -> None:
        [s1] = self._get_available_seat_ids(1)
        owner = "hold-owner-cust"
        attacker = "other-cust-attacker"

        status, hold = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1], "customer_token": owner},
        )
        self.assertEqual(status, 201)

        # Attacker attempts to cancel owner's hold
        status, err = http_json(
            self.base_url,
            "POST",
            "/api/holds/cancel",
            {"customer_token": attacker, "hold_token": hold["hold_token"]},
        )
        self.assertEqual(status, 409)
        self.assertEqual(err["code"], "HOLD_NOT_OWNED")

        # Owner's hold remains active and seat stays HELD
        status, current = http_json(
            self.base_url,
            "GET",
            f"/api/holds/current?customer_token={owner}",
        )
        self.assertEqual(status, 200)
        self.assertIsNotNone(current["hold"])
        self.assertEqual(current["hold"]["hold_token"], hold["hold_token"])

    def test_10_twenty_concurrent_customers_one_winner(self) -> None:
        [target_seat] = self._get_available_seat_ids(1)

        def race(idx: int) -> tuple[int, dict]:
            return http_json(
                self.base_url,
                "POST",
                "/api/holds",
                {"seat_ids": [target_seat], "customer_token": f"crowd-user-{idx:02d}"},
            )

        with ThreadPoolExecutor(max_workers=20) as pool:
            results = list(pool.map(race, range(20)))

        statuses = [code for code, _ in results]
        self.assertEqual(statuses.count(201), 1, f"Expected exactly 1 winner out of 20, got: {statuses}")
        self.assertEqual(statuses.count(409), 19, f"Expected 19 conflicts out of 20, got: {statuses}")

        # Verify activity feed logged exactly ONE HOLD_CREATED for the winner (no rolled-back phantoms)
        status, act = http_json(self.base_url, "GET", "/api/activity?limit=50")
        self.assertEqual(status, 200)
        hold_created_events = [a for a in act["activities"] if a["event_type"] == "HOLD_CREATED"]
        self.assertEqual(len(hold_created_events), 1)

    def test_11_session_reconnection_and_event_date_consistency(self) -> None:
        [s1] = self._get_available_seat_ids(1)
        customer = "reconn-session-user"

        status, hold = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1], "customer_token": customer},
        )
        self.assertEqual(status, 201)

        # Simulate fresh page load: fetch seats, current hold, and bookings with same token
        status, seats_payload = http_json(self.base_url, "GET", f"/api/seats?customer_token={customer}")
        self.assertEqual(status, 200)
        self.assertEqual(seats_payload["event"]["date"], "Saturday, 26 December 2026")
        by_id = {s["id"]: s for s in seats_payload["seats"]}
        self.assertTrue(by_id[s1]["owned_by_me"])

        status, current = http_json(self.base_url, "GET", f"/api/holds/current?customer_token={customer}")
        self.assertEqual(status, 200)
        self.assertEqual(current["hold"]["hold_token"], hold["hold_token"])

        status, bookings_resp = http_json(self.base_url, "GET", f"/api/bookings?customer_token={customer}")
        self.assertEqual(status, 200)
        self.assertEqual(bookings_resp["event"]["date"], "Saturday, 26 December 2026")

    def test_12_expired_hold_rejected_even_before_worker_sweep(self) -> None:
        # Use a long interval check by backdating hold expiry directly in SQLite
        [s1] = self._get_available_seat_ids(1)
        customer = "direct-expire-user"
        status, hold = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1], "customer_token": customer},
        )
        self.assertEqual(status, 201)
        hold_token = hold["hold_token"]

        past_iso = "2020-01-01T00:00:00.000000Z"
        conn = db.get_connection(self.db_path)
        try:
            conn.execute("UPDATE seats SET held_until = ? WHERE hold_token = ?", (past_iso, hold_token))
            conn.execute("UPDATE hold_records SET expires_at = ? WHERE hold_token = ?", (past_iso, hold_token))
        finally:
            conn.close()

        # Checkout must reject with 410 Gone and release seat immediately
        status, err = http_json(
            self.base_url,
            "POST",
            "/api/checkout",
            {"hold_token": hold_token, "customer_token": customer, "idempotency_key": "idem-direct-exp"},
        )
        self.assertEqual(status, 410)
        self.assertEqual(err["code"], "HOLD_EXPIRED")

        _, seats_after = http_json(self.base_url, "GET", "/api/seats")
        by_id = {s["id"]: s for s in seats_after["seats"]}
        self.assertEqual(by_id[s1]["status"], "AVAILABLE")

    def test_13_live_analytics_and_activity_feed_accuracy(self) -> None:
        # Baseline analytics from seeded DB
        status, base_analytics = http_json(self.base_url, "GET", "/api/analytics")
        self.assertEqual(status, 200)
        self.assertEqual(base_analytics["total_seats"], 192)
        self.assertEqual(base_analytics["sold_seats"], len(config.SEED_SOLD_SEATS))
        initial_revenue = base_analytics["total_revenue"]
        initial_bookings = base_analytics["confirmed_bookings_count"]

        [s1, s2] = self._get_available_seat_ids(2)
        customer = "analytics-buyer-1"
        status, hold = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1, s2], "customer_token": customer},
        )
        self.assertEqual(status, 201)

        # Held count increases while revenue remains unchanged
        _, during_hold = http_json(self.base_url, "GET", "/api/analytics")
        self.assertEqual(during_hold["held_seats"], 2)
        self.assertEqual(during_hold["total_revenue"], initial_revenue)

        # Complete checkout
        status, co = http_json(
            self.base_url,
            "POST",
            "/api/checkout",
            {"hold_token": hold["hold_token"], "customer_token": customer, "idempotency_key": "idem-analytics-1"},
        )
        self.assertEqual(status, 201)
        added_amount = co["booking"]["amount"]

        # Revenue, sold count, bookings count, and occupancy all update accurately from DB
        _, after_co = http_json(self.base_url, "GET", "/api/analytics")
        self.assertEqual(after_co["held_seats"], 0)
        self.assertEqual(after_co["sold_seats"], base_analytics["sold_seats"] + 2)
        self.assertEqual(after_co["confirmed_bookings_count"], initial_bookings + 1)
        self.assertEqual(after_co["total_revenue"], initial_revenue + added_amount)
        expected_occ = round((after_co["sold_seats"] / 192) * 100, 1)
        self.assertEqual(after_co["occupancy_pct"], expected_occ)

        # Activity feed contains HOLD_CREATED, PAYMENT_DEMO_COMPLETED, BOOKING_CONFIRMED
        _, act = http_json(self.base_url, "GET", "/api/activity?limit=20")
        event_types = {a["event_type"] for a in act["activities"]}
        self.assertIn("HOLD_CREATED", event_types)
        self.assertIn("PAYMENT_DEMO_COMPLETED", event_types)
        self.assertIn("BOOKING_CONFIRMED", event_types)

        # Verify cancel also emits HOLD_CANCELLED
        [s3] = self._get_available_seat_ids(1)
        status, hold_c = http_json(self.base_url, "POST", "/api/holds", {"seat_ids": [s3], "customer_token": "cancel-log-user"})
        self.assertEqual(status, 201)
        status, _ = http_json(self.base_url, "POST", "/api/holds/cancel", {"customer_token": "cancel-log-user", "hold_token": hold_c["hold_token"]})
        self.assertEqual(status, 200)
        _, act2 = http_json(self.base_url, "GET", "/api/activity?limit=20")
        event_types_2 = {a["event_type"] for a in act2["activities"]}
        self.assertIn("HOLD_CANCELLED", event_types_2)

    def test_14_paying_hold_protected_from_expiry_sweep(self) -> None:
        [s1, s2] = self._get_available_seat_ids(2)
        customer = "paying-grace-user"
        status, hold = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1], "customer_token": customer},
        )
        self.assertEqual(status, 201)
        hold_token = hold["hold_token"]

        # Simulate hold whose normal TTL expired, but payment started 5 seconds ago (inside 30s grace window)
        past_expiry = "2020-01-01T00:00:00.000000Z"
        recent_payment_start = db.utc_iso()
        conn = db.get_connection(self.db_path)
        try:
            conn.execute(
                "UPDATE seats SET held_until = ? WHERE hold_token = ?",
                (past_expiry, hold_token),
            )
            conn.execute(
                "UPDATE hold_records SET status = 'PAYING', expires_at = ?, payment_started_at = ? WHERE hold_token = ?",
                (past_expiry, recent_payment_start, hold_token),
            )
        finally:
            conn.close()

        # Background sweeper must NOT release this PAYING hold
        released = db.cleanup_expired_holds(self.db_path)
        self.assertEqual(released, 0)

        _, seats_after_sweep = http_json(self.base_url, "GET", "/api/seats")
        by_id = {s["id"]: s for s in seats_after_sweep["seats"]}
        self.assertEqual(by_id[s1]["status"], "HELD")

        # Cannot cancel while payment is in flight
        status, cancel_err = http_json(
            self.base_url,
            "POST",
            "/api/holds/cancel",
            {"customer_token": customer, "hold_token": hold_token},
        )
        self.assertEqual(status, 409)
        self.assertEqual(cancel_err["code"], "PAYMENT_IN_PROGRESS")

        # Checkout inside grace window still completes cleanly (201 PAID)
        status, co = http_json(
            self.base_url,
            "POST",
            "/api/checkout",
            {"hold_token": hold_token, "customer_token": customer, "idempotency_key": "idem-grace-ok"},
        )
        self.assertEqual(status, 201)
        self.assertEqual(co["booking"]["status"], "PAID")

        # Stale PAYING hold (payment_started_at > 30s ago) MUST be expired by sweeper
        stale_customer = "paying-stale-user"
        status, hold2 = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s2], "customer_token": stale_customer},
        )
        self.assertEqual(status, 201)
        stale_token = hold2["hold_token"]
        stale_start = "2020-01-01T00:00:00.000000Z"
        conn = db.get_connection(self.db_path)
        try:
            conn.execute("UPDATE seats SET held_until = ? WHERE hold_token = ?", (past_expiry, stale_token))
            conn.execute(
                "UPDATE hold_records SET status = 'PAYING', expires_at = ?, payment_started_at = ? WHERE hold_token = ?",
                (past_expiry, stale_start, stale_token),
            )
        finally:
            conn.close()

        released_stale = db.cleanup_expired_holds(self.db_path)
        self.assertEqual(released_stale, 1)

        _, seats_final = http_json(self.base_url, "GET", "/api/seats")
        by_id_final = {s["id"]: s for s in seats_final["seats"]}
        self.assertEqual(by_id_final[s2]["status"], "AVAILABLE")

    def test_15_checkout_racing_with_expiry_sweep(self) -> None:
        # Run 8 concurrent trials right at the expiry boundary
        available = self._get_available_seat_ids(8)
        for i, seat_id in enumerate(available):
            customer = f"race-exp-cust-{i:02d}"
            status, hold = http_json(
                self.base_url,
                "POST",
                "/api/holds",
                {"seat_ids": [seat_id], "customer_token": customer},
            )
            self.assertEqual(status, 201)
            hold_token = hold["hold_token"]

            # Put expiry just in the past so whichever transaction acquires BEGIN IMMEDIATE first wins cleanly
            past_iso = "2020-01-01T00:00:00.000000Z" if i % 2 == 0 else db.utc_iso(db.utc_now())
            if i % 2 == 1:
                # Set expiry ~150ms in the future and pause briefly so checkout & sweep truly overlap
                from datetime import timedelta
                near_iso = db.utc_iso(db.utc_now() + timedelta(milliseconds=120))
                conn = db.get_connection(self.db_path)
                try:
                    conn.execute("UPDATE seats SET held_until = ? WHERE hold_token = ?", (near_iso, hold_token))
                    conn.execute("UPDATE hold_records SET expires_at = ? WHERE hold_token = ?", (near_iso, hold_token))
                finally:
                    conn.close()
                time.sleep(0.115)
            else:
                conn = db.get_connection(self.db_path)
                try:
                    conn.execute("UPDATE seats SET held_until = ? WHERE hold_token = ?", (past_iso, hold_token))
                    conn.execute("UPDATE hold_records SET expires_at = ? WHERE hold_token = ?", (past_iso, hold_token))
                finally:
                    conn.close()

            barrier = threading.Barrier(2)

            def do_checkout() -> tuple[int, dict]:
                barrier.wait()
                return http_json(
                    self.base_url,
                    "POST",
                    "/api/checkout",
                    {"hold_token": hold_token, "customer_token": customer, "idempotency_key": f"idem-race-{i}"},
                )

            def do_sweep() -> int:
                barrier.wait()
                return db.cleanup_expired_holds(self.db_path)

            with ThreadPoolExecutor(max_workers=2) as pool:
                f_co = pool.submit(do_checkout)
                f_sw = pool.submit(do_sweep)
                co_status, _ = f_co.result()
                _ = f_sw.result()

            self.assertIn(co_status, (201, 410))

            conn = db.get_connection(self.db_path)
            try:
                seat_row = conn.execute("SELECT status, booking_id FROM seats WHERE id = ?", (seat_id,)).fetchone()
                booking_cnt = conn.execute("SELECT COUNT(*) AS c FROM booking_items WHERE seat_id = ?", (seat_id,)).fetchone()["c"]
                rejected_logs = conn.execute(
                    "SELECT COUNT(*) AS c FROM activity_logs WHERE event_type = 'CHECKOUT_EXPIRED_REJECTED' AND reference_token = ?",
                    (hold_token[-10:],),
                ).fetchone()["c"]
            finally:
                conn.close()

            if co_status == 201:
                self.assertEqual(seat_row["status"], "SOLD")
                self.assertEqual(booking_cnt, 1)
                self.assertEqual(rejected_logs, 0)
            else:
                self.assertEqual(seat_row["status"], "AVAILABLE")
                self.assertEqual(booking_cnt, 0)
                self.assertEqual(rejected_logs, 1)

    def test_16_one_active_hold_per_customer_anti_hoarding(self) -> None:
        [s1, s2] = self._get_available_seat_ids(2)
        hoarder = "anti-hoard-cust-1"

        status, hold1 = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s1], "customer_token": hoarder},
        )
        self.assertEqual(status, 201)
        self.assertIn("hold_token", hold1)

        # Second active hold from the same customer MUST be rejected with 409
        status, err = http_json(
            self.base_url,
            "POST",
            "/api/holds",
            {"seat_ids": [s2], "customer_token": hoarder},
        )
        self.assertEqual(status, 409)
        self.assertEqual(err["code"], "ACTIVE_HOLD_EXISTS")
        self.assertIn("one active hold", err["error"].lower())

        # Seat 2 must remain AVAILABLE
        _, seats_after = http_json(self.base_url, "GET", "/api/seats")
        by_id = {s["id"]: s for s in seats_after["seats"]}
        self.assertEqual(by_id[s2]["status"], "AVAILABLE")

    def test_17_rate_limit_per_customer_token(self) -> None:
        [s1] = self._get_available_seat_ids(1)
        spammer = "rate-limit-cust-01"
        statuses = []
        last_body: dict = {}
        for _ in range(21):
            code, body = http_json(
                self.base_url,
                "POST",
                "/api/holds",
                {"seat_ids": [s1], "customer_token": spammer},
            )
            statuses.append(code)
            last_body = body

        self.assertNotIn(429, statuses[:20])
        self.assertEqual(statuses[20], 429)
        self.assertEqual(last_body["code"], "RATE_LIMITED")
        self.assertEqual(last_body["details"]["scope"], "customer")

    def test_18_rate_limit_per_ip(self) -> None:
        [s1] = self._get_available_seat_ids(1)
        statuses = []
        last_body: dict = {}
        for i in range(21):
            code, body = http_json(
                self.base_url,
                "POST",
                "/api/holds",
                {"seat_ids": [s1], "customer_token": f"ip-limit-user-{i:02d}"},
            )
            statuses.append(code)
            last_body = body

        self.assertNotIn(429, statuses[:20])
        self.assertEqual(statuses[20], 429)
        self.assertEqual(last_body["code"], "RATE_LIMITED")
        self.assertEqual(last_body["details"]["scope"], "ip")


if __name__ == "__main__":
    unittest.main(verbosity=2)
