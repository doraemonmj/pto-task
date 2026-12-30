"""On-disk staging protocol. One store per queue. Only the daemon writes active records."""

import datetime
import json
import math
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import sys
import tempfile
import time

from task_ids import ID, archive_key

# On-disk phases. WAIT_DATA, WAIT_DEVICE and RUNNING describe the child only.
TRANSITIONS = {
    "WAIT_MEMORY": ("STAGING", "RELEASING"),
    "STAGING": ("HOLDING", "RELEASING"),
    "HOLDING": ("RELEASING",),
    "RELEASING": ("DONE",),
    "DONE": (),
}
RECORD_ERRORS = (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError)


def reserved_bytes(jobs):
    """Hold each admission through release, including device queue time."""
    return sum(j["reserved"] for j in jobs if j["phase"] != "WAIT_MEMORY")


def size(value):
    match = re.fullmatch(r"([1-9][0-9]{0,18})([KMGT]?)(?:i?B)?", value, re.I)
    if not match:
        raise ValueError("expected a positive memory size such as 80GiB")
    return int(match[1]) << (10 * " KMGT".index(match[2].upper() or " "))


def read(path, owner=None, maximum=1048576):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or (owner is not None and info.st_uid != owner)
        ):
            raise ValueError("invalid file or owner: " + path.name)
        data = stream.read(maximum + 1)
        if len(data) > maximum:
            raise ValueError("oversized record")
        return data


def parse(data):
    values = {}
    for line in data.decode().splitlines():
        key, sep, value = line.partition("=")
        if sep:
            if key == "EXIT_CODE" and key in values:
                raise ValueError("duplicate EXIT_CODE")
            values[key] = value
    return values


def exit_code(value):
    """Accept a JSON integer or a decimal receipt, never a wrapped process status."""
    if isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]{0,2}", value):
        value = int(value)
    if type(value) is not int or not 0 <= value <= 255:
        raise ValueError("invalid exit code")
    return value


def fields(path, owner=None):
    return parse(read(path, owner))


def atomic(path, content, owner=None, mode=0o644):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        try:
            stream.write(content if isinstance(content, bytes) else content.encode())
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            if owner is not None and owner != os.getuid():
                os.fchown(stream.fileno(), owner, -1)
            os.replace(stream.name, path)
        finally:
            Path(stream.name).unlink(missing_ok=True)


def clock():
    # Same origin as /proc/uptime in the submission record.
    return time.clock_gettime(time.CLOCK_BOOTTIME)


def stamp():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def marker(path, reason):
    try:
        with path.open("x") as f:
            f.write("CANCEL_REASON=" + reason + "\n")
    except FileExistsError:
        pass


