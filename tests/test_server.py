import datetime as dt
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from server import (
    create_booking,
    create_handler,
    create_payment,
    create_review,
    dashboard_data,
    initialize_database,
    public_content,
    save_photo,
    update_booking,
    validate_public_origin,
)


def future_open_date():
    day = dt.date.today() + dt.timedelta(days=2)
    while day.day == 1:
        day += dt.timedelta(days=1)
    return day.isoformat()


class BackendTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.db_path = self.root / "test.sqlite3"
        self.upload_dir = self.root / "uploads"
        initialize_database(self.db_path)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_public_origin_requires_https_origin_without_a_path(self):
        self.assertEqual(
            validate_public_origin("https://studio.example"),
            "https://studio.example",
        )
        invalid_origins = (
            "http://studio.example",
            "https://studio.example/admin",
            "https://user@studio.example",
        )
        for value in invalid_origins:
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_public_origin(value)

    def booking(self, **overrides):
        data = {
            "client_name": "Avery Example",
            "client_email": "avery@example.com",
            "event_date": future_open_date(),
            "event_type": "Wedding",
            "venue": "The Garden Room",
            "status": "confirmed",
            "total_price": "1250.00",
            "notes": "Bring a guest book.",
        }
        data.update(overrides)
        return data

    def test_booking_rejects_first_of_month_and_allows_past_history(self):
        with self.assertRaisesRegex(ValueError, "first of each month"):
            create_booking(self.booking(event_date="2099-01-01"), self.db_path)

        old_date = (dt.date.today() - dt.timedelta(days=20)).isoformat()
        booking_id = create_booking(
            self.booking(event_date=old_date, total_price="0", status="completed"),
            self.db_path,
        )
        self.assertGreater(booking_id, 0)
        self.assertEqual(dashboard_data(self.db_path)["bookings"][0]["event_date"], old_date)

    def test_payment_ledger_calculates_received_and_scheduled_amounts(self):
        booking_id = create_booking(self.booking(), self.db_path)
        create_payment(
            {
                "booking_id": booking_id,
                "amount": "250.00",
                "payment_date": dt.date.today().isoformat(),
                "status": "paid",
                "method": "Bank transfer",
            },
            self.db_path,
        )
        create_payment(
            {
                "booking_id": booking_id,
                "amount": "500.00",
                "payment_date": future_open_date(),
                "status": "scheduled",
            },
            self.db_path,
        )

        dashboard = dashboard_data(self.db_path)
        self.assertEqual(dashboard["stats"]["collected_cents"], 25000)
        self.assertEqual(dashboard["stats"]["scheduled_payments_cents"], 50000)
        self.assertEqual(dashboard["bookings"][0]["balance_cents"], 100000)
        self.assertEqual(len(dashboard["upcoming_payments"]), 1)

    def test_only_published_reviews_and_photos_are_public(self):
        create_review(
            {
                "client_name": "Avery",
                "event_type": "Wedding",
                "quote": "A lovely evening.",
                "rating": 5,
                "is_published": False,
            },
            self.db_path,
        )
        create_review(
            {
                "client_name": "Jordan",
                "event_type": "Party",
                "quote": "Everyone had a great time.",
                "rating": 5,
                "is_published": True,
            },
            self.db_path,
        )
        png = b"\x89PNG\r\n\x1a\n" + b"test-image-data"
        save_photo(
            png,
            "party.png",
            "Party",
            "Friends at a party",
            True,
            self.upload_dir,
            self.db_path,
        )

        content = public_content(self.db_path)
        self.assertEqual([review["client_name"] for review in content["reviews"]], ["Jordan"])
        self.assertEqual(len(content["photos"]), 1)
        self.assertTrue((self.upload_dir / content["photos"][0]["filename"]).is_file())

    def test_photo_rejects_non_image_payloads(self):
        with self.assertRaisesRegex(ValueError, "valid JPEG, PNG, or WebP"):
            save_photo(
                b"<svg></svg>",
                "logo.svg",
                "Logo",
                "Studio logo",
                True,
                self.upload_dir,
                self.db_path,
            )

    def test_booking_can_be_updated(self):
        booking_id = create_booking(self.booking(), self.db_path)
        update_booking(
            booking_id,
            self.booking(status="completed", total_price="1350.50"),
            self.db_path,
        )
        booking = dashboard_data(self.db_path)["bookings"][0]
        self.assertEqual(booking["status"], "completed")
        self.assertEqual(booking["total_price_cents"], 135050)


class HttpAdminTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        root = Path(self.temp_dir.name)
        self.db_path = root / "data.sqlite3"
        self.upload_dir = root / "uploads"
        initialize_database(self.db_path)
        handler = create_handler(self.db_path, self.upload_dir, "test-password-1234")
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.origin = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        self.temp_dir.cleanup()

    def request(self, path, method="GET", data=None, headers=None):
        request_headers = {"Origin": self.origin}
        request_headers.update(headers or {})
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            request_headers.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(
            self.origin + path,
            data=body,
            headers=request_headers,
            method=method,
        )
        try:
            response = urllib.request.urlopen(request, timeout=3)
        except urllib.error.HTTPError as error:
            response = error
        return response

    def test_admin_requires_login_and_csrf_token(self):
        unauthorized = self.request("/api/admin/dashboard")
        self.assertEqual(unauthorized.status, 401)

        login = self.request("/api/login", "POST", {"password": "test-password-1234"})
        self.assertEqual(login.status, 200)
        cookie = login.headers["Set-Cookie"].split(";", 1)[0]
        csrf = json.loads(login.read())["csrf_token"]

        dashboard = self.request(
            "/api/admin/dashboard",
            headers={"Cookie": cookie},
        )
        self.assertEqual(dashboard.status, 200)

        denied = self.request(
            "/api/admin/reviews",
            "POST",
            {
                "client_name": "Avery",
                "event_type": "Wedding",
                "quote": "A great night.",
                "rating": 5,
                "is_published": True,
            },
            headers={"Cookie": cookie, "X-CSRF-Token": "wrong-token"},
        )
        self.assertEqual(denied.status, 403)

        saved = self.request(
            "/api/admin/reviews",
            "POST",
            {
                "client_name": "Avery",
                "event_type": "Wedding",
                "quote": "A great night.",
                "rating": 5,
                "is_published": True,
            },
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(saved.status, 201)
        public = json.loads(self.request("/api/public-content").read())
        self.assertEqual(public["reviews"][0]["client_name"], "Avery")

        review_id = json.loads(saved.read())["id"]
        deleted = self.request(
            f"/api/admin/reviews/{review_id}",
            "DELETE",
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(deleted.status, 200)
        self.assertEqual(json.loads(self.request("/api/public-content").read())["reviews"], [])

    def test_deleting_a_booking_removes_its_payment_records(self):
        booking_id = create_booking(
            {
                "client_name": "Avery Example",
                "client_email": "avery@example.com",
                "event_date": future_open_date(),
                "event_type": "Wedding",
                "status": "confirmed",
                "total_price": "1000",
            },
            self.db_path,
        )
        create_payment(
            {
                "booking_id": booking_id,
                "amount": "250",
                "payment_date": dt.date.today().isoformat(),
                "status": "paid",
            },
            self.db_path,
        )
        login = self.request("/api/login", "POST", {"password": "test-password-1234"})
        cookie = login.headers["Set-Cookie"].split(";", 1)[0]
        csrf = json.loads(login.read())["csrf_token"]

        deleted = self.request(
            f"/api/admin/bookings/{booking_id}",
            "DELETE",
            headers={"Cookie": cookie, "X-CSRF-Token": csrf},
        )
        self.assertEqual(deleted.status, 200)
        dashboard = json.loads(
            self.request("/api/admin/dashboard", headers={"Cookie": cookie}).read()
        )
        self.assertEqual(dashboard["payments"], [])

    def test_public_origin_uses_secure_cookie_and_rejects_other_origins(self):
        handler = create_handler(
            self.db_path,
            self.upload_dir,
            "test-password-1234",
            public_origin="https://studio.example",
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        endpoint = f"http://127.0.0.1:{server.server_port}/api/login"

        def login(origin):
            request = urllib.request.Request(
                endpoint,
                data=json.dumps({"password": "test-password-1234"}).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Host": "studio.example",
                    "Origin": origin,
                },
                method="POST",
            )
            try:
                return urllib.request.urlopen(request, timeout=3)
            except urllib.error.HTTPError as error:
                return error

        try:
            denied = login("https://attacker.example")
            self.assertEqual(denied.status, 403)

            accepted = login("https://studio.example")
            self.assertEqual(accepted.status, 200)
            cookie = accepted.headers["Set-Cookie"]
            self.assertIn("; Secure", cookie)
            self.assertIn("HttpOnly", cookie)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
