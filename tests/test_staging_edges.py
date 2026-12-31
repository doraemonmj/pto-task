"""Fault injection and boundary tests in private queues, with no hardware access."""

import contextlib
import errno
import fcntl
import io
import mmap
import os
from pathlib import Path
import pwd
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import queue_paths  # Make the checkout modules importable.
from test_staging import StagingFixture
import task_staging as sdk
from staging import memory_budget, memory_summary
from staging_store import size
from staging_worker import identity


class MemoryBudgetTests(unittest.TestCase):
    def test_auto_scales_and_caps_without_changing_explicit_values(self):
        for total, expected in [(64, 8), (2048, 256), (4096, 256)]:
            values = {"SC_PHYS_PAGES": total << 18, "SC_PAGE_SIZE": 4096}
            with mock.patch("os.sysconf", side_effect=values.__getitem__):
                self.assertEqual(memory_budget("auto"), expected << 30)
        self.assertEqual(memory_budget("0"), 0)
        self.assertEqual(memory_budget("512GiB"), 512 << 30)
        with self.assertRaises(ValueError):
            size("auto")

    def test_available_memory_refreshes_without_changing_reservations(self):
        snapshots = [
            io.StringIO(f"MemFree: 1024 kB\nMemAvailable:   {available} kB\n")
            for available in (768 << 20, 1536, 0)
        ]
        with mock.patch("staging.open", side_effect=snapshots) as open_meminfo:
            for available in ("768 GiB", "1.5 MiB", "0 B"):
                self.assertEqual(
                    memory_summary("256GiB", 64 << 30).split("\t"),
                    ["256 GiB", "64 GiB", "192 GiB", available],
                )
            self.assertEqual([call.args[0] for call in open_meminfo.call_args_list], ["/proc/meminfo"] * 3)

    def test_unavailable_meminfo_preserves_budget_and_reservations(self):
        failures = {
            "unreadable": PermissionError(),
            "missing": io.StringIO("MemFree: 1024 kB\n"),
            "empty": io.StringIO("MemAvailable:\n"),
            "invalid": io.StringIO("MemAvailable: bad kB\n"),
        }
        for case, result in failures.items():
            with self.subTest(case=case), mock.patch("staging.open", side_effect=[result]):
                self.assertEqual(
                    memory_summary("512GiB", 64 << 20).split("\t"),
                    ["512 GiB", "64 MiB", "511.94 GiB", "未知"],
                )