class StageStore:
    def __init__(self, state, logs=None):
        self.state = state
        self.logs = logs
        self.pending = state / "pending"
        self.running = state / "running"
        self.done = state / "done"
        self.kills = state / "kill"
        self.root = state / "staging"
        self.active = self.root / "active"
        self.history = self.root / "history"
        self.children = self.root / "children"
        self.jobs = self.root / "jobs"

    def inbox(self):
        for path in self.pending.glob("stage_*"):
            job = path.name[6:]
            if ID.fullmatch(job):
                yield job

    def active_job(self, job):
        j = json.loads(self.record(job).read_bytes())
        if (
            j["id"] != job
            or not ID.fullmatch(job)
            or j["phase"] not in TRANSITIONS
            or type(j["reserved"]) is not int
            or j["reserved"] <= 0
            or not math.isfinite(j["start"])
            or not isinstance(j["child"], str)
            or (j["child"] and not ID.fullmatch(j["child"]))
            or j["child"] == job
            or (j["phase"] == "HOLDING" and not j["child"])
            or (j["phase"] == "WAIT_MEMORY" and j["child"])
        ):
            raise ValueError("invalid active state")
        return j

    def counts_pending(self, name):
        """Charge the submitting account once, until the device child is claimed."""
        if ID.fullmatch(name):
            return not (self.children / name).exists()
        job = name.removeprefix("stage_")
        if job == name or not ID.fullmatch(job):
            return False
        try:
            j = self.active_job(job)
        except FileNotFoundError:
            return not (self.history / job).exists()
        except RECORD_ERRORS:
            return True
        return self.is_pending(j)

    def is_pending(self, j):
        return j["phase"] not in ("RELEASING", "DONE") and self.child_state(j) in (
            "-",
            "WAIT_DATA",
            "WAIT_DEVICE",
        )

    def record(self, job):
        return self.active / job

    def request(self, job):
        return self.pending / ("stage_" + job)

    def directory(self, job):
        return self.jobs / job

    def archive(self, task, suffix=""):
        if not ID.fullmatch(task):
            raise ValueError("invalid task ID for archive")
        return self.state / "archive" / archive_key(task) / (task + suffix)

    def locate(self, live, task, suffix=""):
        if live.exists() or not ID.fullmatch(task):
            return live
        return self.archive(task, suffix)

    def result(self, task):
        return self.locate(self.done / task, task)

    def log_file(self, task):
        return self.locate(self.logs / (task + ".log"), task, ".log")

    def parent_record(self, task):
        return self.locate(self.history / task, task, ".parent")

    def child_link(self, task):
        return self.locate(self.children / task, task, ".child")

    def read_history(self, task, live, suffix, reader=read):
        try:
            return reader(live)
        except FileNotFoundError:
            return reader(self.archive(task, suffix))

    def parent_of(self, task):
        try:
            pointer = self.read_history(task, self.children / task, ".child")
        except FileNotFoundError:
            return task
        parent = pointer.decode().strip()
        if not ID.fullmatch(parent):
            raise ValueError("invalid child link")
        return parent

    def read_job(self, job):
        try:
            return self.active_job(job)
        except FileNotFoundError:
            pass
        try:
            return json.loads(self.read_history(job, self.history / job, ".parent"))
        except FileNotFoundError:
            return self.from_request(job, fields(self.request(job)))

    @staticmethod
    def from_request(job, req):
        return dict(
            id=job,
            phase="WAIT_MEMORY",
            child="",
            user=req["SUBMIT_USER"],
            memory=req["MEMORY"],
            prepare=req["PREPARE"],
            interactive=req.get("INTERACTIVE") == "1",
            command=req["COMMAND"],
            start=float(req["STAGE_SUBMITTED"]),
        )

    def locked(self, j):
        # os.path.exists also handles private directories belonging to another UID.
        return j.get("locked") or os.path.exists(self.directory(j["id"]) / "share/locked")

    def child_state(self, j):
        child = j["child"]
        if not child:
            return "-"
        if self.result(child).exists():
            return "DONE"
        if (self.running / child).exists():
            locked = self.locked(j)
            return "RUNNING" if locked else "STARTING"
        if (self.pending / child).exists():
            return "WAIT_DEVICE"
        return "WAIT_DATA"

    def load_visible(self, unreadable=None):
        names = set(self.inbox())
        names.update(p.name for p in self.active.glob("*") if ID.fullmatch(p.name))
        for job in sorted(names):
            try:
                j = self.read_job(job)
                if j["phase"] != "DONE":
                    yield j
            except RECORD_ERRORS:
                if unreadable is not None:
                    unreadable.add(job)
                print(f"staging state unavailable: {job}", file=sys.stderr)

    def save(self, j):
        atomic(self.record(j["id"]), json.dumps(j))

    def transition(self, j, name):
        if name not in TRANSITIONS[j["phase"]]:
            raise ValueError(f"invalid staging transition {j['phase']} -> {name}")
        now = clock()
        j.setdefault("events", {"WAIT_MEMORY": j["start"]})[name] = now
        j.setdefault("elapsed", {})[j["phase"]] = round(max(0, now - j["start"]), 3)
        j.update(phase=name, start=now)
        self.save(j)

    def initialize(self, job):
        path = self.request(job)
        uid = path.lstat().st_uid
        raw = read(path, uid)
        req = parse(raw)
        if not math.isfinite(float(req["STAGE_SUBMITTED"])):
            raise ValueError("invalid submission time")
        if (
            req["SUBMIT_USER"] != pwd.getpwuid(uid).pw_name
            or not req["PREPARE"]
            or req["DEVICE"] in ("", "none")
        ):
            raise ValueError("invalid preparation request")
        j = self.from_request(job, req)
        j.update(
            uid=uid,
            reserved=size(req["MEMORY"]),
            boot=req["STAGE_BOOT"],
            submit=req["SUBMIT_TIME"],
            limits={
                k: int(req[k]) for k in ("MEMORY_TIMEOUT", "PREPARE_TIMEOUT", "QUEUE_TIMEOUT", "MAX_TIME")
            },
        )
        folder = self.directory(job)
        folder.mkdir(exist_ok=True)
        folder.chmod(0o755)
        atomic(folder / "request", raw, mode=0o600)
        atomic(folder / "env", read(path.with_suffix(".env"), uid, 8388608), mode=0o600)
        self.save(j)
        return j

    def finish(self, j):
        job, folder = j["id"], self.directory(j["id"])
        self.request(job).with_suffix(".env").unlink(missing_ok=True)
        self.request(job).unlink(missing_ok=True)
        for prefix in ("stage_", "cancel_"):
            (self.kills / (prefix + job)).unlink(missing_ok=True)
        if folder.exists():
            shutil.rmtree(folder)
        if j["phase"] != "DONE":
            j["finish"] = stamp()
            self.transition(j, "DONE")
        os.replace(self.record(job), self.history / job)

    def reconcile(self):
        for folder in (self.active, self.history, self.jobs, self.children):
            folder.mkdir(parents=True, exist_ok=True)
            folder.chmod(0o755)
        active = {}
        unreadable = set()
        for path in self.active.iterdir():
            if not ID.fullmatch(path.name):
                continue
            try:
                j = self.active_job(path.name)
                active[path.name] = j
            except RECORD_ERRORS as exc:
                # Never restart a missing owner or guess its reservation. Continue
                # to service timeouts, cancellations and releases for healthy jobs.
                unreadable.add(path.name)
                print(f"staging admission paused: unreadable {path.name}: {exc}", file=sys.stderr)
        for job in self.inbox():
            path = self.request(job)
            if job in active or job in unreadable:
                continue
            if (self.history / job).exists():
                path.unlink(missing_ok=True)
                continue
            try:
                active[job] = self.initialize(job)
            except (OSError, ValueError, KeyError) as exc:
                print(f"stage rejection {job}: {exc}", file=sys.stderr)
                atomic(
                    self.history / job,
                    json.dumps(
                        dict(
                            id=job,
                            child="",
                            phase="DONE",
                            user="?",
                            command="",
                            prepare="",
                            reason="invalid_request",
                            code=126,
                            finish=stamp(),
                        )
                    ),
                )
                if self.directory(job).exists():
                    shutil.rmtree(self.directory(job))
                path.unlink(missing_ok=True)
                path.with_suffix(".env").unlink(missing_ok=True)
        return active, bool(unreadable)
