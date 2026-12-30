"""Daily task history, with no index or additional record format.

The ID date stays stable across midnight and year changes. Age always uses
publication mtime of the final result, never the submission date or log age.
"""

from datetime import date
import fcntl
import heapq
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import time

from staging_store import read
from task_ids import ID, RECORD, archive_key

# Don't sweep unrelated four-digit directories such as archive/2026.
DAY = re.compile(r"[0-9]{8}|(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])")


def recent_paths(store):
    """Bound auxiliary space to 20 rows. Never expand the directory into argv."""
    children = store.children.is_dir()

    def rows():
        for folder in (store.history, store.done):
            if not folder.is_dir():
                continue
            with os.scandir(folder) as entries:
                for entry in entries:
                    if not RECORD.fullmatch(entry.name) or not entry.is_file(
                        follow_symlinks=False
                    ):
                        continue
                    if (
                        children
                        and folder == store.done
                        and (store.children / entry.name).exists()
                    ):
                        continue
                    try:
                        yield entry.stat(follow_symlinks=False).st_mtime_ns, entry.path
                    except FileNotFoundError:
                        continue

    for _, name in heapq.nlargest(20, rows()):
        yield Path(name)


def recent(store):
    for path in recent_paths(store):
        if path.parent == store.done:
            print(path)
        else:
            try:
                j = json.loads(read(path))
                if j["id"] != path.name or not isinstance(j["command"], str):
                    raise ValueError("invalid parent record")
                # Keep the command last. The CLI formats both kinds of Done
                # rows together and --status retains the full child details.
                print(
                    "stage",
                    path.name,
                    j["user"],
                    j["code"],
                    j.get("device_start") or "-",
                    j.get("device_finish") or "-",
                    j.get("reason") or "-",
                    " ".join(j["command"].splitlines()),
                    sep="\t",
                )
            except (OSError, ValueError, KeyError, TypeError) as exc:
                print(f"skip {path.name}: {exc}", file=sys.stderr)


def regular(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.geteuid()
    ):
        raise ValueError(f"unsafe history file: {path}")
    return info


def directory(path, create=False):
    if create:
        try:
            path.mkdir(mode=0o755)
        except FileExistsError:
            pass
        else:
            path.chmod(0o755)
    info = path.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o002
    ):
        raise ValueError(f"unsafe history directory: {path}")


