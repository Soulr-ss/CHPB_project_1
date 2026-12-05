#!/usr/bin/env python3
"""Local and test-host management backend for the Crystals Houston demo site."""

import datetime as dt
import json
import logging
import mimetypes
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email import policy
from email.parser import BytesParser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit


BASE_DIR = Path(__file__).resolve().parent
DEFAULT_DB_PATH = BASE_DIR / "data" / "management.sqlite3"
DEFAULT_UPLOAD_DIR = BASE_DIR / "uploads"
BIND_HOST = os.environ.get("BIND_HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))
CURRENCY = os.environ.get("CURRENCY", "USD").upper()
MAX_JSON_BYTES = 128 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
SESSION_SECONDS = 8 * 60 * 60
BOOKING_STATUSES = {"inquiry", "confirmed", "completed", "cancelled"}
PAYMENT_STATUSES = {"paid", "scheduled"}
IMAGE_TYPES = {
    "jpeg": (".jpg", "image/jpeg"),
    "png": (".png", "image/png"),
    "webp": (".webp", "image/webp"),
}

if not re.fullmatch(r"[A-Z]{3}", CURRENCY):
    raise ValueError("CURRENCY must be a three-letter currency code, for example USD.")


def validate_public_origin(value):
    if not value:
        return ""
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        parsed.port
    except ValueError:
        raise ValueError("PUBLIC_ORIGIN must be a valid HTTPS origin.")
    if (
        parsed.scheme != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("PUBLIC_ORIGIN must be a valid HTTPS origin with no path.")
    return f"https://{parsed.netloc.lower()}"


PUBLIC_ORIGIN = validate_public_origin(os.environ.get("PUBLIC_ORIGIN", ""))

SCHEMA = """
CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY,
    client_name TEXT NOT NULL,
    client_email TEXT NOT NULL,
    event_date TEXT NOT NULL,
    event_type TEXT NOT NULL,
    venue TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL CHECK (status IN ('inquiry', 'confirmed', 'completed', 'cancelled')),
    total_price_cents INTEGER NOT NULL DEFAULT 0 CHECK (total_price_cents >= 0),
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY,
    booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    payment_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('paid', 'scheduled')),
    method TEXT NOT NULL DEFAULT '',
    reference TEXT NOT NULL DEFAULT '',
    notes TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviews (
    id INTEGER PRIMARY KEY,
    client_name TEXT NOT NULL,
    event_type TEXT NOT NULL,
    quote TEXT NOT NULL,
    rating INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
    is_published INTEGER NOT NULL DEFAULT 0 CHECK (is_published IN (0, 1)),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS photos (
    id INTEGER PRIMARY KEY,
    filename TEXT NOT NULL UNIQUE,
    caption TEXT NOT NULL DEFAULT '',
    alt_text TEXT NOT NULL,
    is_published INTEGER NOT NULL DEFAULT 0 CHECK (is_published IN (0, 1)),
    created_at TEXT NOT NULL
);
"""

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def connect_db(db_path=DEFAULT_DB_PATH):
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(db_path), timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def initialize_database(db_path=DEFAULT_DB_PATH):
    with connect_db(db_path) as connection:
        connection.executescript(SCHEMA)


def parse_money(value, allow_zero=True):
    try:
        amount = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        raise ValueError("Enter a valid amount.")
    if not amount.is_finite() or amount < 0 or (not allow_zero and amount == 0):
        raise ValueError("Enter a positive amount.")
    return int(amount * 100)


def validate_date(value, allow_past=False):
    try:
        parsed = dt.date.fromisoformat(str(value))
    except (TypeError, ValueError):
        raise ValueError("Enter a valid date.")
    if parsed.day == 1:
        raise ValueError("The first of each month is unavailable.")
    if not allow_past and parsed < dt.date.today():
        raise ValueError("Choose today or a future date.")
    return parsed.isoformat()


def validate_booking(data):
    if not isinstance(data, dict):
        raise ValueError("Booking details must be an object.")
    name = str(data.get("client_name", "")).strip()
    email = str(data.get("client_email", "")).strip()
    event_type = str(data.get("event_type", "")).strip()
    status = str(data.get("status", "inquiry")).strip().lower()
    if not name or len(name) > 120:
        raise ValueError("Enter a client name (up to 120 characters).")
    if len(email) > 254 or not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        raise ValueError("Enter a valid client email address.")
    if not event_type or len(event_type) > 120:
        raise ValueError("Enter an event type (up to 120 characters).")
    if status not in BOOKING_STATUSES:
        raise ValueError("Choose a valid booking status.")
    return {
        "client_name": name,
        "client_email": email,
        "event_date": validate_date(
            data.get("event_date"),
            allow_past=status in {"completed", "cancelled"},
        ),
        "event_type": event_type,
        "venue": str(data.get("venue", "")).strip()[:200],
        "status": status,
        "total_price_cents": parse_money(data.get("total_price", "0")),
        "notes": str(data.get("notes", "")).strip()[:2000],
    }


def create_booking(data, db_path=DEFAULT_DB_PATH):
    booking = validate_booking(data)
    booking["created_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    with connect_db(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO bookings
                (client_name, client_email, event_date, event_type, venue, status,
                 total_price_cents, notes, created_at)
            VALUES
                (:client_name, :client_email, :event_date, :event_type, :venue, :status,
                 :total_price_cents, :notes, :created_at)
            """,
            booking,
        )
        return cursor.lastrowid


def update_booking(booking_id, data, db_path=DEFAULT_DB_PATH):
    booking = validate_booking(data)
    with connect_db(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE bookings
            SET client_name = :client_name, client_email = :client_email,
                event_date = :event_date, event_type = :event_type, venue = :venue,
                status = :status, total_price_cents = :total_price_cents, notes = :notes
            WHERE id = :id
            """,
            dict(booking, id=booking_id),
        )
        if cursor.rowcount == 0:
            raise LookupError("Booking not found.")


def create_payment(data, db_path=DEFAULT_DB_PATH):
    try:
        booking_id = int(data.get("booking_id"))
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Choose a booking for this payment.")
    amount_cents = parse_money(data.get("amount", ""), allow_zero=False)
    payment_date = str(data.get("payment_date", "")).strip()
    try:
        payment_date = dt.date.fromisoformat(payment_date).isoformat()
    except ValueError:
        raise ValueError("Enter a valid payment date.")
    status = str(data.get("status", "paid")).strip().lower()
    if status not in PAYMENT_STATUSES:
        raise ValueError("Choose paid or scheduled.")
    payment = {
        "booking_id": booking_id,
        "amount_cents": amount_cents,
        "payment_date": payment_date,
        "status": status,
        "method": str(data.get("method", "")).strip()[:80],
        "reference": str(data.get("reference", "")).strip()[:120],
        "notes": str(data.get("notes", "")).strip()[:1000],
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    with connect_db(db_path) as connection:
        if connection.execute("SELECT 1 FROM bookings WHERE id = ?", (booking_id,)).fetchone() is None:
            raise LookupError("Booking not found.")
        cursor = connection.execute(
            """
            INSERT INTO payments
                (booking_id, amount_cents, payment_date, status, method, reference, notes, created_at)
            VALUES
                (:booking_id, :amount_cents, :payment_date, :status, :method, :reference, :notes, :created_at)
            """,
            payment,
        )
        return cursor.lastrowid


def update_payment(payment_id, data, db_path=DEFAULT_DB_PATH):
    payment = create_payment_data(data)
    with connect_db(db_path) as connection:
        if connection.execute("SELECT 1 FROM bookings WHERE id = ?", (payment["booking_id"],)).fetchone() is None:
            raise LookupError("Booking not found.")
        cursor = connection.execute(
            """
            UPDATE payments
            SET booking_id = :booking_id, amount_cents = :amount_cents,
                payment_date = :payment_date, status = :status, method = :method,
                reference = :reference, notes = :notes
            WHERE id = :id
            """,
            dict(payment, id=payment_id),
        )
        if cursor.rowcount == 0:
            raise LookupError("Payment record not found.")


def create_payment_data(data):
    try:
        booking_id = int(data.get("booking_id"))
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Choose a booking for this payment.")
    amount_cents = parse_money(data.get("amount", ""), allow_zero=False)
    try:
        payment_date = dt.date.fromisoformat(str(data.get("payment_date", "")).strip()).isoformat()
    except ValueError:
        raise ValueError("Enter a valid payment date.")
    status = str(data.get("status", "paid")).strip().lower()
    if status not in PAYMENT_STATUSES:
        raise ValueError("Choose paid or scheduled.")
    return {
        "booking_id": booking_id,
        "amount_cents": amount_cents,
        "payment_date": payment_date,
        "status": status,
        "method": str(data.get("method", "")).strip()[:80],
        "reference": str(data.get("reference", "")).strip()[:120],
        "notes": str(data.get("notes", "")).strip()[:1000],
    }


def validate_review(data):
    if not isinstance(data, dict):
        raise ValueError("Review details must be an object.")
    client_name = str(data.get("client_name", "")).strip()
    event_type = str(data.get("event_type", "")).strip()
    quote = str(data.get("quote", "")).strip()
    try:
        rating = int(data.get("rating", 5))
    except (TypeError, ValueError):
        raise ValueError("Choose a rating from 1 to 5.")
    if not client_name or len(client_name) > 120:
        raise ValueError("Enter a client name (up to 120 characters).")
    if not event_type or len(event_type) > 120:
        raise ValueError("Enter an event type (up to 120 characters).")
    if not quote or len(quote) > 1200:
        raise ValueError("Enter a review (up to 1,200 characters).")
    if rating not in range(1, 6):
        raise ValueError("Choose a rating from 1 to 5.")
    return {
        "client_name": client_name,
        "event_type": event_type,
        "quote": quote,
        "rating": rating,
        "is_published": 1 if data.get("is_published") else 0,
    }


def create_review(data, db_path=DEFAULT_DB_PATH):
    review = validate_review(data)
    with connect_db(db_path) as connection:
        cursor = connection.execute(
            """
            INSERT INTO reviews
                (client_name, event_type, quote, rating, is_published, created_at)
            VALUES
                (:client_name, :event_type, :quote, :rating, :is_published, :created_at)
            """,
            dict(review, created_at=dt.datetime.now(dt.timezone.utc).isoformat()),
        )
        return cursor.lastrowid


def update_review(review_id, data, db_path=DEFAULT_DB_PATH):
    review = validate_review(data)
    with connect_db(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE reviews
            SET client_name = :client_name, event_type = :event_type,
                quote = :quote, rating = :rating, is_published = :is_published
            WHERE id = :id
            """,
            dict(review, id=review_id),
        )
        if cursor.rowcount == 0:
            raise LookupError("Review not found.")


def sniff_image(data):
    if data.startswith(b"\xff\xd8\xff"):
        return IMAGE_TYPES["jpeg"]
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return IMAGE_TYPES["png"]
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return IMAGE_TYPES["webp"]
    raise ValueError("Upload a valid JPEG, PNG, or WebP image.")


def save_photo(data, filename, caption, alt_text, is_published, upload_dir, db_path=DEFAULT_DB_PATH):
    if not data or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("Choose an image smaller than 8 MB.")
    extension, _content_type = sniff_image(data)
    alt_text = str(alt_text).strip()
    if not alt_text or len(alt_text) > 240:
        raise ValueError("Add descriptive alt text (up to 240 characters).")
    caption = str(caption).strip()[:160]
    stored_name = f"{uuid.uuid4().hex}{extension}"
    directory = Path(upload_dir)
    directory.mkdir(parents=True, exist_ok=True)
    file_path = directory / stored_name
    file_path.write_bytes(data)
    try:
        with connect_db(db_path) as connection:
            cursor = connection.execute(
                """
                INSERT INTO photos (filename, caption, alt_text, is_published, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    stored_name,
                    caption,
                    alt_text,
                    1 if is_published else 0,
                    dt.datetime.now(dt.timezone.utc).isoformat(),
                ),
            )
            return cursor.lastrowid
    except Exception:
        file_path.unlink(missing_ok=True)
        raise


def update_photo(photo_id, data, db_path=DEFAULT_DB_PATH):
    caption = str(data.get("caption", "")).strip()[:160]
    alt_text = str(data.get("alt_text", "")).strip()
    if not alt_text or len(alt_text) > 240:
        raise ValueError("Add descriptive alt text (up to 240 characters).")
    with connect_db(db_path) as connection:
        cursor = connection.execute(
            """
            UPDATE photos
            SET caption = ?, alt_text = ?, is_published = ?
            WHERE id = ?
            """,
            (caption, alt_text, 1 if data.get("is_published") else 0, photo_id),
        )
        if cursor.rowcount == 0:
            raise LookupError("Photo not found.")


def dashboard_data(db_path=DEFAULT_DB_PATH):
    today = dt.date.today().isoformat()
    with connect_db(db_path) as connection:
        bookings = [
            dict(row)
            for row in connection.execute(
                """
                SELECT b.*,
                    COALESCE(SUM(CASE WHEN p.status = 'paid' THEN p.amount_cents ELSE 0 END), 0)
                        AS paid_cents,
                    COALESCE(SUM(CASE WHEN p.status = 'scheduled' THEN p.amount_cents ELSE 0 END), 0)
                        AS scheduled_cents
                FROM bookings AS b
                LEFT JOIN payments AS p ON p.booking_id = b.id
                GROUP BY b.id
                ORDER BY b.event_date, b.client_name
                """
            )
        ]
        payments = [
            dict(row)
            for row in connection.execute(
                """
                SELECT p.*, b.client_name, b.event_date, b.event_type
                FROM payments AS p
                JOIN bookings AS b ON b.id = p.booking_id
                ORDER BY p.payment_date DESC, p.id DESC
                """
            )
        ]
        reviews = [dict(row) for row in connection.execute("SELECT * FROM reviews ORDER BY id DESC")]
        photos = [
            dict(row, url=f"/uploads/{row['filename']}")
            for row in connection.execute("SELECT * FROM photos ORDER BY id DESC")
        ]

    for booking in bookings:
        booking["balance_cents"] = max(booking["total_price_cents"] - booking["paid_cents"], 0)

    upcoming = [
        booking
        for booking in bookings
        if booking["event_date"] >= today and booking["status"] not in {"cancelled", "completed"}
    ]
    upcoming_payments = [
        payment for payment in payments if payment["status"] == "scheduled" and payment["payment_date"] >= today
    ]
    return {
        "currency": CURRENCY,
        "stats": {
            "upcoming_bookings": len(upcoming),
            "collected_cents": sum(payment["amount_cents"] for payment in payments if payment["status"] == "paid"),
            "outstanding_cents": sum(booking["balance_cents"] for booking in upcoming),
            "scheduled_payments_cents": sum(payment["amount_cents"] for payment in upcoming_payments),
        },
        "bookings": bookings,
        "upcoming": upcoming,
        "payments": payments,
        "upcoming_payments": upcoming_payments,
        "reviews": reviews,
        "photos": photos,
    }


def public_content(db_path=DEFAULT_DB_PATH):
    with connect_db(db_path) as connection:
        reviews = [
            dict(row)
            for row in connection.execute(
                """
                SELECT client_name, event_type, quote, rating
                FROM reviews
                WHERE is_published = 1
                ORDER BY id DESC
                LIMIT 12
                """
            )
        ]
        photos = [
            dict(row, url=f"/uploads/{row['filename']}")
            for row in connection.execute(
                """
                SELECT caption, alt_text, filename
                FROM photos
                WHERE is_published = 1
                ORDER BY id DESC
                LIMIT 24
                """
            )
        ]
    return {"reviews": reviews, "photos": photos}


def create_handler(db_path, upload_dir, admin_password, public_origin=PUBLIC_ORIGIN):
    class ConfiguredManagementHandler(ManagementHandler):
        pass

    ConfiguredManagementHandler.db_path = Path(db_path)
    ConfiguredManagementHandler.upload_dir = Path(upload_dir)
    ConfiguredManagementHandler.admin_password = admin_password
    ConfiguredManagementHandler.public_origin = public_origin
    ConfiguredManagementHandler.sessions = {}
    ConfiguredManagementHandler.sessions_lock = threading.Lock()
    return ConfiguredManagementHandler


class ManagementHandler(BaseHTTPRequestHandler):
    db_path = DEFAULT_DB_PATH
    upload_dir = DEFAULT_UPLOAD_DIR
    admin_password = ""
    public_origin = ""
    sessions = {}
    sessions_lock = threading.Lock()

    def _path(self):
        return unquote(urlsplit(self.path).path)

    def _host_is_local(self):
        host = self.headers.get("Host", "")
        if self.public_origin:
            expected_host = urlsplit(self.public_origin).netloc.lower()
            return host.lower() == expected_host
        try:
            parsed = urlsplit(f"http://{host}")
            return (
                parsed.hostname in {"127.0.0.1", "localhost"}
                and parsed.port == self.server.server_port
            )
        except ValueError:
            return False

    def _same_origin(self):
        if not self._host_is_local():
            return False
        origin = self.headers.get("Origin", "")
        if self.public_origin:
            return origin == self.public_origin
        try:
            parsed = urlsplit(origin)
            host = self.headers.get("Host", "")
            return (
                parsed.scheme == "http"
                and parsed.hostname in {"127.0.0.1", "localhost"}
                and parsed.netloc == host
                and not parsed.path
                and not parsed.query
                and not parsed.fragment
            )
        except ValueError:
            return False

    def _send_json(self, data, status=200, extra_headers=None):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if extra_headers:
            for name, value in extra_headers:
                self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _error(self, message, status):
        self._send_json({"error": message}, status)

    def _read_body(self, limit=MAX_JSON_BYTES):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("Invalid request length.")
        if length <= 0 or length > limit:
            raise ValueError("Request is empty or larger than the allowed limit.")
        return self.rfile.read(length)

    def _read_json(self):
        if not self.headers.get("Content-Type", "").lower().startswith("application/json"):
            raise ValueError("Send JSON data.")
        try:
            payload = json.loads(self._read_body().decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("Request body must be valid JSON.")
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object.")
        return payload

    def _session(self):
        cookie = SimpleCookie(self.headers.get("Cookie", ""))
        morsel = cookie.get("admin_session")
        if morsel is None:
            return None, None
        session_id = morsel.value
        with self.sessions_lock:
            session = self.sessions.get(session_id)
            if session is None:
                return None, None
            csrf_token, expires_at = session
            if expires_at <= time.time():
                self.sessions.pop(session_id, None)
                return None, None
        return session_id, csrf_token

    def _authorized(self, require_csrf=False):
        if not self._host_is_local():
            self._error("This service does not accept requests for this host.", 403)
            return False
        session_id, csrf_token = self._session()
        if session_id is None:
            self._error("Please sign in again.", 401)
            return False
        if require_csrf:
            provided_token = self.headers.get("X-CSRF-Token", "")
            if not self._same_origin() or not secrets.compare_digest(csrf_token, provided_token):
                self._error("The request could not be verified. Reload and try again.", 403)
                return False
        return True

    def _login(self):
        if not self._same_origin():
            self._error("The request origin could not be verified.", 403)
            return
        try:
            payload = self._read_json()
        except ValueError as error:
            self._error(str(error), 400)
            return
        supplied = str(payload.get("password", ""))
        if not secrets.compare_digest(supplied, self.admin_password):
            self._error("That password is not correct.", 401)
            return
        session_id = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        with self.sessions_lock:
            self.sessions[session_id] = (csrf_token, time.time() + SESSION_SECONDS)
        secure = "; Secure" if self.public_origin else ""
        cookie = (
            f"admin_session={session_id}; HttpOnly; SameSite=Strict; Path=/; "
            f"Max-Age={SESSION_SECONDS}{secure}"
        )
        self._send_json(
            {"authenticated": True, "csrf_token": csrf_token},
            extra_headers=[("Set-Cookie", cookie)],
        )

    def _read_multipart(self):
        content_type = self.headers.get("Content-Type", "")
        if not content_type.lower().startswith("multipart/form-data;") or "\r" in content_type or "\n" in content_type:
            raise ValueError("Upload the image using a multipart form.")
        raw = self._read_body(MAX_IMAGE_BYTES + 128 * 1024)
        message = BytesParser(policy=policy.default).parsebytes(
            f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode("ascii") + raw
        )
        if not message.is_multipart():
            raise ValueError("The image upload could not be read.")
        fields = {}
        file_data = b""
        original_filename = ""
        for part in message.iter_parts():
            name = part.get_param("name", header="content-disposition")
            value = part.get_payload(decode=True) or b""
            filename = part.get_filename()
            if filename is not None:
                original_filename = filename
                file_data = value
            elif name:
                try:
                    fields[name] = value.decode("utf-8")
                except UnicodeDecodeError:
                    raise ValueError("Text fields must use UTF-8.")
        fields["file_data"] = file_data
        fields["original_filename"] = original_filename
        return fields

    def do_GET(self):
        if not self._host_is_local():
            self._error("This service does not accept requests for this host.", 403)
            return
        path = self._path()
        if path == "/api/session":
            session_id, csrf_token = self._session()
            self._send_json({"authenticated": session_id is not None, "csrf_token": csrf_token})
            return
        if path == "/api/public-content":
            self._send_json(public_content(self.db_path))
            return
        if path == "/api/admin/dashboard":
            if self._authorized():
                self._send_json(dashboard_data(self.db_path))
            return
        self._serve_file(path)

    def do_POST(self):
        if self._path() == "/api/login":
            self._login()
            return
        if not self._authorized(require_csrf=True):
            return
        path = self._path()
        try:
            if path == "/api/admin/bookings":
                booking_id = create_booking(self._read_json(), self.db_path)
                self._send_json({"id": booking_id}, 201)
            elif path == "/api/admin/payments":
                payment_id = create_payment(self._read_json(), self.db_path)
                self._send_json({"id": payment_id}, 201)
            elif path == "/api/admin/reviews":
                review_id = create_review(self._read_json(), self.db_path)
                self._send_json({"id": review_id}, 201)
            elif path == "/api/admin/photos":
                fields = self._read_multipart()
                photo_id = save_photo(
                    fields["file_data"],
                    fields["original_filename"],
                    fields.get("caption", ""),
                    fields.get("alt_text", ""),
                    fields.get("is_published", "").lower() == "true",
                    self.upload_dir,
                    self.db_path,
                )
                self._send_json({"id": photo_id}, 201)
            else:
                self._error("That management action was not found.", 404)
        except ValueError as error:
            self._error(str(error), 400)
        except LookupError as error:
            self._error(str(error), 404)
        except sqlite3.IntegrityError:
            self._error("This record conflicts with saved data.", 409)
        except Exception:
            logging.exception("Could not save an admin record.")
            self._error("The record could not be saved. Check the server log.", 500)

    def do_PUT(self):
        if not self._authorized(require_csrf=True):
            return
        path = self._path()
        match = re.fullmatch(r"/api/admin/(bookings|payments|reviews|photos)/(\d+)", path)
        if not match:
            self._error("That management action was not found.", 404)
            return
        collection, record_id = match.group(1), int(match.group(2))
        try:
            payload = self._read_json()
            if collection == "bookings":
                update_booking(record_id, payload, self.db_path)
            elif collection == "payments":
                update_payment(record_id, payload, self.db_path)
            elif collection == "reviews":
                update_review(record_id, payload, self.db_path)
            else:
                update_photo(record_id, payload, self.db_path)
            self._send_json({"updated": True})
        except ValueError as error:
            self._error(str(error), 400)
        except LookupError as error:
            self._error(str(error), 404)
        except sqlite3.IntegrityError:
            self._error("This record conflicts with saved data.", 409)
        except Exception:
            logging.exception("Could not update an admin record.")
            self._error("The record could not be updated. Check the server log.", 500)

    def do_DELETE(self):
        if not self._authorized(require_csrf=True):
            return
        path = self._path()
        match = re.fullmatch(r"/api/admin/(bookings|payments|reviews|photos)/(\d+)", path)
        if not match:
            self._error("That management action was not found.", 404)
            return
        collection, record_id = match.group(1), int(match.group(2))
        table = {
            "bookings": "bookings",
            "payments": "payments",
            "reviews": "reviews",
            "photos": "photos",
        }[collection]
        try:
            with connect_db(self.db_path) as connection:
                selected_column = "filename" if collection == "photos" else "id"
                row = connection.execute(
                    f"SELECT {selected_column} FROM {table} WHERE id = ?",
                    (record_id,),
                ).fetchone()
                if row is None:
                    raise LookupError("Record not found.")
                connection.execute(f"DELETE FROM {table} WHERE id = ?", (record_id,))
            if collection == "photos":
                (Path(self.upload_dir) / row["filename"]).unlink(missing_ok=True)
            self._send_json({"deleted": True})
        except LookupError as error:
            self._error(str(error), 404)
        except Exception:
            logging.exception("Could not delete an admin record.")
            self._error("The record could not be deleted. Check the server log.", 500)

    def do_POST_invalid(self):
        self._error("Method not allowed.", 405)

    def _serve_file(self, path):
        if path in {"/", "/index.html"}:
            file_path = BASE_DIR / "main.html"
        elif path == "/main.html":
            file_path = BASE_DIR / "main.html"
        elif path == "/admin.html":
            file_path = BASE_DIR / "admin.html"
        elif path.startswith("/uploads/"):
            filename = path.removeprefix("/uploads/")
            if not re.fullmatch(r"[a-f0-9]{32}\.(jpg|png|webp)", filename):
                self._error("Image not found.", 404)
                return
            file_path = Path(self.upload_dir) / filename
        else:
            self._error("Page not found.", 404)
            return
        try:
            body = file_path.read_bytes()
        except FileNotFoundError:
            self._error("Page not found.", 404)
            return
        content_type = mimetypes.guess_type(str(file_path))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "strict-origin-when-cross-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' https://images.unsplash.com data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; form-action 'self' mailto:; base-uri 'self'; frame-ancestors 'none'",
        )
        self.send_header("Cache-Control", "no-store" if content_type.startswith("text/html") else "public, max-age=3600")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format_string, *args):
        logging.info("%s - %s", self.address_string(), format_string % args)


def main():
    db_path = Path(os.environ.get("SNAPGATHER_DB_PATH", str(DEFAULT_DB_PATH)))
    upload_dir = Path(os.environ.get("SNAPGATHER_UPLOAD_DIR", str(DEFAULT_UPLOAD_DIR)))
    configured_password = os.environ.get("ADMIN_PASSWORD")
    is_local_bind = BIND_HOST in {"127.0.0.1", "localhost"}
    if is_local_bind and PUBLIC_ORIGIN:
        raise SystemExit("Clear PUBLIC_ORIGIN when running with a local bind address.")
    if not is_local_bind and not PUBLIC_ORIGIN:
        raise SystemExit("Set PUBLIC_ORIGIN to the HTTPS app origin before using a public bind address.")
    if not is_local_bind and (not configured_password or len(configured_password) < 24):
        raise SystemExit("Set ADMIN_PASSWORD to at least 24 characters for a public bind address.")
    if configured_password:
        if len(configured_password) < 12:
            raise SystemExit("ADMIN_PASSWORD must be at least 12 characters.")
        admin_password = configured_password
    else:
        admin_password = secrets.token_urlsafe(18)
        print(f"Generated local admin password: {admin_password}", flush=True)

    initialize_database(db_path)
    handler = create_handler(db_path, upload_dir, admin_password, PUBLIC_ORIGIN)
    server = ThreadingHTTPServer((BIND_HOST, PORT), handler)
    server.daemon_threads = True
    address = PUBLIC_ORIGIN or f"http://127.0.0.1:{server.server_port}"
    print(f"Snap & Gather is running at {address}/", flush=True)
    print(f"Admin page: {address}/admin.html", flush=True)
    print("Press Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping local management server.", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
