"""CPU-only staging tests. The real scheduler and flock use a private state tree."""

import json
import os
import pwd
import re
import subprocess
import sys
import time

from queue_paths import REPO, SRC
from test_ci_lifecycle import QueueFixture


WORKLOAD = """
import os, sys, pathlib, time
import task_staging as job
key = sys.argv[2]
path = pathlib.Path
assert os.environ["PASS_THROUGH"] == key
if sys.argv[1] == 'prepare':
    assert 'TASK_DEVICE' not in os.environ
    assert 'TASK_FREQ_MHZ' not in os.environ
    with job.shared_buffer(4096) as (buf, desc):
        buf[:4] = b'good'
        with job.shared_buffer(4096, writable=True) as (out, result):
            job.snapshot_ready()
            path('prepared-'+key).touch()
            while path('pause-'+key).exists():
                time.sleep(.05)
            job.ready_and_wait({'buffers':{'input':desc,'output':result}})
            path('released-'+key).write_bytes(out[:4])
else:
    assert os.environ['TASK_DEVICE'] == '0'
    data = job.manifest()['buffers']
    with job.attach(data['input']) as inp, job.attach(data['output']) as out:
        assert inp[:4] == b'good'
        out[:4] = b'done'
        path('running-'+key).touch()
        while path('hold-'+key).exists():
            time.sleep(.05)
        print('child ran',key,flush=True)
        if key == 'failure':
            sys.exit(7)
"""


class StagingFixture(QueueFixture):
    def setUp(self):
        super().setUp()
        with self.config.open("a") as f:
            f.write("MEMORY_BUDGET=16KiB\nMAX_STAGING_CONCURRENT=2\nUSAGE_SAMPLING_ENABLED=false\n")
        (self.root / "case.py").write_text(WORKLOAD)
        self.cli = ["bash", str(SRC / "task-submit.sh")]
        self.env["TASK_DEVICE"] = "stale"
        self.env["TASK_FREQ_MHZ"] = "stale"
        self.env["PYTHONDONTWRITEBYTECODE"] = "1"
        self.stage = self.state / "staging"

    def call(self, *args, code=0):
        result = subprocess.run(
            self.cli + list(args),
            env=self.env,
            cwd=self.root,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
        )
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return result.stdout.strip()

    def args(self, key, *options):
        return [
            "--env",
            "PASS_THROUGH=" + key,
            "--memory",
            "8KiB",
            "--prepare",
            f"{sys.executable} case.py prepare {key}",
            "--device",
            "auto",
            *options,
            f"{sys.executable} case.py run {key}",
        ]

    def state_of(self, job):
        for path in (self.stage / "active" / job, self.stage / "history" / job):
            if path.is_file():
                try:
                    return json.loads(path.read_text())
                except FileNotFoundError:
                    pass
        return {}

    def wait_phase(self, job, phase):
        self.wait_for(lambda: self.state_of(job).get("phase") == phase)
        return self.state_of(job)


