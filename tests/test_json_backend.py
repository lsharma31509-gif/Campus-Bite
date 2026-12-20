import json
import re
import tempfile
import unittest
from pathlib import Path

from backend.app import app, atomic_write_json, empty_store
from werkzeug.security import generate_password_hash


class JsonBackendTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.old_config = {
            key: app.config[key]
            for key in ("JSON_DATA_PATH", "ADMIN_SNAPSHOT_PATH", "ADMIN_REGISTRATION_ID", "TESTING")
        }
        data_path = Path(self.temp_dir.name) / "campusbite.json"
        snapshot_path = Path(self.temp_dir.name) / "dashboard.json"
        store = empty_store()
        store["users"] = [
            {"id": 1, "registration_id": "12345678", "password_hash": "unused"},
            {"id": 2, "registration_id": "87654321", "password_hash": "unused"},
        ]
        store["next_ids"]["users"] = 3
        atomic_write_json(str(data_path), store)
        app.config.update(
            JSON_DATA_PATH=str(data_path),
            ADMIN_SNAPSHOT_PATH=str(snapshot_path),
            ADMIN_REGISTRATION_ID="12345678",
            TESTING=True,
        )
        self.data_path = data_path
        self.snapshot_path = snapshot_path
        self.client = app.test_client()

    def tearDown(self):
        app.config.update(self.old_config)

    def sign_in_as(self, user_id):
        with self.client.session_transaction() as session:
            session["user_id"] = user_id
            session["_csrf_token"] = "test-csrf-token"

    def test_dashboard_and_json_summary_require_admin_access(self):
        self.assertEqual(self.client.get("/admin").status_code, 302)
        self.assertEqual(self.client.get("/api/admin/summary").status_code, 401)

        self.sign_in_as(2)
        self.assertEqual(self.client.get("/admin").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/summary").status_code, 403)

        self.sign_in_as(1)
        self.assertEqual(self.client.get("/admin").status_code, 200)
        response = self.client.get("/api/admin/summary")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["totals"]["registered_accounts"], 2)
        self.assertEqual(response.json["totals"]["total_orders"], 0)
        self.assertEqual(json.loads(self.snapshot_path.read_text(encoding="utf-8")), response.json)

    def test_order_endpoint_saves_full_item_details_to_json(self):
        self.sign_in_as(1)
        response = self.client.post(
            "/api/orders",
            headers={"X-CSRF-Token": "test-csrf-token"},
            json={
                "items": [{
                    "name": "Masala Dosa",
                    "category": "meals",
                    "price": 60,
                    "portion": "half",
                    "quantity": 2,
                }],
                "pickup_location": "Building 25 - Ground Floor",
            },
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["total"], 60)
        saved = json.loads(self.data_path.read_text(encoding="utf-8"))
        order = saved["orders"][0]
        self.assertEqual(order["items"][0]["portion"], "half")
        self.assertEqual(order["items"][0]["quantity"], 2)
        self.assertEqual(order["items"][0]["base_price"], 60)
        self.assertEqual(order["total"], 60)
        dashboard = self.client.get("/admin")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b"View price breakdown", dashboard.data)
        self.assertIn(b"Masala Dosa", dashboard.data)

    def test_dashboard_includes_the_full_order_history(self):
        store = json.loads(self.data_path.read_text(encoding="utf-8"))
        store["orders"] = [
            {
                "id": order_id,
                "user_id": 1,
                "pickup_location": "Building 25 - Ground Floor",
                "total": 10,
                "created_at": 1_700_000_000 + order_id,
                "items": [],
            }
            for order_id in range(1, 106)
        ]
        store["next_ids"]["orders"] = 106
        atomic_write_json(str(self.data_path), store)
        self.sign_in_as(1)

        response = self.client.get("/api/admin/summary")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json["recent_orders"]), 105)

    def test_order_endpoint_rejects_missing_csrf_and_invalid_item(self):
        self.sign_in_as(1)
        payload = {
            "items": [{
                "name": "Masala Dosa",
                "category": "meals",
                "price": 60,
                "portion": "full",
                "quantity": 1,
            }],
            "pickup_location": "Building 25 - Ground Floor",
        }
        missing_token = self.client.post("/api/orders", json=payload)
        self.assertEqual(missing_token.status_code, 400)

        payload["items"][0]["category"] = "invalid"
        invalid_item = self.client.post(
            "/api/orders",
            headers={"X-CSRF-Token": "test-csrf-token"},
            json=payload,
        )
        self.assertEqual(invalid_item.status_code, 400)
        saved = json.loads(self.data_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["orders"], [])

    def test_login_requires_math_captcha_and_records_success(self):
        store = json.loads(self.data_path.read_text(encoding="utf-8"))
        store["users"][0]["password_hash"] = generate_password_hash("CampusBiteTest123")
        atomic_write_json(str(self.data_path), store)

        page = self.client.get("/login")
        question = re.search(rb"Solve (\d+) \+ (\d+) = \?", page.data)
        csrf = re.search(rb'name="csrf_token" value="([^"]+)"', page.data)
        self.assertIsNotNone(question)
        self.assertIsNotNone(csrf)
        answer = int(question.group(1)) + int(question.group(2))
        response = self.client.post(
            "/login",
            data={
                "csrf_token": csrf.group(1).decode(),
                "registration_id": "12345678",
                "password": "CampusBiteTest123",
                "captcha_answer": str(answer),
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.client.get("/").status_code, 200)
        saved = json.loads(self.data_path.read_text(encoding="utf-8"))
        self.assertEqual(len(saved["login_events"]), 1)


if __name__ == "__main__":
    unittest.main()
