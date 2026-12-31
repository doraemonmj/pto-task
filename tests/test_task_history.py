"""The real CLI against a private queue. No scheduler or device is needed."""

from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
import pwd
import select
import subprocess
import time

from queue_paths import REPO, SRC
from test_ci_lifecycle import QueueFixture


class TaskHistory(QueueFixture):
    def setUp(self):
        super().setUp()
        self.task = "task_20241123_234000_100"
        self.child = "task_20241124_001500_101"
        self.archive = self.state / "archive/20241123"
        self.now = time.time()

    def cli(self, *args, result=0, limit=False):
        cmd = ["bash", str(SRC / "task-submit.sh"), *args]
        if limit:
            cmd = ["bash", "-c", 'ulimit -Ss 1024 && exec "$@"', "_", *cmd]
        proc = subprocess.run(
            cmd, env=self.env, capture_output=True, text=True, timeout=20
        )
        self.assertEqual(result, proc.returncode, proc.stderr)
        return proc.stdout

    def create(self, path, value, days):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value)
        t = self.now - days * 86400
        os.utime(path, (t, t))
        return path

    def job(self, task, days, code=0):
        end = self.now - days * 86400

        def stamp(t):
            return datetime.fromtimestamp(t).astimezone().isoformat()

        user = pwd.getpwuid(os.getuid()).pw_name
        record = self.create(
            self.state / "done" / task,
            f"SUBMIT_USER={user}\nSTART_TIME={stamp(end - 60)}\nFINISH_TIME={stamp(end)}\n"
            f"EXIT_CODE={code}\nDEVICE=0\nCOMMAND=true\n",
            days,
        )
        log = self.create(self.logs / (task + ".log"), "output " + task + "\n", days)
        return record, log

    def test_archive_lookup_retention_and_stats(self):
        record, log = self.job(self.task, 3, 17)
        before = self.cli("--stats")
        self.assertIn(pwd.getpwuid(os.getuid()).pw_name, before)
        self.assertIn("已归档 1", self.cli("--clean"))
        self.assertFalse(log.exists() or record.exists())
        self.assertIn("已归档 0", self.cli("--clean"))
        self.assertNotIn(self.task, self.cli("--list"))
        self.assertEqual(before, self.cli("--stats"))
        self.assertIn("exit=17", self.cli("--status", self.task))
        self.assertIn("output", self.cli("--log", self.task))
        self.assertIn("output", self.cli("--wait", self.task, result=17))
        self.assertTrue((self.archive / record.name).exists())
        self.assertTrue((self.archive / log.name).exists())
        self.cli("--clean", "--days", "2")
        self.assertFalse(self.archive.exists())
        self.assertIn("not_found", self.cli("--status", self.task))

    def test_stats_never_charge_rejections_or_unstarted_tasks(self):
        user = pwd.getpwuid(os.getuid()).pw_name
        # Deliberately use different offsets for the same one-hour interval.
        finish = datetime.fromtimestamp(self.now - 60, timezone.utc).isoformat().replace("+00:00", "Z")
        start = datetime.fromtimestamp(self.now - 3660, timezone(timedelta(hours=8))).isoformat()
        self.env["TZ"] = "UTC"
        for i, (folder, details) in enumerate((
            ("done", f"FINISH_TIME={finish}\nEXIT_CODE=126\nACCOUNTING_STATE=not_started"),
            ("done", f"START_TIME=\nFINISH_TIME={finish}\nEXIT_CODE=137"),
            ("running", "DEVICE=auto:8"),
            ("done", f"START_TIME={start}\nFINISH_TIME={finish}\nEXIT_CODE=17"),
        )):
            self.create(self.state / folder / f"0101000a000{i}",
                        f"SUBMIT_USER={user}\nDEVICE=0,1\nSUBMIT_TIME={start}\n{details}\n", 0)
        for days in ("7", "0"):
            self.assertIn("总卡时: 2.0 h", self.cli("--stats", "--days", days))

    def test_live_wait_drains_log_before_reporting_exit(self):
        task = "1231a12b3456"
        (self.state / "running" / task).touch()
        log = self.logs / (task + ".log")
        log.write_bytes(b"ready\n")
        with subprocess.Popen(
            ["bash", SRC / "task-submit.sh", "--wait", task], env=self.env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True,
        ) as client:
            try:
                self.assertTrue(select.select([client.stdout], [], [], 5)[0])
                self.assertEqual(client.stdout.readline(), b"ready\n")
                payload = b"Z" * (1024 * 1024) + b"\nlast line\n"
                with log.open("ab") as output:
                    output.write(payload)
                (self.state / "done" / task).write_text("EXIT_CODE=23\n")
                # Deliberately leave the pipe full past the old fixed grace.
                time.sleep(.8)
                out, err = client.communicate(timeout=6)
                self.assertEqual(client.returncode, 23, err)
                self.assertEqual(out.count(b"Z"), len(payload) - len(b"\nlast line\n"))
                self.assertTrue(out.startswith(payload))
                self.assertIn(b"exit=23", out[len(payload):])
            finally:
                if client.poll() is None:
                    client.kill()

    def test_wait_on_orphaned_log_terminates(self):
        (self.logs / (self.task + ".log")).write_text("last output\n")
        proc = subprocess.run(
            ["bash", SRC / "task-submit.sh", "--wait", self.task], env=self.env,
            capture_output=True, text=True, timeout=3,
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn("last output", proc.stdout)
        self.assertIn(self.task, proc.stderr)

    def test_list_reads_each_row_independently_and_preserves_commands(self):
        actual = pwd.getpwuid(os.getuid()).pw_name
        self.create(self.state / "pending" / self.task,
                    'SUBMIT_USER=ignored\nDEVICE=0,1\nCOMMAND=npu-lock 0,1 -c "echo a=b=c"\n', 0)
        self.create(self.state / "pending" / self.child, 'COMMAND=echo second', 0)
        self.create(self.state / "running" / (self.task + "1"),
                    'SUBMIT_USER=test\nCOMMAND=npu-lock 2 -- bash -c "echo value=3"\nDEVICE=2\n', 0)
        self.create(self.state / "done" / (self.task + "2"),
                    'SUBMIT_USER=done\nCOMMAND=npu-lock 3 -- echo last=4\nEXIT_CODE=7\n', 0)
        output = self.cli("--list")
        self.assertRegex(output, rf"{self.task} +{actual} +\S+ +卡0,1 [^\n]+\n +└─ echo a=b=c")
        self.assertRegex(output, rf"{self.child} +{actual} +[^\n]+\n +└─ echo second")
        self.assertRegex(output, r"test +— +卡2 +—\n +└─ echo value=3")
        self.assertRegex(output, r"done +— +exit=7 +\S+ 前 +echo last=4")
        self.assertNotIn("ignored", output)
        self.assertNotIn("npu-lock", output)

    def test_short_and_legacy_history_coexist(self):
        short = "1231a12b3456"
        self.job(short, 3, 7)
        self.job(self.task, 3, 17)
        before = self.cli("--stats")
        self.cli("--clean")
        self.assertTrue((self.state / "archive/1231" / short).is_file())
        self.assertTrue((self.archive / self.task).is_file())
        self.assertEqual(before, self.cli("--stats"))
        for task, result in [(short, 7), (self.task, 17)]:
            self.assertIn("output " + task, self.cli("--log", task))
            self.assertIn(f"exit={result}", self.cli("--status", task))
            self.assertIn("output " + task, self.cli("--wait", task, result=result))

    def test_short_cleanup_skips_year_folders_and_keeps_leap_day(self):
        unrelated = self.state / "archive/2026"
        unrelated.mkdir(parents=True)
        task = "0229a12b3456"
        self.job(task, 3)
        self.cli("--clean")
        self.assertIn("output " + task, self.cli("--log", task))
        self.cli("--clean", "--days", "1")
        self.assertFalse((self.state / "archive/0229").exists())
        self.assertTrue(unrelated.is_dir())

    def test_hot_and_expired_and_busy(self):
        current, log = self.job(self.task, 0)
        old, output = self.job(self.child, 8)
        protected = []
        for i, folder in enumerate(("pending", "running", "staging/active")):
            task = "task_20241123_000000_" + str(i)
            record = json.dumps(
                dict(id=task, phase="WAIT_MEMORY", child="", start=1, reserved=10)
            )
            protected.append(self.create(self.state / folder / task, record, 20))
            protected.append(self.create(self.logs / (task + ".log"), "active", 20))
        orphan = self.create(self.logs / "task_20241101_000000_99.log", "old", 9)
        system_log = self.create(self.logs / "taskqueue.log", "daemon", 9)
        self.cli("--clean")
        self.assertTrue(all(p.exists() for p in [current, log, system_log, *protected]))
        self.assertFalse(any(p.exists() for p in (old, output, orphan)))

    def test_config_and_invalid_arguments(self):
        self.config.write_text(self.config.read_text() + "TASK_RETENTION_DAYS=12\n")
        self.job(self.task, 9)
        for arg in ("-1", "no", "1d"):
            self.cli("--clean", "--days", arg, result=1)
        self.cli("--clean")
        self.assertTrue((self.archive / self.task).exists())
        self.cli("--days", "7", "--clean")
        self.assertFalse(self.archive.exists())

    def test_done_parent_shares_columns_and_keeps_child_details_in_status(self):
        stage = self.state / "staging"
        child = self.child + "12345678901234567890123456"
        self.job(child, 0)
        self.create(stage / "children" / child, self.task, 0)
        self.job(self.task + "1", 0, 17)
        command = "bash /data/" + "deep/" * 30 + "final/job.sh --batch 3"
        parent = dict(
            id=self.task, child=child, user="alice", phase="DONE", code=0,
            command=command, prepare="prepare", child_exit=0,
            device_start="2026-12-24T09:56:58+08:00",
            device_finish="2026-12-24T09:58:01+08:00",
        )
        self.create(stage / "history" / self.task, json.dumps(parent), 0)
        self.env["COLUMNS"] = "144"
        done = self.cli("--list").split("\n最近完成\n")[1].split("\n\n")[0]
        self.assertNotIn(child, done)
        self.assertNotIn("exit=0", done)
        self.assertEqual(len(done.splitlines()), 3)  # header and two single-line entries
        row = next(line for line in done.splitlines() if line.startswith(self.task + " "))
        self.assertRegex(row, r"alice +1m3s +成功 \[父任务\] +\d+s 前 +bash /data/")
        self.assertIn("...", row)
        self.assertTrue(row.endswith("final/job.sh --batch 3"))
        self.assertRegex(done, r"1m0s\s+exit=17\s+\d+s 前")
        status = self.cli("--status", self.task)
        self.assertIn(child, status)
        self.assertIn(command, status)

    def test_done_parent_shows_cleanup_and_preparation_failures(self):
        parent = dict(
            id=self.task,
            child=self.child,
            user="alice",
            command="run",
            code=1,
            child_exit=0,
            reason="prepare_cleanup_failed",
        )
        path = self.create(self.state / "staging/history" / self.task, json.dumps(parent), 0)
        output = self.cli("--list")
        self.assertRegex(output, r"alice +— +exit=1 \[父任务\] \[prepare_cleanup_failed\] +\d+s 前 +run")
        parent.update(child="", code=124, reason="memory_timeout")
        path.write_text(json.dumps(parent))
        self.assertRegex(self.cli("--list"), r"alice +— +exit=124 \[父任务\] \[memory_timeout\]")

    def test_staged_across_dates(self):
        self.check_staged_across_dates()

    def test_staged_exit_codes_do_not_wrap_to_success(self):
        stage = self.state / "staging"
        self.create(stage / "children" / self.child, self.task, 0)
        job = dict(id=self.task, phase="DONE", child=self.child, code=256)
        self.create(stage / "history" / self.task, json.dumps(job), 0)
        record = self.create(self.state / "done" / self.child, "EXIT_CODE=256\n", 0)
        self.cli("--wait", self.task, result=1)
        self.cli("--wait", self.child, result=1)
        record.write_text("EXIT_CODE=17\nEXIT_CODE=0\n")
        self.cli("--wait", self.child, result=1)
        record.write_text("EXIT_CODE=255\n")
        self.cli("--wait", self.child, result=255)

    def test_short_staged_across_new_year(self):
        self.task, self.child = "1231f00d1234", "01010001beef"
        self.check_staged_across_dates()

    def check_staged_across_dates(self):
        stage = self.state / "staging"
        child, log = self.job(self.child, 9, 7)
        link = self.create(stage / "children" / self.child, self.task, 9)
        parent = self.create(self.logs / (self.task + ".log"), "prepare output\n", 9)
        active = self.create(
            stage / "active" / self.task,
            json.dumps(
                dict(
                    id=self.task,
                    child=self.child,
                    phase="RELEASING",
                    start=1,
                    reserved=10,
                )
            ),
            9,
        )
        self.cli("--clean")
        self.assertTrue(all(p.exists() for p in (child, log, link, parent)))
        active.unlink()
        self.create(
            stage / "history" / self.task,
            json.dumps(
                dict(
                    phase="DONE",
                    id=self.task,
                    child=self.child,
                    user="test",
                    prepare="prepare",
                    command="use",
                    code=3,
                    child_exit=7,
                )
            ),
            2,
        )
        self.cli("--clean")
        self.assertFalse(child.exists() or link.exists())
        self.assertIn(self.child, self.cli("--status", self.task))
        self.assertIn(self.task, self.cli("--status", self.child))
        self.assertIn("prepare output", self.cli("--log", self.task))
        self.assertIn("output " + self.child, self.cli("--wait", self.child, result=7))
        self.cli("--wait", self.task, result=3)
        self.cli("--clean", "--days", "1")
        self.assertFalse(any((self.state / "archive").iterdir()))

    def test_no_clobber_and_retry(self):
        p, log = self.job(self.task, 2)
        marker = self.create(self.archive / log.name, "conflict", 2)
        self.cli("--clean", result=1)
        self.assertEqual(marker.read_text(), "conflict")
        self.assertTrue(p.exists() and log.exists())
        marker.unlink()
        log.rename(marker)
        self.cli("--clean")
        self.assertIn("output", self.cli("--log", self.task))
        self.assertFalse(p.exists())

    def test_lock_and_symlinks(self):
        p, log = self.job(self.task, 9)
        fd = os.open(self.state, os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.cli("--clean", result=1)
            self.assertTrue(p.exists() and log.exists())
        finally:
            os.close(fd)
        log.unlink()
        log.symlink_to(self.config)
        self.cli("--clean", result=1)
        self.assertTrue(p.exists() and log.is_symlink() and self.config.exists())

    def test_disabled_or_broken_accounting(self):
        record, log = self.job(self.task, 10)
        db = self.state / "usage-monitor/usage.sqlite3"
        db.parent.mkdir(mode=0o700)
        db.touch()
        self.create(record, "invalid", 10)
        self.cli("--clean", result=1)
        self.assertTrue(record.exists() and log.exists())
        self.config.write_text(
            self.config.read_text() + "USAGE_MONITOR_ENABLED=false\n"
        )
        self.cli("--clean")
        self.assertFalse(record.exists() or log.exists())

    def test_known_failed_finals_archive_with_original_logs_and_expire(self):
        db = self.state / "usage-monitor/usage.sqlite3"
        db.parent.mkdir(mode=0o700)
        db.touch()
        for task, device, start, code in [(self.task, "autp", "2024-11-23T23:40:01Z", 1),
                                           (self.child, "2", "", 137)]:
            record, _ = self.job(task, 2)
            self.create(record, f"SUBMIT_USER=test\nSUBMIT_TIME=2024-11-23T23:40:00Z\n"
                        f"DEVICE={device}\nDEVICE_REQUEST_RAW={device}\nSTART_TIME={start}\n"
                        f"FINISH_TIME=2024-11-24T00:15:00Z\nEXIT_CODE={code}\n", 2)
        self.assertIn("已归档 2", self.cli("--clean"))
        self.assertIn("已归档 0", self.cli("--clean"))
        for task in (self.task, self.child):
            self.assertIn("output " + task, self.cli("--log", task))
        self.cli("--clean", "--days", "1")
        self.assertFalse(any((self.state / "archive").iterdir()))

    def test_empty_day_and_residues(self):
        record, log = self.job(self.task, 8)
        leftovers = [
            self.create(record.with_suffix(".env"), "env", 8),
            self.create(log.with_suffix(".sh"), "stale script", 8),
            self.state / "fifo" / self.task,
        ]
        os.mkfifo(leftovers[-1])
        self.archive.mkdir(parents=True)
        self.cli("--clean")
        self.assertFalse(
            any(p.exists() for p in leftovers + [self.archive, record, log])
        )

    def test_inconsistent_parent_does_not_delete_unrelated_job(self):
        result, log = self.job(self.child, 0)
        parent = self.create(
            self.state / "staging/history" / self.task,
            json.dumps(dict(id=self.task, phase="DONE", child=self.child)),
            9,
        )
        self.cli("--clean", result=1)
        self.assertTrue(all(p.exists() for p in (result, log, parent)))

    def test_same_id_date_different_expiry(self):
        first = self.task
        second = self.task + "1"
        self.job(first, 6)
        self.job(second, 2)
        self.cli("--clean")
        self.cli("--clean", "--days", "4")
        self.assertEqual(
            {p.name for p in self.archive.iterdir()}, {second, second + ".log"}
        )
        self.assertIn("not_found", self.cli("--status", first))
        self.assertIn("exit=0", self.cli("--status", second))

    def test_missing_child_link_during_release(self):
        old, log = self.job(self.child, 9)
        active = self.state / "staging/active" / self.task
        self.create(
            active,
            json.dumps(
                dict(
                    id=self.task,
                    phase="RELEASING",
                    child=self.child,
                    start=1,
                    reserved=10,
                )
            ),
            9,
        )
        self.cli("--clean")
        self.assertTrue(old.exists() and log.exists())
        active.write_text("broken")
        self.cli("--clean", result=1)
        self.assertTrue(old.exists() and log.exists())

    def test_unknown_and_misplaced_files(self):
        old, log = self.job(self.child, 10)
        keep = [
            self.create(self.state / "done/task_readme", "notes", 10),
            self.create(self.logs / "task_readme.log", "notes", 10),
            self.create(self.archive / self.child, "EXIT_CODE=1", 10),
        ]
        self.cli("--clean", result=1)
        self.assertTrue(all(p.exists() for p in keep))
        self.assertFalse(old.exists() or log.exists())

    def test_wait_during_archive(self):
        _, log = self.job(self.task, 2, 17)
        content = b"X" * 4194304
        log.write_bytes(content)
        proc = subprocess.Popen(
            ["bash", str(SRC / "task-submit.sh"), "--wait", self.task],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
        )
        try:
            self.assertTrue(select.select([proc.stdout], [], [], 10)[0])
            self.assertIsNone(proc.poll())
            self.cli("--clean")
            output, error = proc.communicate(timeout=10)
            self.assertEqual(proc.returncode, 17, error)
            self.assertTrue(output.startswith(content))
            self.assertIn(b"exit=17", output)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()

    def test_existing_cleanup_schedule(self):
        setup = (REPO / "setup.sh").read_text()
        check = setup.split("# A site-managed cron", 1)[1].split("if grep -qsE ", 1)[1]
        pattern = check.split("'")[1]
        for args in ("--clean", "--days 30 --clean", "--clean --days 30"):
            for client in ("task-submit", "pto-task"):
                line = f"17 3 * * * root /usr/local/bin/{client} {args}"
                for prefix, expected in (("", 0), ("# ", 1)):
                    result = subprocess.run(
                        ["grep", "-qE", pattern], input=prefix + line, text=True
                    )
                    self.assertEqual(result.returncode, expected, line)

    def test_stats_while_done_is_moved(self):
        self.job(self.task, 2)
        expected = self.cli("--stats")
        # Pause awk between filename enumeration and the first open.
        wrapper = self.root / "bin/awk"
        wrapper.write_text(
            '#!/bin/bash\nif [[ "$*" == *"NPU 使用统计"* ]]; then\n'
            '    touch "$CI_TEST_ROOT/enumerated"\n'
            '    while [[ ! -e "$CI_TEST_ROOT/continue" ]]; do sleep .02; done\n'
            'fi\nexec /usr/bin/awk "$@"\n'
        )
        wrapper.chmod(0o755)
        proc = self.spawn(["bash", str(SRC / "task-submit.sh"), "--stats"])
        try:
            self.wait_for(lambda: (self.root / "enumerated").exists())
            self.cli("--clean")
        finally:
            (self.root / "continue").touch()
        self.assertEqual(proc.wait(timeout=10), 0)
        output = self.handles[-1]
        output.seek(0)
        self.assertEqual(output.read(), expected)

    def test_many_results(self):
        for i in range(4500):
            self.create(
                self.state / "done" / f"task_20241123_234000_{i}",
                "EXIT_CODE=0\n",
                (i + 1) / 86400,
            )
        self.assertIn("NPU 使用统计", self.cli("--stats", limit=True))
        rows = (
            self.cli("--list", "--all", limit=True)
            .split("\n最近完成\n")[1].split("\n\n")[0]
            .splitlines()[1:]
        )
        self.assertEqual(
            [r.split()[0] for r in rows if r.strip()],
            [f"task_20241123_234000_{i}" for i in range(20)],
        )
