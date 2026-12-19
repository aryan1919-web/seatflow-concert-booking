"""Threaded HTTP server exposing the SeatFlow REST API and static frontend."""

from __future__ import annotations

import json
import logging
import math
import mimetypes
import threading
import time
import traceback
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

from backend import config, service
from backend.db import cleanup_expired_holds, init_db

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("seatflow")

MAX_BODY_BYTES = 1024 * 1024  # 1 MB


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter."""

    def __init__(self, max_requests: int, window_seconds: float):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def allow(self, key: str) -> tuple[bool, int]:
        """Record a request for `key`. Returns (allowed, retry_after_seconds)."""
        if self.max_requests <= 0 or self.window_seconds <= 0:
            return True, 0
        now = time.monotonic()
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                bucket = deque()
                self._buckets[key] = bucket
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= self.max_requests:
                retry_after = max(1, math.ceil(self.window_seconds - (now - bucket[0])))
                return False, retry_after
            bucket.append(now)
            # Occasional cleanup of stale empty buckets
            if len(self._buckets) > 4096:
                stale_keys = [k for k, dq in self._buckets.items() if not dq or dq[-1] <= cutoff]
                for sk in stale_keys:
                    self._buckets.pop(sk, None)
            return True, 0


class ExpiryWorker(threading.Thread):
    """Background daemon that periodically releases expired seat holds."""

    def __init__(self, interval_seconds: float, db_path: Optional[Path] = None):
        super().__init__(daemon=True, name="seatflow-expiry-worker")
        self.interval_seconds = interval_seconds
        self.db_path = db_path
        self._stop_event = threading.Event()

    def stop(self) -> None:
        self._stop_event.set()

    def run(self) -> None:
        logger.info("Hold expiry worker started (interval=%.1fs)", self.interval_seconds)
        while not self._stop_event.wait(self.interval_seconds):
            try:
                released = cleanup_expired_holds(self.db_path)
                if released > 0:
                    logger.info("Auto-expired and released %d seat(s)", released)
            except Exception as exc:
                logger.warning("Expiry worker error: %s", exc)


class SeatFlowHandler(BaseHTTPRequestHandler):
    server_version = "SeatFlow/1.0"
    db_path: Optional[Path] = None
    frontend_dir: Path = config.FRONTEND_DIR
    customer_hold_limiter: Optional[SlidingWindowRateLimiter] = None
    ip_hold_limiter: Optional[SlidingWindowRateLimiter] = None

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        logger.info("%s - %s", self.address_string(), format % args)

    def _send_json(self, status_code: int, payload: dict[str, Any], extra_headers: Optional[dict[str, str]] = None) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(
        self,
        status_code: int,
        message: str,
        code: str = "ERROR",
        details: Optional[dict[str, Any]] = None,
        extra_headers: Optional[dict[str, str]] = None,
    ) -> None:
        payload: dict[str, Any] = {"error": message, "code": code}
        if details:
            payload["details"] = details
        self._send_json(status_code, payload, extra_headers=extra_headers)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            return {}
        try:
            length = int(raw_len)
        except ValueError:
            raise service.ServiceError(400, "Invalid Content-Length header.", "INVALID_LENGTH")
        if length < 0 or length > MAX_BODY_BYTES:
            raise service.ServiceError(400, "Request body size is out of bounds.", "INVALID_BODY_SIZE")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise service.ServiceError(400, "Request body must be valid JSON.", "INVALID_JSON")
        if not isinstance(data, dict):
            raise service.ServiceError(400, "JSON body must be an object.", "INVALID_JSON")
        return data

    def _get_customer_token_from_request(self, query: dict[str, list[str]], body: Optional[dict[str, Any]] = None) -> Optional[str]:
        if body and body.get("customer_token") is not None:
            return body.get("customer_token")
        header_val = self.headers.get("X-Customer-Token")
        if header_val:
            return header_val
        qs_vals = query.get("customer_token")
        if qs_vals:
            return qs_vals[0]
        return None

    def _serve_static(self, path: str) -> None:
        if path in ("", "/"):
            target = self.frontend_dir / "index.html"
        else:
            rel = path.lstrip("/")
            candidate = (self.frontend_dir / rel).resolve()
            frontend_root = self.frontend_dir.resolve()
            if not str(candidate).startswith(str(frontend_root)):
                self._send_error_json(404, "Not found.", "NOT_FOUND")
                return
            if candidate.is_file():
                target = candidate
            elif "." not in Path(rel).name:
                target = self.frontend_dir / "index.html"
            else:
                self._send_error_json(404, "Asset not found.", "NOT_FOUND")
                return

        if not target.is_file():
            self._send_error_json(404, "Frontend file not found.", "NOT_FOUND")
            return

        content_type, _ = mimetypes.guess_type(str(target))
        if not content_type:
            content_type = "application/octet-stream"
        if content_type.startswith("text/") or content_type in ("application/javascript", "application/json"):
            content_type = f"{content_type}; charset=utf-8"

        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        try:
            if path == "/api/health":
                self._send_json(200, service.get_health(self.db_path))
            elif path == "/api/seats":
                token = self._get_customer_token_from_request(query)
                self._send_json(200, service.get_seats(token, self.db_path))
            elif path == "/api/holds/current":
                token = self._get_customer_token_from_request(query)
                self._send_json(200, service.get_current_hold(token, self.db_path))
            elif path == "/api/bookings":
                token = self._get_customer_token_from_request(query)
                self._send_json(200, service.get_bookings(token, self.db_path))
            elif path == "/api/analytics":
                self._send_json(200, service.get_analytics(self.db_path))
            elif path == "/api/activity":
                raw_limit = query.get("limit", ["15"])[0]
                try:
                    limit = int(raw_limit)
                except ValueError:
                    raise service.ServiceError(400, "limit must be an integer.", "INVALID_LIMIT")
                self._send_json(200, service.get_activity(limit, self.db_path))
            else:
                self._send_error_json(404, f"Endpoint not found: GET {path}", "NOT_FOUND")
        except service.ServiceError as exc:
            self._send_error_json(exc.status_code, exc.message, exc.code, exc.details)
        except Exception:
            logger.error("Unhandled GET error:\n%s", traceback.format_exc())
            self._send_error_json(500, "Unexpected server error.", "INTERNAL_ERROR")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        query = parse_qs(parsed.query)

        try:
            body = self._read_json_body()
            if path == "/api/holds":
                token = self._get_customer_token_from_request(query, body)
                client_ip = self.client_address[0] if self.client_address else "unknown"

                if isinstance(token, str) and token.strip() and self.customer_hold_limiter is not None:
                    allowed, retry_after = self.customer_hold_limiter.allow(f"cust:{token.strip()}")
                    if not allowed:
                        self._send_error_json(
                            429,
                            f"Too many hold requests for this customer. Please retry in {retry_after}s.",
                            "RATE_LIMITED",
                            {"scope": "customer", "retry_after_seconds": retry_after},
                            extra_headers={"Retry-After": str(retry_after)},
                        )
                        return

                if self.ip_hold_limiter is not None:
                    allowed, retry_after = self.ip_hold_limiter.allow(f"ip:{client_ip}")
                    if not allowed:
                        self._send_error_json(
                            429,
                            f"Too many hold requests from this IP address. Please retry in {retry_after}s.",
                            "RATE_LIMITED",
                            {"scope": "ip", "retry_after_seconds": retry_after},
                            extra_headers={"Retry-After": str(retry_after)},
                        )
                        return

                result = service.create_hold(body.get("seat_ids"), token, self.db_path)
                self._send_json(201, result)
            elif path == "/api/holds/cancel":
                token = self._get_customer_token_from_request(query, body)
                result = service.cancel_hold(token, body.get("hold_token"), self.db_path)
                self._send_json(200, result)
            elif path == "/api/checkout":
                token = self._get_customer_token_from_request(query, body)
                idem_key = body.get("idempotency_key") or self.headers.get("Idempotency-Key")
                result, status_code = service.checkout(
                    body.get("hold_token"),
                    token,
                    idem_key,
                    self.db_path,
                )
                self._send_json(status_code, result)
            else:
                self._send_error_json(404, f"Endpoint not found: POST {path}", "NOT_FOUND")
        except service.ServiceError as exc:
            self._send_error_json(exc.status_code, exc.message, exc.code, exc.details)
        except Exception:
            logger.error("Unhandled POST error:\n%s", traceback.format_exc())
            self._send_error_json(500, "Unexpected server error.", "INTERNAL_ERROR")


def create_server(
    host: str = config.HOST,
    port: int = config.PORT,
    db_path: Optional[Path] = None,
    seed_demo_sold: bool = True,
    cleanup_interval: Optional[float] = None,
    rate_limit_customer_max: Optional[int] = None,
    rate_limit_ip_max: Optional[int] = None,
    rate_limit_window_seconds: Optional[float] = None,
) -> tuple[ThreadingHTTPServer, ExpiryWorker]:
    target_db = Path(db_path) if db_path is not None else config.DB_PATH
    init_db(target_db, seed_demo_sold=seed_demo_sold)

    win = rate_limit_window_seconds if rate_limit_window_seconds is not None else config.RATE_LIMIT_HOLDS_WINDOW_SECONDS
    cust_max = rate_limit_customer_max if rate_limit_customer_max is not None else config.RATE_LIMIT_HOLDS_MAX
    ip_max = rate_limit_ip_max if rate_limit_ip_max is not None else config.RATE_LIMIT_IP_MAX

    class BoundHandler(SeatFlowHandler):
        pass

    BoundHandler.db_path = target_db
    BoundHandler.frontend_dir = config.FRONTEND_DIR
    BoundHandler.customer_hold_limiter = SlidingWindowRateLimiter(cust_max, win) if cust_max > 0 else None
    BoundHandler.ip_hold_limiter = SlidingWindowRateLimiter(ip_max, win) if ip_max > 0 else None

    httpd = ThreadingHTTPServer((host, port), BoundHandler)
    httpd.daemon_threads = True

    interval = cleanup_interval if cleanup_interval is not None else config.CLEANUP_INTERVAL_SECONDS
    worker = ExpiryWorker(interval_seconds=interval, db_path=target_db)
    worker.start()
    return httpd, worker


def main() -> None:
    httpd, worker = create_server()
    host, port = httpd.server_address[:2]
    logger.info("SeatFlow server listening on http://%s:%s (DB: %s, Hold TTL: %ss)", host, port, config.DB_PATH, config.HOLD_TTL_SECONDS)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down SeatFlow server...")
    finally:
        worker.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
