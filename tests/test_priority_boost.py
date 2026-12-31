"""Isolated administrator commands, expiry and real CPU-only dispatch."""

import fcntl
import os
import random
import shutil
import subprocess
import time
from unittest import mock

from queue_paths import SRC
import priority_boost as boost
from test_ci_lifecycle import QueueFixture


class BoostTests(QueueFixture):
    def setUp(self):
        super().setUp()
        self.ledger = self.config.with_name("taskqueue-priority-boost.conf")
        self.emergency = self.config.with_name("taskqueue-priority-emergency.conf")
        self.client = ["bash", str(SRC / "task-submit.sh")]
        self.pending = self.state / "pending"

    def admin_prefix(self):
        if os.geteuid() == 0:
            return []
        # Root only inside this private user namespace. No host sudo needed.
        args = ["unshare", "-Ur"]
        if not shutil.which("unshare") or subprocess.call(args + ["true"], stderr=subprocess.DEVNULL):
            self.skipTest("requires root or an unprivileged user namespace")
        return args

    def cli(self, *args, admin=True, ok=True):
        prefix = self.admin_prefix() if admin else []
        p = subprocess.run(prefix + self.client + list(args), env=self.env, cwd=self.root,
                           text=True, capture_output=True, timeout=10)
        self.assertEqual(p.returncode == 0, ok, p)
        return (p.stdout if ok else p.stderr).strip()

    def tasks(self, count):
        return [self.cli("--no-device", "true") for _ in range(count)]

    def test_emergency_is_opt_in_admin_only_and_expires(self):
        self.assertIn("无有效授权", self.cli("--emergency", admin=False))
        if os.geteuid() != 0:
            for action in ("grant", "revoke"):
                self.assertIn("只有 root", self.cli("--emergency", action, "root", admin=False, ok=False))
        self.assertFalse(self.emergency.exists())
        old = self.tasks(1)[0]
        self.cli("--priority", "grant", "root", "--days", "1")
        self.assertNotIn("[紧急", self.cli("--list"))
        before = int(time.time())
        self.cli("--emergency", "grant", "root")
        name, start, end = self.emergency.read_text().split()
        self.assertEqual(name, "root")
        self.assertLessEqual(before, int(start))
        self.assertEqual(int(end) - int(start), 300)
        self.assertIn("root", self.cli("--emergency", "list"))
        self.assertIn("紧急队列", self.cli("--priority", "list"))
        new = self.tasks(1)[0]
        listing = self.cli("--list")
        self.assertEqual([line.split()[1] for line in listing.splitlines() if "[紧急 #" in line], [old, new])
        self.assertIn("[紧急 #1]", listing)
        snapshot = self.emergency.read_bytes()
        self.cli("--emergency", "grant", "root", "--minutes", "30", ok=False)
        self.assertEqual(self.emergency.read_bytes(), snapshot)
        self.cli("--emergency", "revoke", "root")
        self.assertFalse(self.emergency.exists())
        self.assertIn("[优先 #1]", self.cli("--list"))
        self.cli("--emergency", "grant", "root", "--minutes", "30")
        _, start, end = self.emergency.read_text().split()
        self.assertEqual(int(end) - int(start), 1800)
        self.emergency.write_text(f"root {before-60} {before}\n")
        self.assertIn("无有效授权", self.cli("--emergency"))
        self.assertNotIn("[紧急", self.cli("--list"))
        self.assertIn("[优先 #1]", self.cli("--list"))

    def test_emergency_twelve_hour_grant_survives_other_updates(self):
        self.cli("--emergency", "grant", "root", "--minutes", "720")
        row = self.emergency.read_text().strip()
        name, start, end = row.split()
        self.assertEqual(name, "root")
        self.assertEqual(int(end) - int(start), 43200)
        self.assertIn("root", self.cli("--emergency", "list"))
        self.cli("--emergency", "grant", "root", "--minutes", "720", ok=False)
        self.cli("--emergency", "grant", "nobody", "--minutes", "31")
        self.assertIn(row, self.emergency.read_text().splitlines())
        self.cli("--emergency", "revoke", "root")
        self.assertNotIn("root", self.cli("--emergency", "list"))
        self.assertIn("nobody", self.cli("--emergency", "list"))

    def test_emergency_rejects_invalid_grants_and_unsafe_ledgers(self):
        for args in [(), ("root", "--days", "1"), ("bad/name",), ("root", "other"),
                     ("nonexistent-queue-user-for-test",), ("root", "--minutes", "-1"),
                     ("root", "--minutes", "0"), ("root", "--minutes", "721"),
                     ("root", "--minutes", "0720"), ("root", "--minutes", "9999")]:
            self.cli("--emergency", "grant", *args, ok=False)
        self.assertFalse(self.emergency.exists())
        self.cli("--emergency", "grant", "root", "--minutes", "1")
        self.emergency.chmod(0o666)
        self.assertIn("无有效授权", self.cli("--emergency"))
        self.cli("--emergency", "revoke", "root", ok=False)
        self.emergency.chmod(0o644)
        with self.config.open("a") as f:
            f.write("PRIORITY_AGING_SECONDS=0\n")
        self.assertIn("无有效授权", self.cli("--emergency"))
        self.cli("--emergency", "revoke", "root")
        self.cli("--emergency", "grant", "root", ok=False)
        self.assertFalse(self.emergency.exists())

    def test_concurrent_emergency_grants_cannot_renew(self):
        command = self.admin_prefix() + self.client + ["--emergency", "grant", "root"]
        children = [self.spawn(command) for _ in range(3)]
        self.assertEqual(sorted(p.wait(timeout=10) for p in children), [0, 1, 1])
        self.assertEqual(len(self.emergency.read_text().splitlines()), 1)

    def test_concurrent_emergency_updates_preserve_other_grants(self):
        command = self.admin_prefix() + self.client + ["--emergency"]
        self.cli("--emergency", "grant", "root", "--minutes", "1")
        children = [self.spawn(command + args) for args in
                    (["grant", "nobody"], ["revoke", "root"])]
        self.assertEqual([p.wait(timeout=10) for p in children], [0, 0])
        self.assertEqual([row.split()[0] for row in self.emergency.read_text().splitlines()], ["nobody"])
        self.cli("--emergency", "revoke", "nobody")
        self.assertFalse(self.emergency.exists())

    def test_ordinary_user_cannot_change_boosts(self):
        task = "task_20261226_163202_12345"
        (self.pending / task).touch()
        for action in ("boost", "unboost"):
            with mock.patch.object(os, "geteuid", return_value=123):
                with self.assertRaises(PermissionError):
                    boost.update(action, self.ledger, self.state, [task])
            if os.geteuid() != 0:
                # The fixture's fake 'id -u' reports root. The CLI checks EUID.
                err = self.cli("--priority", action, task, admin=False, ok=False)
                self.assertIn("只有 root", err)
        self.assertFalse(self.ledger.exists())

    def test_ordering_across_overlapping_batches(self):
        rng = random.Random(1800)
        entries = {}
        expected = []
        for tick in range(200):
            batch = rng.sample(range(20), rng.randint(1, 8))
            action = "boost"
            if expected and rng.random() < .3:
                action = "unboost"
                batch = rng.sample(expected, rng.randint(1, len(expected)))
            expected = [key for key in expected if key not in batch]
            if action == "boost":
                expected[:0] = batch
            updated = boost.reorder(entries, {key: key for key in batch}, action, tick)
            self.assertEqual(list(updated), expected)
            for key, value in updated.items():
                self.assertEqual(value, (key, tick + boost.TTL_NS) if key in batch else entries[key])
            entries = updated

    def test_publication_failure_leaves_previous_snapshot(self):
        self.ledger.write_text("previous\n")
        before = set(self.ledger.parent.iterdir())
        with mock.patch.object(os, "replace", side_effect=OSError("write failed")):
            with self.assertRaisesRegex(OSError, "write failed"):
                boost.publish(self.ledger, {"task": (1, 2)})
        self.assertEqual(self.ledger.read_text(), "previous\n")
        self.assertEqual(set(self.ledger.parent.iterdir()), before)

    def test_concurrent_admin_updates_preserve_each_batch(self):
        tasks = self.tasks(6)
        batches = [tasks[i:i + 2] for i in range(0, len(tasks), 2)]
        prefix = self.admin_prefix() + self.client + ["--priority", "boost"]
        children = [self.spawn(prefix + pair) for pair in batches]
        for child in children:
            self.assertEqual(child.wait(timeout=10), 0)
        order = [row.split()[0] for row in self.ledger.read_text().splitlines()]
        self.assertCountEqual([order[i:i + 2] for i in range(0, len(order), 2)], batches)
        self.assertEqual(self.cli("--list").count("[应急置顶]"), len(tasks))

    def test_unpublished_staged_parent_and_unsafe_entries(self):
        a, b, c = self.tasks(3)
        (self.pending / a).rename(self.pending / ("stage_" + a))
        (self.pending / b).unlink()
        (self.pending / b).symlink_to(self.pending / c)
        for bad in (a, b, c + ".env"):
            self.cli("--priority", "boost", c, bad, ok=False)
        self.assertFalse(self.ledger.exists())
        children = self.state / "staging" / "children"
        children.mkdir(parents=True)
        (children / c).write_text(a)
        self.cli("--priority", "boost", c)
        self.assertIn(f"置顶 #1  {c}", self.cli("--priority", "list"))
        for prefix in ("cancel_", "stage_"):
            marker = self.state / "kill" / (prefix + a)
            marker.touch()
            self.assertNotIn("[应急置顶]", self.cli("--list"))
            self.assertNotIn(c, self.cli("--priority", "list"))
            self.cli("--priority", "boost", c, ok=False)
            marker.unlink()
        self.ledger.chmod(0o666)
        self.assertNotIn("[应急置顶]", self.cli("--list"))
        self.cli("--priority", "boost", c, ok=False)
        self.cli("--priority", "grant", "root", "--days", "1")
        self.assertIn("root", self.cli("--priority", "list"))
        self.ledger.unlink()
        self.ledger.symlink_to(self.config)
        before = self.config.read_bytes()
        self.cli("--priority", "boost", c, ok=False)
        self.assertEqual(before, self.config.read_bytes())

    def test_prepend_order_renew_revoke_and_expiry(self):
        a, b, c = self.tasks(3)
        before = time.time_ns()
        self.cli("--priority", "boost", c, b)
        after = time.time_ns()
        first = self.ledger.read_text().splitlines()
        until = int(first[0].split()[2])
        self.assertLessEqual(before + 1800 * 10**9, until)
        self.assertLessEqual(until, after + 1800 * 10**9)
        self.assertEqual(until, int(first[1].split()[2]))
        self.assertEqual(self.ledger.stat().st_mode & 0o777, 0o644)
        self.cli("--priority", "boost", b, a)
        self.assertEqual(first[0], self.ledger.read_text().splitlines()[-1])
        listing = self.cli("--list")
        self.assertEqual([r.split()[1] for r in listing.splitlines() if "[应急置顶]" in r], [b, a, c])
        self.assertIn(f"置顶 #1  {b}", self.cli("--priority", "list"))
        self.cli("--priority", "unboost", b, c)
        self.assertIn(f"置顶 #1  {a}", self.cli("--priority", "list"))
        self.assertNotIn(b, self.cli("--priority", "list"))
        # Move only the expiry into the past, preserving the task publication.
        task, stamp, _ = self.ledger.read_text().split()
        self.ledger.write_text(f"{task} {stamp} 1000000000000000000\n")
        self.assertNotIn("[应急置顶]", self.cli("--list"))
        self.assertNotIn(a, self.cli("--priority", "list"))

    def test_invalid_batch_or_concurrent_cancel_preserves_original(self):
        a, b, c = self.tasks(3)
        self.cli("--priority", "boost", a)
        original = self.ledger.read_bytes()
        for args in [(), (b, b), (b, "../invalid"), (b, "task_20261226_123400_9")]:
            self.cli("--priority", "boost", *args, ok=False)
        self.cli("--priority", "unboost", a, b, ok=False)
        with (self.pending / c).open() as pending:
            fcntl.flock(pending, fcntl.LOCK_EX)
            self.cli("--priority", "boost", b, c, ok=False)
        (self.state / "kill" / c).touch()
        self.cli("--priority", "boost", b, c, ok=False)
        (self.pending / b).rename(self.state / "running" / b)
        self.cli("--priority", "boost", b, ok=False)
        with self.config.open("a") as f:
            f.write("PRIORITY_AGING_SECONDS=0\n")
        self.cli("--priority", "boost", a, ok=False)
        self.assertNotIn("[应急置顶]", self.cli("--list"))
        self.assertEqual(self.ledger.read_bytes(), original)
        self.cli("--priority", "unboost", a)
        self.assertFalse(self.ledger.exists())

    def test_cancel_and_id_reuse(self):
        a, b = self.tasks(2)
        self.cli("--priority", "boost", b, a)
        self.cli("--cancel", b)
        self.assertIn(f"置顶 #1  {a}", self.cli("--priority", "list"))
        (self.pending / b).write_text("DEVICE=none\nCOMMAND=true\n")
        self.assertNotIn(b, self.cli("--priority", "list"))
        self.assertEqual(1, self.cli("--list").count("[应急置顶]"))
        self.cli("--priority", "unboost", a)
        self.assertFalse(self.ledger.exists())

    def test_daemon_consumes_boost_once_without_preempting(self):
        self.daemon = self.spawn(self.admin_prefix() + ["bash", str(SRC / "task-daemon.sh"), "--live-reload-v3"])
        self.wait_for(lambda: (self.state / "task-daemon.pid").exists())
        running = self.cli("--no-device", "while [ ! -e release ]; do sleep .05; done; echo running >> order")
        self.wait_for(lambda: (self.state / "running" / running).exists())
        normal = self.cli("--no-device", "echo normal >> order")
        urgent = self.cli("--no-device", "echo urgent >> order")
        self.cli("--priority", "boost", urgent)
        self.assertTrue((self.state / "running" / running).exists())
        (self.root / "release").touch()
        for task in (running, urgent, normal):
            self.assertEqual(self.done(task)["EXIT_CODE"], "0")
        self.assertEqual((self.root / "order").read_text().splitlines(), ["running", "urgent", "normal"])
        self.assertNotIn(urgent, self.cli("--priority", "list"))

    def test_restart_reads_existing_boost_without_refreshing_it(self):
        first = self.cli("--no-device", "echo first >> order")
        second = self.cli("--no-device", "echo second >> order")
        (self.state / "maintenance").touch()
        prefix = self.admin_prefix() + ["bash", str(SRC / "task-daemon.sh"), "--live-reload-v3"]
        self.daemon = self.spawn(prefix)
        pid_file = self.state / "task-daemon.pid"
        self.wait_for(pid_file.exists)
        self.cli("--priority", "boost", second)
        snapshot = self.ledger.read_bytes()
        self.daemon.terminate()
        self.daemon.wait(timeout=10)
        self.daemon = self.spawn(prefix)
        self.wait_for(lambda: pid_file.exists() and pid_file.read_text().strip() == str(self.daemon.pid))
        self.assertEqual(snapshot, self.ledger.read_bytes())
        (self.state / "maintenance").unlink()
        for task in (second, first):
            self.assertEqual(self.done(task)["EXIT_CODE"], "0")
        self.assertEqual((self.root / "order").read_text().splitlines(), ["second", "first"])
