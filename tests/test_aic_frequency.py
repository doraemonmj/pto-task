"""File-only queue tests and simulated device control. Never load the real HAL."""
import ctypes as c
import os
from pathlib import Path
import pwd
import shutil
import signal
import subprocess
import tempfile
import unittest
from unittest import mock

import aic_frequency as clock
from test_ci_lifecycle import QueueFixture


REPO = Path(__file__).resolve().parents[1]
USER = pwd.getpwuid(os.getuid()).pw_name


class FrequencyPolicyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for sub in ("pending", "locks", "running", "done", "kill", "fifo"):
            (self.root / sub).mkdir()
        self.conf = self.root / "taskqueue.conf"
        self.conf.write_text(f'STATE_DIR="{self.root}"\nAVAILABLE_DEVICES=0,1\n')
        self.policy = self.root / "aic-frequencies.conf"
        self.policy.write_text("1500, 1550 # in MHz\n")
        self.env = dict(os.environ, TASKQUEUE_CONF=str(self.conf))
        self.env.pop("TASKQUEUE_INSIDE", None)

    def cli(self, *args, ok=True):
        result = subprocess.run(["bash", str(REPO / "task-submit.sh"), *args], cwd=self.root,
                                env=self.env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode == 0, ok, result)
        return result.stdout if ok else result.stderr

    def test_explicit_only_and_live_changes(self):
        self.assertIn("  A5 降频  │ 1500、1550 MHz（默认不调频）", self.cli("--list").splitlines())
        for device, level in (("auto", "1500"), ("1,0", "1550")):
            task = self.cli("--device", device, "--freq", level, "true").strip()
            self.assertIn(f"FREQ_MHZ={level}\n", (self.root / "pending" / task).read_text())
        self.policy.write_text("1550 # 仅开放一档\n")
        self.assertIn("  A5 降频  │ 1550 MHz（默认不调频）", self.cli("--list").splitlines())
        self.assertIn("unavailable", self.cli("--freq", "1500", "--device", "0", "true", ok=False))
        self.policy.write_text("bad")
        self.assertIn("配置异常", self.cli("--list"))
        self.cli("--device", "auto", "--freq", "1550", "true", ok=False)
        self.cli("--device", "0", "true")
        self.policy.write_text("")
        self.assertIn("  A5 降频  │ 关闭", self.cli("--list").splitlines())
        self.policy.unlink()
        self.assertNotIn("A5 降频", self.cli("--list"))
        self.assertIn("disabled", self.cli("--device", "0", "--freq", "1550", "true", ok=False))
        self.cli("true")

    def test_no_implicit_range_or_cpu_jobs(self):
        for value in ("1525", "0", "01500", "+1500", "65536", "1.5GHz", "1500,1550", "1500\n"):
            self.cli("--device", "auto", "--freq", value, "true", ok=False)
        self.cli("--freq", "1500", "--freq", "1550", "--device", "auto", "true", ok=False)
        self.cli("--freq", "1500", "--no-device", "true", ok=False)
        self.cli("--freq", "1500", "true", ok=False)
        self.cli("--device", "auto", "--freq", ok=False)
        self.assertFalse(list((self.root / "pending").iterdir()))

    def test_unsafe_policy(self):
        self.policy.chmod(0o666)
        with self.assertRaises(ValueError):
            clock.levels(self.policy, os.getuid())
        self.policy.chmod(0o644)
        with self.assertRaises(ValueError):
            clock.levels(self.policy, os.getuid() + 1)
        link = self.root / "link"
        link.symlink_to(self.policy)
        with self.assertRaises(OSError):
            clock.levels(link, os.getuid())
        os.link(self.policy, self.root / "other")
        with self.assertRaises(ValueError):
            clock.levels(self.policy, os.getuid())

    def test_queued_request_rechecked_under_lock(self):
        self.policy.write_text("1550")
        with mock.patch.dict(os.environ, NPU_LOCKED_DEVICE="1"), \
                mock.patch.object(clock.os, "geteuid", return_value=0), \
                mock.patch.object(clock, "levels", return_value=[1550]) as read, \
                mock.patch.object(clock, "A5Driver") as driver:
            with self.assertRaisesRegex(ValueError, "device locks"):
                clock.launch(self.policy, "1550", "0", USER, "HwHiAiUser")
            with self.assertRaisesRegex(ValueError, "unavailable"):
                clock.launch(self.policy, "1500", "1", USER, "HwHiAiUser")
            read.assert_called_once_with(self.policy, 0)
            driver.assert_not_called()


