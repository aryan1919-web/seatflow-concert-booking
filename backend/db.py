"""SQLite database initialization, schema, seeding, and expiry helpers."""

from __future__ import annotations

import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from backend import config


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def utc_iso(dt: Optional[datetime] = None) -> str:
    value = dt if dt is not None else utc_now()
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_utc(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_connection(db_path: Optional[Path] = None) -> sqlite3.Connection:
    target = Path(db_path) if db_path is not None else config.DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(target),
        timeout=config.SQLITE_BUSY_TIMEOUT_MS / 1000.0,
        isolation_level=None,  # Explicit transaction control (BEGIN IMMEDIATE / COMMIT / ROLLBACK)
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {int(config.SQLITE_BUSY_TIMEOUT_MS)}")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_reference TEXT NOT NULL UNIQUE,
    hold_token TEXT NOT NULL UNIQUE,
    customer_token TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    amount INTEGER NOT NULL CHECK(amount >= 0),
    status TEXT NOT NULL CHECK(status IN ('PAID', 'CANCELLED', 'PENDING')),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS seats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    section TEXT NOT NULL CHECK(section IN ('VIP', 'Premium', 'Standard')),
    row_label TEXT NOT NULL,
    seat_number INTEGER NOT NULL CHECK(seat_number >= 1),
    price INTEGER NOT NULL CHECK(price >= 0),
    status TEXT NOT NULL CHECK(status IN ('AVAILABLE', 'HELD', 'SOLD')),
    hold_token TEXT,
    held_until TEXT,
    booking_id INTEGER,
    UNIQUE(event_id, row_label, seat_number),
    FOREIGN KEY(booking_id) REFERENCES bookings(id)
);

CREATE TABLE IF NOT EXISTS booking_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id INTEGER NOT NULL,
    seat_id INTEGER NOT NULL UNIQUE,
    price INTEGER NOT NULL CHECK(price >= 0),
    FOREIGN KEY(booking_id) REFERENCES bookings(id),
    FOREIGN KEY(seat_id) REFERENCES seats(id)
);

CREATE TABLE IF NOT EXISTS hold_records (
    hold_token TEXT PRIMARY KEY,
    customer_token TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('ACTIVE', 'EXPIRED', 'CANCELLED', 'COMPLETED')),
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_seats_event_status ON seats(event_id, status);
CREATE INDEX IF NOT EXISTS idx_seats_hold_token ON seats(hold_token);
CREATE INDEX IF NOT EXISTS idx_seats_status_held_until ON seats(status, held_until);
CREATE INDEX IF NOT EXISTS idx_bookings_customer_token ON bookings(customer_token);
CREATE INDEX IF NOT EXISTS idx_booking_items_booking_id ON booking_items(booking_id);
CREATE INDEX IF NOT EXISTS idx_hold_records_customer_status ON hold_records(customer_token, status);
"""


def init_db(db_path: Optional[Path] = None, seed_demo_sold: bool = True) -> None:
    conn = get_connection(db_path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute("BEGIN IMMEDIATE")
        try:
            existing = conn.execute(
                "SELECT COUNT(*) AS cnt FROM seats WHERE event_id = ?",
                (config.EVENT_ID,),
            ).fetchone()["cnt"]
            if existing == 0:
                rows_to_insert = []
                for sec in config.SEAT_SECTIONS:
                    for row_label in sec["rows"]:
                        for seat_num in range(1, config.SEATS_PER_ROW + 1):
                            rows_to_insert.append(
                                (
                                    config.EVENT_ID,
                                    sec["section"],
                                    row_label,
                                    seat_num,
                                    sec["price"],
                                    "AVAILABLE",
                                    None,
                                    None,
                                    None,
                                )
                            )
                conn.executemany(
                    """
                    INSERT INTO seats (
                        event_id, section, row_label, seat_number,
                        price, status, hold_token, held_until, booking_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows_to_insert,
                )

                if seed_demo_sold and config.SEED_SOLD_SEATS:
                    _seed_initial_sold_seats(conn)
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _seed_initial_sold_seats(conn: sqlite3.Connection) -> None:
    placeholders = " OR ".join(["(row_label = ? AND seat_number = ?)"] * len(config.SEED_SOLD_SEATS))
    params: list[object] = [config.EVENT_ID]
    for row_label, seat_num in config.SEED_SOLD_SEATS:
        params.extend([row_label, seat_num])

    seat_rows = conn.execute(
        f"SELECT id, price FROM seats WHERE event_id = ? AND ({placeholders})",
        params,
    ).fetchall()
    if not seat_rows:
        return

    now_iso = utc_iso(utc_now() - timedelta(hours=3))
    hold_token = f"seed-hold-{uuid.uuid4().hex[:12]}"
    booking_ref = "SF-DEMO-0001"
    total = sum(int(r["price"]) for r in seat_rows)

    conn.execute(
        """
        INSERT INTO hold_records (hold_token, customer_token, expires_at, status, created_at)
        VALUES (?, ?, ?, 'COMPLETED', ?)
        """,
        (hold_token, "seed-demo-buyer", now_iso, now_iso),
    )

    cur = conn.execute(
        """
        INSERT INTO bookings (
            booking_reference, hold_token, customer_token, idempotency_key,
            amount, status, created_at
        ) VALUES (?, ?, ?, ?, ?, 'PAID', ?)
        """,
        (booking_ref, hold_token, "seed-demo-buyer", f"seed-idem-{hold_token}", total, now_iso),
    )
    booking_id = cur.lastrowid

    for r in seat_rows:
        conn.execute(
            """
            UPDATE seats
            SET status = 'SOLD', hold_token = NULL, held_until = NULL, booking_id = ?
            WHERE id = ? AND status = 'AVAILABLE'
            """,
            (booking_id, r["id"]),
        )
        conn.execute(
            "INSERT INTO booking_items (booking_id, seat_id, price) VALUES (?, ?, ?)",
            (booking_id, r["id"], r["price"]),
        )


def expire_holds_in_tx(conn: sqlite3.Connection, now_iso: Optional[str] = None) -> int:
    """Release expired HELD seats inside an active write transaction.

    Never touches SOLD seats.
    """
    current_iso = now_iso if now_iso is not None else utc_iso()
    expired_tokens_rows = conn.execute(
        """
        SELECT DISTINCT hold_token
        FROM seats
        WHERE status = 'HELD' AND held_until IS NOT NULL AND held_until <= ?
        """,
        (current_iso,),
    ).fetchall()

    cur = conn.execute(
        """
        UPDATE seats
        SET status = 'AVAILABLE', hold_token = NULL, held_until = NULL
        WHERE status = 'HELD' AND held_until IS NOT NULL AND held_until <= ?
        """,
        (current_iso,),
    )
    released_count = cur.rowcount

    for row in expired_tokens_rows:
        token = row["hold_token"]
        if token:
            conn.execute(
                """
                UPDATE hold_records
                SET status = 'EXPIRED'
                WHERE hold_token = ? AND status = 'ACTIVE'
                """,
                (token,),
            )

    conn.execute(
        """
        UPDATE hold_records
        SET status = 'EXPIRED'
        WHERE status = 'ACTIVE' AND expires_at <= ?
        """,
        (current_iso,),
    )
    return released_count


def cleanup_expired_holds(db_path: Optional[Path] = None) -> int:
    """Run a standalone atomic cleanup pass for expired holds."""
    conn = get_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            released = expire_holds_in_tx(conn)
            conn.execute("COMMIT")
            return released
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()
