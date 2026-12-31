"""Single-writer state machine for staging and the handoff to the device scheduler."""

import hashlib
import os
from pathlib import Path
import subprocess
import sys

import staging_worker as worker
from staging_preload import admission_ranks
from staging_store import ID, atomic, clock, exit_code, fields, marker, reserved_bytes, stamp
from submit_limits import load_policy


def link_child(store, j):
    child = j["child"]
    atomic(store.children / child, j["id"])
    # An interrupted publication is repaired by advance() under the same ID.
    (store.pending / f".{child}.task.tmp").unlink(missing_ok=True)


def allocate_child(store, j):
    allocator = Path(__file__).resolve().parent / "schedulers/_task_ids.sh"
    logs = store.logs or store.state.parent / "logs"
    result = subprocess.run(["/bin/bash", allocator, store.state, logs], stdout=subprocess.PIPE, text=True)
    child = result.stdout.strip()
    if result.returncode or not ID.fullmatch(child):
        raise OSError("cannot reserve a staged task ID")
    j["child"] = child
    j["events"]["WAIT_DATA"] = clock()
    store.save(j)
    link_child(store, j)


def publish(store, j):
    folder, child = store.directory(j["id"]), j["child"]
    req = fields(folder / "request")
    for key in (
        "PREPARE",
        "MEMORY",
        "MEMORY_TIMEOUT",
        "PREPARE_TIMEOUT",
        "QUEUE_TIMEOUT",
        "STAGE_SUBMITTED",
        "STAGE_BOOT",
    ):
        req.pop(key, None)
    req.update(SUBMIT_TIME=stamp(), STAGE_PARENT=j["id"])
    env = (folder / "env").read_bytes()
    orig = next((v[11:] for v in reversed(env.split(b"\0")) if v.startswith(b"PYTHONPATH=")), b"")
    extras = dict(
        TASK_STAGE_PARENT=j["id"],
        TASK_STAGE_MANIFEST_SHA256=j["manifest_sha256"],
        **worker.stage_environment(folder, j, "device", os.fsdecode(orig)),
    )
    env += b"".join(os.fsencode(k + "=" + v) + b"\0" for k, v in extras.items())
    # Commit intent first. Recovery never replays a possibly consumed command.
    record_bytes = "".join(f"{k}={v}\n" for k, v in req.items()).encode()
    atomic(folder / "claim", hashlib.sha256(record_bytes + env).digest(), mode=0o600)
    store.transition(j, "HOLDING")
    atomic(store.pending / (child + ".env"), env, j["uid"], 0o600)
    atomic(store.pending / child, record_bytes, j["uid"])


def expired(j, key):
    limit = j["limits"][key]
    return limit and clock() - j["start"] >= limit


def fail(store, j, reason, code=1):
    if "reason" not in j:
        failed = j["phase"]
        if failed == "HOLDING":
            if store.locked(j):
                failed = "RUNNING"
            elif "claimed" in j or (store.running / j["child"]).exists():
                failed = "STARTING"
            else:
                failed = "WAIT_DEVICE"
        j.update(reason=reason, code=code, failed_phase=failed)
        store.save(j)


def cancel_reason(store, j):
    job = j["id"]
    try:
        req = fields(store.directory(job) / "request")
    except (OSError, ValueError):
        return "request_lost"
    if j["boot"] != worker.BOOT:
        return "host_restarted"
    if req.get("CI_CLIENT_BOUND") == "1" and (
        req.get("CI_CLIENT_BOOT_ID") != worker.BOOT
        or worker.identity(req.get("CI_CLIENT_PID")) != req.get("CI_CLIENT_START_TICKS")
    ):
        return "client_lost"
    if (store.kills / ("stage_" + job)).exists():
        try:
            if fields(store.kills / ("stage_" + job)).get("CANCEL_REASON") == "signal":
                return "signal"
        except (OSError, ValueError):
            pass
        return "user_cancel"
    if (store.kills / ("cancel_" + job)).exists() and not (
        j["child"] and ((store.running / j["child"]).exists() or (store.done / j["child"]).exists())
    ):
        try:
            reason = fields(store.kills / ("cancel_" + job)).get("CANCEL_REASON")
        except (OSError, ValueError):
            reason = None
        return "device_queue_timeout" if reason == "device_queue_timeout" else "user_cancel"
    return ""


