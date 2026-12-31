"""Exercise the real scheduler with a frozen diagnostic writer and a full pipe."""

import io
import json
import os
from pathlib import Path
import signal
from unittest import mock

import queue_paths  # Make the checkout modules importable.
import daemon_log
from test_ci_lifecycle import QueueFixture


class DaemonLogTests(QueueFixture):
    def writer(self):
        pid = self.daemon.pid
        children = Path(f"/proc/{pid}/task/{pid}/children")
        for child in children.read_text().split():
            try:
                if b"/daemon_log.py\0" in Path(f"/proc/{child}/cmdline").read_bytes():
                    return int(child)
            except FileNotFoundError:
                continue

    def test_full_pipe_preserves_dispatch_job_output_and_heartbeat(self):
        self.start_daemon()
        path = self.logs / "taskqueue.log"
        monitor = self.state / "monitor.json"
        self.wait_for(lambda: path.exists() and monitor.exists())
        writer = self.wait_for(self.writer)
        os.kill(writer, signal.SIGSTOP)
        try:
            self.wait_for(lambda: ") T " in Path(f"/proc/{writer}/stat").read_text())
            fd = os.open(f"/proc/{self.daemon.pid}/fd/4", os.O_WRONLY | os.O_NONBLOCK)
            try:
                with self.assertRaises(BlockingIOError):
                    for _ in range(4096):
                        os.write(fd, b"x" * 4095 + b"\n")
            finally:
                os.close(fd)
            seq = json.loads(monitor.read_text())["snapshot_seq"]
            client, task = self.submit('echo done; exit 17', ci=False, run=False)
            self.assertEqual(client.wait(timeout=4), 0)
            self.assertEqual(self.done(task)["EXIT_CODE"], "17")
            self.assertIn("done", (self.logs / f"{task}.log").read_text())
            self.wait_for(lambda: json.loads(monitor.read_text())["snapshot_seq"] > seq)
            self.assertEqual(writer, self.writer())
        finally:
            os.kill(writer, signal.SIGCONT)
        self.wait_for(lambda: "records (pipe full)" in path.read_text())

    def test_writer_restart(self):
        self.start_daemon()
        writer = self.wait_for(self.writer)
        os.kill(writer, signal.SIGKILL)
        path = self.logs / "taskqueue.log"
        self.wait_for(lambda: path.exists() and "diagnostic writer restarted" in path.read_text())
        self.assertNotEqual(writer, self.writer())

    def test_rotation_and_io_error_recovery(self):
        path = self.logs / "taskqueue.log"
        path.write_bytes(b"a" * (daemon_log.MAX_SIZE + 1) + b"\n" + b"old\n" * 700)
        daemon_log.append(path, b"new\n")
        self.assertEqual(path.read_bytes(), b"old\n" * 500 + b"new\n")
        original = daemon_log.append
        calls = []

        def fail_once(path, line):
            calls.append(line)
            if len(calls) == 1:
                raise OSError("busy")
            original(path, line)

        with mock.patch.object(daemon_log, "append", fail_once), mock.patch("sys.stderr", io.StringIO()):
            daemon_log.consume(path, io.BytesIO(b"one\ntwo\n"))
        self.assertTrue(path.read_text().endswith("dropped 1 records after write errors\ntwo\n"))
