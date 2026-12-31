"""Queue protocol tests with independent stores and no daemon or hardware."""

import contextlib
import fcntl
import io
import os
import signal
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import queue_paths  # Make the checkout modules importable.
import staging_scheduler as scheduler
from staging_store import StageStore, clock, marker
import staging_worker as worker
from submit_limits import count_submissions

PARENT = "task_20261220_100000_1"
CHILD = "task_20261220_100001_2"


class StateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = self.queue("first")
        self.job = dict(id=PARENT, phase="WAIT_MEMORY", child="", start=clock(), reserved=4096)
        self.store.save(self.job)

    def queue(self, name):
        store = StageStore(self.root / name, self.root / name / "logs")
        for folder in (store.pending, store.running, store.done, store.kills):
            folder.mkdir(parents=True)
        store.reconcile()
        return store

    def test_child_id_stays_reserved_until_reverse_link_is_published(self):
        store = self.store
        store.transition(self.job, "STAGING")
        with mock.patch.object(scheduler, "atomic", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                scheduler.allocate_child(store, self.job)
        job = store.active_job(PARENT)
        child = job["child"]
        self.assertRegex(child, r"^[0-9]{4}[0-9a-f]{8}$")
        claim = store.pending / f".{child}.task.tmp"
        self.assertTrue(claim.exists())
        with mock.patch.object(scheduler, "prepare"):
            scheduler.advance(store, job, budget=4096, mode="root", grace=1,
                              cleanup_grace=1, wait_reason=None)
        self.assertEqual(store.parent_of(child), PARENT)
        self.assertFalse(claim.exists())

    def test_same_id_in_two_queues(self):
        other = self.queue("second")
        other.save(dict(self.job, reserved=8192))
        self.store.transition(self.job, "STAGING")
        self.assertEqual(self.store.read_job(PARENT)["phase"], "STAGING")
        self.assertEqual(other.read_job(PARENT)["phase"], "WAIT_MEMORY")
        self.assertEqual(other.read_job(PARENT)["reserved"], 8192)

    def test_detached_prepare_workers_are_scoped_to_the_stage_folder(self):
        folder = self.store.directory(PARENT)
        self.job.update(pid=99999999, ticks="1", run_uid=os.getuid(), boot=worker.BOOT)
        with contextlib.ExitStack() as cleanup:
            workers = []
            for path in (folder, self.queue("second").directory(PARENT)):
                env = dict(os.environ, TASKQUEUE_TASK_ID=PARENT, TASK_STAGE_DIR=str(path / "share"))
                proc = cleanup.enter_context(subprocess.Popen(["sleep", "30"], env=env, start_new_session=True))
                cleanup.callback(proc.kill)
                workers.append(proc.pid)
            found = [pid for pid, _ in worker.residual_workers(self.job, folder)]
            self.assertEqual(found, workers[:1])

    def test_invalid_transitions_do_not_modify_state_or_timing(self):
        before = self.store.read_job(PARENT)
        for target in ("HOLDING", "DONE", "WAIT_MEMORY", "WAIT_DATA", "unknown"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.store.transition(self.job, target)
            self.assertEqual(self.job, before)
            self.assertEqual(self.store.read_job(PARENT), before)

    def test_pending_count_follows_child_claim(self):
        store = self.store
        store.request(PARENT).touch()
        self.assertEqual(count_submissions(store.state, os.getuid(), False), 1)
        self.assertEqual(count_submissions(store.state, os.getuid(), True), 1)
        store.transition(self.job, "STAGING")
        self.job["child"] = CHILD
        (store.children / CHILD).write_text(PARENT)
        store.transition(self.job, "HOLDING")
        (store.pending / CHILD).touch()
        for location, phase, count in (
            (store.pending, "WAIT_DEVICE", 1),
            (store.running, "STARTING", 0),
            (store.done, "DONE", 0),
        ):
            with self.subTest(phase=phase):
                self.assertEqual(store.child_state(self.job), phase)
                self.assertEqual(count_submissions(store.state, os.getuid(), False), count)
                self.assertEqual(count_submissions(store.state, os.getuid(), True), int(phase != "DONE"))
                self.assertEqual(store.is_pending(self.job), bool(count))
            if location != store.done:
                target = store.running if location == store.pending else store.done
                (location / CHILD).rename(target / CHILD)

    def test_damaged_record_blocks_new_admissions_without_losing_pending_count(self):
        store = self.store
        store.request(PARENT).touch()
        for change in ({"phase": "HOLDING"}, {"child": PARENT}, {"child": "../other"}, {"reserved": True}):
            with self.subTest(change=change), contextlib.redirect_stderr(io.StringIO()):
                store.save(dict(self.job, **change))
                self.assertEqual(store.reconcile(), ({}, True))
                self.assertEqual(count_submissions(store.state, os.getuid(), False), 1)
        store.save(self.job)
        self.assertEqual(store.reconcile(), ({PARENT: self.job}, False))

    def test_child_claim_between_scans_shares_parent_slot(self):
        store = self.store
        store.request(PARENT).touch()
        store.transition(self.job, "STAGING")
        self.job["child"] = CHILD
        (store.children / CHILD).write_text(PARENT)
        store.transition(self.job, "HOLDING")
        (store.pending / CHILD).touch()
        original_scan = os.scandir

        def claim_on_running_scan(path):
            if path == store.running:
                (store.pending / CHILD).rename(store.running / CHILD)
            return original_scan(path)

        with mock.patch("os.scandir", side_effect=claim_on_running_scan):
            self.assertEqual(count_submissions(store.state, os.getuid(), True), 1)
        self.assertTrue((store.running / CHILD).exists())
        self.assertEqual(count_submissions(store.state, os.getuid(), False), 0)

    def test_release_waits_for_every_open_lease(self):
        path = self.root / "readers"
        path.touch()
        with path.open("rb") as first, path.open("rb") as last:
            for reader in (first, last):
                fcntl.flock(reader, fcntl.LOCK_SH)
            self.assertFalse(worker.release_readers(self.root))
            fcntl.flock(first, fcntl.LOCK_UN)
            self.assertFalse(worker.release_readers(self.root))
            self.assertFalse((self.root / "release").exists())
        self.assertTrue(worker.release_readers(self.root))
        self.assertTrue((self.root / "release").exists())

    def test_cleanup_grace_only_extends_successful_device_jobs(self):
        (self.store.directory(PARENT) / "share").mkdir(parents=True)
        (self.store.directory(PARENT) / "share/manifest.json").touch()
        self.job.update(phase="RELEASING", pid=1234, released=100, child_exit=0)
        with (
            mock.patch.object(worker, "alive", return_value=True),
            mock.patch.object(worker.os, "killpg") as kill,
            mock.patch.object(scheduler, "clock") as now,
        ):
            def check(age, expected):
                now.return_value = 100 + age
                kill.reset_mock()
                scheduler.release(self.store, self.job, grace=5, cleanup_grace=30)
                if expected is None:
                    kill.assert_not_called()
                else:
                    kill.assert_called_once_with(1234, expected)

            check(29.9, None)
            check(30, signal.SIGTERM)
            check(35, signal.SIGKILL)
            self.job.update(child_exit=7, reason="device_failed")
            check(4.9, None)
            check(5, signal.SIGTERM)
            check(10, signal.SIGKILL)
            self.job.update(child_exit=0, reason="user_cancel")
            check(5, signal.SIGTERM)
            del self.job["reason"]
            marker(self.store.kills / ("stage_" + PARENT), "user_cancel")
            check(5, signal.SIGTERM)

    def test_cancel_during_validation_never_publishes(self):
        store = self.store
        folder = store.directory(PARENT)
        (folder / "share").mkdir(parents=True)
        (folder / "share/manifest.json").touch()
        (folder / "request").touch()
        self.job.update(boot=worker.BOOT, child=CHILD, limits={"PREPARE_TIMEOUT": 0})
        store.transition(self.job, "STAGING")

        def cancel(*args):
            marker(store.kills / ("cancel_" + PARENT), "user_cancel")
            return "digest"

        with (
            mock.patch.object(worker, "alive", return_value=True),
            mock.patch.object(worker, "manifest_digest", side_effect=cancel) as validate,
        ):
            scheduler.prepare(store, self.job)
        validate.assert_called_once()
        self.assertEqual(store.read_job(PARENT)["reason"], "user_cancel")
        self.assertFalse((store.pending / CHILD).exists())
        self.assertFalse((folder / "claim").exists())