def read_receipt(store, j, result):
    """Recover a missing or malformed device result after its supervisor has exited."""
    try:
        info = fields(result)
        code = exit_code(info["EXIT_CODE"])
        if "STAGE_CLAIM" in info:
            j["claimed"] = float(info["STAGE_CLAIM"])
        if "STAGE_MAX_TIME" in info:
            j["effective_max_time"] = int(info["STAGE_MAX_TIME"])
    except (FileNotFoundError, KeyError, ValueError) as error:
        # With no running supervisor left, retrying a damaged terminal
        # record forever would hold the producer and its reservation.
        missing = isinstance(error, FileNotFoundError)
        fail(store, j, "child_missing" if missing else "invalid_child_result", 143 if missing else 125)
        code = j["code"]
        accounting = "not_started" if missing and "claimed" not in j else "unknown"
        atomic(
            result,
            f"SUBMIT_USER={j['user']}\nSUBMIT_TIME={j['submit']}\nCOMMAND={j['command']}\n"
            f"DEVICE=none\nACCOUNTING_STATE={accounting}\nFINISH_TIME={stamp()}\n"
            f"EXIT_CODE={code}\nCANCEL_REASON={j['reason']}\n",
        )
        info = fields(result)
    return info, code


def child_result(store, j):
    """Do not retire the producer until the child supervisor has finished sweeping."""
    child = j["child"]
    if not child:
        return True
    if (store.running / child).exists():
        if "reason" in j and not (store.done / child).exists():
            marker(store.kills / child, j["reason"])
        return False
    result = store.done / child
    if not result.exists() and (store.pending / child).is_file() and "reason" not in j:
        return False
    info, code = read_receipt(store, j, result)
    (store.pending / child).unlink(missing_ok=True)
    (store.pending / (child + ".env")).unlink(missing_ok=True)
    j["child_exit"] = code
    j["events"]["child_done"] = clock()
    if j["phase"] == "HOLDING":
        j["elapsed"]["WAIT_DEVICE"] = round(max(0, j.get("claimed", clock()) - j["start"]), 3)
    j["device"] = info.get("DEVICE", "none")
    j["device_start"] = info.get("START_TIME")
    j["device_finish"] = info.get("FINISH_TIME")
    if code:
        reason = "device_rejected" if info.get("ACCOUNTING_STATE") == "not_started" else "device_failed"
        fail(store, j, info.get("CANCEL_REASON", reason), code)
    j.setdefault("code", code)
    return True


def release(store, j, grace, cleanup_grace):
    folder = store.directory(j["id"])
    if j["phase"] != "RELEASING":
        store.transition(j, "RELEASING")
    if not folder.exists():
        store.finish(j)
        return
    if "released" not in j:
        if not worker.release_readers(folder):
            if not j.get("waiting_for_readers"):
                j["waiting_for_readers"] = True
                store.save(j)
            return
        j.pop("waiting_for_readers", None)
        j["released"] = clock()
        store.save(j)
    age = clock() - j["released"]
    # A successful producer may still be closing large snapshots after the
    # device is free. A kill request during cleanup keeps the old deadline.
    normal = (
        j.get("child_exit") == 0
        and "reason" not in j
        and not (store.kills / ("stage_" + j["id"])).exists()
    )
    if not worker.workers_stopped(j, folder, age, grace, cleanup_grace if normal else None):
        return
    if "pid" in j and "prepare_exit" not in j:
        code = worker.prepare_exit(store, j)
        j["prepare_exit"] = code
        if code != 0 and "HOLDING" in j["events"] and j.get("reason") != "snapshot_lost":
            j["cleanup_error"] = "prepare_cleanup_failed"
            fail(store, j, "prepare_cleanup_failed", code or 1)
        store.save(j)
    store.finish(j)


def check_cancel(store, j):
    reason = cancel_reason(store, j)
    if reason:
        fail(store, j, reason, 124 if reason == "device_queue_timeout" else 143)


def preparation_ok(store, j):
    check_cancel(store, j)
    if not worker.alive(j):
        j["prepare_exit"] = worker.prepare_exit(store, j)
        fail(store, j, "prepare_exited", j["prepare_exit"] or 1)
    if expired(j, "PREPARE_TIMEOUT"):
        fail(store, j, "prepare_timeout", 124)
    return "reason" not in j


def prepare(store, j):
    if not preparation_ok(store, j):
        return
    folder = store.directory(j["id"])
    if not j["child"] and (folder / "share/snapshot").is_file():
        allocate_child(store, j)
    if j["child"] and (folder / "share/manifest.json").is_file():
        j["manifest_sha256"] = worker.manifest_digest(folder, j)
        # A large manifest can race cancellation, exit or the preparation deadline.
        if preparation_ok(store, j):
            publish(store, j)


def monitor_child(store, j):
    child = j["child"]
    if not worker.alive(j):
        fail(store, j, "snapshot_lost")
    if not j.get("locked") and store.locked(j):
        j["locked"] = True
        store.save(j)
    if (store.running / child).exists() and "effective_max_time" not in j:
        try:
            data = fields(store.running / child)
            if "STAGE_MAX_TIME" in data:
                j["effective_max_time"] = int(data["STAGE_MAX_TIME"])
                j["claimed"] = float(data["STAGE_CLAIM"])
                store.save(j)
        except FileNotFoundError:
            pass
    if (store.pending / child).exists() and expired(j, "QUEUE_TIMEOUT"):
        fail(store, j, "device_queue_timeout", 124)


