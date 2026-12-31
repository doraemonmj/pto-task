"""Preload planning with CPU-only workloads and isolated device locks."""

from pathlib import Path
import signal
import tempfile
import time
import unittest

import queue_paths  # Make the checkout modules importable.
from staging_preload import admission_ranks
from staging_store import StageStore
from test_staging import StagingFixture, WORKLOAD


CARDS = "0,1,2,3,4,5,6,7"


class PreloadPolicy(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = StageStore(Path(temp.name))
        self.store.pending.mkdir()
        self.store.running.mkdir()
        self.jobs = {}
        self.order = []

    def parent(self, name, phase="WAIT_MEMORY", child=""):
        self.jobs[name] = dict(id=name, phase=phase, child=child)
        self.order.append("stage_" + name)

    def direct(self, device):
        name = f"task_20261224_123456_{len(self.order)}"
        (self.store.pending / name).write_text(f"DEVICE={device}\n")
        self.order.append(name)
        return name

    def ranks(self, size=3, **options):
        return admission_ranks(self.store, self.jobs, self.order, size, **options)

    def test_mixed_devices_ignore_cpu_and_cancelled_tasks(self):
        self.direct("none")
        self.direct("")
        removed = self.direct("auto:8")
        (self.store.pending / removed).unlink()
        self.direct("auto")
        self.direct("0,1")
        self.parent("third")
        self.direct("auto:4")
        self.parent("fifth")
        self.assertEqual(self.ranks(), {"third": 2})
        self.assertEqual(self.ranks(5), {"third": 2, "fifth": 4})

    def test_published_child_counts_once_until_claim(self):
        self.parent("preparing", "STAGING")
        self.parent("ready", "HOLDING")
        child = self.direct("auto:8")
        self.jobs["ready"]["child"] = child
        self.parent("a")
        self.parent("b")
        self.assertEqual(self.ranks(), {"a": 2})
        (self.store.pending / child).rename(self.store.running / child)
        self.assertEqual(self.ranks(), {"a": 1, "b": 2})

    def test_arrival_after_sort_waits_for_next_snapshot(self):
        self.parent("late")
        self.order.clear()
        self.assertEqual(self.ranks(), {})

    def test_predictor_can_be_replaced(self):
        self.parent("a")
        self.parent("b")
        self.assertEqual(self.ranks(1), {"a": 0})
        self.assertEqual(self.ranks(1, predict=lambda queue, n: list(queue)[-n:]), {"b": 0})


class PreloadQueue(StagingFixture):
    def setUp(self):
        super().setUp()
        with self.config.open("a") as f:
            f.write(f"AVAILABLE_DEVICES={CARDS}\n")
        (self.root / "case.py").write_text(
            WORKLOAD.replace("== '0'", f"== os.environ.get('EXPECTED_CARDS', '{CARDS}')")
        )

    def eight(self, name, *args):
        return self.call(*self.args(name, "--device-num", "8", *args))

    def wait_reason(self, job, reason):
        self.wait_for(lambda: self.state_of(job).get("wait_reason") == reason)
        self.assertNotIn("pid", self.state_of(job))
        self.assertEqual(self.state_of(job)["child"], "")

    def test_turn_released_at_claim_while_memory_is_still_charged(self):
        with self.config.open("a") as f:
            f.write("STAGING_LOOKAHEAD=1\n")
        self.start_daemon()
        pause = self.root / "pause-first"
        hold = self.root / "hold-first"
        pause.touch()
        hold.touch()
        first = self.eight("first")
        self.wait_for(lambda: (self.root / "prepared-first").exists())
        second = self.eight("second")
        self.wait_reason(second, "preload_turn")
        self.assertIn("wait=preload_turn", self.call("--list"))
        self.wait_for(lambda: "等待进入预加载窗口" in self.call("--why", second))
        self.assertFalse((self.root / "prepared-second").exists())
        pause.unlink()
        self.wait_for(lambda: (self.root / "running-first").exists())
        self.wait_phase(second, "HOLDING")
        self.assertRegex(self.call("--list"), r"已预约：16 KiB +剩余额度：0 B")
        third = self.eight("third")
        self.wait_reason(third, "preload_turn")
        self.call("--cancel", third)
        self.assertEqual(self.wait_phase(third, "DONE")["reason"], "user_cancel")
        hold.unlink()
        for job in (first, second):
            self.assertEqual(self.wait_phase(job, "DONE")["code"], 0)

    def grant_priority(self):
        # Model two submitters in the existing unprivileged stat fixture.
        # Only the priority sorter sees a second owner, for both request files.
        stat = self.root / "bin/stat"
        stat.write_text(r'''#!/bin/bash
if [[ "$1" == '--printf=%U %.9Z %n\0' ]]; then
    shift
    for f in "$@"; do
        owner=ordinary
        if grep -q 'case.py run urgent' "$f"; then owner=priority; fi
        /usr/bin/stat --printf="$owner %.9Z %n\0" "$f"
    done
    exit
fi
''' + stat.read_text())
        self.config.with_name("taskqueue-priority.conf").write_text(
            f"priority {int(time.time()) + 300} 1\n"
        )

    def priority_pair(self, size):
        self.grant_priority()
        self.start_daemon()
        (self.root / "busy").touch()
        self.call("--device", "0", "touch started; while test -e busy; do sleep .1; done")
        self.wait_for(lambda: (self.root / "started").exists())
        first = self.eight("first", "--memory", size)
        self.wait_phase(first, "HOLDING")
        return first, self.eight("urgent")

    def test_priority_gets_last_prepare_slot_inside_window(self):
        self.grant_priority()
        with self.config.open("a") as f:
            f.write("MAX_STAGING_CONCURRENT=1\n")
        pause = self.root / "pause-urgent"
        pause.touch()
        first = self.eight("first")
        urgent = self.eight("urgent")
        self.start_daemon()
        self.wait_for(lambda: (self.root / "prepared-urgent").exists())
        self.wait_reason(first, "prepare_slots")
        pause.unlink()
        for job in (urgent, first):
            self.assertEqual(self.wait_phase(job, "DONE")["code"], 0)

    def test_emergency_gets_last_slot_without_window(self):
        self.grant_priority()
        self.config.with_name("taskqueue-priority.conf").unlink()
        now = int(time.time())
        self.config.with_name("taskqueue-priority-emergency.conf").write_text(
            f"priority {now} {now + 300}\n"
        )
        stat = self.root / "bin/stat"
        stat.write_text('#!/bin/bash\nif [[ "$1" == -c && "$2" == "%u:%a" && '
                        '"$4" == *-emergency.conf ]]; then echo 0:644; exit; fi\n'
                        + stat.read_text())
        with self.config.open("a") as f:
            f.write("MAX_STAGING_CONCURRENT=1\nSTAGING_LOOKAHEAD=0\n")
        for name in ("first", "urgent"):
            (self.root / ("pause-" + name)).touch()
        first = self.eight("first")
        urgent = self.eight("urgent")
        self.start_daemon()
        self.wait_for(lambda: list(self.root.glob("prepared-*")))
        self.assertTrue((self.root / "prepared-urgent").exists())
        self.wait_reason(first, "prepare_slots")
        for name in ("urgent", "first"):
            (self.root / ("pause-" + name)).unlink()
        for job in (urgent, first):
            self.assertEqual(self.wait_phase(job, "DONE")["code"], 0)

    def test_priority_without_memory_never_blocks_ready_child(self):
        first, urgent = self.priority_pair("16KiB")
        self.wait_reason(urgent, "memory_budget")
        (self.root / "busy").unlink()
        self.assertEqual(self.wait_phase(first, "DONE")["code"], 0)
        self.assertEqual(self.wait_phase(urgent, "DONE")["code"], 0)

    def test_priority_can_prepare_and_overtake_without_eviction(self):
        first, urgent = self.priority_pair("8KiB")
        self.wait_phase(urgent, "HOLDING")
        self.assertEqual(self.state_of(first)["phase"], "HOLDING")
        (self.root / "busy").unlink()
        winner = self.wait_phase(urgent, "DONE")
        other = self.wait_phase(first, "DONE")
        self.assertEqual((winner["code"], other["code"]), (0, 0))
        self.assertLess(winner["claimed"], other["claimed"])

    def test_default_starts_third_but_not_fourth(self):
        self.start_daemon()
        hold = self.root / "busy"
        hold.touch()
        busy = self.call("--device", CARDS, "touch started; while test -e busy; do sleep .1; done")
        self.wait_for(lambda: (self.root / "started").exists())
        cpu = self.call("--no-device", "true")
        front = [
            self.call("--device", cards, f"touch front-{n}")
            for n, cards in enumerate(("0", "0,1", CARDS))
        ]
        parent = self.call(*self.args("candidate", "--device-num", "4", "--env", "EXPECTED_CARDS=0,1,2,3"))
        self.wait_reason(parent, "preload_turn")
        self.assertFalse((self.root / "prepared-candidate").exists())
        self.call("--cancel", front.pop())
        self.wait_phase(parent, "HOLDING")
        self.assertFalse((self.root / "front-0").exists())
        hold.unlink()
        for task in [busy, cpu, *front]:
            self.assertEqual(self.done(task)["EXIT_CODE"], "0")
        self.assertEqual(self.wait_phase(parent, "DONE")["code"], 0)

    def test_mixed_parents_share_window_and_zero_disables_it(self):
        with self.config.open("a") as f:
            f.write("MEMORY_BUDGET=32KiB\n")
        self.start_daemon()
        hold = self.root / "busy"
        hold.touch()
        busy = self.call("--device", CARDS, "touch started; while test -e busy; do sleep .1; done")
        self.wait_for(lambda: (self.root / "started").exists())
        parents = []
        for count in (8, 2, 4, 1):
            expected = ",".join(CARDS.split(",")[:count])
            parents.append(self.call(*self.args(
                f"job-{count}", "--device-num", str(count), "--env", f"EXPECTED_CARDS={expected}"
            )))
        for parent in parents[:3]:
            self.wait_phase(parent, "HOLDING")
        self.wait_reason(parents[3], "preload_turn")
        self.assertIn("wait=preload_turn", self.call("--status", parents[3]))
        with self.config.open("a") as f:
            f.write("STAGING_LOOKAHEAD=0\n")
        self.daemon.send_signal(signal.SIGHUP)
        self.wait_phase(parents[3], "HOLDING")
        hold.unlink()
        self.assertEqual(self.done(busy)["EXIT_CODE"], "0")
        for parent in parents:
            self.assertEqual(self.wait_phase(parent, "DONE")["code"], 0)

    def test_missing_parent_entry_cannot_leave_an_unlimited_wait(self):
        parent = self.eight("lost", "--memory-timeout", "0")
        maintenance = self.state / "maintenance"
        maintenance.touch()
        self.start_daemon()
        self.wait_reason(parent, "admission_paused")
        (self.state / "pending" / ("stage_" + parent)).unlink()
        maintenance.unlink()
        self.assertEqual(self.wait_phase(parent, "DONE")["reason"], "request_lost")
        self.assertFalse((self.root / "prepared-lost").exists())

    def test_direct_task_ahead_reload_and_timeout(self):
        with self.config.open("a") as f:
            f.write("STAGING_LOOKAHEAD=1\n")
        self.start_daemon()
        hold = self.root / "busy"
        hold.touch()
        busy = self.call("--device", "0", "touch started; while test -e busy; do sleep .1; done")
        self.wait_for(lambda: (self.root / "started").exists())
        front = self.call("--device", CARDS, "touch front")
        late = self.eight("late", "--memory-timeout", "2")
        self.wait_reason(late, "preload_turn")
        timeout = self.wait_phase(late, "DONE")
        self.assertEqual((timeout["code"], timeout["reason"]), (124, "memory_timeout"))
        self.assertEqual(timeout["wait_reason"], "preload_turn")
        self.assertIn("wait=preload_turn", self.call("--wait", late, code=124))
        self.assertIn("wait=preload_turn", self.call("--status", late))
        next_job = self.eight("next")
        self.wait_reason(next_job, "preload_turn")
        with self.config.open("a") as f:
            f.write("STAGING_LOOKAHEAD=2\n")
        self.daemon.send_signal(signal.SIGHUP)
        self.wait_phase(next_job, "HOLDING")
        self.assertFalse((self.root / "front").exists())
        hold.unlink()
        self.assertEqual(self.done(busy)["EXIT_CODE"], "0")
        self.assertEqual(self.done(front)["EXIT_CODE"], "0")
        self.assertEqual(self.wait_phase(next_job, "DONE")["code"], 0)
