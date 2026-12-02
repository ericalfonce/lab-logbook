import tempfile
import unittest
from pathlib import Path

import app as logbook


class LabLogbookTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.original_db_path = logbook.DB_PATH
        logbook.DB_PATH = str(Path(self.temp_dir.name) / "test.db")
        logbook.init_db()
        logbook.app.config.update(TESTING=True, SECRET_KEY="test-secret")
        self.client = logbook.app.test_client()

    def tearDown(self):
        logbook.DB_PATH = self.original_db_path
        self.temp_dir.cleanup()

    def test_health_check_and_security_headers(self):
        response = self.client.get("/healthz")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "ok"})
        self.assertEqual(response.headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response.headers["X-Frame-Options"], "SAMEORIGIN")

    def test_checkin_and_checkout_flow(self):
        response = self.client.post(
            "/checkin",
            data={"user_name": "Ada Lovelace", "user_class": "Form 3A", "computer_id": "1"},
            follow_redirects=True,
        )
        self.assertIn(b"Checked in! Welcome, Ada Lovelace.", response.data)
        with self.client.session_transaction() as browser_session:
            session_id = browser_session["my_sessions"][0]
        response = self.client.post(f"/checkout/{session_id}", follow_redirects=True)
        self.assertIn(b"Checked out.", response.data)
        with logbook.app.app_context():
            row = logbook.get_db().execute(
                "SELECT check_out_time, duration_minutes FROM sessions WHERE id = ?", (session_id,)
            ).fetchone()
            self.assertIsNotNone(row["check_out_time"])
            self.assertIsNotNone(row["duration_minutes"])

    def test_cannot_check_in_to_an_occupied_computer(self):
        first = self.client.post("/checkin", data={"user_name": "First User", "computer_id": "1"})
        self.assertEqual(first.status_code, 302)
        second_client = logbook.app.test_client()
        response = second_client.post(
            "/checkin",
            data={"user_name": "Second User", "computer_id": "1"},
            follow_redirects=True,
        )
        self.assertIn(b"That computer is not available.", response.data)


if __name__ == "__main__":
    unittest.main()