def admit(store, j, budget, mode, wait_reason):
    check_cancel(store, j)
    # A new submission can miss one ordering snapshot. A lost inbox entry
    # can never appear in a later one, even if the private copy is intact.
    if wait_reason == "preload_turn" and not store.request(j["id"]).is_file():
        fail(store, j, "request_lost")
    if j["reserved"] > budget:
        fail(store, j, "over_budget")
    if expired(j, "MEMORY_TIMEOUT"):
        if wait_reason:
            j.setdefault("wait_reason", wait_reason)
        fail(store, j, "memory_timeout", 124)
    if "reason" in j:
        return
    if wait_reason:
        if j.get("wait_reason") != wait_reason:
            j["wait_reason"] = wait_reason
            store.save(j)
    else:
        j.pop("wait_reason", None)
        worker.launch(store, j, mode)


def advance(store, j, *, budget, mode, grace, cleanup_grace, wait_reason):
    if j["phase"] == "DONE":
        store.finish(j)
        return
    if j["phase"] == "RELEASING":
        release(store, j, grace, cleanup_grace)
        return
    # The daemon may have stopped between persisting the assigned child ID
    # and writing its reverse lookup. Repair it before any device publication.
    if j["child"] and not (store.children / j["child"]).exists():
        link_child(store, j)
    if j["phase"] == "WAIT_MEMORY":
        admit(store, j, budget, mode, wait_reason)
        if "reason" not in j:
            return
    elif j["phase"] == "STAGING":
        prepare(store, j)
        if "reason" not in j:
            return
    elif j["phase"] == "HOLDING":
        check_cancel(store, j)
        monitor_child(store, j)
    if child_result(store, j):
        release(store, j, grace, cleanup_grace)


def admission_wait(j, paused, ranks, remaining, slots, preparing):
    if paused:
        return "admission_paused"
    if ranks is not None and j["id"] not in ranks:
        return "preload_turn"
    if j["reserved"] > remaining:
        return "memory_budget"
    if slots and preparing >= slots:
        return "prepare_slots"
    return None


def tick(
    store, *, budget, slots, mode, grace, cleanup_grace=None, paused=False,
    submit_limits=None, lookahead=0, order=(), docker_only=False,
):
    jobs, unreadable = store.reconcile()
    policy = None
    if submit_limits is not None and submit_limits.exists():
        try:
            policy = load_policy(submit_limits)
        except (OSError, ValueError) as exc:
            # A bad edit must not prevent existing producers from releasing memory.
            print(f"staging admission paused: {exc}", file=sys.stderr)
            paused = True
    paused = paused or unreadable
    ranks = None
    if lookahead and not paused:
        try:
            ranks = admission_ranks(store, jobs, order, lookahead)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            print(f"staging admission paused: {exc}", file=sys.stderr)
            paused = True
    priority = ranks or {}
    if not lookahead and not paused:
        # Without a position limit the daemon sends only the emergency prefix.
        # Rank those parents first, without denying admission to other jobs.
        parents = (line[6:].strip() for line in order if line.startswith("stage_"))
        priority = {name: position for position, name in enumerate(parents)}
    fallback = lookahead or len(priority)
    active = jobs.values()
    used = reserved_bytes(active)
    preparing = sum(j["phase"] == "STAGING" for j in active)
    for j in sorted(active, key=lambda r: (priority.get(r["id"], fallback), r["start"], r["id"])):
        old = j["phase"]
        try:
            # Preparation is itself a host command. Never launch it when the
            # daemon requires managed containers, including from old clients.
            if docker_only and old == "WAIT_MEMORY":
                fail(store, j, "docker_required", 126)
            # initialize() verified the account against the original request owner.
            if policy:
                base, users = policy
                if users.get(j["user"], base).denied and store.is_pending(j):
                    fail(store, j, "submission_denied", 75)
            wait_reason = admission_wait(j, paused, ranks, budget - used, slots, preparing)
            advance(
                store, j, budget=budget, mode=mode, grace=grace,
                cleanup_grace=cleanup_grace, wait_reason=wait_reason,
            )
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, OverflowError) as exc:
            print(f"stage failure {j['id']}: {exc}", file=sys.stderr)
            fail(store, j, "stage_error")
            # Retry recovery on the next tick, retaining all reservations.
        if old == "WAIT_MEMORY" and j["phase"] == "STAGING":
            used += j["reserved"]
            preparing += 1


def check_child(store, child):
    j = store.read_job(store.parent_of(child))
    if (
        j["phase"] != "HOLDING"
        or j["child"] != child
        or "reason" in j
        or cancel_reason(store, j)
        or not worker.alive(j)
        or expired(j, "QUEUE_TIMEOUT")
    ):
        return False
    try:
        worker.validate_claim(store, j)
    except (ValueError, OSError, KeyError) as exc:
        print(f"{child} invalid staging handoff: {exc}", file=sys.stderr)
        sys.exit(2)
    return worker.alive(j) and not expired(j, "QUEUE_TIMEOUT")
