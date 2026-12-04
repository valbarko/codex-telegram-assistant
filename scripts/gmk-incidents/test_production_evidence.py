from datetime import datetime
import importlib.util
from pathlib import Path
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


if __name__ == "__main__":
    unittest.main()
