"""Core SeatFlow booking service with atomic SQLite transactions."""

from __future__ import annotations

import re
import sqlite3
import uuid
from datetime import timedelta
from pathlib import Path
from typing import Any, Optional

from backend import config
from backend.db import (
    expire_holds_in_tx,
    get_connection,
    log_activity_in_tx,
    payment_grace_cutoff_iso,
    utc_iso,
    utc_now,
)

TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{4,128}$")


class ServiceError(Exception):
    """Domain exception mapped to an HTTP status code."""

    def __init__(self, status_code: int, message: str, code: str = "ERROR", details: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.code = code
        self.details = details or {}


def validate_token(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ServiceError(400, f"{field_name} must be a non-empty string.", "INVALID_TOKEN")
    cleaned = value.strip()
    if not TOKEN_PATTERN.match(cleaned):
        raise ServiceError(
            400,
            f"{field_name} must be 4-128 characters using letters, numbers, '.', '_', ':', or '-'.",
            "INVALID_TOKEN",
        )
    return cleaned


def _format_seat_label(row_label: str, seat_number: int) -> str:
    return f"{row_label}{seat_number}"


def _serialize_seat(row: sqlite3.Row, customer_token: Optional[str] = None, my_hold_tokens: Optional[set[str]] = None) -> dict[str, Any]:
    status = row["status"]
    hold_token = row["hold_token"]
    owned_by_me = bool(
        status == "HELD"
        and hold_token
        and my_hold_tokens
        and hold_token in my_hold_tokens
    )
    return {
        "id": row["id"],
        "event_id": row["event_id"],
        "section": row["section"],
        "row_label": row["row_label"],
        "seat_number": row["seat_number"],
        "label": _format_seat_label(row["row_label"], row["seat_number"]),
        "price": row["price"],
        "status": status,
        "held_until": row["held_until"] if status == "HELD" else None,
        "owned_by_me": owned_by_me,
        "sold": status == "SOLD",
    }


def _generate_booking_reference(conn: sqlite3.Connection) -> str:
    for _ in range(10):
        candidate = f"SF-{uuid.uuid4().hex[:8].upper()}"
        exists = conn.execute(
            "SELECT 1 FROM bookings WHERE booking_reference = ?",
            (candidate,),
        ).fetchone()
        if not exists:
            return candidate
    return f"SF-{uuid.uuid4().hex[:12].upper()}"


def _fetch_booking_with_items(conn: sqlite3.Connection, booking_row: sqlite3.Row) -> dict[str, Any]:
    items = conn.execute(
        """
        SELECT bi.seat_id, bi.price, s.section, s.row_label, s.seat_number
        FROM booking_items bi
        JOIN seats s ON s.id = bi.seat_id
        WHERE bi.booking_id = ?
        ORDER BY s.row_label, s.seat_number
        """,
        (booking_row["id"],),
    ).fetchall()
    seats = [
        {
            "id": item["seat_id"],
            "section": item["section"],
            "row_label": item["row_label"],
            "seat_number": item["seat_number"],
            "label": _format_seat_label(item["row_label"], item["seat_number"]),
            "price": item["price"],
        }
        for item in items
    ]
    return {
        "id": booking_row["id"],
        "booking_reference": booking_row["booking_reference"],
        "hold_token": booking_row["hold_token"],
        "customer_token": booking_row["customer_token"],
        "idempotency_key": booking_row["idempotency_key"],
        "amount": booking_row["amount"],
        "status": booking_row["status"],
        "payment_mode": "DEMO",
        "created_at": booking_row["created_at"],
        "seats": seats,
        "seat_labels": [s["label"] for s in seats],
    }


def get_health(db_path: Optional[Path] = None) -> dict[str, Any]:
    conn = get_connection(db_path)
    try:
        seat_count = conn.execute("SELECT COUNT(*) AS cnt FROM seats").fetchone()["cnt"]
        return {
            "status": "ok",
            "service": "SeatFlow",
            "server_time": utc_iso(),
            "database": "sqlite",
            "total_seats": seat_count,
            "hold_ttl_seconds": config.HOLD_TTL_SECONDS,
        }
    finally:
        conn.close()


def get_seats(customer_token: Optional[str] = None, db_path: Optional[Path] = None) -> dict[str, Any]:
    cleaned_customer: Optional[str] = None
    if customer_token:
        cleaned_customer = customer_token.strip()
        if cleaned_customer and not TOKEN_PATTERN.match(cleaned_customer):
            cleaned_customer = None

    conn = get_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            now_iso = utc_iso()
            expired_released = expire_holds_in_tx(conn, now_iso)

            my_hold_tokens: set[str] = set()
            if cleaned_customer:
                grace_cutoff = payment_grace_cutoff_iso(now_iso)
                hold_rows = conn.execute(
                    """
                    SELECT hold_token FROM hold_records
                    WHERE customer_token = ?
                      AND (
                          (status = 'ACTIVE' AND expires_at > ?)
                          OR (status = 'PAYING' AND payment_started_at IS NOT NULL AND payment_started_at > ?)
                      )
                    """,
                    (cleaned_customer, now_iso, grace_cutoff),
                ).fetchall()
                my_hold_tokens = {r["hold_token"] for r in hold_rows}

            rows = conn.execute(
                """
                SELECT id, event_id, section, row_label, seat_number, price, status, hold_token, held_until
                FROM seats
                WHERE event_id = ?
                ORDER BY row_label, seat_number
                """,
                (config.EVENT_ID,),
            ).fetchall()
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        seats = [_serialize_seat(r, cleaned_customer, my_hold_tokens) for r in rows]
        summary = {
            "total": len(seats),
            "available": sum(1 for s in seats if s["status"] == "AVAILABLE"),
            "held": sum(1 for s in seats if s["status"] == "HELD"),
            "held_by_me": sum(1 for s in seats if s["owned_by_me"]),
            "sold": sum(1 for s in seats if s["status"] == "SOLD"),
        }
        return {
            "event": config.EVENT_INFO,
            "sections": config.SEAT_SECTIONS,
            "seats_per_row": config.SEATS_PER_ROW,
            "hold_ttl_seconds": config.HOLD_TTL_SECONDS,
            "server_time": now_iso,
            "expired_released": expired_released,
            "summary": summary,
            "seats": seats,
        }
    finally:
        conn.close()


def create_hold(
    seat_ids: Any,
    customer_token: Any,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    customer = validate_token(customer_token, "customer_token")

    if not isinstance(seat_ids, list) or len(seat_ids) == 0:
        raise ServiceError(400, "seat_ids must be a non-empty list of seat IDs.", "INVALID_SEAT_IDS")
    if len(seat_ids) > config.MAX_SEATS_PER_HOLD:
        raise ServiceError(
            400,
            f"You can hold at most {config.MAX_SEATS_PER_HOLD} seats in a single booking.",
            "TOO_MANY_SEATS",
        )

    parsed_ids: list[int] = []
    seen: set[int] = set()
    for raw_id in seat_ids:
        if isinstance(raw_id, bool) or not isinstance(raw_id, int) or raw_id <= 0:
            raise ServiceError(400, "Each seat_id must be a positive integer.", "INVALID_SEAT_IDS")
        if raw_id in seen:
            raise ServiceError(400, "Duplicate seat IDs are not allowed in one hold request.", "DUPLICATE_SEAT_IDS")
        seen.add(raw_id)
        parsed_ids.append(raw_id)

    conn = get_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            now = utc_now()
            now_iso = utc_iso(now)
            expire_holds_in_tx(conn, now_iso)

            placeholders = ",".join("?" for _ in parsed_ids)
            rows = conn.execute(
                f"""
                SELECT id, event_id, section, row_label, seat_number, price, status, hold_token, held_until
                FROM seats
                WHERE event_id = ? AND id IN ({placeholders})
                ORDER BY row_label, seat_number
                """,
                [config.EVENT_ID, *parsed_ids],
            ).fetchall()

            found_ids = {int(r["id"]) for r in rows}
            missing_ids = [sid for sid in parsed_ids if sid not in found_ids]
            if missing_ids:
                conn.execute("ROLLBACK")
                raise ServiceError(
                    404,
                    f"Seats not found: {missing_ids}",
                    "SEAT_NOT_FOUND",
                    {"missing_seat_ids": missing_ids},
                )

            unavailable = []
            for r in rows:
                if r["status"] != "AVAILABLE":
                    unavailable.append(
                        {
                            "id": r["id"],
                            "label": _format_seat_label(r["row_label"], r["seat_number"]),
                            "status": r["status"],
                        }
                    )

            if unavailable:
                labels = ", ".join(item["label"] for item in unavailable)
                conn.execute("ROLLBACK")
                raise ServiceError(
                    409,
                    f"One or more selected seats are no longer available: {labels}.",
                    "SEAT_UNAVAILABLE",
                    {"unavailable_seats": unavailable},
                )

            # Release any previous active hold by the same customer? No — keep it strict:
            # prompt requires checking all requested seats are available; a customer can hold
            # a new set cleanly after cancelling, or replace cleanly? Wait: if a user selects
            # 2 seats, clicks Hold, then wants to add/change, we show their active hold panel
            # with Cancel Hold and Proceed to Payment. Keeping one active hold per user is super clean.
            grace_cutoff = payment_grace_cutoff_iso(now_iso)
            existing_hold = conn.execute(
                """
                SELECT hold_token, status FROM hold_records
                WHERE customer_token = ?
                  AND (
                      (status = 'ACTIVE' AND expires_at > ?)
                      OR (status = 'PAYING' AND payment_started_at IS NOT NULL AND payment_started_at > ?)
                  )
                LIMIT 1
                """,
                (customer, now_iso, grace_cutoff),
            ).fetchone()
            if existing_hold:
                conn.execute("ROLLBACK")
                raise ServiceError(
                    409,
                    "You already have an active seat hold. Only one active hold is allowed per customer — complete payment or cancel it before holding new seats.",
                    "ACTIVE_HOLD_EXISTS",
                    {"active_hold_token": existing_hold["hold_token"], "status": existing_hold["status"]},
                )

            hold_token = f"hold-{uuid.uuid4().hex}"
            held_until_dt = now + timedelta(seconds=config.HOLD_TTL_SECONDS)
            held_until_iso = utc_iso(held_until_dt)

            conn.execute(
                """
                INSERT INTO hold_records (hold_token, customer_token, expires_at, status, created_at)
                VALUES (?, ?, ?, 'ACTIVE', ?)
                """,
                (hold_token, customer, held_until_iso, now_iso),
            )

            update_cur = conn.execute(
                f"""
                UPDATE seats
                SET status = 'HELD', hold_token = ?, held_until = ?
                WHERE event_id = ? AND id IN ({placeholders}) AND status = 'AVAILABLE'
                """,
                [hold_token, held_until_iso, config.EVENT_ID, *parsed_ids],
            )
            if update_cur.rowcount != len(parsed_ids):
                conn.execute("ROLLBACK")
                raise ServiceError(
                    409,
                    "Seat availability changed during the transaction. No seats were held.",
                    "HOLD_CONFLICT",
                )

            updated_rows = conn.execute(
                f"""
                SELECT id, event_id, section, row_label, seat_number, price, status, hold_token, held_until
                FROM seats
                WHERE hold_token = ?
                ORDER BY row_label, seat_number
                """,
                (hold_token,),
            ).fetchall()

            labels_summary = ", ".join(_format_seat_label(r["row_label"], r["seat_number"]) for r in updated_rows)
            log_activity_in_tx(
                conn,
                "HOLD_CREATED",
                f"Held {len(updated_rows)} seat(s): {labels_summary} ({config.HOLD_TTL_SECONDS}s TTL).",
                reference_token=hold_token[-10:],
                customer_token=customer,
                created_at=now_iso,
            )

            conn.execute("COMMIT")
        except ServiceError:
            raise
        except Exception:
            conn.execute("ROLLBACK")
            raise

        seats_out = [_serialize_seat(r, customer, {hold_token}) for r in updated_rows]
        total_amount = sum(int(s["price"]) for s in seats_out)
        return {
            "hold_token": hold_token,
            "customer_token": customer,
            "held_until": held_until_iso,
            "server_time": now_iso,
            "ttl_seconds": config.HOLD_TTL_SECONDS,
            "seats": seats_out,
            "seat_labels": [s["label"] for s in seats_out],
            "total_amount": total_amount,
        }
    finally:
        conn.close()


def get_current_hold(customer_token: Any, db_path: Optional[Path] = None) -> dict[str, Any]:
    customer = validate_token(customer_token, "customer_token")

    conn = get_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            now_iso = utc_iso()
            expire_holds_in_tx(conn, now_iso)

            grace_cutoff = payment_grace_cutoff_iso(now_iso)
            hold_row = conn.execute(
                """
                SELECT hold_token, customer_token, expires_at, status, payment_started_at, created_at
                FROM hold_records
                WHERE customer_token = ?
                  AND (
                      (status = 'ACTIVE' AND expires_at > ?)
                      OR (status = 'PAYING' AND payment_started_at IS NOT NULL AND payment_started_at > ?)
                  )
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (customer, now_iso, grace_cutoff),
            ).fetchone()

            if not hold_row:
                conn.execute("COMMIT")
                return {
                    "hold": None,
                    "server_time": now_iso,
                }

            hold_token = hold_row["hold_token"]
            is_paying = hold_row["status"] == "PAYING"
            if is_paying:
                seat_rows = conn.execute(
                    """
                    SELECT id, event_id, section, row_label, seat_number, price, status, hold_token, held_until
                    FROM seats
                    WHERE hold_token = ? AND status = 'HELD'
                    ORDER BY row_label, seat_number
                    """,
                    (hold_token,),
                ).fetchall()
            else:
                seat_rows = conn.execute(
                    """
                    SELECT id, event_id, section, row_label, seat_number, price, status, hold_token, held_until
                    FROM seats
                    WHERE hold_token = ? AND status = 'HELD' AND held_until > ?
                    ORDER BY row_label, seat_number
                    """,
                    (hold_token, now_iso),
                ).fetchall()

            if not seat_rows:
                conn.execute(
                    "UPDATE hold_records SET status = 'EXPIRED' WHERE hold_token = ? AND status IN ('ACTIVE', 'PAYING')",
                    (hold_token,),
                )
                conn.execute("COMMIT")
                return {
                    "hold": None,
                    "server_time": now_iso,
                }

            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        seats_out = [_serialize_seat(r, customer, {hold_token}) for r in seat_rows]
        return {
            "server_time": now_iso,
            "hold": {
                "hold_token": hold_token,
                "customer_token": customer,
                "status": hold_row["status"],
                "payment_started_at": hold_row["payment_started_at"],
                "held_until": hold_row["expires_at"],
                "created_at": hold_row["created_at"],
                "seats": seats_out,
                "seat_labels": [s["label"] for s in seats_out],
                "total_amount": sum(int(s["price"]) for s in seats_out),
            },
        }
    finally:
        conn.close()


def cancel_hold(
    customer_token: Any,
    hold_token: Optional[str] = None,
    db_path: Optional[Path] = None,
) -> dict[str, Any]:
    customer = validate_token(customer_token, "customer_token")
    cleaned_hold = validate_token(hold_token, "hold_token") if hold_token is not None else None

    conn = get_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            now_iso = utc_iso()
            expire_holds_in_tx(conn, now_iso)

            if cleaned_hold:
                hold_row = conn.execute(
                    "SELECT hold_token, customer_token, status FROM hold_records WHERE hold_token = ?",
                    (cleaned_hold,),
                ).fetchone()
                if not hold_row:
                    conn.execute("ROLLBACK")
                    raise ServiceError(404, "Hold not found.", "HOLD_NOT_FOUND")
                if hold_row["customer_token"] != customer:
                    conn.execute("ROLLBACK")
                    raise ServiceError(409, "You do not own this hold.", "HOLD_NOT_OWNED")
                if hold_row["status"] == "COMPLETED":
                    conn.execute("ROLLBACK")
                    raise ServiceError(409, "This hold has already been paid and converted to a booking.", "HOLD_ALREADY_PAID")
                if hold_row["status"] == "PAYING":
                    conn.execute("ROLLBACK")
                    raise ServiceError(409, "Payment is currently in progress for this hold and cannot be cancelled right now.", "PAYMENT_IN_PROGRESS")
                if hold_row["status"] != "ACTIVE":
                    conn.execute("COMMIT")
                    return {
                        "cancelled": False,
                        "released_seats": 0,
                        "message": f"Hold is already {hold_row['status'].lower()}.",
                        "server_time": now_iso,
                    }
                target_tokens = [cleaned_hold]
            else:
                active_rows = conn.execute(
                    """
                    SELECT hold_token FROM hold_records
                    WHERE customer_token = ? AND status = 'ACTIVE'
                    """,
                    (customer,),
                ).fetchall()
                target_tokens = [r["hold_token"] for r in active_rows]

            if not target_tokens:
                conn.execute("COMMIT")
                return {
                    "cancelled": False,
                    "released_seats": 0,
                    "message": "No active hold to cancel.",
                    "server_time": now_iso,
                }

            placeholders = ",".join("?" for _ in target_tokens)
            held_before_rows = conn.execute(
                f"""
                SELECT hold_token, row_label, seat_number
                FROM seats
                WHERE hold_token IN ({placeholders}) AND status = 'HELD'
                ORDER BY row_label, seat_number
                """,
                target_tokens,
            ).fetchall()

            cur = conn.execute(
                f"""
                UPDATE seats
                SET status = 'AVAILABLE', hold_token = NULL, held_until = NULL
                WHERE hold_token IN ({placeholders}) AND status = 'HELD'
                """,
                target_tokens,
            )
            released = cur.rowcount

            conn.execute(
                f"""
                UPDATE hold_records
                SET status = 'CANCELLED'
                WHERE hold_token IN ({placeholders}) AND status = 'ACTIVE'
                """,
                target_tokens,
            )

            cancelled_labels = ", ".join(
                _format_seat_label(r["row_label"], r["seat_number"]) for r in held_before_rows
            )
            if released > 0:
                log_activity_in_tx(
                    conn,
                    "HOLD_CANCELLED",
                    f"Hold cancelled — released {released} seat(s): {cancelled_labels}.",
                    reference_token=target_tokens[0][-10:],
                    customer_token=customer,
                    created_at=now_iso,
                )

            conn.execute("COMMIT")
        except ServiceError:
            raise
        except Exception:
            conn.execute("ROLLBACK")
            raise

        return {
            "cancelled": True,
            "released_seats": released,
            "hold_tokens": target_tokens,
            "server_time": now_iso,
        }
    finally:
        conn.close()


def checkout(
    hold_token: Any,
    customer_token: Any,
    idempotency_key: Any = None,
    db_path: Optional[Path] = None,
) -> tuple[dict[str, Any], int]:
    """Confirm a valid active hold into a PAID demo booking.

    Returns (payload, status_code) where status_code is 201 on fresh booking
    and 200 on idempotent replay.
    """
    cleaned_hold = validate_token(hold_token, "hold_token")
    customer = validate_token(customer_token, "customer_token")
    if idempotency_key is None or (isinstance(idempotency_key, str) and not idempotency_key.strip()):
        cleaned_idem = f"idem-hold-{cleaned_hold}"
    else:
        cleaned_idem = validate_token(idempotency_key, "idempotency_key")

    conn = get_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            now_iso = utc_iso()

            # 1. Idempotency check FIRST so duplicate requests always return the existing booking.
            existing_by_idem = conn.execute(
                "SELECT * FROM bookings WHERE idempotency_key = ?",
                (cleaned_idem,),
            ).fetchone()
            if existing_by_idem:
                if existing_by_idem["customer_token"] != customer:
                    conn.execute("ROLLBACK")
                    raise ServiceError(409, "Idempotency key belongs to another customer.", "IDEMPOTENCY_CONFLICT")
                if existing_by_idem["hold_token"] != cleaned_hold:
                    conn.execute("ROLLBACK")
                    raise ServiceError(409, "Idempotency key was already used for a different hold.", "IDEMPOTENCY_CONFLICT")
                booking = _fetch_booking_with_items(conn, existing_by_idem)
                conn.execute("COMMIT")
                return (
                    {
                        "booking": booking,
                        "idempotent_replay": True,
                        "message": "Duplicate checkout ignored. Returning existing booking.",
                        "server_time": now_iso,
                    },
                    200,
                )

            existing_by_hold = conn.execute(
                "SELECT * FROM bookings WHERE hold_token = ?",
                (cleaned_hold,),
            ).fetchone()
            if existing_by_hold:
                if existing_by_hold["customer_token"] != customer:
                    conn.execute("ROLLBACK")
                    raise ServiceError(409, "This hold belongs to another customer.", "HOLD_NOT_OWNED")
                booking = _fetch_booking_with_items(conn, existing_by_hold)
                conn.execute("COMMIT")
                return (
                    {
                        "booking": booking,
                        "idempotent_replay": True,
                        "message": "Booking was already processed. Returning existing booking.",
                        "server_time": now_iso,
                    },
                    200,
                )

            # 2. Check hold record existence and ownership before/after expiration sweep.
            hold_row = conn.execute(
                "SELECT hold_token, customer_token, expires_at, status FROM hold_records WHERE hold_token = ?",
                (cleaned_hold,),
            ).fetchone()
            if not hold_row:
                conn.execute("ROLLBACK")
                raise ServiceError(404, "Hold token not found.", "HOLD_NOT_FOUND")

            if hold_row["customer_token"] != customer:
                conn.execute("ROLLBACK")
                raise ServiceError(409, "You do not own this hold.", "HOLD_NOT_OWNED")

            # 3. Expire outdated holds (respects PAYING grace window; commits cleanly if expired).
            expire_holds_in_tx(conn, now_iso)
            grace_cutoff = payment_grace_cutoff_iso(now_iso)

            # Re-read hold record after expiration sweep.
            hold_row = conn.execute(
                "SELECT hold_token, customer_token, expires_at, status, payment_started_at FROM hold_records WHERE hold_token = ?",
                (cleaned_hold,),
            ).fetchone()

            is_paying_within_grace = (
                hold_row["status"] == "PAYING"
                and hold_row["payment_started_at"] is not None
                and hold_row["payment_started_at"] > grace_cutoff
            )

            if hold_row["status"] == "EXPIRED" or (not is_paying_within_grace and hold_row["expires_at"] <= now_iso):
                # Release only if still HELD (never releases twice or touches SOLD seats).
                conn.execute(
                    """
                    UPDATE seats
                    SET status = 'AVAILABLE', hold_token = NULL, held_until = NULL
                    WHERE hold_token = ? AND status = 'HELD'
                    """,
                    (cleaned_hold,),
                )
                conn.execute(
                    "UPDATE hold_records SET status = 'EXPIRED' WHERE hold_token = ? AND status IN ('ACTIVE', 'PAYING')",
                    (cleaned_hold,),
                )
                log_activity_in_tx(
                    conn,
                    "CHECKOUT_EXPIRED_REJECTED",
                    f"Late checkout rejected (HTTP 410) for expired hold {cleaned_hold[-10:]}. Customer must NOT be charged.",
                    reference_token=cleaned_hold[-10:],
                    customer_token=customer,
                    created_at=now_iso,
                )
                conn.execute("COMMIT")
                raise ServiceError(
                    410,
                    "Your seat hold has expired. You have NOT been charged, and the seats have been released back on sale.",
                    "HOLD_EXPIRED",
                )

            if hold_row["status"] == "CANCELLED":
                conn.execute("ROLLBACK")
                raise ServiceError(410, "This hold was cancelled before payment.", "HOLD_CANCELLED")

            if hold_row["status"] not in ("ACTIVE", "PAYING"):
                conn.execute("ROLLBACK")
                raise ServiceError(409, f"Hold is not active (status: {hold_row['status']}).", "HOLD_INVALID")

            # Mark hold as PAYING with payment_started_at before finalizing booking
            conn.execute(
                """
                UPDATE hold_records
                SET status = 'PAYING', payment_started_at = COALESCE(payment_started_at, ?)
                WHERE hold_token = ? AND status IN ('ACTIVE', 'PAYING')
                """,
                (now_iso, cleaned_hold),
            )

            # 4. Validate all seats associated with the hold.
            seat_rows = conn.execute(
                """
                SELECT id, section, row_label, seat_number, price, status, hold_token, held_until
                FROM seats
                WHERE hold_token = ?
                ORDER BY row_label, seat_number
                """,
                (cleaned_hold,),
            ).fetchall()

            if not seat_rows:
                conn.execute(
                    "UPDATE hold_records SET status = 'EXPIRED' WHERE hold_token = ? AND status IN ('ACTIVE', 'PAYING')",
                    (cleaned_hold,),
                )
                log_activity_in_tx(
                    conn,
                    "CHECKOUT_EXPIRED_REJECTED",
                    f"Checkout rejected (HTTP 410) — no held seats remained for hold {cleaned_hold[-10:]}. Customer must NOT be charged.",
                    reference_token=cleaned_hold[-10:],
                    customer_token=customer,
                    created_at=now_iso,
                )
                conn.execute("COMMIT")
                raise ServiceError(410, "No held seats remain for this hold token. You have NOT been charged.", "HOLD_EXPIRED")

            for s in seat_rows:
                if s["status"] != "HELD":
                    conn.execute("ROLLBACK")
                    raise ServiceError(
                        409,
                        f"Seat {_format_seat_label(s['row_label'], s['seat_number'])} is no longer held.",
                        "SEAT_STATE_INVALID",
                    )
                if not is_paying_within_grace and (not s["held_until"] or s["held_until"] <= now_iso):
                    conn.execute(
                        "UPDATE hold_records SET status = 'EXPIRED' WHERE hold_token = ? AND status IN ('ACTIVE', 'PAYING')",
                        (cleaned_hold,),
                    )
                    conn.execute(
                        """
                        UPDATE seats
                        SET status = 'AVAILABLE', hold_token = NULL, held_until = NULL
                        WHERE hold_token = ? AND status = 'HELD'
                        """,
                        (cleaned_hold,),
                    )
                    log_activity_in_tx(
                        conn,
                        "CHECKOUT_EXPIRED_REJECTED",
                        f"Late checkout rejected (HTTP 410) for expired seat hold {cleaned_hold[-10:]}. Customer must NOT be charged.",
                        reference_token=cleaned_hold[-10:],
                        customer_token=customer,
                        created_at=now_iso,
                    )
                    conn.execute("COMMIT")
                    raise ServiceError(410, "Your seat hold has expired. You have NOT been charged.", "HOLD_EXPIRED")

            # 5. Create booking & transition seats atomically HELD -> SOLD.
            total_amount = sum(int(s["price"]) for s in seat_rows)
            booking_ref = _generate_booking_reference(conn)

            cur = conn.execute(
                """
                INSERT INTO bookings (
                    booking_reference, hold_token, customer_token, idempotency_key,
                    amount, status, created_at
                ) VALUES (?, ?, ?, ?, ?, 'PAID', ?)
                """,
                (booking_ref, cleaned_hold, customer, cleaned_idem, total_amount, now_iso),
            )
            booking_id = cur.lastrowid

            seat_ids = [int(s["id"]) for s in seat_rows]
            placeholders = ",".join("?" for _ in seat_ids)
            update_cur = conn.execute(
                f"""
                UPDATE seats
                SET status = 'SOLD', hold_token = NULL, held_until = NULL, booking_id = ?
                WHERE id IN ({placeholders}) AND status = 'HELD' AND hold_token = ?
                """,
                [booking_id, *seat_ids, cleaned_hold],
            )
            if update_cur.rowcount != len(seat_rows):
                conn.execute("ROLLBACK")
                raise ServiceError(
                    409,
                    "One or more seats could not be finalized. Payment was not recorded.",
                    "CHECKOUT_CONFLICT",
                )

            conn.executemany(
                "INSERT INTO booking_items (booking_id, seat_id, price) VALUES (?, ?, ?)",
                [(booking_id, int(s["id"]), int(s["price"])) for s in seat_rows],
            )

            conn.execute(
                "UPDATE hold_records SET status = 'COMPLETED' WHERE hold_token = ?",
                (cleaned_hold,),
            )

            booking_row = conn.execute(
                "SELECT * FROM bookings WHERE id = ?",
                (booking_id,),
            ).fetchone()
            booking = _fetch_booking_with_items(conn, booking_row)

            labels_summary = ", ".join(booking["seat_labels"])
            log_activity_in_tx(
                conn,
                "PAYMENT_DEMO_COMPLETED",
                f"Demo payment completed for {booking_ref} (₹{total_amount:,}).",
                reference_token=booking_ref,
                customer_token=customer,
                created_at=now_iso,
            )
            log_activity_in_tx(
                conn,
                "BOOKING_CONFIRMED",
                f"Booking {booking_ref} confirmed for seat(s): {labels_summary}.",
                reference_token=booking_ref,
                customer_token=customer,
                created_at=now_iso,
            )

            conn.execute("COMMIT")

            return (
                {
                    "booking": booking,
                    "idempotent_replay": False,
                    "message": "Demo payment confirmed. Your seats are officially booked!",
                    "server_time": now_iso,
                },
                201,
            )
        except ServiceError:
            raise
        except sqlite3.IntegrityError:
            conn.execute("ROLLBACK")
            raise ServiceError(
                409,
                "Booking conflict detected due to a concurrent request. Please retry or check My Bookings.",
                "INTEGRITY_CONFLICT",
            )
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def get_bookings(customer_token: Any, db_path: Optional[Path] = None) -> dict[str, Any]:
    customer = validate_token(customer_token, "customer_token")

    conn = get_connection(db_path)
    try:
        rows = conn.execute(
            """
            SELECT * FROM bookings
            WHERE customer_token = ?
            ORDER BY id DESC
            """,
            (customer,),
        ).fetchall()
        bookings = [_fetch_booking_with_items(conn, r) for r in rows]
        return {
            "customer_token": customer,
            "event": config.EVENT_INFO,
            "bookings": bookings,
            "server_time": utc_iso(),
        }
    finally:
        conn.close()


def get_analytics(db_path: Optional[Path] = None) -> dict[str, Any]:
    """Return authoritative live inventory & booking revenue analytics from SQLite."""
    conn = get_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            now_iso = utc_iso()
            expire_holds_in_tx(conn, now_iso)

            counts = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_seats,
                    SUM(CASE WHEN status = 'AVAILABLE' THEN 1 ELSE 0 END) AS available_seats,
                    SUM(CASE WHEN status = 'HELD' THEN 1 ELSE 0 END) AS held_seats,
                    SUM(CASE WHEN status = 'SOLD' THEN 1 ELSE 0 END) AS sold_seats
                FROM seats
                WHERE event_id = ?
                """,
                (config.EVENT_ID,),
            ).fetchone()

            booking_stats = conn.execute(
                """
                SELECT
                    COUNT(*) AS confirmed_bookings_count,
                    COALESCE(SUM(amount), 0) AS total_revenue
                FROM bookings
                WHERE status = 'PAID'
                """
            ).fetchone()

            section_rows = conn.execute(
                """
                SELECT
                    s.section,
                    COUNT(*) AS total,
                    SUM(CASE WHEN s.status = 'AVAILABLE' THEN 1 ELSE 0 END) AS available,
                    SUM(CASE WHEN s.status = 'HELD' THEN 1 ELSE 0 END) AS held,
                    SUM(CASE WHEN s.status = 'SOLD' THEN 1 ELSE 0 END) AS sold,
                    COALESCE(SUM(CASE WHEN b.status = 'PAID' THEN bi.price ELSE 0 END), 0) AS revenue
                FROM seats s
                LEFT JOIN booking_items bi ON bi.seat_id = s.id
                LEFT JOIN bookings b ON b.id = bi.booking_id
                WHERE s.event_id = ?
                GROUP BY s.section
                """,
                (config.EVENT_ID,),
            ).fetchall()

            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        total_seats = int(counts["total_seats"] or 0)
        available_seats = int(counts["available_seats"] or 0)
        held_seats = int(counts["held_seats"] or 0)
        sold_seats = int(counts["sold_seats"] or 0)

        occupancy_pct = round((sold_seats / total_seats) * 100, 1) if total_seats > 0 else 0.0
        held_pct = round((held_seats / total_seats) * 100, 1) if total_seats > 0 else 0.0

        section_order = {sec["section"]: i for i, sec in enumerate(config.SEAT_SECTIONS)}
        sections_out = sorted(
            [
                {
                    "section": r["section"],
                    "total": int(r["total"] or 0),
                    "available": int(r["available"] or 0),
                    "held": int(r["held"] or 0),
                    "sold": int(r["sold"] or 0),
                    "revenue": int(r["revenue"] or 0),
                }
                for r in section_rows
            ],
            key=lambda item: section_order.get(item["section"], 99),
        )

        return {
            "event_id": config.EVENT_ID,
            "server_time": now_iso,
            "total_seats": total_seats,
            "available_seats": available_seats,
            "held_seats": held_seats,
            "sold_seats": sold_seats,
            "occupancy_pct": occupancy_pct,
            "held_pct": held_pct,
            "confirmed_bookings_count": int(booking_stats["confirmed_bookings_count"] or 0),
            "total_revenue": int(booking_stats["total_revenue"] or 0),
            "currency_symbol": config.EVENT_INFO["currency_symbol"],
            "sections": sections_out,
        }
    finally:
        conn.close()


def get_activity(limit: int = 15, db_path: Optional[Path] = None) -> dict[str, Any]:
    """Return the most recent persistent booking/hold activity records."""
    safe_limit = max(1, min(int(limit), 50))
    conn = get_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            now_iso = utc_iso()
            expire_holds_in_tx(conn, now_iso)
            rows = conn.execute(
                """
                SELECT id, event_type, message, reference_token, customer_label, created_at
                FROM activity_logs
                ORDER BY id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

        activities = [
            {
                "id": r["id"],
                "event_type": r["event_type"],
                "message": r["message"],
                "reference_token": r["reference_token"],
                "customer_label": r["customer_label"],
                "created_at": r["created_at"],
            }
            for r in rows
        ]
        return {
            "server_time": now_iso,
            "activities": activities,
        }
    finally:
        conn.close()
