"""Exercise the list client with isolated, device-free queues."""

import os
import subprocess
from unittest.mock import patch

from queue_paths import SRC
import queue_list
from test_ci_lifecycle import QueueFixture, fields


class QueueListTests(QueueFixture):
    def listing(self, *options, columns=80):
        return subprocess.check_output(
            ["bash", SRC / "task-submit.sh", "--list", *options],
            cwd=self.root, env=dict(self.env, COLUMNS=str(columns)), text=True, timeout=10,
        )

    def test_default_detail_limit_keeps_the_entire_queue_in_order(self):
        names = [f"0101{n:08x}" for n in range(1, 13)]
        for name in names:
            (self.state / "pending" / name).write_text(
                "DEVICE=auto:2\nSUBMIT_USER=ignored\nCOMMAND=python train.py --case " + name[-2:] + "\n"
            )
        for n in range(6):
            path = self.state / "done" / f"0202{n:08x}"
            path.write_text("SUBMIT_USER=alice\nEXIT_CODE=0\nCOMMAND=echo finish\n")
            os.utime(path, (n, n))

        for options, details, count in (((), 5, 3), (("--all",), 12, 6)):
            output = self.listing(*options)
            pending, done = output.split("\n最近完成\n")
            self.assertNotIn("ignored", pending)
            rows = [line for line in pending.splitlines() if line.startswith("#")]
            self.assertEqual([line.split()[1] for line in rows], names)
            self.assertEqual(pending.count("└─ python train.py"), details)
            self.assertTrue(all("尚无调度快照" in line for line in rows[:details]))
            for line, task in zip(rows[details:], names[details:]):
                self.assertNotIn("快照", line)
                self.assertIn("python train.py --case " + task[-2:], line)
            results = [line for line in done.splitlines() if line.startswith("0202")]
            self.assertEqual([line.split()[0] for line in results],
                             [f"0202{5-i:08x}" for i in range(count)])
            self.assertTrue(all("成功" in line and "echo finish" in line for line in results))

        with patch("queue_list.decision", return_value="等待") as explain:
            list(queue_list.pending_rows(queue_list.StageStore(self.state), names,
                                        (0, 0, 0), {}, 0, {}, "", 5))
            self.assertEqual([call.args[2] for call in explain.call_args_list], names[:5])

    def test_execution_time_ignores_queue_wait_and_invalid_intervals(self):
        for i, start in enumerate(("", "10:31:00", "10:30:00")):
            record = self.state / "done" / f"0101ee00000{i}"
            record.write_text(
                "SUBMIT_USER=alice\nSUBMIT_TIME=2026-01-01T10:00:00Z\n"
                + (f"START_TIME=2026-01-01T{start}Z\n" if start else "")
                + "FINISH_TIME=2026-01-01T10:30:18Z\nEXIT_CODE=0\n"
            )
        for options in ((), ("--all",)):
            output = self.listing(*options)
            for i, expected in enumerate(("—", "—", "18s")):
                self.assertRegex(output, rf"0101ee00000{i} +alice +{expected} +成功")

    def test_commands_keep_both_ends_and_fit_the_terminal(self):
        path = self.state / "running" / "task_20260101_120000_123"
        path.write_text("SUBMIT_USER=test\nDEVICE=none\nCOMMAND=python " + "测试" * 45 + " --case last\n")
        for columns in (80, 100, 120):
            line = next(row for row in self.listing(columns=columns).splitlines() if "└─" in row)
            self.assertIn("python 测试", line)
            self.assertIn("...", line)
            self.assertTrue(line.endswith("--case last"))
            self.assertLessEqual(queue_list.width(line), columns)

    def test_remaining_time_uses_the_limit_applied_at_start(self):
        with self.config.open("a") as config:
            config.write("MAX_TIME_HARD_CAP=600\n")
        client, task = self.submit(run=False, ci=False)
        self.assertEqual(client.wait(timeout=5), 0)
        self.start_daemon()
        record = self.state / "running" / task
        self.wait_for(lambda: fields(record).get("EFFECTIVE_MAX_TIME") == "600")
        with self.config.open("a") as config:
            config.write("MAX_TIME_HARD_CAP=1800\n")
        self.assertRegex(self.listing(), rf"{task} +\S+ +\S+ +CPU +(9|10)m\n +└─ sleep 60")
