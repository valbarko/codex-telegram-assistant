from datetime import datetime
import importlib.util
import json
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).with_name("production-evidence.py")
spec = importlib.util.spec_from_file_location("evidence", path)
evidence = importlib.util.module_from_spec(spec)
spec.loader.exec_module(evidence)


class ProductionEvidenceTest(unittest.TestCase):
    def test_extracts_only_correlated_package_and_restart_facts(self):
        def sample(path, _limit):
            if path == "/var/log/dpkg.log":
                return [
                    "2026-12-04 05:00:00 status installed openssl:amd64 1",
                    "2026-12-04 06:23:49 status installed libssl3t64:amd64 2",
                    "2026-12-04 06:23:49 status installed other-package:amd64 1",
                ]
            return ["Log started: 2026-12-04  06:23:48",
                    " systemctl restart mysql.service php8.5-fpm.service"]

        with patch.object(evidence, "recent_lines", side_effect=sample):
            result = evidence.apt_evidence(datetime.fromisoformat("2026-12-04T06:24:03+03:00"))
        self.assertEqual(result, {"packages": [{"at": "2026-12-04T06:23:49+03:00", "package": "libssl3t64"}],
                                  "unattended_upgrade_requested_mysql_restart": True})

    def test_edge_response_reports_bounded_statuses_without_query_or_private_data(self):
        def entry(ts, route, status):
            return f'{ts} INFO request {{"request":{{"uri":"{route}","headers":{{"Cookie":"secret"}}}},"status":{status}}}'

        requested = ["/api/mobile/notifications.php"]
        rows = [entry("2026/12/04 03:24:03.140", requested[0] + "?token=private", 500),
                entry("2026/12/04 03:24:07.999", "/private/admin", 500),
                entry("2026/12/04 03:24:09.116", requested[0], 200)]
        with patch.object(evidence, "recent_lines", return_value=rows):
            matches = list(evidence.edge_requests(requested))
        result = evidence.route_evidence(datetime.fromisoformat("2026-12-04T06:24:03+03:00"), requested, matches)
        self.assertEqual(result, [{"route": requested[0], "errors_near_event": [{"status": 500, "count": 1}],
                                   "first_2xx_within_ten_minutes": "2026-12-04T06:24:09+03:00"}])

    def test_never_reads_through_symbolic_link(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory) / "data"
            data.write_text("hidden\n")
            pointer = data.with_name("link")
            pointer.symlink_to(data)
            self.assertEqual(list(evidence.recent_lines(pointer, 256)), [])

    def test_tvk_counts_only_in_window_requests_and_keeps_raw_values_local(self):
        at = 1796484376

        def entry(ts, host, route, status, duration):
            return json.dumps({"ts": ts, "status": status, "duration": duration,
                               "request": {"host": host, "uri": route, "headers": {"Cookie": ["private"]}}})

        result = evidence.tvk_http(at - 10, at + 10, [
            entry(at - 11, "trenervkarmane.ru", "/api/older.php", 503, 70),
            entry(at, "trenervkarmane.ru", "/healthz", 200, 0.001),
            entry(at + 1, "gdeklienty.ru", "/api/unrelated.php", 503, 80),
            entry(at + 2, "trenervkarmane.ru", "/api/version.php?secret=private", 200, 67.312),
            entry(at + 3, "www.trenervkarmane.ru", "/api/access_state.php", 503, 4),
        ])
        self.assertEqual(result["requests"], 3)
        self.assertEqual(result["api_5xx"], 1)
        self.assertEqual(result["api_over_60s"], 1)
        self.assertEqual(result["api_max_ms"], 67312)
        self.assertEqual(result["last_slow_api_finished_at"], "2026-12-05T18:26:18+03:00")
        self.assertNotRegex(json.dumps(result), "version.php|secret|private|Cookie")

    def test_tvk_journal_keeps_signal_context_without_copying_job_or_request_text(self):
        at = 1796484376
        units = {name: unit for unit, name in evidence.TVK_JOURNAL_UNITS.items()}

        def entry(service, stamp, message):
            return json.dumps({"_SYSTEMD_UNIT": units[service], "__REALTIME_TIMESTAMP": stamp * 1_000_000,
                               "MESSAGE": message})

        lines = [entry("tvk_ci", at - 240, "2026-12-05 15:22:16Z: Running job: private branch"),
                 entry("monitor", at, "load_1m=8.03 load_5m=5.80 load_15m=3.97 cpus=4 consecutive_high=2"),
                 entry("monitor", at, "health=200 curl_exit=0 latency_s=0.012 consecutive_failures=0"),
                 entry("caddy", at + 10, json.dumps({"msg": "aborting with incomplete response",
                                                    "request": {"host": "trenervkarmane.ru", "uri": "/private"}}))]
        with patch.object(evidence, "command", return_value=CompletedProcess([], 0, "\n".join(lines).encode())):
            result = evidence.tvk_journal(at, at - 120, at + 60)
        self.assertEqual(result["load_samples"][0]["load_1m"], 8.03)
        self.assertEqual(result["health_samples"][0]["latency_ms"], 12)
        self.assertEqual(result["workload_activity"][0]["state"], "started")
        self.assertEqual(result["tvk_incomplete_responses"], 1)
        self.assertNotIn("private", json.dumps(result))


if __name__ == "__main__":
    unittest.main()