class Cleanup:
    def __init__(self, store, days):
        if days < 0:
            raise ValueError("negative retention")
        self.store = store
        self.now = time.time()
        self.today = date.fromtimestamp(self.now)
        self.cutoff = self.now - days * 86400
        self.root = store.state / "archive"
        self.db = None
        self.protected_children = set()
        self.errors = self.moved = self.removed = self.orphans = 0

    def busy(self, task):
        s = self.store
        return any(
            p.exists()
            for p in (
                s.running / task,
                s.pending / task,
                s.request(task),
                s.record(task),
            )
        )

    def change(self, pairs, expire):
        # Preflight all destinations before touching either half of a task.
        # Move logs first and the completion marker last. An interrupted run
        # can resume using a mix of live and archived files.
        actions = []
        for src, dst in pairs:
            info = regular(src)
            archived = dst != src and regular(dst)
            if info and archived:
                raise FileExistsError(dst)
            if expire:
                if info or archived:
                    actions.append((src if info else dst, None))
            elif info:
                directory(dst.parent, create=True)
                if info.st_dev != dst.parent.stat().st_dev:
                    raise ValueError("history and logs must share a filesystem")
                actions.append((src, dst))
        for src, dst in actions:
            if dst is None:
                src.unlink()
            else:
                src.rename(dst)
        if expire:
            self.removed += 1
        else:
            self.moved += 1

    def process(self, path, parent=False):
        s = self.store
        task = path.name.removesuffix(".parent")
        if path.parent not in (s.history, s.done) and path.parent.name != archive_key(task):
            raise ValueError("misplaced history record")
        info = regular(path)
        if info is None:
            return
        stamp = info.st_mtime
        archived = path.parent not in (s.history, s.done)
        expire = stamp < self.cutoff
        if not expire and (archived or date.fromtimestamp(stamp) >= self.today):
            return
        if self.busy(task):
            return
        if not ID.fullmatch(task):
            # Old importers used nonstandard IDs. A filename alone does not
            # establish ownership of either the record or its matching log.
            keys = {line.partition(b"=")[0] for line in read(path).splitlines()}
            if not {b"SUBMIT_USER", b"DEVICE", b"FINISH_TIME"} <= keys:
                return
        pairs = []
        result = None
        if parent:
            job = json.loads(read(path))
            if not ID.fullmatch(task) or job["id"] != task or job["phase"] != "DONE":
                raise ValueError("invalid parent result")
            child = job["child"]
            if child:
                if not ID.fullmatch(child) or child == task:
                    raise ValueError("invalid child ID")
                if self.busy(child):
                    return
                link = s.child_link(child)
                if link.exists():
                    if read(link).decode().strip() != task:
                        raise ValueError("inconsistent child owner")
                    result = child
                elif s.result(child).exists() or s.log_file(child).exists():
                    raise ValueError("missing child owner")
        else:
            if task in self.protected_children or s.child_link(task).exists():
                return  # Only the finished parent can move or expire the pair.
            result = task

        if result:
            done = s.done / result
            log = s.logs / (result + ".log")
            if self.db is not None and regular(done):
                import usage_monitor

                usage_monitor.archive_record(self.db, done)
            if ID.fullmatch(result):
                pairs.extend(
                    [(log, s.archive(result, ".log")), (done, s.archive(result))]
                )
            elif expire:
                pairs.extend([(log, log), (done, done)])
            else:
                return
        if parent:
            if child:
                pairs.append((s.children / child, s.archive(child, ".child")))
            pairs.extend(
                [
                    (s.logs / (task + ".log"), s.archive(task, ".log")),
                    (s.history / task, s.archive(task, ".parent")),
                ]
            )
        self.change(pairs, expire)
        if result:
            # These transient files normally disappear at task exit. Keep
            # removing leftovers from older daemons, never from pending/.
            for residue in (s.done / (result + ".env"), s.logs / (result + ".sh")):
                if regular(residue):
                    residue.unlink()
            fifo = s.state / "fifo" / result
            if fifo.is_fifo():
                fifo.unlink()

    def attempt(self, fn, path, *args):
        try:
            fn(path, *args)
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error) as exc:
            if self.db is not None:
                self.db.rollback()
            self.errors += 1
            print(f"retained {path.name}: {exc}", file=sys.stderr)

    def orphan(self, path):
        task = path.stem
        if not ID.fullmatch(task):
            return
        s = self.store
        info = regular(path)
        if info is None or info.st_mtime >= self.cutoff:
            return
        if (
            self.busy(task)
            or task in self.protected_children
            or s.result(task).exists()
            or s.parent_record(task).exists()
            or s.child_link(task).exists()
        ):
            return
        path.unlink()
        self.orphans += 1

    def protect_child(self, path):
        child = json.loads(read(path))["child"]
        if child and ID.fullmatch(child):
            self.protected_children.add(child)

    def sweep(self):
        s = self.store
        for folder in (s.done, s.root, s.history, s.children, s.logs, s.active):
            if folder.exists() or folder.is_symlink():
                directory(folder)
        directory(self.root, create=True)
        # The reverse link may be absent during recovery. Consult parent
        # records before handling any child as an ordinary job or orphan.
        for path in s.active.glob("*"):
            if not ID.fullmatch(path.name):
                continue
            try:
                job = s.active_job(path.name)
            except FileNotFoundError:
                continue  # Atomically transferred to history.
            if job["child"]:
                self.protected_children.add(job["child"])
        for path in s.history.glob("*"):
            if ID.fullmatch(path.name):
                self.attempt(self.protect_child, path)
        # Iterate directory snapshots so renames cannot skip entries. Archive
        # directories are never removed recursively: preserve unrelated files.
        folders = [p for p in self.root.iterdir() if DAY.fullmatch(p.name)]
        for folder in folders:
            directory(folder)
            for path in folder.glob("*.parent"):
                if ID.fullmatch(path.stem):
                    self.attempt(self.protect_child, path)
        for folder in folders:
            for path in list(folder.iterdir()):
                if ID.fullmatch(path.name) or (
                    path.suffix == ".parent" and ID.fullmatch(path.stem)
                ):
                    self.attempt(self.process, path, path.suffix == ".parent")
                elif path.suffix == ".log":
                    self.attempt(self.orphan, path)
        for folder in (s.done, s.history):
            for path in list(folder.glob("*")):
                if RECORD.fullmatch(path.name):
                    self.attempt(self.process, path, folder == s.history)
        for path in s.logs.glob("*.log"):
            self.attempt(self.orphan, path)
        for folder in self.root.iterdir():
            if DAY.fullmatch(folder.name) and not any(folder.iterdir()):
                folder.rmdir()

    def run(self, accounting=True):
        import usage_monitor

        state = self.store.state
        directory(state)
        fd = os.open(state, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            database = state / "usage-monitor/usage.sqlite3"
            if accounting and database.exists():
                self.db = usage_monitor.database(database, int(self.now))
            self.sweep()
        finally:
            if self.db is not None:
                self.db.close()
            os.close(fd)
        print(
            f"已归档 {self.moved}，已清理 {self.removed}，孤立日志 {self.orphans}，失败 {self.errors}"
        )
        return int(bool(self.errors))
