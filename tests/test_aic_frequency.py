"""File-only queue tests and simulated device control. Never load the real HAL."""
import ctypes as c
import os
from pathlib import Path
import pwd
import shutil
import signal
import subprocess
import tempfile
import threading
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

    def test_per_user_policy(self):
        self.env.update(USER="wrong-user", LOGNAME="wrong-user")
        self.policy.write_text(f"1500,1550\nusers = test-user, {USER} # approved\n")
        self.cli("--freq", "1550", "--device", "0", "true")
        for row in ("users=wrong-user", "users="):
            self.policy.write_text(f"1500\n{row}\n")
            self.assertIn("无调频权限", self.cli("--list"))
            self.assertIn("无调频权限", self.cli("--freq", "1500", "--device", "0", "true", ok=False))
            self.cli("--device", "0", "true")
        for row in ("users=alice,", "users=alice\nusers=bob", "user=bob", "users=*"):
            self.policy.write_text(f"1500\n{row}\n")
            self.assertIn("配置异常", self.cli("--list"))
            self.cli("--freq", "1500", "--device", "0", "true", ok=False)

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
            clock.levels(self.policy, os.getuid(), USER)
        self.policy.chmod(0o644)
        with self.assertRaises(ValueError):
            clock.levels(self.policy, os.getuid() + 1, USER)
        link = self.root / "link"
        link.symlink_to(self.policy)
        with self.assertRaises(OSError):
            clock.levels(link, os.getuid(), USER)
        os.link(self.policy, self.root / "other")
        with self.assertRaises(ValueError):
            clock.levels(self.policy, os.getuid(), USER)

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
            read.assert_called_once_with(self.policy, 0, USER)
            driver.assert_not_called()


class QueueTests(QueueFixture):
    """Exercise the CLI, scheduler, lock, payload pipe and cleanup in a private queue."""

    def setUp(self):
        super().setUp()
        app = self.app = self.root / "private/app"
        app.mkdir(parents=True)
        shutil.copytree(REPO / "schedulers", app / "schedulers")
        for script in ("task-daemon.sh", "daemon_log.py", "npu_lock.sh", "monitor.py", "task_ids.py", "task_identity.py"):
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
    def adjust(d, f=None):
        print('adjust', d, f, flush=True)
        if f and os.path.isfile({str(self.root / 'crash')!r}):
            os.kill(os.getpid(), 9)
        if not f and os.path.isfile({str(self.root / 'fail')!r}):
            raise RuntimeError('failed restore')
    driver.adjust.side_effect = adjust
    scope['launch'].__globals__.update(A5Driver=lambda: driver,
        levels=lambda path, uid, user: scope['levels'](path, os.getuid(), user))
    os.geteuid = lambda: 0
try:
    sys.exit(scope['main'](*sys.argv[1:]))
except (ValueError, PermissionError, RuntimeError) as exc:
    print(exc)
    sys.exit(125)
