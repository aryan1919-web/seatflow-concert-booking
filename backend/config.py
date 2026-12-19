"""SeatFlow configuration constants."""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
FRONTEND_DIR = BASE_DIR / "frontend"
DATA_DIR = BASE_DIR / "data"
DB_PATH = Path(os.environ.get("SEATFLOW_DB_PATH", str(DATA_DIR / "seatflow.db")))

HOST = os.environ.get("SEATFLOW_HOST", "127.0.0.1")
PORT = int(os.environ.get("SEATFLOW_PORT", "8000"))

HOLD_TTL_SECONDS = int(os.environ.get("SEATFLOW_HOLD_TTL_SECONDS", "120"))
PAYMENT_IN_FLIGHT_GRACE_SECONDS = int(os.environ.get("SEATFLOW_PAYMENT_GRACE_SECONDS", "30"))
CLEANUP_INTERVAL_SECONDS = float(os.environ.get("SEATFLOW_CLEANUP_INTERVAL_SECONDS", "5"))
SQLITE_BUSY_TIMEOUT_MS = int(os.environ.get("SEATFLOW_BUSY_TIMEOUT_MS", "5000"))
MAX_SEATS_PER_HOLD = int(os.environ.get("SEATFLOW_MAX_SEATS_PER_HOLD", "8"))

RATE_LIMIT_HOLDS_MAX = int(os.environ.get("SEATFLOW_RATE_LIMIT_HOLDS_MAX", "20"))
RATE_LIMIT_HOLDS_WINDOW_SECONDS = float(os.environ.get("SEATFLOW_RATE_LIMIT_WINDOW_SECONDS", "10"))
RATE_LIMIT_IP_MAX = int(os.environ.get("SEATFLOW_RATE_LIMIT_IP_MAX", str(RATE_LIMIT_HOLDS_MAX)))

EVENT_ID = "grand-music-fest-2026"
EVENT_INFO = {
    "id": EVENT_ID,
    "name": "The Grand Music Festival 2026",
    "venue": "Ahmedabad Arena",
    "city": "Ahmedabad, India",
    "date": "Saturday, 26 December 2026",
    "short_date": "26 Dec 2026",
    "time": "6:30 PM IST (Gates open 5:00 PM)",
    "description": (
        "An unforgettable night of live stadium acoustics, headline performances, "
        "immersive stage visuals, and 192 curated reserved seats in this interactive demo."
    ),
    "currency": "INR",
    "currency_symbol": "₹",
}

SEAT_SECTIONS = [
    {"section": "VIP", "rows": ["A", "B", "C"], "price": 4999, "description": "Front-stage pit access & lounge entry"},
    {"section": "Premium", "rows": ["D", "E", "F", "G"], "price": 2999, "description": "Elevated center sightlines & fast entry"},
    {"section": "Standard", "rows": ["H", "I", "J", "K", "L"], "price": 1499, "description": "Full arena view with crisp surround sound"},
]

SEATS_PER_ROW = 16

# Pre-seeded sold seats so the map immediately reflects a live, partially booked concert
SEED_SOLD_SEATS = [
    ("A", 7), ("A", 8), ("A", 9), ("A", 10),
    ("B", 4), ("B", 5),
    ("D", 8), ("D", 9),
    ("F", 11), ("F", 12),
    ("I", 6), ("I", 7),
]
