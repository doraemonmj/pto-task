"""Only local queue files are used. No daemon or hardware is required."""
import concurrent.futures
import fcntl
import os
from pathlib import Path
import pwd
import subprocess
import tempfile
import unittest
from unittest import mock

import submit_limits
from submit_limits import LimitExceeded, Limits, MINUTE, admit, count_submissions, reserve_submission

REPO = Path(__file__).resolve().parents[1]
USER = pwd.getpwuid(os.getuid()).pw_name


class SubmitLimitsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        # setup.sh falls back to a device probe on hosts without device nodes.
        (cls.root / "bin").mkdir()
        probe = cls.root / "bin/npu-smi"
        probe.write_text("#!/bin/sh\nexit 1\n")
        probe.chmod(0o755)
        cls.install_env = dict(os.environ, PATH=f"{probe.parent}:{os.environ['PATH']}")
        cls.install = ["bash", str(REPO / "setup.sh"), "--tools-root", str(cls.root / "tools"),
                       "--bin-dir", str(cls.root / "bin"), "--sbin-dir", str(cls.root / "sbin"),
                       "--non-interactive"]
        subprocess.run(cls.install, check=True, stdout=subprocess.DEVNULL, env=cls.install_env)
        cls.host = cls.root / "tools/pto-task"
        cls.policy = cls.host / "config/submit-limits.toml"
        cls.initial = cls.policy.read_text()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.policy.write_text(self.initial)
        self.temp = tempfile.TemporaryDirectory(dir=self.root)
        self.addCleanup(self.temp.cleanup)
        self.state = Path(self.temp.name)
        self.pending = self.state / "pending"
        for sub in ("pending", "locks", "running", "done", "kill"):
            (self.state / sub).mkdir()
        # Even if a caller supplies an alternate config, use the installed policy.
        self.conf = self.state / "custom.conf"
        self.conf.write_text(f'STATE_DIR="{self.state}"\nAVAILABLE_DEVICES=0,1\n')
        self.env = dict(os.environ, TASKQUEUE_CONF=str(self.conf), USER="other", LOGNAME="other")
        self.env.pop("TASKQUEUE_INSIDE", None)

    def cli(self, *args, alias=False, code=0):
        command = self.root / "bin" / ("pto-task" if alias else "task-submit")
        result = subprocess.run([str(command), *args], cwd=self.state, env=self.env,
                                capture_output=True, text=True, timeout=10)
        if code is not None:
            self.assertEqual(result.returncode, code, result)
        return result

    def stage(self, number):
        task_id = f"task_20260101_000000_{number}"
        for kind in ("task", "env"):
            (self.pending / f".{task_id}.{kind}.tmp").touch()
        return task_id

    def test_default_and_preserved_config(self):
        self.assertIn("提交限制 │ 关闭", self.cli("--list").stdout)
        self.assertNotIn("例外用户：", self.cli("--list").stdout)
        self.cli("true")
        self.assertFalse(any((self.state / "locks").glob("submit-*")))
        self.policy.write_text("[default]\nenabled = true\nmax_pending = 1\n")
        subprocess.run(self.install, check=True, stdout=subprocess.DEVNULL, env=self.install_env)
        self.assertIn("排队+运行上限：1 个", self.cli("--list").stdout)
        self.env["GITHUB_ACTIONS"] = "true"
        rejected = self.cli("--run", "true", code=75)
        self.assertEqual(rejected.stdout, "")
        self.assertIn("排队和运行任务总数已达上限", rejected.stderr)
        self.assertNotIn("任务已提交", rejected.stderr)
        self.assertEqual(len(list(self.pending.iterdir())), 2)

    def test_enabling_installed_defaults(self):
        self.policy.write_text(self.initial.replace("\nenabled = false\n", "\nenabled = true\n", 1))
        listed = self.cli("--list").stdout
        self.assertIn("提交频率：3 次/分钟", listed)
        self.assertIn("排队+运行上限：6 个", listed)
        for _ in range(3):
            self.cli("true")
        self.assertIn("提交频率已达上限", self.cli("true", alias=True, code=75).stderr)

    def test_deny_either_limit_before_charging_or_publishing(self):
        for key in ("max_submits_per_minute", "max_pending"):
            with self.subTest(key=key):
                self.policy.write_text(f"[default]\nenabled=true\n{key}=-1\n")
                listed = self.cli("--list").stdout
                self.assertIn("提交限制 │ 默认禁止提交", listed)
                self.assertNotIn("-1 次/分钟", listed)
                self.assertNotIn("-1 个", listed)
                for args in (("--no-device", "true"), ("--device", "auto", "--run", "true"),
                             ("--memory", "1MiB", "--prepare", "true", "--device", "auto", "true")):
                    result = self.cli(*args, code=75, alias="--device" in args)
                    self.assertEqual(result.stdout, "")
                    self.assertIn("禁止提交", result.stderr)
                self.assertFalse(list(self.pending.iterdir()))
                self.assertFalse(list((self.state / "locks").glob("submit-*")))

    def test_deny_inheritance_exemption_and_hot_restore(self):
        defaults = "[default]\nenabled=true\nmax_pending=-1\nmax_submits_per_minute=1\n"
        user = f'[users."{USER}"]\n'
        self.policy.write_text(defaults + user + "max_submits_per_minute=0\n")
        self.assertIn(f"{USER}（禁止提交）", self.cli("--list").stdout)
        self.cli("true", code=75)
        self.policy.write_text(defaults + user + "max_pending=0\n")
        task = self.cli("true").stdout.strip()
        self.assertIn("提交频率已达上限", self.cli("true", code=75).stderr)
        self.policy.write_text(defaults + user + "enabled=false\n")
        self.cli("true")
        self.policy.write_text(f"[default]\nenabled=false\n{user}enabled=true\nmax_pending=-1\n")
        self.cli("true", code=75)
        self.cli("--cancel", task)
        self.policy.write_text("[default]\nenabled=false\nmax_pending=-1\n")
        self.cli("true")

    def test_pending_limit_across_minutes(self):
        limits = Limits(enabled=True)
        self.assertEqual(limits.max_submits_per_minute, 3)
        self.assertEqual(limits.max_pending, 6)
        # Two bursts fill the queue. In minute three the rate window is clear.
        for i in range(6):
            with mock.patch("time.monotonic_ns", return_value=(1 + i // 3) * MINUTE + i):
                admit(self.state, self.stage(i), limits, {})
        with mock.patch("time.monotonic_ns", return_value=3 * MINUTE + 6):
            with self.assertRaisesRegex(LimitExceeded, "排队和运行任务总数已达上限（6 个）"):
                admit(self.state, self.stage(6), limits, {})

    def test_display_and_overrides(self):
        self.policy.write_text(f"""
[default]
enabled = true
max_pending = 1
max_submits_per_minute = 2
[users."{USER}"]
enabled = false
[users.fast]
max_pending = 20
[users.slow]
max_submits_per_minute = 0
[users."dev.ops"]
max_pending = 0
""")
        listed = self.cli("--list").stdout
        lines = listed.splitlines()
        pos = next(i for i, line in enumerate(lines) if "提交限制 │" in line)
        self.assertRegex(lines[pos], r"提交限制 │ 开启 +提交频率：2 次/分钟 +排队\+运行上限：1 个$")
        row = lines[pos + 1]
        self.assertTrue(row.startswith("           │ 例外用户："))
        for entry in (f"{USER}（不限流）", "fast（2 次/分钟，排队+运行上限：20 个）",
                      "slow（提交频率不限，排队+运行上限：1 个）", "dev.ops（2 次/分钟，排队+运行上限：不限）"):
            self.assertIn(entry, row)
        for _ in range(3):
            self.cli("true")
        self.policy.write_text(f'[default]\nenabled = false\nmax_pending = 3\n'
                               f'[users."{USER}"]\nenabled = true\nmax_submits_per_minute = 0\n')
        listed = self.cli("--list").stdout
        self.assertIn(f"提交限制 │ 关闭\n           │ 例外用户：{USER}（提交频率不限，排队+运行上限：3 个）", listed)
        self.cli("true", code=75)

    def test_project_python_does_not_break_submission(self):
        shadow = self.state / "python3"
        shadow.write_text("#!/bin/sh\nexit 91\n")
        shadow.chmod(0o755)
        self.env["PATH"] = f"{self.state}:{self.env['PATH']}"
        self.assertIn("提交限制 │ 关闭", self.cli("--list").stdout)
        self.cli("true")
        self.policy.write_text("[default]\nenabled = true\nmax_pending = 1\n")
        self.assertIn("排队+运行上限：1 个", self.cli("--list", alias=True).stdout)
        self.cli("true", code=75)

    def test_install_repairs_private_policy_but_rejects_hard_links(self):
        self.policy.chmod(0o600)
        try:
            link = self.state / "linked"
            os.link(self.policy, link)
            result = subprocess.run(self.install, env=self.install_env, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("unsafe submission policy", result.stderr)
            self.assertEqual(link.stat().st_mode & 0o777, 0o600)
            link.unlink()
            subprocess.run(self.install, check=True, stdout=subprocess.DEVNULL, env=self.install_env)
            self.assertEqual(self.policy.stat().st_mode & 0o777, 0o644)
            self.assertEqual(self.policy.read_text(), self.initial)
        finally:
            self.policy.chmod(0o644)

    def test_pending_and_rate_lifetimes(self):
        self.policy.write_text("[default]\nenabled = true\nmax_pending = 1\nmax_submits_per_minute = 2\n")
        first = self.cli("--device", "auto", "true").stdout.strip()
        (self.pending / first).write_text("SUBMIT_USER=other\n")
        self.assertEqual(count_submissions(self.state, os.getuid() + 1, True), 0)
        self.assertEqual(count_submissions(self.state, os.getuid(), True), 1)
        self.cli("true", code=75)
        self.cli("--cancel", first)
        second = self.cli("--no-device", "true", alias=True).stdout.strip()
        (self.pending / second).rename(self.state / "running" / second)
        self.assertIn("排队和运行任务总数已达上限", self.cli("--run", "true", code=75).stderr)
        (self.state / "running" / second).rename(self.state / "done" / second)
        rejected = self.cli("--run", "true", code=75)
        self.assertIn("提交频率已达上限", rejected.stderr)
        self.assertIn("秒后重试", rejected.stderr)
        self.assertEqual([p.name for p in self.pending.iterdir()], [second + ".env"])
        self.policy.write_text("[default]\nenabled = true\nmax_pending = 1\nmax_submits_per_minute = 0\n")
        self.cli("true")

    def test_live_running_policy_and_user_override(self):
        base = "[default]\nenabled=true\nmax_pending=2\nmax_submits_per_minute=0\n"
        self.policy.write_text(base)
        first = self.cli("--device", "auto", "true").stdout.strip()
        running = self.state / "running" / first
        (self.pending / first).rename(running)
        second = self.cli("--no-device", "true").stdout.strip()
        self.assertIn("排队和运行任务总数已达上限", self.cli("true", alias=True, code=75).stderr)
        self.assertEqual(count_submissions(self.state, os.getuid() + 1, True), 0)

        queued = base + "include_running=false\n"
        self.policy.write_text(queued)
        self.assertIn("排队上限：2 个", self.cli("--list").stdout)
        third = self.cli("true", alias=True).stdout.strip()
        self.assertIn("排队数量已达上限", self.cli("true", code=75).stderr)
        self.cli("--cancel", third)
        self.policy.write_text(queued + f'[users."{USER}"]\ninclude_running=true\n')
        self.assertIn(f"{USER}（提交频率不限，排队+运行上限：2 个）", self.cli("--list").stdout)
        self.cli("true", code=75)
        self.assertTrue(running.exists())
        self.assertTrue((self.pending / second).exists())
        # The terminal result can be visible before running/ is cleaned up.
        (self.state / "done" / first).write_text("EXIT_CODE=7\n")
        self.cli("true")

    def test_claim_between_queue_scans_counts_once(self):
        task = self.stage(10)
        admit(self.state, task, Limits(True, 0, 2), {})
        running = self.state / "running"
        original_scan = os.scandir

        def claim_on_running_scan(path):
            if path == running:
                (self.pending / task).rename(running / task)
            return original_scan(path)

        with mock.patch("os.scandir", side_effect=claim_on_running_scan):
            self.assertEqual(count_submissions(self.state, os.getuid(), True), 1)
        self.assertTrue((running / task).exists())
        self.assertEqual(count_submissions(self.state, os.getuid(), False), 0)

    def test_running_ignores_non_tasks_and_symlinks(self):
        running = self.state / "running"
        task = "task_20260101_000000_1"
        (running / task).touch()
        (running / (task + ".env")).touch()
        (running / (task + "2")).symlink_to(running / task)
        (running / (task + "3")).mkdir()
        (running / ("stage_" + task + "4")).touch()
        (running / ".dispatch-lock.env").touch()
        self.assertEqual(count_submissions(self.state, os.getuid(), True), 1)

    def test_installed_host_policy_without_overrides(self):
        self.env.pop("TASKQUEUE_CONF")
        self.policy.write_text(f'[users."{USER}"]\nenabled = true\nmax_pending = 1\n')
        name = self.cli("true").stdout.strip()
        task = self.host / "state/pending" / name
        self.assertTrue(task.is_file())
        self.assertEqual(task.with_suffix(".env").stat().st_mode & 0o777, 0o600)
        self.cli("true", alias=True, code=75)
        self.cli("--cancel", name)

    def test_unsafe_lock_path_and_maintenance(self):
        self.policy.write_text("[default]\nenabled = true\n")
        other = self.state / "other"
        other.mkdir(mode=0o700)
        (self.state / "locks" / f"submit-{os.getuid()}").symlink_to(other)
        self.cli("true", code=1)
        self.assertEqual(list(other.iterdir()), [])
        (self.state / "maintenance").write_text("maintenance\n")
        rejected = self.cli("--run", "true", code=1)
        self.assertIn("暂停任务提交", rejected.stderr)
        self.assertEqual(rejected.stdout, "")
        self.assertEqual(list(self.pending.iterdir()), [])

    def test_concurrent_clients(self):
        (self.state / "running" / "task_20260101_000000_1").touch()
        for rate, pending in ((0, 4), (2, 0)):
            self.policy.write_text(f"[default]\nenabled = true\nmax_pending = {pending}\n"
                                   f"max_submits_per_minute = {rate}\n")
            with concurrent.futures.ThreadPoolExecutor(12) as pool:
                results = list(pool.map(lambda n: self.cli("true", alias=n % 2, code=None), range(12)))
            accepted = [r.stdout.strip() for r in results if r.returncode == 0]
            self.assertEqual(len(accepted), rate or (pending - 1), results)
            self.assertEqual(sum(r.returncode == 75 for r in results), 12 - len(accepted))
            self.assertEqual({p.name for p in self.pending.iterdir()},
                             {name + suffix for name in accepted for suffix in ("", ".env")})
            for name in accepted:
                self.cli("--cancel", name)

    def test_lock_covers_checks_and_publish(self):
        directory = self.state / "locks" / f"submit-{os.getuid()}"
        calls = []

        def checked(function):
            def wrapper(*args):
                # A separately opened descriptor must contend even in this process.
                fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    with self.assertRaises(BlockingIOError, msg=function.__name__):
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                finally:
                    os.close(fd)
                calls.append(function.__name__)
                return function(*args)
            return wrapper

        with mock.patch.multiple(submit_limits, count_submissions=checked(count_submissions),
                                 reserve_submission=checked(reserve_submission),
                                 publish=checked(submit_limits.publish)):
            admit(self.state, self.stage(1), Limits(enabled=True), {})
        self.assertEqual(calls, ["count_submissions", "reserve_submission", "publish"])

    def test_uid_isolation(self):
        limits = Limits(True, 1, 1)
        admit(self.state, self.stage(1), limits, {})
        # Simulate the second submitter and its private lock directory without
        # needing root. The first task's on-disk owner remains the real UID.
        other = os.getuid() + 1
        with mock.patch("os.getuid", return_value=other), \
                mock.patch("os.fstat", return_value=mock.Mock(st_uid=other, st_mode=0o700)):
            admit(self.state, self.stage(2), limits, {})
            with self.assertRaisesRegex(LimitExceeded, "提交频率"):
                admit(self.state, self.stage(3), limits, {})
        with self.assertRaisesRegex(LimitExceeded, "排队和运行任务总数"):
            admit(self.state, self.stage(4), limits, {})

    def test_clock_rollback_and_reboot(self):
        limits = Limits(True, 1, 0)
        boot = self.state / "boot_id"
        boot.write_text("boot-a")
        with mock.patch.object(submit_limits, "BOOT_ID", boot), \
                mock.patch("time.time_ns", side_effect=[2 * MINUTE, MINUTE]), \
                mock.patch("time.monotonic_ns", side_effect=[MINUTE, MINUTE + 1, 1]):
            admit(self.state, self.stage(1), limits, {})
            with self.assertRaisesRegex(LimitExceeded, "60 秒后重试"):
                admit(self.state, self.stage(2), limits, {})
            boot.write_text("boot-b")
            admit(self.state, self.stage(3), limits, {})
        self.assertEqual(len(list((self.state / "locks").rglob("at-*"))), 1)

    def test_window_and_lowered_limit(self):
        reserve_submission(self.state, 2, MINUTE)
        reserve_submission(self.state, 2, MINUTE + 1)
        with self.assertRaises(LimitExceeded):
            reserve_submission(self.state, 2, 2 * MINUTE - 1)
        with self.assertRaises(LimitExceeded):
            reserve_submission(self.state, 1, 2 * MINUTE)
        reserve_submission(self.state, 1, 2 * MINUTE + 1)
        self.assertEqual(len(list(self.state.glob("at-*"))), 1)

    def test_failed_publish_rolls_back(self):
        name = "task_20260101_000000_1"
        (self.pending / f".{name}.env.tmp").touch()
        with self.assertRaises(FileNotFoundError):
            admit(self.state, name, Limits(True, 1, 0), {})
        self.assertEqual(list(self.pending.iterdir()), [])
        self.assertEqual(list((self.state / "locks").rglob("at-*")), [])

    def test_invalid_policy(self):
        for value in ("include_running = 1", "include_running=true\ninclude_running=false",
                      "enabled = yes", "max_pending = -2", "max_submits_per_minute = -01",
                      "max_pending = -0", "max_pending = 1\nmax_pending = 2",
                      "max_submit = 3", "[users.bad]\nenabled = on"):
            self.policy.write_text("[default]\n" + value + "\n")
            self.assertIn("配置无效", self.cli("true", code=1).stderr)
            self.assertEqual(list(self.pending.iterdir()), [])
        self.assertIn("提交限制 │ 配置异常", self.cli("--list").stdout)
        self.assertIn("Pending", self.cli("--list").stdout)
