"""Check the scheduler's published reasons without touching any hardware."""

import json
import os
import subprocess
import time

from queue_paths import SRC
import monitor
import queue_wait
from test_ci_lifecycle import QueueFixture


class QueueWaitTests(QueueFixture):
    def why(self, task, code=0):
        reply = subprocess.run(
            ["bash", SRC / "task-submit.sh", "--why", task], env=self.env,
            cwd=self.root, capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(reply.returncode, code, reply.stderr)
        return reply.stdout

    def test_parent_is_visible_before_child_allocation(self):
        task = "0101aaabbb11"
        active = self.state / "staging/active"
        active.mkdir(parents=True)
        (active / task).write_text(json.dumps(dict(
            id=task, phase="STAGING", start=1, reserved=4096, child="",
        )))
        self.assertIn("等待预加载数据", self.why(task))

    def test_scheduler_capacity_is_observed_and_invalidated(self):
        with self.config.open("a") as config:
            config.write('AVAILABLE_DEVICES=0,1,2\nDEVICE_GROUPS="0,1;2"\n')
        first = "01010abc0001"
        second = "task_20260101_120000_77"
        for task, request, affinity in ((first, "auto:8", 0), (second, "auto:3", 1)):
            path = self.state / "pending" / task
            path.write_text(f"DEVICE={request}\nDEVICE_GROUP_AFFINITY={affinity}\nCOMMAND=echo secret-value\n")
        self.assertIn("尚无调度快照", self.why(first))
        self.start_daemon()
        path = self.state / "monitor.json"
        self.wait_for(path.is_file)
        self.assertIn("还缺 5 卡，申请 8 卡，可用 3 卡", self.why(first))
        self.assertIn("同组还缺 1 卡", self.why(second))
        self.assertNotIn("secret-value", path.read_text())
        self.assertNotIn("_waits", monitor.query(path)[0])
        self.daemon.terminate()
        self.daemon.wait(timeout=5)
        self.assertIn("调度器已停止", self.why(first))
        self.why(first[4:], 1)
        self.why(first + ".env", 1)
        self.why("010111111111", 1)

    def test_current_queue_overrides_stale_waits(self):
        head, task = "01010abc0001", "01010abc0002"
        pending = self.state / "pending"
        (pending / head).touch()
        (pending / task).write_text("DEVICE=auto\n")
        record = ["priority", head, "-", (pending / task).stat().st_ctime_ns]
        data = {"_waits": {task: record}, "scheduler": {"max_concurrent": 3}}

        def explain():
            return queue_wait.decision(self.state, data, task, "auto")

        self.assertIn(head, explain())
        self.assertIn("#1", queue_wait.decision(self.state, data, task, "auto", positions={head: 1}))
        for code in ("reserved_pool_overlap", "reserved_concurrency_slot"):
            record[0] = code
            self.assertIn(head, explain())
        (pending / head).unlink()
        self.assertEqual(queue_wait.UNKNOWN, explain())
        record[:2] = ["concurrency", "-"]
        self.assertIn("上限 3", explain())
        record[0] = "eight_card_limit"
        self.assertIn("8 卡任务并发", explain())
        record[3] -= 1
        self.assertEqual(queue_wait.UNKNOWN, explain())
        (self.state / "maintenance").touch()
        self.assertIn("维护中", self.why(task))

    def test_wait_diagnostics_cannot_displace_the_monitor_snapshot(self):
        path = self.state / "monitor.json"
        monitor.atomic_json(path, {"snapshot_seq": 4, "_waits": {"overflow": "x" * monitor.MAX_BYTES}})
        self.assertEqual(json.loads(path.read_text()), {"snapshot_seq": 4})
        script = """
            source schedulers/_core.sh
            SCHEDULER_WAIT_COUNT=0
            for ((i=0; i<500; i++)); do
                printf -v id '1231%08x' "$i"
                SCHEDULER_ORDERED_TASKS+=("$id")
            done
            scheduler_note_remaining 0 concurrency
            printf '%s' "$SCHEDULER_WAIT_ROWS"
        """
        notes = subprocess.check_output(["bash", "-c", script], cwd=SRC, text=True).splitlines()
        self.assertEqual(len(notes), 128)
        self.assertEqual(notes[-1], "12310000007f concurrency - -")

    def test_concurrent_limit_and_expiry(self):
        client, running = self.submit("sleep 60", ci=False, run=False)
        self.assertEqual(client.wait(timeout=5), 0)
        self.start_daemon()
        self.wait_for(lambda: (self.state / "running" / running).exists())
        client, pending = self.submit("true", ci=False, run=False)
        self.assertEqual(client.wait(timeout=5), 0)
        self.wait_for(lambda: "并发已满" in self.why(pending))
        self.assertIn("运行阶段", self.why(running))

        def listing():
            return subprocess.check_output(["bash", SRC / "task-submit.sh", "--list"],
                                           env=self.env, cwd=self.root, text=True, timeout=5)

        self.assertRegex(listing(), rf"{pending} .*并发已满")
        path = self.state / "monitor.json"
        value = json.loads(path.read_text())
        value["observed_monotonic_ns"] = time.monotonic_ns() - 20_000_000_000
        value["daemon"] = monitor.process_identity(os.getpid())
        self.daemon.terminate()
        self.daemon.wait(timeout=8)
        monitor.atomic_json(path, value)
        self.assertIn("已过期", self.why(pending))
        expired = listing()
        self.assertIn("已过期", expired)
        self.assertNotIn("并发已满", expired)
        self.assertNotIn("空闲 ", expired)
        self.assertNotIn("_waits", monitor.query(path, include_waits=True)[0])