class QueueTests(QueueFixture):
    """Exercise the CLI, scheduler, lock, payload pipe and cleanup in a private queue."""

    def test_dispatch(self):
        app = self.root / "private/app"
        app.mkdir(parents=True)
        shutil.copytree(REPO / "schedulers", app / "schedulers")
        for script in ("task-daemon.sh", "npu_lock.sh", "monitor.py"):
            shutil.copy(REPO / script, app)
        # Replace only the hardware and root identity in the private copy.
        # This test process stays unprivileged. The shipped program has no test mode.
        (app / "aic_frequency.py").write_text(f"""
import os, runpy, sys
from unittest.mock import Mock
scope = runpy.run_path({str(REPO / "aic_frequency.py")!r})
if sys.argv[1] == 'run':
    assert 'CLIENT_ONLY' not in os.environ
    driver = Mock()
    driver.acl.aclInit.return_value = driver.acl.aclrtSetDevice.return_value = 0
    driver.acl.aclFinalize.return_value = driver.acl.aclrtResetDevice.return_value = 0
    driver.adjust.side_effect = lambda d, f=None: print('adjust', d, f, flush=True)
    scope['launch'].__globals__.update(A5Driver=lambda: driver,
        levels=lambda path, uid: scope['levels'](path, os.getuid()))
    os.geteuid = lambda: 0
try:
    sys.exit(scope['main'](*sys.argv[1:]))
except ValueError as exc:
    print(exc)
    sys.exit(125)
""")
        policy = self.config.parent / "aic-frequencies.conf"
        policy.write_text("1500,1550")
        self.env["TASK_FREQ_MHZ"] = "stale"

        def submit(freq, command):
            argv = ["bash", str(REPO / "task-submit.sh"), "--device", "auto"]
            if freq:
                argv.extend(["--freq", freq])
            return subprocess.check_output(argv + ["--env", "CLIENT_ONLY=ok", command],
                                           env=self.env, cwd=self.root, text=True).strip()

        stale = submit("1500", "touch unexpected-start")
        spoof = submit("1550", "touch unexpected-start")
        record = self.state / "pending" / spoof
        record.write_text(record.read_text().replace("SUBMIT_USER=" + USER, "SUBMIT_USER=wrong-user"))
        policy.write_text("1550")
        self.daemon = self.spawn(["bash", str(app / "task-daemon.sh")])
        self.assertEqual(self.done(stale)["EXIT_CODE"], "125")
        self.assertIn("unavailable", (self.logs / f"{stale}.log").read_text())
        self.assertEqual(self.done(spoof)["EXIT_CODE"], "126")
        self.assertFalse((self.root / "unexpected-start").exists())
        task = submit("1550", "echo worker $TASK_FREQ_MHZ $TASK_DEVICE $CLIENT_ONLY; exit 17")
        result = self.done(task)
        self.assertEqual((result["FREQ_MHZ"], result["EXIT_CODE"]), ("1550", "17"))
        log = (self.logs / f"{task}.log").read_text()
        self.assertLess(log.index("adjust 0 1550"), log.index("worker 1550 0 ok"))
        self.assertLess(log.index("worker 1550 0 ok"), log.index("adjust 0 None"))
        self.assertLess(log.index("adjust 0 None"), log.index("已释放设备"))
        normal = submit("", 'echo normal $TASK_DEVICE && test -z "${TASK_FREQ_MHZ+x}"')
        self.assertEqual(self.done(normal)["EXIT_CODE"], "0")
        self.assertNotIn("adjust", (self.logs / f"{normal}.log").read_text())


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.driver = mock.Mock()
        self.acl = self.driver.acl
        for name in ("aclInit", "aclrtSetDevice", "aclrtResetDevice", "aclFinalize"):
            getattr(self.acl, name).return_value = 0

    def test_rollback_on_second_card_failure(self):
        self.driver.adjust.side_effect = [None, RuntimeError("set failed"), None, None]
        workload = mock.Mock()
        with self.assertRaisesRegex(RuntimeError, "set failed"):
            clock.run_locked(self.driver, [3, 1], 1550, workload)
        workload.assert_not_called()
        self.assertEqual(self.driver.mock_calls, [
            mock.call.precheck(3, 1550), mock.call.precheck(1, 1550),
            mock.call.acl.aclInit(None),
            mock.call.acl.aclrtSetDevice(3), mock.call.adjust(3, 1550),
            mock.call.acl.aclrtSetDevice(1), mock.call.adjust(1, 1550),
            mock.call.adjust(1), mock.call.acl.aclrtResetDevice(1),
            mock.call.adjust(3), mock.call.acl.aclrtResetDevice(3),
            mock.call.acl.aclFinalize(),
        ])

    def test_restore_failure_still_releases_all_contexts(self):
        self.driver.adjust.side_effect = [None, None, RuntimeError("restore failed"), None]
        with self.assertRaisesRegex(RuntimeError, "restore failed"):
            clock.run_locked(self.driver, [3, 1], 1500, lambda: 0)
        self.driver.adjust.assert_called_with(3)
        self.assertEqual(self.acl.aclrtResetDevice.call_count, 2)
        self.acl.aclFinalize.assert_called_once()

    def test_workload_failure_or_exception(self):
        def work():
            self.driver.adjust.assert_called_with(0, 1500)
            self.acl.aclrtResetDevice.assert_not_called()
            return 17

        self.assertEqual(clock.run_locked(self.driver, [0], 1500, work), 17)
        self.driver.adjust.assert_called_with(0)
        with self.assertRaises(InterruptedError):
            clock.run_locked(self.driver, [0], 1500, mock.Mock(side_effect=InterruptedError))
        self.assertEqual(self.acl.aclFinalize.call_count, 2)

    def test_drop_privileges_and_cancel(self):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"exec test\0TASK_DEVICE=9\0TASK_FREQ_MHZ=9\0PYTHONPATH=from-client\0")
        os.close(write_fd)
        handlers = {}
        account = mock.Mock(pw_uid=123, pw_gid=456)
        with mock.patch.dict(os.environ, NPU_LOCKED_DEVICE="0,1"), \
                mock.patch.object(clock.os, "geteuid", return_value=0), \
                mock.patch.object(clock, "levels", return_value=[1500]), \
                mock.patch.object(clock.pwd, "getpwnam", return_value=account), \
                mock.patch.object(clock.grp, "getgrnam", return_value=mock.Mock(gr_gid=999)), \
                mock.patch.object(clock.os, "getgrouplist", return_value=[456]), \
                mock.patch.object(clock.os, "fdopen", return_value=os.fdopen(read_fd, "rb")), \
                mock.patch.object(clock.signal, "signal", side_effect=handlers.__setitem__), \
                mock.patch.object(clock, "A5Driver", return_value=self.driver), \
                mock.patch.object(clock.subprocess, "Popen") as start:
            def wait():
                handlers[signal.SIGTERM](signal.SIGTERM, None)
                return -signal.SIGTERM
            start.return_value.wait.side_effect = wait
            self.assertEqual(clock.launch("unused", "1500", "1,0", "tester", "HwHiAiUser"), 143)
            start.return_value.terminate.assert_called_once()
            opts = start.call_args.kwargs
            self.assertEqual((opts["user"], opts["group"]), (123, 456))
            self.assertEqual(set(opts["extra_groups"]), {456, 999})
            self.assertEqual(opts["env"], dict(TASK_DEVICE="1,0", NPU_LOCKED_DEVICE="0,1",
                                                TASK_FREQ_MHZ="1500", PYTHONPATH="from-client"))
            self.driver.adjust.assert_called_with(1)
            self.acl.aclFinalize.assert_called_once()

    def test_hal_abi(self):
        driver = object.__new__(clock.A5Driver)
        requests = []

        def setter(device, module, selector, buffer, size):
            cfg = c.cast(buffer, c.POINTER(clock.FrequencyConfig)).contents
            requests.append((device, module, selector, size, cfg.target, cfg.action, cfg.mhz))
            return 0

        driver.setter = setter
        driver.adjust(1, 1500)
        driver.adjust(1)
        self.assertEqual(requests, [(1, 12, 38, 36, 0, 2, 1500), (1, 12, 38, 36, 0, 3, 0)])
