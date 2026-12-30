"""Faults in private CPU queues. Never change system storage or suspend a host service."""
import json
import os
from pathlib import Path
import signal
import subprocess
import time

import monitor
from test_ci_lifecycle import QueueFixture, REPO


class QueueHealth(QueueFixture):
    def cli(self, *args):
        return subprocess.check_output(["bash", REPO / "task-submit.sh", *args],
                                       cwd=self.root, env=self.env, text=True, timeout=6)

    def test_old_generation_cannot_publish_after_reload(self):
        path = self.state / "monitor.json"
        path.write_text("new")
        monitor.atomic_json(path, {"version": "old"}, generation=self.root / "removed")
        self.assertEqual(path.read_text(), "new")

    def test_guard_and_manual_maintenance(self):
        task = "1201aacceeff"
        (self.state / "pending" / task).write_text("DEVICE=auto\n")
        marker = self.state / "maintenance"
        for note, expected in (("system-doctor-resource:123", "资源守护已暂停派发"),
                               ("manual", "维护中")):
            marker.write_text(note)
            self.assertIn(expected, self.cli("--why", task))
            self.assertIn(expected, self.cli("--list"))

    def test_late_snapshot_is_not_enough_to_infer_stall(self):
        self.start_daemon()
        path = self.state / "monitor.json"
        self.wait_for(path.exists)
        os.kill(self.daemon.pid, signal.SIGSTOP)
        try:
            self.wait_for(lambda: ") T " in Path(f"/proc/{self.daemon.pid}/stat").read_text())
            data = json.loads(path.read_text())
            tick = Path("/dev/shm") / ("pto-task-" + data["boot_id"]) / "tick"
            self.assertIsNotNone(monitor.heartbeat_age(data))
            data["observed_monotonic_ns"] = time.monotonic_ns() - 21_000_000_000
            monitor.atomic_json(path, data)
            self.assertEqual(monitor.query(path)[0]["reason"], "snapshot_expired")
            now = float(Path("/proc/uptime").read_text().split()[0])
            tick.write_text(f"{self.daemon.pid} {now-22:.2f}\n")
            stale, rc = monitor.query(path, include_waits=True)
            self.assertEqual((rc, stale["reason"]), (1, "scheduler_stalled"))
            self.assertNotIn("_waits", stale)
            self.assertIn("未推进", self.cli("--list"))
            tick.write_text(f"1 {now-22:.2f}\n")
            self.assertEqual(monitor.query(path)[0]["reason"], "snapshot_expired")
        finally:
            os.kill(self.daemon.pid, signal.SIGCONT)
        self.wait_for(lambda: monitor.query(path)[0]["reason"] != "snapshot_expired")
        self.assertNotIn("未推进", self.cli("--list"))

    def test_blocked_publication_does_not_block_or_multiply(self):
        wrapper = self.root / "bin/python3"
        wrapper.write_text('''#!/bin/bash
if [[ " $* " == *"monitor.py publish "* ]]; then
    echo $$ >> "$CI_TEST_ROOT/publishers"
    while [[ ! -e "$CI_TEST_ROOT/release" ]]; do sleep .05; done
fi
exec /usr/bin/python3 "$@"
''')
        wrapper.chmod(0o755)
        self.start_daemon()
        seen = self.root / "publishers"
        try:
            self.wait_for(seen.exists)
            for _ in range(2):
                _, task = self.submit("exit 19", ci=False, run=False)
                self.assertEqual(self.done(task)["EXIT_CODE"], "19")
            self.assertEqual(len(seen.read_text().splitlines()), 1)
        finally:
            (self.root / "release").touch()
        self.wait_for((self.state / "monitor.json").exists)

    def test_result_commit_retries_without_rerunning_the_job(self):
        wrapper = self.root / "bin/mv"
        wrapper.write_text('''#!/bin/bash
if [[ "${!#}" == "$CI_TEST_ROOT/state/done/"* && ! -e "$CI_TEST_ROOT/release" ]]; then
    touch "$CI_TEST_ROOT/blocked"
    exit 1
fi
exec /usr/bin/mv "$@"
''')
        wrapper.chmod(0o755)
        self.start_daemon()
        _, task = self.submit("echo once >> executed; exit 17", ci=False, run=False)
        try:
            self.wait_for((self.root / "blocked").exists)
            self.assertFalse((self.state / "done" / task).exists())
            self.assertTrue((self.state / "running" / task).exists())
        finally:
            (self.root / "release").touch()
        self.assertEqual(self.done(task)["EXIT_CODE"], "17")
        self.assertEqual((self.root / "executed").read_text(), "once\n")
