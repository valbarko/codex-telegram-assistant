import importlib.util
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[2] / "scripts/ops/targeted/telo-ci-watch.py"
SPEC = importlib.util.spec_from_file_location("telo_ci_watch", SOURCE)
watch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watch)


class WatchTests(unittest.TestCase):
    def test_listener_without_worker(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            group = "/system.slice/system-valci.slice/telo-ci-targeted.service"
            cg = root / "cgroup" / group.lstrip("/")
            cg.mkdir(parents=True)
            (cg / "cgroup.procs").write_text("123\n124\n")
            for pid, name in (("123", "Runner.Worker"), ("124", "Runner.Listener")):
                proc = root / "proc" / pid
                proc.mkdir(parents=True)
                (proc / "comm").write_text(name + "\n")
                (proc / "cmdline").write_bytes(("/opt/runner/" + name).encode() + b"\0")
            row = dict(ActiveState="active", SubState="running", MainPID="123", ControlGroup=group)
            with patch.object(watch, "CGROUP", root / "cgroup"), patch.object(watch, "PROC", root / "proc"):
                self.assertTrue(watch.listener_present(watch.TARGETED, row))
                (cg / "cgroup.procs").write_text("123\n")
                self.assertFalse(watch.listener_present(watch.TARGETED, row))
                row["ActiveState"] = "inactive"
                self.assertFalse(watch.listener_present(watch.TARGETED, row))

    def test_admission_markers(self):
        fresh = SimpleNamespace(st_mtime=100)
        with patch.object(watch, "marker", side_effect=[None, None, fresh]):
            self.assertIsNone(watch.admission(144))
        with patch.object(watch, "marker", side_effect=[None, None, fresh]):
            self.assertIsNotNone(watch.admission(145))
        with patch.object(watch, "marker", side_effect=[fresh, None, fresh]):
            self.assertIsNotNone(watch.admission(110))
        with patch.object(watch, "marker", side_effect=[None, fresh, fresh]):
            self.assertIsNotNone(watch.admission(110))

    def test_invalid_marker_and_missing_measurement(self):
        info = SimpleNamespace(st_mode=0o120777, st_uid=0)
        with patch.object(Path, "lstat", return_value=info):
            with self.assertRaises(ValueError):
                watch.marker(Path("/fake"))
        with patch.object(watch, "unit_properties", side_effect=subprocess.TimeoutExpired("systemctl", 5)):
            self.assertTrue(all(value == "Не удалось проверить состояние" for value in watch.observe().values()))

    def test_partial_systemd_failure(self):
        answers = [subprocess.TimeoutExpired("systemctl", 5),
                   SimpleNamespace(stdout="Id=telo-ci.service\nActiveState=active\n"),
                   subprocess.CalledProcessError(1, "systemctl"),
                   SimpleNamespace(stdout="Id=telo-ci-light.service\nActiveState=active\n")]
        with patch.object(watch.subprocess, "run", side_effect=answers):
            self.assertEqual(set(watch.unit_properties()), {watch.UNITS[0], watch.UNITS[2]})

    def test_delay_recovery_and_no_repeats(self):
        state = {}
        good = dict.fromkeys(watch.UNITS)
        bad = dict(good, **{watch.TARGETED: "Слушатель остановлен"})
        for now in range(1000, 1300, 30):
            watch.transition(state, bad, now)
        self.assertEqual(state["events"], [])
        watch.transition(state, bad, 1300)
        watch.transition(state, bad, 1330)
        self.assertEqual(len(state["events"]), 1)
        watch.transition(state, good, 1360)
        watch.transition(state, good, 1390)
        self.assertEqual(len(state["events"]), 2)
        self.assertIn("Восстановлен", state["events"][1]["outbox"]["ci/telegram"]["text"])

    def test_gap_resets_pending_but_not_incident(self):
        state = {}
        bad = dict.fromkeys(watch.UNITS, "Не удалось проверить состояние")
        watch.transition(state, bad, 1000)
        watch.transition(state, bad, 1300)
        self.assertEqual(state["events"], [])
        for now in range(1330, 1600, 30):
            watch.transition(state, bad, now)
        watch.transition(state, bad, 1600)
        self.assertEqual(len(state["events"]), 3)
        watch.transition(state, bad, 2000)
        self.assertEqual(len(state["events"]), 3)
        watch.transition(state, dict.fromkeys(watch.UNITS), 2030)
        self.assertEqual(len(state["events"]), 6)

    def test_delivery_preserves_order_and_caps_retries(self):
        state = {"events": []}
        watch.enqueue(state["events"], watch.TARGETED, "Недоступен", "Причина", 100)
        watch.enqueue(state["events"], watch.TARGETED, "Восстановлен", "Причина", 110)
        saved = []
        save = lambda: saved.append(True)
        for _ in range(watch.MAX_ATTEMPTS):
            row = state["events"][0]["outbox"]["ci/telegram"]
            watch.deliver(state, row["next"], save, None)
        self.assertEqual(state["failed_deliveries"], 1)
        self.assertEqual(len(state["events"]), 1)
        def flush(event, now, external, callback):
            self.assertFalse(external)
            event["outbox"].clear()
            callback()
        watch.deliver(state, 110, save, SimpleNamespace(flush=flush))
        self.assertEqual(state["events"], [])
        self.assertTrue(saved)

    def test_saturated_outbox_retries_transitions(self):
        state = {"events": [{}] * watch.MAX_EVENTS}
        good = dict.fromkeys(watch.UNITS)
        bad = {**good, watch.TARGETED: "Слушатель остановлен"}
        for now in range(1000, 1301, 30):
            watch.transition(state, bad, now)
        row = state["units"][watch.TARGETED]
        self.assertFalse(row.get("alerted"))
        state["events"].pop()
        watch.transition(state, bad, 1330)
        self.assertTrue(row["alerted"])
        watch.transition(state, good, 1360)
        self.assertTrue(row["alerted"])
        state["events"].pop()
        watch.transition(state, good, 1390)
        self.assertEqual(row, {})
        self.assertIn("Восстановлен", state["events"][-1]["outbox"]["ci/telegram"]["text"])

    def test_atomic_state(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(watch, "STATE", Path(directory)):
            watch.write_state({"a": 1})
            watch.write_state({"a": 2})
            self.assertEqual((Path(directory) / "state.json").read_text(), '{"a": 2}')
            self.assertFalse((Path(directory) / "state.tmp").exists())


if __name__ == "__main__":
    unittest.main()
