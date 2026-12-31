"""CLI failures in private queues. No host service, device or sudo required."""

import errno
import fcntl
import os
import pwd
import shutil
import subprocess
import unittest
from unittest import mock

from queue_paths import SRC
import queue_errors
import submit_limits
from test_ci_lifecycle import QueueFixture


JOB = "task_20261101_120000_1"
SUBMIT = ("--no-device", "--env", "TEST_TOKEN=private-value", "echo private-command")


class QueueErrors(QueueFixture):
    def setUp(self):
        super().setUp()
        self.cli = SRC / "task-submit.sh"
        self.lock = self.state / "locks/update-reservation.lock"
        self.pending = self.state / "pending"
        self.policy = self.config.with_name("submit-limits.toml")
        self.env["LC_ALL"] = "C.UTF-8"

    def fail_cli(self, *args, code=1):
        result = subprocess.run(["bash", self.cli, *args], cwd=self.root, env=self.env,
                                capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(result.stdout, "")
        for text in ("private-command", "private-value", "Traceback"):
            self.assertNotIn(text, result.stderr)
        return result.stderr

    def shim(self, name, body):
        path = self.root / "bin" / name
        path.write_text("#!/bin/bash\n" + body + "\n")
        path.chmod(0o755)

    def test_bad_device_is_rejected_before_publication(self):
        for device in ("autp", "0,,1", "01", "0,0", "auto:0", "1,", "-1"):
            with self.subTest(device=device):
                self.assertIn("--device", self.fail_cli("--device", device, "true"))
        self.assertFalse(any(self.pending.iterdir()))

    def test_ambiguous_commands_and_bad_deadlines_are_not_published(self):
        for args in (
            ("true", "false"), ("--run", "true\nexit 23"), ("echo hello\rbye",),
            ("--timeout", "junk", "true"), ("--timeout", "-1", "true"),
            ("--timeout", "18446744073709551616", "true"), ("--max-time", "2m", "true"),
        ):
            with self.subTest(args=args):
                self.fail_cli(*args)
        self.assertFalse(any(self.pending.iterdir()))

    def test_lock_parser_never_hangs_or_enters_a_shell_on_missing_arguments(self):
        for args in (("--timeout",), ("-t",), ("-c",), ("--",), ("-t", "bad", "--", "true")):
            with self.subTest(args=args):
                proc = subprocess.run(
                    ["bash", SRC / "npu_lock.sh", "0", *args], cwd=self.root,
                    env=dict(self.env, TASKQUEUE_LOCK_STATE_DIR=str(self.state)),
                    stdin=subprocess.DEVNULL, capture_output=True, timeout=1,
                )
                self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(any((self.state / "locks").glob("npu_device*")))

    def test_lock_ids_have_one_spelling_per_device(self):
        for device in ("01", "1,", "0,01", "1,,2", "1\n2"):
            with self.subTest(device=device):
                proc = subprocess.run(
                    ["bash", SRC / "npu_lock.sh", device, "--", "true"], cwd=self.root,
                    env=dict(self.env, TASKQUEUE_LOCK_STATE_DIR=str(self.state)),
                    capture_output=True, timeout=2,
                )
                self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(any((self.state / "locks").glob("npu_device*")))

    def test_env_file_preserves_last_line_and_strips_crlf(self):
        path = self.root / "test.env"
        path.write_bytes(b'export QUEUE_ITEM="a=b"\r\nQUEUE_LAST=last')
        task = subprocess.check_output(
            ["bash", self.cli, "--env-file", path, "true"], env=self.env,
            cwd=self.root, timeout=5, text=True,
        ).strip()
        entries = (self.pending / (task + ".env")).read_bytes().split(b"\0")
        self.assertEqual(entries[-3:], [b"QUEUE_ITEM=a=b", b"QUEUE_LAST=last", b""])

    def test_old_invalid_request_is_rejected_without_execution(self):
        (self.pending / JOB).write_text("DEVICE=autp\nCOMMAND=touch ran\n")
        self.start_daemon()
        result = self.done(JOB)
        self.assertEqual(result["ACCOUNTING_STATE"], "not_started")
        self.assertEqual(result["EXIT_CODE"], "126")
        self.assertFalse((self.root / "ran").exists())

    def test_device_validation_covers_sequence_and_integer_overflow(self):
        too_many = "18446744073709551617"  # signed Bash arithmetic wraps this to 1
        self.fail_cli("--device", "auto:" + too_many, "true")
        self.fail_cli("--device-num", too_many, "true")
        (self.root / "task-submit.conf").write_text("DEVICE_SEQ_1=01\n")
        self.assertIn("DEVICE_SEQ_1", self.fail_cli("--device", "auto", "true"))
        self.assertFalse(any(self.pending.iterdir()))
        (self.pending / JOB).write_text(f"DEVICE=auto:{too_many}\nCOMMAND=touch ran\n")
        self.start_daemon()
        result = self.done(JOB)
        self.assertEqual(result["ACCOUNTING_STATE"], "not_started")
        self.assertEqual(result["EXIT_CODE"], "126")
        self.assertFalse((self.root / "ran").exists())

    def test_distinct_causes_preserve_original_error(self):
        for code, hint in ((errno.EROFS, "只读"), (errno.EPERM, "访问被拒绝"),
                           (errno.EACCES, "文件属主"), (errno.ENOSPC, "inode"),
                           (errno.EDQUOT, "配额"), (errno.EIO, "管理员"),
                           (errno.ENOTDIR, "STATE_DIR"), (errno.ELOOP, "路径")):
            with self.subTest(code=code):
                exc = OSError(code, os.strerror(code), str(self.lock))
                message = queue_errors.describe("无法提交", exc)
                self.assertIn(str(exc), message)
                self.assertIn(hint, message)
                if code != errno.EROFS:
                    self.assertNotIn("只读", message)

    def test_shell_diagnostics_never_write_to_probe(self):
        with mock.patch("queue_errors.os.statvfs") as statvfs:
            fs = statvfs.return_value
            fs.f_flag = os.ST_RDONLY
            self.assertIn("普通终端", queue_errors.write_hint(str(self.lock)))
            fs.f_flag = 0
            fs.f_blocks, fs.f_files = 100, 100
            for fs.f_bavail, fs.f_favail in ((0, 50), (50, 0)):
                self.assertIn("inode", queue_errors.write_hint(str(self.lock)))
            fs.f_bavail = fs.f_favail = 50
            self.assertNotIn("只读", queue_errors.write_hint(str(self.lock)))
        self.assertFalse(self.lock.exists())

    def test_missing_locks_directory_and_invalid_lock_type(self):
        self.lock.parent.rmdir()
        for case in ("missing", "directory"):
            if case == "directory":
                self.lock.mkdir(parents=True)
            err = self.fail_cli(*SUBMIT)
            self.assertIn("无法打开更新协调锁", err)
            self.assertIn(str(self.lock), err)
            self.assertIn("STATE_DIR", err)
            self.assertNotIn("正在等待", err)
            self.assertFalse(any(self.pending.iterdir()))

    @unittest.skipIf(os.getuid() == 0, "root bypasses file mode checks")
    def test_permission_denied_is_not_lock_contention(self):
        self.lock.touch(mode=0o400)
        err = self.fail_cli(*SUBMIT)
        self.assertIn("Permission denied", err)
        self.assertIn("文件属主", err)
        self.assertIn(f"UID {os.getuid()}", err)
        self.assertIn("0400", err)
        self.assertNotIn("只读", err)
        self.assertNotIn("正在等待", err)

    def test_per_user_lock_failure_identifies_directory(self):
        error = OSError(errno.ENOLCK, os.strerror(errno.ENOLCK))
        with mock.patch("submit_limits.fcntl.flock", side_effect=error), self.assertRaises(OSError) as result:
            with submit_limits.user_lock(self.state, os.getuid()):
                self.fail("proceeded without a lock")
        self.assertEqual(result.exception.filename, str(self.lock.parent / f"submit-{os.getuid()}"))
        self.assertIn("锁支持", queue_errors.hint(result.exception.errno))

    def test_exclusive_lock_waits_then_publishes_once(self):
        with self.lock.open("w") as holder:
            fcntl.flock(holder, fcntl.LOCK_EX)
            with (self.root / "error").open("w") as err:
                client = subprocess.Popen(["bash", self.cli, *SUBMIT], cwd=self.root, env=self.env,
                                          stdout=subprocess.PIPE, stderr=err, text=True)
                self.processes.append(client)
                self.wait_for(lambda: "自动继续" in (self.root / "error").read_text(), timeout=5)
                self.assertIsNone(client.poll())
                self.assertFalse(any(self.pending.iterdir()))
                fcntl.flock(holder, fcntl.LOCK_UN)
                out, _ = client.communicate(timeout=5)
        self.assertEqual(client.returncode, 0)
        self.assertEqual((self.root / "error").read_text().count("正在等待更新协调锁"), 1)
        job = out.strip()
        self.assertEqual({p.name for p in self.pending.iterdir()}, {job, job + ".env"})

    def test_flock_failure_is_not_a_wait_or_open_error(self):
        self.shim("flock", "echo 'No locks available' >&2; exit 71")
        err = self.fail_cli(*SUBMIT)
        self.assertIn("No locks available", err)
        self.assertIn("无法获取更新协调锁", err)
        self.assertNotIn("正在等待", err)
        self.assertNotIn("无法打开", err)

    def test_missing_pending(self):
        self.pending.rmdir()
        err = self.fail_cli(*SUBMIT)
        self.assertIn("无法写入任务文件", err)
        self.assertIn(str(self.pending), err)
        self.assertNotIn("无法打开更新协调锁", err)

    def test_partial_environment_is_never_published_or_charged(self):
        self.policy.write_text("[default]\nenabled = true\n")
        self.shim("env", r"printf 'PARTIAL=private-value\0'; exit 1")
        err = self.fail_cli(*SUBMIT)
        self.assertIn("无法保存环境快照", err)
        self.assertNotIn("限流", err)
        self.assertFalse(any(self.pending.iterdir()))
        self.assertFalse(list(self.lock.parent.glob("submit-*")))

    def test_failure_never_removes_a_preexisting_environment(self):
        self.shim("chmod", r'''
snapshot=${2%.task.tmp}.env.tmp
printf 'keep' > "$snapshot"
exit "$CHMOD_RESULT"
''')
        for result in ("1", "0"):
            self.env["CHMOD_RESULT"] = result
            self.fail_cli(*SUBMIT)
            snapshot, = self.pending.iterdir()
            self.assertTrue(snapshot.name.endswith(".env.tmp"))
            self.assertEqual(snapshot.read_text(), "keep")
            snapshot.unlink()

    def test_permission_and_publication_failure_cleanup(self):
        for name, code, message in (("chmod", "exit 1", "任务文件权限"),
                                    ("mv", "exit 1", "发布环境快照"),
                                    ("mv", '[[ "$1" == *.env.tmp ]] && exec /bin/mv "$@"; exit 1',
                                     "发布任务文件")):
            self.shim(name, code)
            self.assertIn(message, self.fail_cli(*SUBMIT))
            self.assertFalse(any(self.pending.iterdir()))
            (self.root / "bin" / name).unlink()

    def test_broken_policy_rejection_and_io_are_distinct(self):
        self.policy.write_text("[default]\nenabled = garbage\n")
        self.assertIn("配置无效", self.fail_cli(*SUBMIT))
        self.policy.write_text("[default]\nenabled = true\nmax_pending = -1\n")
        err = self.fail_cli(*SUBMIT, code=75)
        self.assertIn("当前账号禁止提交", err)
        self.assertNotIn("权限", err)
        self.policy.write_text("[default]\nenabled = true\n")
        user_dir = self.lock.parent / f"submit-{os.getuid()}"
        user_dir.touch()
        err = self.fail_cli(*SUBMIT)
        self.assertIn("无法访问用户限流状态", err)
        self.assertIn(str(user_dir), err)
        self.assertNotIn("提交被限流", err)
        self.assertFalse(any(self.pending.iterdir()))

    def install_client(self):
        self.cli = self.root / "app/task-submit"
        self.cli.parent.mkdir()
        shutil.copyfile(SRC / "task-submit.sh", self.cli)
        schedulers = self.cli.parent / "schedulers"
        schedulers.mkdir()
        shutil.copy(SRC / "schedulers/_task_ids.sh", schedulers)

    def test_missing_id_helper_reports_incomplete_installation(self):
        self.install_client()
        (self.cli.parent / "schedulers/_task_ids.sh").unlink()
        self.assertIn("_task_ids.sh", self.fail_cli(*SUBMIT))
        self.assertFalse(any(self.pending.iterdir()))

    def test_missing_client_component_reports_installation_and_log(self):
        self.install_client()
        self.policy.touch()
        err = self.fail_cli(*SUBMIT)
        self.assertIn("submit_limits.py", err)
        self.assertIn(str(self.logs / "auto-update.log"), err)
        self.assertIn("--version", err)
        self.assertFalse(any(self.pending.iterdir()))
        shutil.copy(SRC / "submit_limits.py", self.cli.parent)
        self.assertIn("staging_store.py", self.fail_cli(*SUBMIT))
        shutil.copy(SRC / "staging_store.py", self.cli.parent)
        self.assertIn("task_ids.py", self.fail_cli(*SUBMIT))
        self.assertFalse(any(self.pending.iterdir()))

    def test_missing_snapshot_during_policy_publish_is_not_a_policy_error(self):
        self.policy.touch()
        result = subprocess.run(["python3", "-I", "-B", SRC / "submit_limits.py", "submit",
                                 self.policy, self.state, JOB], env=self.env, cwd=self.root,
                                text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn("无法发布环境快照", result.stderr)
        self.assertIn(".env.tmp", result.stderr)
        self.assertNotIn("提交限流配置", result.stderr)

    def test_incomplete_upgrade_preserves_original_io_error(self):
        self.install_client()
        for module in ("submit_limits.py", "staging.py", "staging_store.py", "task_ids.py", "task_identity.py"):
            shutil.copy(SRC / module, self.cli.parent)
        self.policy.write_text("[default]\nenabled = true\n")
        user_dir = self.lock.parent / f"submit-{os.getuid()}"
        user_dir.touch()
        err = self.fail_cli(*SUBMIT)
        self.assertIn(str(user_dir), err)
        self.assertIn("queue_errors.py", err)
        self.assertFalse(any(self.pending.iterdir()))
        (self.pending / ("stage_" + JOB)).write_text(
            "SUBMIT_USER=test\nMEMORY=1KiB\nSTAGE_SUBMITTED=0\nPREPARE=x\nCOMMAND=x\n")
        (self.state / "kill").rmdir()
        err = self.fail_cli("--kill", JOB)
        self.assertIn(str(self.state / "kill" / ("stage_" + JOB)), err)
        self.assertIn("queue_errors.py", err)

    def test_missing_custom_config_names_the_requested_file(self):
        self.install_client()
        self.config.unlink()
        err = self.fail_cli(*SUBMIT)
        self.assertIn(str(self.config), err)
        self.assertIn("TASKQUEUE_CONF", err)

    def test_service_retry_is_reported_after_queue_timeout(self):
        self.install_client()
        (self.cli.parent / ".pto-task-activation-retry").touch()
        (self.pending / JOB).touch()
        err = self.fail_cli("--timeout", "1", "--wait", JOB)
        self.assertIn("已取消仍在排队的任务", err)
        self.assertIn("pto-task.service", err)
        self.assertIn(str(self.logs / "auto-update.log"), err)
        self.assertFalse((self.pending / JOB).exists())

    def test_missing_logs_and_malformed_results(self):
        self.assertIn("--status", self.fail_cli("--log", JOB))
        (self.pending / JOB).touch()
        self.assertIn("尚未生成日志", self.fail_cli("--log", JOB))
        (self.pending / JOB).unlink()
        for record in ("COMMAND=private-command\n", "EXIT_CODE=private-value\n",
                       "EXIT_CODE=256\n", "EXIT_CODE=0=\n", "EXIT_CODE=0\nEXIT_CODE=17\n"):
            (self.state / "done" / JOB).write_text(record)
            err = self.fail_cli("--status", JOB)
            self.assertIn("EXIT_CODE", err)
            self.assertIn(str(self.logs / "taskqueue.log"), err)
            self.assertIn("EXIT_CODE", self.fail_cli("--wait", JOB))

    @unittest.skipIf(os.getuid() == 0, "root bypasses file mode checks")
    def test_unreadable_log_is_not_reported_as_missing(self):
        log = self.logs / (JOB + ".log")
        log.touch(mode=0)
        err = self.fail_cli("--log", JOB)
        self.assertIn("权限", err)
        self.assertIn(str(log), err)
        self.assertNotIn("日志不存在", err)

    def test_incomplete_list_warns_on_stderr(self):
        self.pending.rmdir()
        result = subprocess.run(["bash", self.cli, "--list"], cwd=self.root, env=self.env,
                                capture_output=True, text=True, timeout=8)
        self.assertIn("任务列表可能不完整", result.stderr)
        self.assertIn(str(self.pending), result.stderr)
        self.assertNotIn("警告", result.stdout)

    def test_kill_denied_keeps_task_and_names_marker(self):
        record = self.state / "running" / JOB
        record.touch()
        (self.state / "kill").rmdir()
        err = self.fail_cli("--kill", JOB)
        self.assertIn("No such file or directory", err)
        self.assertIn(str(self.state / "kill" / JOB), err)
        self.assertIn("可能仍在执行", err)
        self.assertTrue(record.exists())

    def test_staged_cancel_and_kill_name_their_markers(self):
        (self.pending / ("stage_" + JOB)).write_text(
            f"SUBMIT_USER={pwd.getpwuid(os.getuid()).pw_name}\nMEMORY=1KiB\n"
            "STAGE_SUBMITTED=0\nPREPARE=private-command\nCOMMAND=private-command\n")
        (self.state / "kill").rmdir()
        for operation, prefix in (("--cancel", "cancel_"), ("--kill", "stage_")):
            err = self.fail_cli(operation, JOB)
            self.assertIn("无法写入取消请求", err)
            self.assertIn(str(self.state / "kill" / (prefix + JOB)), err)

    def test_cancel_does_not_report_a_missing_task_on_cleanup_failure(self):
        (self.pending / JOB).touch()
        (self.pending / (JOB + ".env")).mkdir()
        err = self.fail_cli("--cancel", JOB)
        self.assertIn("已移除排队任务", err)
        self.assertNotIn("任务不存在", err)

    def test_maintenance_is_not_an_update_error(self):
        (self.state / "maintenance").write_text("driver maintenance\n")
        err = self.fail_cli(*SUBMIT)
        self.assertIn("driver maintenance", err)
        self.assertIn("--maintenance status", err)
        self.assertNotIn("更新协调锁", err)

    def test_admin_writes_do_not_assume_sudo_will_fix_a_bad_path(self):
        for name, args in (("maintenance", ("--maintenance", "on")),
                           ("available_devices", ("--devices", "0"))):
            path = self.state / name
            path.mkdir()
            err = self.fail_cli(*args)
            self.assertIn(str(path), err)
            self.assertIn("类型", err)
            self.assertNotIn("sudo", err)

    def test_device_file_write_still_notifies_daemon_on_chmod_failure(self):
        # A private signal receiver stands in for the scheduler.
        listener = self.spawn(["python3", "-c", """
import signal
from pathlib import Path
signal.signal(signal.SIGHUP, lambda *_: Path("notified").touch())
Path("listening").touch()
signal.pause()
"""])
        self.wait_for(lambda: (self.root / "listening").exists())
        (self.state / "task-daemon.pid").write_text(str(listener.pid))
        self.shim("chmod", "exit 1")
        result = subprocess.run(["bash", self.cli, "--devices", "0"], cwd=self.root,
                                env=self.env, capture_output=True, text=True, timeout=5)
        self.assertEqual((self.state / "available_devices").read_text().strip(), "0")
        self.assertIn("无法设置读取权限", result.stderr)
        self.assertEqual(result.returncode, 1)
        self.assertIn("已通知", result.stdout)
        self.wait_for(lambda: (self.root / "notified").exists())
