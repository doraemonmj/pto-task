"""Preparation process, manifest checks and last-reader handoff. No scheduling policy."""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import pwd
import signal
import subprocess

import task_staging
from staging_store import atomic, fields, read

BOOT = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
APP = Path(__file__).resolve().parent


def identity(pid):
    try:
        info = Path(f"/proc/{int(pid)}/stat").read_text().rsplit(") ", 1)[1].split()
        return info[19] if info[0] not in ("Z", "X") else None
    except (OSError, ValueError, IndexError, TypeError):
        return None


def stage_environment(folder, j, role, pythonpath):
    return dict(
        TASK_STAGE_ROLE=role,
        TASK_STAGE_DIR=str(folder / "share"),
        TASK_STAGE_BYTES=str(j["reserved"]),
        PYTHONPATH=str(APP) + (os.pathsep + pythonpath if pythonpath else ""),
    )


def launch(store, j, mode):
    folder = store.directory(j["id"])
    req = fields(folder / "request")
    env = {}
    for value in (folder / "env").read_bytes().split(b"\0"):
        if b"=" in value:
            key, val = os.fsdecode(value).split("=", 1)
            env[key] = val
    for key in ("TASK_DEVICE", "TASK_FREQ_MHZ", "NPU_LOCKED_DEVICE", "ASCEND_RT_VISIBLE_DEVICES"):
        env.pop(key, None)
    share = folder / "share"
    share.mkdir(mode=0o700)
    account = pwd.getpwuid(j["uid"])
    drop = {}
    if mode == "HwHiAiUser" and os.getuid() == 0 and account.pw_uid:
        os.chown(share, account.pw_uid, account.pw_gid)
        drop = dict(
            user=account.pw_uid,
            group=account.pw_gid,
            extra_groups=os.getgrouplist(account.pw_name, account.pw_gid),
        )
    j["run_uid"] = drop.get("user", os.getuid())
    atomic(folder / "readers", "", j["run_uid"], 0o600)
    env.update(
        TASKQUEUE_INSIDE="1",
        TASKQUEUE_TASK_ID=j["id"],
        **stage_environment(folder, j, "prepare", env.get("PYTHONPATH")),
    )
    # Persist the reservation before launch. A child may not run until its PID is durable.
    store.transition(j, "STAGING")
    with (store.logs / (j["id"] + ".log")).open("xb") as output:
        proc = subprocess.Popen(
            [
                "/bin/bash",
                "-c",
                # The tick exits before the producer does. Keep its exit code
                # available even if the daemon restarts during cleanup.
                'read -r go || exit 125; /bin/bash -c "$1" </dev/null; rc=$?; '
                'printf "%s" "$rc" > "$TASK_STAGE_DIR/prepare.exit"; exit "$rc"',
                "prepare",
                j["prepare"],
            ],
            cwd=req["WORK_DIR"],
            env=env,
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=output,
            stderr=subprocess.STDOUT,
            **drop,
        )
        j.update(pid=proc.pid, ticks=identity(proc.pid))
        store.save(j)
        with proc.stdin:
            proc.stdin.write(b"go\n")


def alive(j):
    return j.get("ticks") and j["boot"] == BOOT and identity(j["pid"]) == j["ticks"]


def residual_workers(j, folder):
    """A preparation helper can survive its leader, even in a new session."""
    if not j.get("ticks") or j["boot"] != BOOT:
        return
    # A recycled PID can now refer to another session. Only inspect exact
    # environment markers in that case.
    reused = identity(j["pid"]) not in (None, j["ticks"])
    markers = {os.fsencode("TASKQUEUE_TASK_ID=" + j["id"]),
               os.fsencode("TASK_STAGE_DIR=" + str(folder / "share"))}
    for proc in Path("/proc").glob("[0-9]*"):
        try:
            if proc.stat().st_uid != j["run_uid"]:
                continue
            pid = int(proc.name)
            ticks = identity(pid)
            if not ticks or int(ticks) < int(j["ticks"]):
                continue
            if (not reused and os.getsid(pid) == j["pid"]) or markers.issubset(
                (proc / "environ").read_bytes().split(b"\0")
            ):
                if identity(pid) == ticks:
                    yield pid, ticks
        except OSError:
            continue


def prepare_exit(store, j):
    try:
        code = int(read(store.directory(j["id"]) / "share/prepare.exit", j["run_uid"], 4))
        return code if 0 <= code <= 255 else None
    except (OSError, ValueError):
        return None


def release_readers(folder):
    """Publish release only under an exclusive lease. False means retry next tick."""
    try:
        lease = (folder / "readers").open("rb")
    except FileNotFoundError:
        return True  # Failed or cancelled before launch.
    with lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        (folder / "release").touch()
        return True


def workers_stopped(j, folder, age, grace, cleanup_grace=None):
    if alive(j):
        abort = "reason" in j and not (folder / "share/manifest.json").exists()
        term_after = grace if cleanup_grace is None else cleanup_grace
        if age >= max(1, term_after) or abort:
            try:
                os.killpg(j["pid"], signal.SIGKILL if age >= term_after + grace else signal.SIGTERM)
            except ProcessLookupError:
                pass
        return False
    leftover = list(residual_workers(j, folder))
    if leftover:
        for pid, ticks in leftover:
            try:
                if identity(pid) != ticks:
                    continue
                os.kill(pid, signal.SIGKILL if age >= grace else signal.SIGTERM)
            except ProcessLookupError:
                pass
        return False
    return True


def manifest_digest(folder, j, expected=None):
    data = read(folder / "share/manifest.json")
    digest = hashlib.sha256(data).hexdigest()
    if expected is not None and digest != expected:
        raise ValueError("staging manifest changed while queued")
    task_staging.validate(json.loads(data), j["reserved"], j["pid"])
    return digest


def validate_claim(store, j):
    """Run only in the short-lived check process. Drops privileges permanently."""
    child = j["child"]
    folder = store.directory(j["id"])
    work_dir = fields(folder / "request")["WORK_DIR"]
    record_bytes = read(store.pending / child, j["uid"])
    env = read(store.pending / (child + ".env"), j["uid"], 8388608)
    if hashlib.sha256(record_bytes + env).digest() != read(folder / "claim"):
        raise ValueError("staged command or environment changed")
    if os.getuid() == 0 and j["run_uid"]:
        account = pwd.getpwuid(j["run_uid"])
        os.initgroups(account.pw_name, account.pw_gid)
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)
    if not os.path.isdir(work_dir) or not os.access(work_dir, os.X_OK):
        raise ValueError("working directory is no longer accessible")
    manifest_digest(folder, j, j["manifest_sha256"])