class StorageEdges(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.share = self.root / "share"
        self.share.mkdir()
        (self.root / "readers").touch()
        self.page = mmap.PAGESIZE
        env = mock.patch.dict(
            os.environ,
            TASK_STAGE_DIR=str(self.share),
            TASK_STAGE_ROLE="prepare",
            TASK_STAGE_BYTES=str(self.page * 2),
        )
        env.start()
        self.addCleanup(env.stop)
        self.assertEqual(sdk._allocated, 0)

    def tearDown(self):
        self.assertEqual(sdk._allocated, 0)

    def test_page_rounding_and_aliases(self):
        with sdk.shared_buffer(1) as (_, a), sdk.shared_buffer(self.page) as (_, b):
            sdk.validate({"buffers": {"a": a, "alias": a}}, self.page)
            sdk.validate({"buffers": {"a": a, "b": b}}, self.page * 2)
            with self.assertRaises(ValueError):
                sdk.validate({"buffers": {"a": a, "b": b}}, self.page * 2 - 1)
            with self.assertRaises(MemoryError):
                with sdk.shared_buffer(1):
                    self.fail("third page allocated")
        with sdk.shared_buffer(self.page + 1):
            self.assertEqual(sdk._allocated, self.page * 2)

    def test_invalid_sizes(self):
        for value in (True, False, 0, -1, 1.2, "1", None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                with sdk.shared_buffer(value):
                    self.fail("invalid size was accepted")
        for text in ("0", "-1", "2.5G", "1GBx", "1 MB", "GiB", "1e9", " 8", "1GiB "):
            with self.subTest(text=text), self.assertRaises(ValueError):
                size(text)
        for unit, power in (("B", 0), ("KiB", 1), ("mb", 2), ("G", 3), ("tib", 4)):
            self.assertEqual(size("3" + unit), 3 * 1024**power)

    def test_late_allocation_failure_rollback(self):
        os.environ["TASK_STAGE_BYTES"] = str(self.page * 33)
        before = len(os.listdir("/proc/self/fd"))
        with self.assertRaises(OSError) as exc, contextlib.ExitStack() as stack:
            for _ in range(32):
                stack.enter_context(sdk.shared_buffer(1))
            with mock.patch("os.posix_fallocate", side_effect=OSError(errno.ENOSPC, "out of space")):
                stack.enter_context(sdk.shared_buffer(1))
        self.assertEqual(exc.exception.errno, errno.ENOSPC)
        self.assertEqual(len(os.listdir("/proc/self/fd")), before)
        with sdk.shared_buffer(33 * self.page):
            pass

    def test_simultaneous_allocators(self):
        barrier = threading.Barrier(9, timeout=5)
        outcomes = []

        def allocate():
            try:
                with sdk.shared_buffer(1):
                    outcomes.append("ok")
                    barrier.wait()
            except MemoryError:
                outcomes.append("full")
                barrier.wait()

        threads = [threading.Thread(target=allocate) for _ in range(8)]
        for t in threads:
            t.start()
        barrier.wait()
        for t in threads:
            t.join(timeout=5)
        self.assertEqual(sorted(outcomes), ["full"] * 6 + ["ok"] * 2)

    def test_read_only_seal_cannot_be_declared_writable(self):
        source = self.root / "weights"
        source.write_bytes(b"original")
        with sdk.stage_file(source) as entry:
            with self.assertRaises(PermissionError):
                with open(entry["path"], "r+b", buffering=0) as handle:
                    handle.write(b"x")
            with self.assertRaises(ValueError):
                sdk.validate({"buffers": {"x": dict(entry, writable=True)}}, self.page)
        self.assertEqual(source.read_bytes(), b"original")

    def test_reject_non_string_buffer_names(self):
        with sdk.shared_buffer(4) as (_, entry):
            with self.assertRaises(ValueError):
                sdk.validate({"buffers": {1: entry, "1": entry}}, self.page)

    def test_reused_fd_and_missing_source(self):
        with sdk.shared_buffer(4) as (_, old):
            pass
        with sdk.shared_buffer(4) as (_, new):
            self.assertNotEqual(old["inode"], new["inode"])
            with self.assertRaises((ValueError, FileNotFoundError)):
                sdk.validate({"buffers": {"old": old}}, self.page)
        with self.assertRaises(FileNotFoundError):
            with sdk.stage_file(self.root / "absent"):
                pass
        empty = self.root / "empty"
        empty.touch()
        with self.assertRaises(ValueError):
            with sdk.stage_file(empty):
                pass

    def test_exported_view_keeps_lease(self):
        with sdk.shared_buffer(32) as (_, entry):
            os.environ["TASK_STAGE_ROLE"] = "device"
            mapping = sdk.attach(entry)
            view = memoryview(mapping)
            with self.assertRaises(BufferError):
                mapping.close()
            with (self.root / "readers").open("rb") as guard:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                view.release()
                mapping.close()
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (self.root / "release").touch()
            with self.assertRaises(RuntimeError):
                sdk.attach(entry)

    def test_fifo_input_rejected_without_waiting_for_writer(self):
        fifo = self.root / "pipe"
        os.mkfifo(fifo)
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-c",
                "import sys, task_staging as j\ntry:\n with j.stage_file(sys.argv[1]): pass\nexcept ValueError: sys.exit(17)",
                str(fifo),
            ],
            cwd=Path(sdk.__file__).parent,
            timeout=2,
        )
        self.assertEqual(result.returncode, 17)

    def test_oversized_manifest_never_published(self):
        with sdk.shared_buffer(1) as (_, entry):
            with self.assertRaises(ValueError):
                sdk.ready_and_wait({"buffers": {"w": entry}, "layout": "x" * 1048576})
        self.assertFalse(list(self.share.iterdir()))


