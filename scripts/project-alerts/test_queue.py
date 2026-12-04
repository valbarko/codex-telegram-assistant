import importlib.util
import pathlib
import sqlite3
import unittest

spec = importlib.util.spec_from_file_location("alert_queue", pathlib.Path(__file__).with_name("queue.py"))
queue = importlib.util.module_from_spec(spec)
spec.loader.exec_module(queue)


class QueueTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.execute("""CREATE TABLE alerts (
            id TEXT PRIMARY KEY, event TEXT NOT NULL, received INTEGER NOT NULL,
            available INTEGER NOT NULL, diagnosis TEXT, done INTEGER
        )""")
        self.alert = {"id": "a" * 64, "project": "tvk", "source": "tvk_ops", "kind": "runtime",
                      "occurred_at": "2026-12-04T06:24:03+03:00", "signals": ["http_503", "secret"],
                      "routes": ["/health", "/health?token=private"],
                      "facts": {"status": 503, "region": "local", "token": "private", "invalid": "private free text"},
                      "message": "sensitive original Telegram contents"}
        self.diagnosis = {"summary": "Есть ошибка", "cause": "Нужна проверка",
                          "impact": "Один маршрут", "recommendation": "Проверить сервис",
                          "confidence": "unknown"}

    def test_persistence_dedup_deferral_and_no_raw_contents(self):
        self.assertEqual(queue.handle(self.db, "request", self.alert, 60), {"status": "pending"})
        [evidence] = queue.handle(self.db, "pending", now=60)["incidents"]
        self.assertEqual(evidence["facts"], {"status": 503, "region": "local"})
        self.assertEqual(evidence["routes"], ["/health"])
        self.assertEqual(evidence["signals"], ["http_503"])
        self.assertNotIn("message", evidence)
        queue.handle(self.db, "defer", {"id": self.alert["id"]}, 90)
        self.assertEqual(queue.handle(self.db, "pending", now=91)["incidents"], [])
        self.assertEqual(len(queue.handle(self.db, "pending", now=251)["incidents"]), 1)
        with self.assertRaises(ValueError):
            queue.handle(self.db, "request", {**self.alert, "project": "other"}, 261)

        payload = {"id": self.alert["id"], "diagnosis": self.diagnosis}
        self.assertEqual(queue.handle(self.db, "submit", payload, 263), {"accepted": True})
        queue.handle(self.db, "submit", {**payload, "diagnosis": {**self.diagnosis, "cause": "Replayed"}}, 264)
        self.assertEqual(queue.handle(self.db, "request", self.alert, 263),
                         {"status": "diagnosed", "diagnosis": self.diagnosis})
        self.assertEqual(queue.handle(self.db, "pending", now=265)["incidents"], [])
        queue.handle(self.db, "ack", {"id": self.alert["id"]}, 270)
        self.assertEqual(queue.handle(self.db, "request", self.alert, 271)["status"], "diagnosed")

    def test_missing_and_malformed_diagnoses_remain_pending(self):
        queue.handle(self.db, "request", self.alert, 60)
        with self.assertRaises(ValueError):
            queue.handle(self.db, "submit", {"id": self.alert["id"], "diagnosis": {**self.diagnosis, "cause": "https://private"}}, 90)
        self.assertEqual(queue.handle(self.db, "request", self.alert, 365 * 86400), {"status": "pending"})


if __name__ == "__main__":
    unittest.main()