class StagingTests(StagingFixture):
    def test_plain_device_job_runs_while_staging_budget_is_full(self):
        pause = self.root / "pause-full"
        pause.touch()
        self.start_daemon()
        first = self.call(*self.args("full", "--memory", "16KiB"))
        self.wait_for(lambda: self.state_of(first).get("child"))
        second = self.call(*self.args("waiting"))
        self.wait_phase(second, "WAIT_MEMORY")

        # A preparing parent owns neither the single execution slot nor card 0.
        plain = self.call("--device", "auto", 'echo "plain=$TASK_DEVICE"; exit 7')
        self.assertEqual(self.done(plain)["EXIT_CODE"], "7")
        self.assertIn("plain=0", self.call("--wait", plain, code=7))
        self.assertEqual(self.state_of(second)["phase"], "WAIT_MEMORY")
        self.assertRegex(self.call("--list"), r"已预约：16 KiB +剩余额度：0 B")
        pause.unlink()
        for job in (first, second):
            self.assertEqual(self.wait_phase(job, "DONE")["code"], 0)

    def test_find_and_cancel_plain_job_with_staged_submission(self):
        marker = "workspace[1]/run"
        plain = self.call("--no-device", "echo " + "x" * 100 + marker)
        staged = self.call(*self.args("other"))
        self.assertEqual(self.call("--find", marker), plain)
        self.assertEqual(self.call("--find", "case.py"), staged)
        pending = self.state / "pending" / plain
        self.assertTrue(pending.with_suffix(".env").exists())
        self.call("--cancel", plain)
        self.assertFalse(pending.exists())
        self.assertFalse(pending.with_suffix(".env").exists())
        self.assertEqual(self.call("--find", marker), "")
        self.assertEqual(self.call("--find", "case.py"), staged)
        self.start_daemon()
        self.assertEqual(self.wait_phase(staged, "DONE")["code"], 0)
        self.assertFalse((self.state / "done" / plain).exists())

    def test_handoff_and_exit(self):
        self.start_daemon()
        task = self.call(*self.args("basic"))
        result = self.wait_phase(task, "DONE")
        self.assertEqual(result["code"], 0, result)
        self.assertEqual((self.root / "released-basic").read_bytes(), b"done")
        output = self.call("--wait", task)
        self.assertIn("child ran basic", output)
        self.assertIn("device=0 lock=acquired", output)
        self.assertIn("device=0 lock=released", output)
        self.assertEqual(result["effective_max_time"], 300)
        self.assertIn("WAIT_DEVICE", result["elapsed"])
        self.assertLess(result["events"]["HOLDING"], result["events"]["child_done"])
        child_log = self.call("--log", result["child"])
        self.assertIn("child ran basic", child_log)
        self.assertNotIn("=== prepare", child_log)
        self.assertIn("=== prepare", self.call("--log", task))
        self.assertIn(task, self.call("--status", result["child"]))
        self.assertIn(task, self.call("--list"))
        self.assertFalse((self.stage / "jobs" / task).exists())
        self.assertFalse(list((self.state / "pending").glob("*")))
        self.assertFalse(list((self.state / "running").glob("[0-9]???????????")))

    def test_two_parents_and_limits(self):
        for key in ("one", "two"):
            (self.root / ("pause-" + key)).touch()
        self.start_daemon()
        first, second, third = [self.call(*self.args(key)) for key in ("one", "two", "three")]
        self.wait_for(lambda: self.state_of(first).get("child") and self.state_of(second).get("child"))
        self.wait_phase(third, "WAIT_MEMORY")
        self.assertFalse(list((self.state / "running").glob("[0-9]???????????")))
        self.assertFalse(list((self.state / "pending").glob("[0-9]???????????")))
        self.assertEqual(self.call("--find", "case.py").splitlines(), sorted([first, second, third]))
        listing = self.call("--list")
        self.assertIn("WAIT_DATA", listing)
        self.assertIn("内存预算：16 KiB", listing)
        self.assertRegex(listing, r"已预约：16 KiB +剩余额度：0 B")
        (self.root / "pause-two").unlink()
        self.wait_phase(second, "DONE")
        self.assertFalse((self.root / "running-one").exists())
        self.wait_phase(third, "DONE")
        self.call("--cancel", self.state_of(first)["child"])
        self.assertEqual(self.wait_phase(first, "DONE")["reason"], "user_cancel")
        self.assertFalse((self.root / "running-one").exists())

    def test_device_failure_and_kill(self):
        self.start_daemon()
        self.call(*self.args("failure", "--run"), code=7)
        self.assertEqual((self.root / "released-failure").read_bytes(), b"done")
        (self.root / "hold-test").touch()
        task = self.call(*self.args("test"))
        self.wait_for(lambda: (self.root / "running-test").exists())
        self.assertEqual(self.call("--find", "case.py"), task)
        listing = self.call("--list")
        self.assertIn(f"[RUNNING parent={task}]", listing)
        self.assertRegex(listing, r"已预约：8 KiB +剩余额度：8 KiB")
        self.assertNotIn("@" + self.state_of(task)["child"], listing)
        self.call("--kill", task)
        self.assertEqual(self.wait_phase(task, "DONE")["reason"], "user_cancel")
        self.assertTrue((self.root / "released-test").exists())

    def test_prepare_and_queue_timeout(self):
        (self.root / "pause-slow").touch()
        self.start_daemon()
        job = self.call(*self.args("slow", "--prepare-timeout", "1"))
        self.assertEqual(self.wait_phase(job, "DONE")["reason"], "prepare_timeout")
        (self.root / "hold-busy").touch()
        busy = self.call(*self.args("busy"))
        self.wait_for(lambda: (self.root / "running-busy").exists())
        job = self.call(*self.args("late", "--timeout", "1"))
        self.assertEqual(self.wait_phase(job, "DONE")["reason"], "device_queue_timeout")
        self.assertFalse((self.root / "running-late").exists())
        (self.root / "hold-busy").unlink()
        self.wait_phase(busy, "DONE")

    def test_reject_and_memory_timeout(self):
        self.call("--prepare", "true", "--memory", "24KiB", "--device", "0", "echo bad", code=1)
        self.call("--prepare", "true", "--memory", "4KiB", "--no-device", "echo bad", code=1)
        self.call("--prepare", "true", "--device", "0", "echo bad", code=1)
        self.call("--memory", "1KiB", "--device", "0", "echo bad", code=1)
        self.call("--no-device", *self.args("mixed"), code=1)
        self.start_daemon()
        (self.root / "pause-blocker").touch()
        job = self.call(*self.args("blocker", "--memory", "16KiB"))
        self.wait_phase(job, "STAGING")
        w = self.call(*self.args("waiting", "--memory-timeout", "1"))
        self.assertEqual(self.wait_phase(w, "DONE")["reason"], "memory_timeout")
        self.call("--cancel", job)
        self.wait_phase(job, "DONE")

    def test_client_loss_and_snapshot_loss(self):
        (self.root / "pause-ci").touch()
        self.start_daemon()
        p = self.spawn(self.cli + self.args("ci", "--run"), dict(self.env, GITHUB_ACTIONS="true"))
        self.wait_for(lambda: (self.root / "prepared-ci").exists())
        job = self.call("--find", "case.py")
        p.kill()
        p.wait(timeout=3)
        self.assertEqual(self.wait_phase(job, "DONE")["reason"], "client_lost")
        job = self.call("--memory", "4KiB", "--prepare", "exit 2", "--device", "0", "echo bad")
        self.assertEqual(self.wait_phase(job, "DONE")["reason"], "prepare_exited")

    def test_device_timeout_and_limit(self):
        with self.config.open("a") as f:
            f.write(f'MAX_TIME_HARD_CAP_BY_USER="{pwd.getpwuid(os.getuid()).pw_name}=2"\n')
        self.start_daemon()
        (self.root / "hold-timeout").touch()
        job = self.call(*self.args("timeout", "--max-time", "0"))
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["reason"], "device_timeout", result)
        self.assertEqual(result["failed_phase"], "RUNNING")
        self.assertEqual(result["effective_max_time"], 2)
        self.assertTrue((self.root / "released-timeout").exists())

    def test_active_submission_counts_once(self):
        (self.config.parent / "submit-limits.toml").write_text(
            "[default]\nenabled=true\nmax_submits_per_minute=0\nmax_pending=1\n"
        )
        (self.root / "pause-limit").touch()
        (self.root / "hold-limit").touch()
        self.start_daemon()
        job = self.call(*self.args("limit"))
        self.wait_for(lambda: self.state_of(job).get("child"))
        self.assertRegex(job, r"^[0-9]{4}[0-9a-f]{8}$")
        self.assertRegex(self.state_of(job)["child"], r"^[0-9]{4}[0-9a-f]{8}$")
        self.assertNotEqual(job, self.state_of(job)["child"])
        self.call("--no-device", "echo refused", code=75)
        (self.root / "pause-limit").unlink()
        self.wait_for(lambda: (self.root / "running-limit").exists())
        self.call("--no-device", "echo refused", code=75)
        (self.root / "hold-limit").unlink()
        self.assertEqual(self.wait_phase(job, "DONE")["code"], 0)
        self.call("--no-device", "--run", "echo accepted")

    def test_parent_survives_scheduler_restart(self):
        (self.root / "pause-restart").touch()
        self.start_daemon()
        job = self.call(*self.args("restart", "--memory", "16KiB"))
        self.wait_for(lambda: self.state_of(job).get("child"))
        before = self.state_of(job)
        self.daemon.kill()
        self.daemon.wait(timeout=4)
        self.start_daemon()
        other = self.call(*self.args("other"))
        self.wait_phase(other, "WAIT_MEMORY")
        self.assertEqual(self.state_of(job)["pid"], before["pid"])
        (self.root / "pause-restart").unlink()
        after = self.wait_phase(job, "DONE")
        self.assertEqual(after["child"], before["child"])
        self.assertEqual(after["code"], 0)
        self.assertEqual(self.wait_phase(other, "DONE")["code"], 0)

    def test_maintenance_blocks_dispatch_but_allows_cancel(self):
        (self.root / "pause-early").touch()
        self.start_daemon()
        job = self.call(*self.args("early"))
        self.wait_for(lambda: self.state_of(job).get("child"))
        (self.state / "maintenance").touch()
        time.sleep(0.5)
        (self.root / "pause-early").unlink()
        self.wait_phase(job, "HOLDING")
        self.assertFalse((self.root / "running-early").exists())
        self.call("--kill", job)
        self.wait_phase(job, "DONE")
        (self.state / "maintenance").unlink()

    def test_full_budget_reusable_after_each_exit(self):
        self.start_daemon()
        for key, code in (("normal", 0), ("cancel", 143), ("timeout", 124)):
            with self.subTest(key=key):
                pause = self.root / ("pause-" + key)
                pause.touch()
                timeout = "3" if key == "timeout" else "30"
                job = self.call(*self.args(key, "--memory", "16KiB", "--prepare-timeout", timeout))
                self.wait_for(lambda: self.state_of(job).get("child"))
                next_job = self.call(*self.args("after-" + key, "--memory", "16KiB"))
                self.wait_phase(next_job, "WAIT_MEMORY")
                self.assertRegex(self.call("--list"), r"已预约：16 KiB +剩余额度：0 B")
                if key == "normal":
                    pause.unlink()
                elif key == "cancel":
                    self.call("--cancel", job)
                self.assertEqual(self.wait_phase(job, "DONE")["code"], code)
                self.assertEqual(self.wait_phase(next_job, "DONE")["code"], 0)
                self.assertRegex(self.call("--list"), r"已预约：0 B +剩余额度：16 KiB")
                for finished in (job, next_job):
                    self.assertFalse((self.stage / "jobs" / finished).exists())
                    self.assertFalse((self.stage / "active" / finished).exists())

    def test_slow_parent_cleanup_holds_memory_but_releases_device(self):
        # Keep the snapshot open beyond this fixture's one-second KILL_GRACE.
        workload = WORKLOAD.replace(
            "            path('released-'+key)",
            """            path('cleaning').touch()
            deadline = time.monotonic() + 20
            while not path('finish-cleanup').exists():
                assert time.monotonic() < deadline
                time.sleep(.05)
            path('released-'+key)""",
        )
        (self.root / "case.py").write_text(workload)
        self.start_daemon(PREPARE_CLEANUP_GRACE="1")
        job = self.call(*self.args("slow", "--memory", "16KiB"))
        self.wait_for(lambda: (self.root / "cleaning").exists())
        time.sleep(2)
        self.call("--device", "0", "--run", "touch reused")
        self.assertTrue((self.root / "reused").exists())
        self.assertEqual(self.state_of(job)["phase"], "RELEASING")
        self.assertRegex(self.call("--list"), r"已预约：16 KiB +剩余额度：0 B")
        (self.root / "finish-cleanup").touch()
        result = self.wait_phase(job, "DONE")
        self.assertEqual((result["child_exit"], result["prepare_exit"], result["code"]), (0, 0, 0))
        self.assertRegex(self.call("--list"), r"已预约：0 B +剩余额度：16 KiB")

    def test_extra_consumer_delays_quota_but_not_card(self):
        self.start_daemon()
        (self.root / "hold-reader").touch()
        job = self.call(*self.args("reader", "--memory", "16KiB"))
        self.wait_for(lambda: (self.root / "running-reader").exists())
        share = self.stage / "jobs" / job / "share"
        observer = self.spawn(
            [
                sys.executable,
                "-c",
                """
import task_staging as job
from pathlib import Path
import time
with job.attach(job.manifest()['buffers']['input']) as weights:
    Path('reader-attached').touch()
    while not Path('close-reader').exists():
        time.sleep(.05)
    assert weights[:4] == b'good'
""",
            ],
            dict(
                self.env,
                TASK_STAGE_DIR=str(share),
                TASK_STAGE_ROLE="device",
                TASK_STAGE_BYTES="16384",
                PYTHONPATH=str(SRC),
            ),
        )
        self.wait_for(lambda: (self.root / "reader-attached").exists())
        (self.root / "hold-reader").unlink()
        child = self.wait_phase(job, "RELEASING")["child"]
        self.assertIn("child ran", self.call("--wait", child))
        queued = self.call(*self.args("next"))
        self.wait_phase(queued, "WAIT_MEMORY")
        self.call("--device", "0", "--run", "echo still-available")
        self.assertTrue(self.state_of(job)["waiting_for_readers"])
        self.assertRegex(self.call("--list"), r"已预约：16 KiB +剩余额度：0 B")
        self.assertFalse((self.root / "released-reader").exists())
        (self.root / "close-reader").touch()
        self.assertEqual(observer.wait(timeout=5), 0)
        self.assertEqual(self.wait_phase(job, "DONE")["code"], 0)
        self.assertEqual(self.wait_phase(queued, "DONE")["code"], 0)

    def test_sealed_example_and_clean(self):
        self.start_daemon()
        source = self.root / "weights.bin"
        source.write_bytes(b"original")
        script = f"{sys.executable} {REPO}/examples/staged_weights.py"
        (self.root / "hold-busy").touch()
        busy = self.call(*self.args("busy"))
        self.wait_for(lambda: (self.root / "running-busy").exists())
        job = self.call(
            "--memory",
            "4KiB",
            "--prepare",
            script + " prepare weights.bin",
            "--device",
            "auto",
            script + " run",
        )
        child = self.wait_phase(job, "HOLDING")["child"]
        self.wait_for(lambda: (self.state / "pending" / child).exists())
        source.write_bytes(b"changed!")
        os.utime(self.state / "pending" / child, (1, 1))
        self.call("--clean", "--days", "1")
        self.assertTrue((self.state / "pending" / child).exists())
        (self.root / "hold-busy").unlink()
        self.wait_phase(busy, "DONE")
        self.assertIn("prefix=" + b"original".hex(), self.call("--wait", job))
        self.assertEqual(source.read_bytes(), b"changed!")
        for path in (self.state / "done" / child, self.stage / "history" / job):
            os.utime(path, (1, 1))
        self.call("--clean", "--days", "1")
        self.assertFalse((self.stage / "children" / child).exists())
        self.assertFalse((self.stage / "history" / job).exists())

    def test_snapshot_loss_while_pending(self):
        self.start_daemon()
        (self.root / "hold-busy").touch()
        busy = self.call(*self.args("busy"))
        self.wait_for(lambda: (self.root / "running-busy").exists())
        job = self.call(*self.args("lost"))
        info = self.wait_phase(job, "HOLDING")
        os.kill(info["pid"], 9)
        self.assertEqual(self.wait_phase(job, "DONE")["reason"], "snapshot_lost")
        (self.root / "hold-busy").unlink()
        self.wait_phase(busy, "DONE")
        self.assertFalse((self.root / "running-lost").exists())

    def test_pending_order_starts_at_publication(self):
        self.start_daemon()
        (self.root / "hold-busy").touch()
        busy = self.call(*self.args("busy"))
        self.wait_for(lambda: (self.root / "running-busy").exists())
        (self.root / "pause-delayed").touch()
        job = self.call(*self.args("delayed"))
        self.wait_for(lambda: self.state_of(job).get("child"))
        child = self.state_of(job)["child"]
        first = self.call("--device", "0", "test ! -e running-delayed && touch regular-first")
        (self.root / "pause-delayed").unlink()
        self.wait_phase(job, "HOLDING")
        pending = self.call("--list").split("\n排队中\n")[1].split("\n预加载\n")[0]
        self.assertLess(pending.index(first), pending.index(child))
        (self.root / "hold-busy").unlink()
        self.wait_phase(busy, "DONE")
        self.wait_phase(job, "DONE")
        self.assertTrue((self.root / "regular-first").exists())

    def test_reject_allocation_before_ready(self):
        self.start_daemon()
        job = self.call(*self.args("small", "--memory", "4KiB"))
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["reason"], "prepare_exited")
        self.assertEqual(result["child"], "")
        self.assertIn("allocation exceeds", self.call("--log", job))

    def test_invalid_manifest_does_not_lock_device(self):
        self.start_daemon()
        (self.root / "hold-busy").touch()
        busy = self.call(*self.args("busy"))
        self.wait_for(lambda: (self.root / "running-busy").exists())
        job = self.call(*self.args("invalid"))
        self.wait_phase(job, "HOLDING")
        (self.stage / "jobs" / job / "share" / "manifest.json").write_text("{}")
        (self.root / "hold-busy").unlink()
        self.wait_phase(busy, "DONE")
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["reason"], "device_rejected")
        self.assertNotIn("lock=acquired", self.call("--log", job))
        self.assertFalse((self.root / "running-invalid").exists())

    def test_two_device_locks_follow_last_read(self):
        with self.config.open("a") as f:
            f.write("AVAILABLE_DEVICES=0,1\n")
        self.start_daemon()
        (self.root / "pause-pair").touch()
        job = self.call(
            *self.args("pair", "--device-num", "2")[:-1],
            """python3 -c 'import task_staging as j; print(j.manifest()["buffers"]["input"]["size"])' --device "$TASK_DEVICE" """,
        )
        self.wait_for(lambda: (self.root / "prepared-pair").exists())
        self.assertFalse(list((self.state / "locks").glob("npu_device_*.lock")))
        last_write = time.clock_gettime(time.CLOCK_BOOTTIME)
        (self.root / "pause-pair").unlink()
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["code"], 0, result)
        log = self.call("--log", job)
        events = re.findall(r"boot_seconds=([\d.]+) device=(\d+) lock=(\w+)", log)
        self.assertEqual(
            [(device, op) for _, device, op in events],
            [("0", "acquired"), ("1", "acquired"), ("0", "released"), ("1", "released")],
        )
        self.assertLessEqual(last_write, result["events"]["HOLDING"])
        # /proc/uptime is truncated to centiseconds.
        self.assertLessEqual(result["events"]["HOLDING"], float(events[0][0]) + 0.01)
        self.assertLessEqual(float(events[-1][0]), result["events"]["RELEASING"])

    def test_interactive_multiple_lines(self):
        import pty

        self.start_daemon()
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        command = 'read -r a && read -r b && echo "$a-$b" > received'
        proc = subprocess.Popen(
            self.cli + self.args("tty", "-i", "--run")[:-1] + [command],
            env=self.env,
            cwd=self.root,
            stdin=slave,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        self.processes.append(proc)
        self.wait_for(lambda: list((self.state / "fifo").glob("[0-9]???????????")))
        os.write(master, b"first\nsecond\n")
        output = proc.communicate(timeout=9)[0]
        self.assertEqual(proc.returncode, 0, output)
        self.assertEqual((self.root / "received").read_text().strip(), "first-second")

    def test_parent_cleanup_failure(self):
        self.start_daemon()
        args = self.args("cleanup")
        args[5] += " && exit 23"
        job = self.call(*args)
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["child_exit"], 0)
        self.assertEqual(result["code"], 23, result)
        self.assertEqual(result["failed_phase"], "RELEASING")
        self.assertEqual(result["reason"], "prepare_cleanup_failed")
        self.call("--wait", result["child"])
        self.call("--wait", job, code=23)

    def test_reconnect_queue_deadline(self):
        self.start_daemon()
        (self.root / "hold-busy").touch()
        busy = self.call(*self.args("busy"))
        self.wait_for(lambda: (self.root / "running-busy").exists())
        job = self.call(*self.args("late", "--timeout", "0"))
        child = self.wait_phase(job, "HOLDING")["child"]
        try:
            self.call("--timeout", "1", "--wait", child, code=124)
            result = self.wait_phase(job, "DONE")
            self.assertEqual(result["reason"], "device_queue_timeout")
            self.assertFalse((self.root / "running-late").exists())
        finally:
            (self.root / "hold-busy").unlink()
            self.wait_phase(busy, "DONE")

    def test_changed_manifest_does_not_lock(self):
        self.start_daemon()
        (self.root / "hold-busy").touch()
        busy = self.call(*self.args("busy"))
        self.wait_for(lambda: (self.root / "running-busy").exists())
        job = self.call(*self.args("changed"))
        self.wait_phase(job, "HOLDING")
        path = self.stage / "jobs" / job / "share" / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["buffers"]["input"] = manifest["buffers"]["output"]
        path.write_text(json.dumps(manifest))
        (self.root / "hold-busy").unlink()
        self.wait_phase(busy, "DONE")
        result = self.wait_phase(job, "DONE")
        self.assertNotIn("lock=acquired", self.call("--log", job))
        self.assertEqual(result["reason"], "device_rejected")

    def test_find_flag_substring(self):
        (self.root / "pause-flag").touch()
        self.start_daemon()
        args = self.args("flag")
        args[-1] += " --custom-flag"
        job = self.call(*args)
        self.wait_for(lambda: self.state_of(job).get("child"))
        try:
            self.assertEqual(self.call("--find", "--custom-flag"), job)
        finally:
            self.call("--cancel", job)
            self.wait_phase(job, "DONE")

    def test_recover_child_index_before_enqueue(self):
        (self.root / "pause-repair").touch()
        self.start_daemon()
        job = self.call(*self.args("repair"))
        self.wait_for(lambda: self.state_of(job).get("child"))
        child = self.state_of(job)["child"]
        self.daemon.kill()
        self.daemon.wait(timeout=4)
        # Reproduce a stop between writing the parent ID pair and its reverse lookup.
        (self.stage / "children" / child).unlink()
        (self.root / "pause-repair").unlink()
        self.start_daemon()
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["code"], 0, result)
        self.assertEqual(result["child"], child)
        self.assertIn(job, self.call("--status", child))
        self.assertIn(child, self.call("--status", job))
        done = self.call("--list").split("\n最近完成\n")[1].split("\n\n")[0]
        self.assertEqual(done.count(job), 1)
        self.assertNotIn(child, done)
        self.assertEqual(done.count("[父任务]"), 1)

    def test_missing_child_environment_is_rejected(self):
        (self.root / "pause-env").touch()
        self.start_daemon()
        job = self.call(*self.args("env"))
        self.wait_for(lambda: self.state_of(job).get("child"))
        (self.state / "maintenance").touch()
        time.sleep(0.5)
        (self.root / "pause-env").unlink()
        child = self.wait_phase(job, "HOLDING")["child"]
        self.wait_for(lambda: (self.state / "pending" / child).exists())
        (self.state / "pending" / (child + ".env")).unlink()
        (self.state / "maintenance").unlink()
        self.assertEqual(self.wait_phase(job, "DONE")["reason"], "device_rejected")
        self.assertNotIn("lock=acquired", self.call("--log", job))

    def test_stage_limit_separate_from_memory_and_device(self):
        with self.config.open("a") as f:
            f.write("MAX_STAGING_CONCURRENT=1\nSCHEDULER_MODE=pool_aware_reservation\n")
        self.start_daemon()
        (self.root / "pause-a").touch()
        (self.root / "hold-a").touch()
        a = self.call(*self.args("a"))
        self.wait_for(lambda: (self.root / "prepared-a").exists())
        b = self.call(*self.args("b"))
        self.wait_phase(b, "WAIT_MEMORY")
        self.call("--device", "0", "--run", "echo ok")
        self.assertFalse((self.root / "prepared-b").exists())
        (self.root / "pause-a").unlink()
        self.wait_for(lambda: (self.root / "running-a").exists())
        self.wait_phase(b, "HOLDING")
        self.assertFalse((self.root / "running-b").exists())
        (self.root / "hold-a").unlink()
        for job in (a, b):
            self.assertEqual(self.wait_phase(job, "DONE")["code"], 0)

    def test_ci_loss_while_device_running(self):
        self.start_daemon()
        (self.root / "hold-bound").touch()
        client = self.spawn(self.cli + self.args("bound", "--run"), dict(self.env, GITHUB_ACTIONS="true"))
        self.wait_for(lambda: (self.root / "running-bound").exists())
        job = self.call("--find", "case.py")
        client.kill()
        client.wait(timeout=3)
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["reason"], "client_lost")
        self.assertTrue((self.root / "released-bound").exists())
        self.assertFalse((self.state / "running" / result["child"]).exists())
        self.assertFalse((self.stage / "jobs" / job).exists())

    def test_cleanup_preserves_device_failure(self):
        self.start_daemon()
        args = self.args("failure")
        args[5] += " && exit 23"
        job = self.call(*args)
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["code"], 7)
        self.assertEqual(result["prepare_exit"], 23)
        self.assertEqual(result["reason"], "device_failed")
        self.assertEqual(result["cleanup_error"], "prepare_cleanup_failed")

    def test_restart_during_device_wait_and_duplicate_cancel(self):
        self.start_daemon()
        (self.root / "pause-requeue").touch()
        job = self.call(*self.args("requeue"))
        self.wait_for(lambda: self.state_of(job).get("child"))
        (self.state / "maintenance").touch()
        time.sleep(0.5)
        (self.root / "pause-requeue").unlink()
        before = self.wait_phase(job, "HOLDING")
        self.wait_for(lambda: (self.state / "pending" / before["child"]).exists())
        self.daemon.kill()
        self.daemon.wait(timeout=4)
        self.start_daemon()
        self.assertEqual(before["start"], self.state_of(job)["start"])
        self.call("--cancel", before["child"])
        self.call("--kill", job)
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["reason"], "user_cancel")
        self.assertEqual(result["child"], before["child"])
        self.assertFalse(list((self.state / "pending").glob("*")))
        self.assertFalse((self.root / "running-requeue").exists())

    def test_cancel_between_check_and_claim(self):
        # Stop at the exact boundary after validation, before taking the
        # shared claim lock. The cancellation must still win here.
        flock = self.root / "bin/flock"
        flock.write_text("""#!/bin/bash
if [[ "$*" == "-sn 9" ]]; then
    path=$(readlink /proc/$$/fd/9)
    parent=$(cat "$CI_TEST_ROOT/state/staging/children/${path##*/}" 2>/dev/null)
    if [[ -n "$parent" ]]; then
        printf 'CANCEL_REASON=user_cancel\\n' > "$CI_TEST_ROOT/state/kill/cancel_$parent"
    fi
fi
exec /usr/bin/flock "$@"
""")
        flock.chmod(0o755)
        self.start_daemon()
        job = self.call(*self.args("edge"))
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["reason"], "user_cancel")
        self.assertNotIn("lock=acquired", self.call("--log", job))
        self.assertFalse((self.root / "running-edge").exists())

    def test_wait_signal_before_ready(self):
        import signal

        self.start_daemon()
        (self.root / "pause-signal").touch()
        client = self.spawn(self.cli + self.args("signal", "--run"))
        self.wait_for(lambda: (self.root / "prepared-signal").exists())
        job = self.call("--find", "case.py")
        client.send_signal(signal.SIGHUP)
        self.assertEqual(client.wait(timeout=5), 143)
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["reason"], "signal")
        self.assertNotIn("lock=acquired", self.call("--log", job))
        self.assertFalse((self.stage / "jobs" / job).exists())

    def test_missing_timeouts_and_bad_reconnect(self):
        for option in ("--timeout", "--max-time", "--prepare-timeout", "--memory-timeout"):
            self.call("--memory", "4KiB", "--prepare", "true", option, code=1)
        self.start_daemon()
        (self.root / "pause-live").touch()
        job = self.call(*self.args("live"))
        self.wait_for(lambda: (self.root / "prepared-live").exists())
        self.call("--timeout", "-1", "--wait", job, code=1)
        (self.root / "pause-live").unlink()
        self.assertEqual(self.wait_phase(job, "DONE")["code"], 0)