class QueueEdges(StagingFixture):
    def test_running_job_counts_through_live_limit_changes(self):
        policy = self.config.parent / "submit-limits.toml"
        base = "[default]\nenabled=true\nmax_pending=1\nmax_submits_per_minute=0\n"
        policy.write_text(base)
        self.start_daemon()
        task = self.call("--no-device", "touch started; while [ ! -e finish ]; do sleep .05; done; exit 7")
        self.wait_for(lambda: (self.root / "started").exists())
        self.call("--no-device", "true", code=75)
        policy.write_text(base + "include_running=false\n")
        waiting = self.call("--no-device", "true")
        self.call("--cancel", waiting)
        policy.write_text(base + "include_running=true\n")
        self.call("--no-device", "true", code=75)
        (self.root / "finish").touch()
        self.assertEqual(self.done(task)["EXIT_CODE"], "7")
        self.call("--no-device", "--run", "true")

    def test_daemon_checks_pending_owner_and_honors_hot_exemption(self):
        # Simulate an older submitter that published before a policy change.
        plain = self.call("--no-device", "touch unexpected")
        pending = self.state / "pending" / plain
        pending.write_text(pending.read_text().replace(f"SUBMIT_USER={pwd.getpwuid(os.getuid()).pw_name}",
                                                       "SUBMIT_USER=exempt"))
        staged = self.call(*self.args("denied"))
        policy = self.config.parent / "submit-limits.toml"
        deny = "[default]\nenabled=true\nmax_submits_per_minute=-1\n[users.exempt]\nenabled=false\n"
        policy.write_text(deny)
        self.start_daemon()
        self.assertEqual(self.done(plain)["EXIT_CODE"], "75")
        self.assertIn("禁止提交", self.call("--log", plain))
        self.assertFalse((self.root / "unexpected").exists())
        result = self.wait_phase(staged, "DONE")
        self.assertEqual((result["reason"], result["code"]), ("submission_denied", 75))
        self.assertFalse((self.root / "prepared-denied").exists())
        self.assertFalse(list((self.state / "running").glob("[0-9]???????????")))
        self.assertFalse(list((self.state / "pending").glob("*")))
        policy.write_text(deny + f'[users."{pwd.getpwuid(os.getuid()).pw_name}"]\nmax_submits_per_minute=2\n')
        self.call("--no-device", "--run", "true")
        self.call(*self.args("allowed", "--run"))

    def test_hot_deny_releases_preparation_but_preserves_running_child(self):
        hold = self.root / "hold-running"
        hold.touch()
        self.start_daemon()
        running = self.call(*self.args("running"))
        self.wait_for(lambda: (self.root / "running-running").exists())
        queued = self.call(*self.args("waiting"))
        self.wait_phase(queued, "HOLDING")
        (self.config.parent / "submit-limits.toml").write_text("[default]\nenabled=true\nmax_pending=-1\n")
        rejected = self.wait_phase(queued, "DONE")
        self.assertEqual((rejected["reason"], rejected["code"]), ("submission_denied", 75))
        self.assertFalse((self.stage / "jobs" / queued).exists())
        self.assertFalse((self.root / "running-waiting").exists())
        self.assertIn("已预约：8 KiB", self.call("--list"))
        hold.unlink()
        self.assertEqual(self.wait_phase(running, "DONE")["code"], 0)
        self.assertIn("已预约：0 B", self.call("--list"))

    def test_missing_budget_defaults_to_auto(self):
        self.config.write_text(self.config.read_text().replace("MEMORY_BUDGET=16KiB\n", ""))
        self.env["MEMORY_BUDGET"] = "0"
        self.start_daemon()
        listing = self.call("--list")
        self.assertRegex(listing, r"内存预算：.+（自动）")
        self.assertIn("已预约：0 B", listing)
        self.assertIn("系统可用：", listing)
        self.call(*self.args("default", "--run"))
        self.call(*self.args("over", "--memory", "257GiB"), code=1)
        self.call(*self.args("invalid", "--memory", "auto"), code=1)

    def test_explicit_disable_and_reload_default(self):
        base = self.config.read_text().replace("MEMORY_BUDGET=16KiB\n", "")
        self.config.write_text(base + "MEMORY_BUDGET=0\n")
        self.env["MEMORY_BUDGET"] = "auto"
        self.start_daemon()
        self.assertIn("  父子任务 │ 关闭", self.call("--list").splitlines())
        self.call(*self.args("disabled"), code=1)
        self.assertFalse(list((self.state / "pending").glob("stage_*")))
        self.call("--no-device", "--run", "true")
        self.config.write_text(base)
        self.daemon.send_signal(signal.SIGHUP)
        self.wait_for(lambda: "config reloaded" in (self.logs / "taskqueue.log").read_text())
        self.call(*self.args("reenabled", "--run"))

    def test_reload_cleanup_grace(self):
        self.start_daemon()
        base = self.config.read_text()
        log = self.logs / "taskqueue.log"
        self.wait_for(log.exists)
        for setting, expected in [("12", 12), ("invalid", 12), ("0", 12), (None, 30)]:
            before = log.read_text()
            self.config.write_text(base + (f"PREPARE_CLEANUP_GRACE={setting}\n" if setting else ""))
            self.daemon.send_signal(signal.SIGHUP)
            self.wait_for(lambda: "config reloaded:" in log.read_text()[len(before) :])
            update = log.read_text()[len(before) :]
            self.assertIn(f"prepare_cleanup_grace={expected}", update)
            self.assertIn("kill_grace=1 ", update)

    def test_auto_at_startup_and_after_hot_reload(self):
        self.config.write_text(self.config.read_text().replace("MEMORY_BUDGET=16KiB", "MEMORY_BUDGET=auto"))
        self.start_daemon()
        self.call(*self.args("auto", "--run"))
        self.daemon.send_signal(signal.SIGHUP)
        self.wait_for(lambda: "config reloaded" in (self.logs / "taskqueue.log").read_text())
        self.call(*self.args("reloaded", "--run"))

    def test_list_aligned_module_details(self):
        with self.config.open("a") as f:
            f.write("MAX_CONCURRENT=8\nMAX_TIME_HARD_CAP=180\nTASK_RETENTION_DAYS=3\n"
                    "MAX_TIME_HARD_CAP_BY_USER=duanshijin=0,zhangxingxing=0,yangyaodong=0\n"
                    "MEMORY_BUDGET=256GiB\n")
        (self.config.parent / "submit-limits.toml").write_text(
            "[default]\nenabled=true\nmax_submits_per_minute=2\nmax_pending=4\n"
        )
        header = self.call("--list").rsplit("\n\n", 1)[-1].splitlines()
        self.assertEqual(len(header), 8)
        self.assertEqual(header[0], "=== 配置 ===")
        self.assertEqual(header[1], "  任务并发 │ 最大并发：8           8 卡并发：不限")
        self.assertEqual(header[2], "  运行时长 │ 默认上限：3 分钟")
        self.assertEqual(header[3], "           │ 例外用户：duanshijin（不限时）、zhangxingxing（不限时）、yangyaodong（不限时）")
        self.assertEqual(header[4], "  提交限制 │ 开启                  提交频率：2 次/分钟     排队+运行上限：4 个")
        self.assertEqual(header[5], "  父子任务 │ 开启                  准备并发：2 个          内存预算：256 GiB")
        self.assertTrue(header[6].startswith("           │ 已预约：0 B           剩余额度：256 GiB       系统可用："))
        self.assertEqual(header[7], "  日志清理 │ 开启                  保留时间：3 天")

    def test_grouped_config_and_unavailable_reservations(self):
        self.env.update(MAX_STAGING_CONCURRENT="999", AUTO_CLEAN_ENABLED="true")
        with self.config.open("a") as f:
            f.write("MAX_STAGING_CONCURRENT=0\nTASK_RETENTION_DAYS=3\nAUTO_CLEAN_ENABLED=false\n")
        active = self.stage / "active"
        active.mkdir(parents=True)
        (active / "task_20260101_000000_1").write_text("corrupt")
        listing = self.call("--list")
        self.assertRegex(listing, r"任务并发 │ 最大并发：1 +8 卡并发：不限")
        self.assertRegex(listing, r"父子任务 │ 开启 +准备并发：不限 +内存预算：16 KiB")
        self.assertRegex(listing, r"已预约：未知 +剩余额度：未知")
        self.assertIn("提交限制 │ 关闭", listing)
        self.assertIn("  日志清理 │ 关闭", listing.splitlines())
        self.assertNotIn("\n预加载\n", listing)
        with self.config.open("a") as f:
            f.write("MEMORY_BUDGET=bad\n")
        listing = self.call("--list")
        self.assertIn("内存预算配置异常", listing)
        self.assertIn("排队中", listing)

    def test_quoted_working_directory(self):
        self.start_daemon()
        folder = self.root / "model's inputs 训练"
        folder.mkdir()
        (self.root / "case.py").rename(folder / "case.py")
        result = subprocess.run(
            self.cli + self.args("quoted", "--run"),
            env=self.env,
            cwd=folder,
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual((folder / "released-quoted").read_bytes(), b"done")

    def test_device_num_missing_exits(self):
        result = subprocess.run(
            self.cli + ["--prepare", "true", "--memory", "1KiB", "--device-num"],
            env=self.env,
            cwd=self.root,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
        self.assertEqual(result.returncode, 1)

    def test_prepare_exit_preserves_code(self):
        self.start_daemon()
        job = self.call("--memory", "1KiB", "--device", "0", "--prepare", "exit 42", "echo invalid")
        info = self.wait_phase(job, "DONE")
        self.assertEqual(info["prepare_exit"], 42)
        self.assertEqual(info["code"], 42)
        self.assertFalse(info["child"])
        self.call("--wait", job, code=42)

    def restart(self):
        self.daemon.kill()
        self.daemon.wait(timeout=4)
        self.start_daemon()

    def test_restart_before_result_rename(self):
        # Stop exactly between the lock holder exiting and its live supervisor
        # committing the result. A new daemon must not replace success with 137.
        mv = self.root / "bin/mv"
        mv.write_text("""#!/bin/bash
if [[ "$1" == -f && "$3" == "$CI_TEST_ROOT/state/done/"[0-9]* ]] &&
   grep -qx "RUN_TASK_PID=$PPID" "$CI_TEST_ROOT/state/running/${3##*/}" 2>/dev/null; then
    touch "$CI_TEST_ROOT/committing"
    for ((n=0;n<200;n++)); do
        [[ -f "$CI_TEST_ROOT/resume" ]] && break
        sleep .05
    done
fi
exec /usr/bin/mv "$@"
""")
        mv.chmod(0o755)
        self.start_daemon()
        job = self.call(*self.args("commit"))
        self.wait_for(lambda: (self.root / "committing").exists())
        child = self.state_of(job)["child"]
        try:
            self.restart()
            time.sleep(2)
            self.assertFalse((self.state / "done" / child).exists())
            self.assertEqual(self.state_of(job)["phase"], "HOLDING")
        finally:
            (self.root / "resume").touch()
        info = self.wait_phase(job, "DONE")
        self.assertEqual(info["code"], 0, info)
        self.call("--wait", child)
        self.assertEqual(self.call("--log", job).count("child ran commit"), 1)

    def test_restart_running_and_release_with_readers(self):
        (self.root / "hold-live").touch()
        self.start_daemon()
        job = self.call(*self.args("live", "--memory", "16KiB"))
        self.wait_for(lambda: (self.root / "running-live").exists())
        before = self.state_of(job)
        with (self.stage / "jobs" / job / "readers").open("rb") as reader:
            fcntl.flock(reader, fcntl.LOCK_SH)
            self.restart()
            (self.root / "hold-live").unlink()
            self.wait_phase(job, "RELEASING")
            self.wait_for(lambda: self.state_of(job).get("waiting_for_readers"))
            self.restart()
            queued = self.call(*self.args("after"))
            self.wait_phase(queued, "WAIT_MEMORY")
            self.call("--wait", before["child"])
            self.assertEqual(self.state_of(job)["pid"], before["pid"])
            self.assertFalse((self.root / "released-live").exists())
        info = self.wait_phase(job, "DONE")
        self.assertEqual(info["code"], 0)
        self.assertEqual(self.call("--log", job).count("child ran live"), 1)
        self.assertEqual(self.wait_phase(queued, "DONE")["code"], 0)

    def test_producer_dies_while_device_running(self):
        (self.root / "hold-lost").touch()
        self.start_daemon()
        job = self.call(*self.args("lost"))
        self.wait_for(lambda: (self.root / "running-lost").exists())
        before = self.state_of(job)
        os.kill(before["pid"], signal.SIGKILL)
        info = self.wait_phase(job, "DONE")
        self.assertEqual(info["reason"], "snapshot_lost")
        self.assertNotEqual(info["child_exit"], 0)
        self.assertFalse((self.state / "running" / before["child"]).exists())
        self.assertFalse((self.stage / "jobs" / job).exists())
        self.call("--device", "0", "--run", "echo free")

    def test_partial_multicard_timeout(self):
        with self.config.open("a") as conf:
            conf.write("AVAILABLE_DEVICES=0,1\n")
        with (self.state / "locks/npu_device_1.lock").open("w") as busy:
            fcntl.flock(busy, fcntl.LOCK_EX)
            self.start_daemon()
            job = self.call(*self.args("partial", "--device-num", "2", "--max-time", "2"))
            info = self.wait_phase(job, "DONE")
            output = self.call("--log", job)
            self.assertIn("device=0 lock=acquired", output)
            self.assertNotIn("device=1 lock=acquired", output)
            self.assertFalse((self.root / "running-partial").exists())
            self.assertEqual(info["failed_phase"], "STARTING", info)
            self.assertEqual(info["reason"], "device_timeout", info)
            with (self.state / "locks/npu_device_0.lock").open("r") as free:
                fcntl.flock(free, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertTrue((self.root / "released-partial").exists())

    def test_stop_during_prepare_and_kill_stubborn_helper(self):
        self.start_daemon()
        (self.root / "pause-stop").touch()
        script = self.root / "case.py"
        script.write_text(
            script.read_text().replace(
                "    assert 'TASK_DEVICE' not in os.environ",
                """    import subprocess
    child=subprocess.Popen([sys.executable,"-c","import signal,time,pathlib; signal.signal(signal.SIGTERM,signal.SIG_IGN); pathlib.Path('alive').touch(); time.sleep(30)"],start_new_session=True)
    path('helper').write_text(str(child.pid))
""",
            )
        )
        job = self.call(*self.args("stop"))
        self.wait_for(lambda: (self.root / "alive").exists() and self.state_of(job).get("child"))
        helper = int((self.root / "helper").read_text())
        before = identity(helper)
        self.assertTrue(before)
        try:
            self.call("--kill", job)
            info = self.wait_phase(job, "DONE")
            self.assertEqual(info["reason"], "user_cancel")
            self.assertNotEqual(identity(helper), before)
            self.assertFalse((self.root / "running-stop").exists())
        finally:
            if identity(helper) == before:
                os.kill(helper, signal.SIGKILL)

    def test_lost_request_does_not_pin_budget(self):
        (self.root / "pause-missing").touch()
        self.start_daemon()
        job = self.call(*self.args("missing", "--memory", "16KiB"))
        self.wait_for(lambda: self.state_of(job).get("child"))
        path = self.stage / "jobs" / job / "request"
        saved = path.read_bytes()
        path.unlink()
        try:
            self.wait_for(lambda: self.state_of(job).get("phase") == "DONE", timeout=4)
        finally:
            if path.parent.exists() and not path.exists():
                path.write_bytes(saved)
        self.assertNotEqual(self.state_of(job)["code"], 0)
        self.assertFalse((self.root / "running-missing").exists())
        self.call(*self.args("next", "--run", "--memory", "16KiB"))

    def test_unexpected_receipt_corruption_does_not_stall_cleanup(self):
        self.start_daemon()
        (self.root / "pause-receipt").touch()
        job = self.call(*self.args("receipt"))
        self.wait_for(lambda: self.state_of(job).get("child"))
        (self.state / "maintenance").touch()
        time.sleep(0.6)
        (self.root / "pause-receipt").unlink()
        child = self.wait_phase(job, "HOLDING")["child"]
        self.wait_for(lambda: (self.state / "pending" / child).exists())
        (self.state / "pending" / child).unlink()
        result = self.state / "done" / child
        result.write_text("EXIT_CODE=bad\n")
        try:
            self.wait_for(lambda: self.state_of(job).get("phase") == "DONE", timeout=4)
        finally:
            if self.state_of(job).get("phase") != "DONE":
                result.unlink(missing_ok=True)
        self.assertNotEqual(self.state_of(job)["code"], 0)
        self.assertFalse((self.state / "pending" / (child + ".env")).exists())
        self.assertFalse((self.root / "running-receipt").exists())

    def test_unreadable_active_record_isolated(self):
        # No safe way to compute remaining quota until the record is repaired.
        # Unrelated active parents must still observe cancellation and release.
        self.start_daemon()
        for key in ("good", "damaged"):
            (self.root / ("pause-" + key)).touch()
        bad = self.call(*self.args("damaged"))
        good = self.call(*self.args("good"))
        self.wait_for(lambda: self.state_of(bad).get("child") and self.state_of(good).get("child"))
        path = self.stage / "active" / bad
        saved = path.read_bytes()
        path.write_bytes(b'{"id":')
        try:
            self.call("--cancel", good)
            self.wait_for(lambda: self.state_of(good).get("phase") == "DONE", timeout=5)
            other = self.call(*self.args("other"))
            self.wait_phase(other, "WAIT_MEMORY")
            self.call("--no-device", "--run", "echo ordinary")
            self.assertFalse((self.root / "prepared-other").exists())
        finally:
            path.write_bytes(saved)
            self.call("--cancel", bad)
            self.wait_phase(bad, "DONE")
        self.assertEqual(self.wait_phase(other, "DONE")["code"], 0)

    def test_directory_disappears_in_queue(self):
        self.start_daemon()
        folder = self.root / "model"
        folder.mkdir()
        (self.root / "case.py").rename(folder / "case.py")
        (folder / "pause-gone").touch()
        job = subprocess.check_output(
            self.cli + self.args("gone"), cwd=folder, env=self.env, text=True
        ).strip()
        self.wait_for(lambda: self.state_of(job).get("child"))
        (self.state / "maintenance").touch()
        time.sleep(0.5)
        (folder / "pause-gone").unlink()
        self.wait_phase(job, "HOLDING")
        folder.rename(self.root / "renamed")
        (self.state / "maintenance").unlink()
        result = self.wait_phase(job, "DONE")
        self.assertEqual(result["reason"], "device_rejected")
        self.assertNotIn("lock=acquired", self.call("--log", job))

    def test_lower_budget_honors_existing_reservation(self):
        self.start_daemon()
        (self.root / "pause-large").touch()
        large = self.call(*self.args("large", "--memory", "16KiB"))
        self.wait_for(lambda: self.state_of(large).get("child"))
        with self.config.open("a") as config:
            config.write("MEMORY_BUDGET=8KiB\n")
        self.daemon.send_signal(signal.SIGHUP)
        self.wait_for(lambda: "config reloaded" in (self.logs / "taskqueue.log").read_text())
        self.call(*self.args("over", "--memory", "8193"), code=1)
        small = self.call(*self.args("small", "--memory", "8192"))
        self.wait_phase(small, "WAIT_MEMORY")
        self.assertEqual(self.state_of(large)["reserved"], 16384)
        self.assertRegex(self.call("--list"), r"已预约：16 KiB +剩余额度：0 B")
        (self.root / "pause-large").unlink()
        self.assertEqual(self.wait_phase(large, "DONE")["code"], 0)
        self.assertEqual(self.wait_phase(small, "DONE")["code"], 0)

    def test_restarting_with_committed_result_keeps_exit(self):
        self.start_daemon()
        job = self.call(*self.args("failure"))
        child = self.wait_phase(job, "DONE")["child"]
        done = self.state / "done" / child
        original = done.read_bytes()
        self.daemon.kill()
        self.daemon.wait(timeout=4)
        (self.state / "running" / child).write_bytes(original)
        self.start_daemon()
        self.wait_for(lambda: not (self.state / "running" / child).exists())
        self.assertEqual(done.read_bytes(), original)
        self.call("--wait", child, code=7)