""")
        self.policy = self.config.parent / "aic-frequencies.conf"
        self.policy.write_text("1500,1550")
        self.state.chmod(0o775)
        (self.state / "locks").chmod(0o1777)
        self.recovery = self.state / "locks/aic-frequency"
        self.env["TASK_FREQ_MHZ"] = "stale"

    def enqueue(self, freq, command):
        argv = ["bash", str(REPO / "task-submit.sh"), "--device", "auto"]
        if freq:
            argv.extend(["--freq", freq])
        return subprocess.check_output(argv + ["--env", "CLIENT_ONLY=ok", command],
                                       env=self.env, cwd=self.root, text=True).strip()

    def start_queue(self):
        self.daemon = self.spawn(["bash", str(self.app / "task-daemon.sh")])
        self.wait_for(lambda: (self.state / "task-daemon.pid").exists())

    def test_revocation_while_queued(self):
        task = self.enqueue("1500", "touch unexpected-start")
        self.policy.write_text("1500\nusers=\n")
        self.start_queue()
        self.assertEqual(self.done(task)["EXIT_CODE"], "125")
        self.assertIn("无调频权限", (self.logs / f"{task}.log").read_text())
        self.assertFalse((self.root / "unexpected-start").exists())
        self.assertFalse((self.recovery / ".aic-restore-0").exists())

    def test_ordinary_lock_refuses_unexpected_marker(self):
        self.recovery.mkdir()
        (self.recovery / ".aic-restore-0").touch()
        env = dict(self.env, TASKQUEUE_INSIDE="1", TASKQUEUE_LOCK_STATE_DIR=str(self.state),
                   NPU_LOCKED_DEVICE="")
        result = subprocess.run(["bash", str(self.app / "npu_lock.sh"), "0", "--timeout", "1", "--",
                                 "touch", "unexpected-start"], env=env, cwd=self.root,
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 125, result)
        self.assertIn("needs frequency recovery", result.stderr)
        self.assertFalse((self.root / "unexpected-start").exists())

    def test_crash_restart_and_recovery_with_policy_disabled(self):
        self.start_queue()
        marker = self.recovery / ".aic-restore-0"
        (self.root / "crash").touch()
        task = self.enqueue("1500", "touch unexpected-start")
        self.assertEqual(self.done(task)["EXIT_CODE"], "137")
        self.assertTrue(marker.is_file())
        self.daemon.terminate()
        self.daemon.wait(timeout=10)
        (self.root / "crash").unlink()
        self.policy.unlink()
        (self.root / "fail").touch()
        self.start_queue()
        self.assertTrue(marker.is_file())
        failed = self.enqueue("", "touch unexpected-start")
        self.assertEqual(self.done(failed)["EXIT_CODE"], "125")
        self.assertFalse((self.root / "unexpected-start").exists())
        self.assertTrue(marker.is_file())
        (self.root / "fail").unlink()
        task = self.enqueue("", 'test -z "${TASK_FREQ_MHZ+x}" && echo normal')
        self.assertEqual(self.done(task)["EXIT_CODE"], "0")
        log = (self.logs / f"{task}.log").read_text()
        self.assertLess(log.index("adjust 0 None"), log.index("normal"))
        self.assertFalse(marker.exists())

    def test_dispatch(self):
        stale = self.enqueue("1500", "touch unexpected-start")
        spoof = self.enqueue("1550", "touch unexpected-start")
        record = self.state / "pending" / spoof
        record.write_text(record.read_text().replace("SUBMIT_USER=" + USER, "SUBMIT_USER=wrong-user"))
        self.policy.write_text("1550")
        self.start_queue()
        self.assertEqual(self.done(stale)["EXIT_CODE"], "125")
        self.assertIn("unavailable", (self.logs / f"{stale}.log").read_text())
        self.assertEqual(self.done(spoof)["EXIT_CODE"], "126")
        self.assertFalse((self.root / "unexpected-start").exists())
        task = self.enqueue("1550", "echo worker $TASK_FREQ_MHZ $TASK_DEVICE $CLIENT_ONLY; exit 17")
        result = self.done(task)
        self.assertEqual((result["FREQ_MHZ"], result["EXIT_CODE"]), ("1550", "17"))
        log = (self.logs / f"{task}.log").read_text()
        self.assertLess(log.index("adjust 0 1550"), log.index("worker 1550 0 ok"))
        self.assertLess(log.index("worker 1550 0 ok"), log.index("adjust 0 None"))
        self.assertLess(log.index("adjust 0 None"), log.index("已释放设备"))
        normal = self.enqueue("", 'echo normal $TASK_DEVICE && test -z "${TASK_FREQ_MHZ+x}"')
        self.assertEqual(self.done(normal)["EXIT_CODE"], "0")
        self.assertNotIn("adjust", (self.logs / f"{normal}.log").read_text())


class ControlTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name)
        self.driver = mock.Mock()
        self.acl = self.driver.acl
        for name in ("aclInit", "aclrtSetDevice", "aclrtResetDevice", "aclFinalize"):
            getattr(self.acl, name).return_value = 0

    def test_rollback_on_second_card_failure(self):
        self.driver.adjust.side_effect = [None, RuntimeError("set failed"), None, None]
        workload = mock.Mock()
        with self.assertRaisesRegex(RuntimeError, "set failed"):
            clock.run_locked(self.driver, [3, 1], 1550, workload, self.state)
        workload.assert_not_called()
        self.driver.check_board.assert_has_calls([mock.call(3), mock.call(1)], any_order=True)
        calls = [call for call in self.driver.mock_calls if call[0] != "check_board"]
        self.assertEqual(calls, [
            mock.call.precheck(3, 1550), mock.call.precheck(1, 1550),
            mock.call.acl.aclInit(None),
            mock.call.acl.aclrtSetDevice(3), mock.call.adjust(3, 1550),
            mock.call.acl.aclrtSetDevice(1), mock.call.adjust(1, 1550),
            mock.call.adjust(1), mock.call.adjust(3),
            mock.call.acl.aclrtResetDevice(1), mock.call.acl.aclrtResetDevice(3),
            mock.call.acl.aclFinalize(),
        ])

    def test_restore_failure_still_releases_all_contexts(self):
        self.driver.adjust.side_effect = [None, None, RuntimeError("restore failed"),
                                          RuntimeError("restore failed"), None]
        with self.assertRaisesRegex(RuntimeError, "restore failed"):
            clock.run_locked(self.driver, [3, 1], 1500, lambda: 0, self.state)
        self.driver.adjust.assert_called_with(3)
        self.assertEqual(self.acl.aclrtResetDevice.call_count, 2)
        self.acl.aclFinalize.assert_called_once()

        self.assertTrue((self.state / ".aic-restore-1").exists())
        self.assertFalse((self.state / ".aic-restore-3").exists())

    def test_repair_only_marked_devices_before_workload(self):
        (self.state / ".aic-restore-3").touch()
        (self.state / ".aic-restore-4").touch()
        self.driver.adjust.side_effect = [RuntimeError("transient"), None]

        def work():
            self.acl.aclFinalize.assert_called_once()
            return 0

        self.assertEqual(clock.run_locked(self.driver, [3, 1], None, work, self.state), 0)
        self.assertEqual(self.driver.adjust.call_args_list, [mock.call(3), mock.call(3)])
        self.acl.aclrtSetDevice.assert_called_once_with(3)
        self.assertFalse((self.state / ".aic-restore-3").exists())
        self.assertTrue((self.state / ".aic-restore-4").exists())

    def test_parallel_board_checks_finish_before_acl(self):
        barrier = threading.Barrier(2, timeout=3)
        self.driver.check_board.side_effect = lambda _: barrier.wait()
        self.assertEqual(clock.run_locked(self.driver, [0, 1], 1500, lambda: 0, self.state), 0)
        self.assertFalse(list(self.state.iterdir()))
        self.driver.reset_mock()
        self.driver.check_board.side_effect = RuntimeError("unsupported")
        with self.assertRaisesRegex(RuntimeError, "unsupported"):
            clock.run_locked(self.driver, [0, 1], 1500, self.fail, self.state)
        self.acl.aclInit.assert_not_called()

    def test_cancel_during_second_context_does_not_apply_another_clock(self):
        def cancelled():
            return signal.SIGTERM if self.acl.aclrtSetDevice.call_count == 2 else 0

        result = clock.run_locked(self.driver, [0, 1], 1500, self.fail, self.state, cancelled)
        self.assertEqual(result, 143)
        self.assertEqual(self.driver.adjust.call_args_list, [mock.call(0, 1500), mock.call(0)])
        self.assertEqual(self.acl.aclrtResetDevice.call_count, 2)
        self.assertFalse(list(self.state.iterdir()))

    def test_restore_precedes_explicit_request_and_unsafe_markers_are_rejected(self):
        marker = self.state / ".aic-restore-1"
        marker.touch()
        self.assertEqual(clock.run_locked(self.driver, [1], 1550, lambda: 0, self.state), 0)
        self.assertEqual(self.driver.adjust.call_args_list,
                         [mock.call(1), mock.call(1, 1550), mock.call(1)])
        self.assertFalse(marker.exists())
        marker.symlink_to(self.state / "missing")
        self.driver.reset_mock()
        with self.assertRaisesRegex(ValueError, "unsafe frequency recovery marker"):
            clock.run_locked(self.driver, [1], None, self.fail, self.state)
        self.acl.aclInit.assert_not_called()

    def test_workload_failure_or_exception(self):
        def work():
            self.driver.adjust.assert_called_with(0, 1500)
            self.acl.aclrtResetDevice.assert_not_called()
            return 17

        self.assertEqual(clock.run_locked(self.driver, [0], 1500, work, self.state), 17)
        self.driver.adjust.assert_called_with(0)
        with self.assertRaises(InterruptedError):
            clock.run_locked(self.driver, [0], 1500, mock.Mock(side_effect=InterruptedError), self.state)
        self.assertEqual(self.acl.aclFinalize.call_count, 2)

    def test_recovery_directory_on_shared_install(self):
        self.state.chmod(0o775)
        locks = self.state / "locks"
        locks.mkdir()
        locks.chmod(0o777)
        with self.assertRaisesRegex(ValueError, "unsafe frequency lock"):
            clock.recovery_dir(self.state)
        locks.chmod(0o1777)
        directory = clock.recovery_dir(self.state)
        self.assertEqual(directory, locks / "aic-frequency")
        self.assertEqual(directory.stat().st_mode & 0o022, 0)
        directory.chmod(0o775)
        with self.assertRaisesRegex(ValueError, "unsafe frequency recovery"):
            clock.recovery_dir(self.state)
        directory.rmdir()
        directory.symlink_to(self.state)
        with self.assertRaisesRegex(ValueError, "unsafe frequency recovery"):
            clock.recovery_dir(self.state)

    def test_drop_privileges_and_cancel(self):
        (self.state / "locks").mkdir()
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"exec test\0TASK_DEVICE=9\0TASK_FREQ_MHZ=9\0PYTHONPATH=from-client\0")
        os.close(write_fd)
        handlers = {}
        account = mock.Mock(pw_uid=123, pw_gid=456)
        with mock.patch.dict(os.environ, NPU_LOCKED_DEVICE="0,1", TASKQUEUE_LOCK_STATE_DIR=str(self.state)), \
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
