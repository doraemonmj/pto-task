"""Command-line entry point for staged jobs and daemon ticks."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import pwd
import select
import shutil
import signal
import stat
import sys
import time

# Installed scripts run with python -I. Resolve siblings only from this app directory.
if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from staging_store import ID, StageStore, clock, exit_code, fields, marker, reserved_bytes, size


def describe(j, status):
    child = j["child"] or "-"
    if j.get("wait_reason") and (j["phase"] == "WAIT_MEMORY" or j.get("reason") == "memory_timeout"):
        status = "wait=" + j["wait_reason"]
    print(
        f"{j['id']}  {j['phase']}  [user={j['user']}] {j.get('memory', '')}  child={child} {status}"
        f"  {j.get('reason', '')} {j['prepare']}"
    )
    if child != "-" and status in ("WAIT_DATA", "DONE"):
        print(f"  {child}  {status}  parent={j['id']}  exit={j.get('child_exit', '-')}")


def request_cancel(path, reason):
    try:
        marker(path, reason)
    except OSError as exc:
        action = "无法写入取消请求，任务可能仍在执行"
        if not exc.filename:
            exc.filename = str(path)
        try:
            from queue_errors import describe as describe_error
        except ImportError:
            raise ValueError(f"{action}，{exc}。请管理员检查 queue_errors.py 是否安装完整。") from exc
        raise ValueError(describe_error(action, exc)) from exc


def cancel_pending(store, job, reason):
    """The scheduler takes a shared lock on the child during the claim."""
    j = store.read_job(job)
    child = j["child"]
    path = store.pending / child if child else None
    if path and path.is_file():
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return False
        with os.fdopen(fd, "rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            if not path.is_file():
                return False
            request_cancel(store.kills / ("cancel_" + job), reason)
            return True
    if not store.is_pending(j):
        return False
    request_cancel(store.kills / ("cancel_" + job), reason)
    return True


def control(store, task, op, timeout):
    if timeout < 0:
        raise ValueError("timeout must be nonnegative")
    job = store.parent_of(task)
    j = store.read_job(job)
    if op == "status":
        if j["phase"] != "DONE":
            j["current_seconds"] = round(max(0, clock() - j["start"]), 3)
        describe(j, store.child_state(j))
        print(json.dumps(j, ensure_ascii=False))
        return 0
    if op in ("cancel", "kill"):
        if j["phase"] == "DONE":
            return 0
        if op == "cancel":
            if os.getuid() not in (0, pwd.getpwnam(j["user"]).pw_uid):
                raise PermissionError("only the submitter may --cancel")
            if not cancel_pending(store, job, "user_cancel"):
                raise ValueError("already claimed; use --kill")
        else:
            request_cancel(store.kills / ("stage_" + job), "user_cancel")
        print("已发送取消请求: " + job)
        return 0
    if op == "log":
        stream_logs(store, task, j, {})
        return 0
    return follow(store, job, task, timeout, j.get("interactive"))


def forward_input(path):
    """Read only with an open FIFO. Raw reads avoid hiding lines from select()."""
    if not path.exists() or not select.select([sys.stdin], [], [], 0)[0]:
        return True
    try:
        fifo = os.open(path, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fifo, "wb", buffering=0) as writer:
            if stat.S_ISFIFO(os.fstat(fifo).st_mode):
                line = os.read(sys.stdin.fileno(), 4096)
                if not line:
                    return False
                writer.write(line)
    except OSError:
        pass
    return True


def stream_logs(store, task, j, offsets):
    job = j["id"]
    for tid in (job, j["child"]):
        if not tid or (task != job and tid != task):
            continue
        try:
            with store.read_history(
                tid, store.logs / (tid + ".log"), ".log", lambda path: path.open("rb")
            ) as f:
                if tid not in offsets:
                    print(f"=== {'prepare' if tid == job else 'device'} {tid} ===", flush=True)
                f.seek(offsets.get(tid, 0))
                shutil.copyfileobj(f, sys.stdout.buffer)
                sys.stdout.buffer.flush()
                offsets[tid] = f.tell()
        except FileNotFoundError:
            pass


def follow(store, job, task, timeout, interactive):
    offsets = {}
    forward = interactive and sys.stdin.isatty()

    def interrupt(sig, frame):
        request_cancel(store.kills / ("stage_" + job), "signal")
        sys.exit(130 if sig == signal.SIGINT else 143)

    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(sig, interrupt)
    deadline = None
    while True:
        j = store.read_job(job)
        # Observe completion before the last read. The child can append output
        # and publish its receipt between two polls, even during parent cleanup.
        if task != job and store.result(task).exists():
            code = exit_code(store.read_history(task, store.done / task, "", fields)["EXIT_CODE"])
            stream_logs(store, task, j, offsets)
            return code
        stream_logs(store, task, j, offsets)
        if j["phase"] == "DONE":
            code = exit_code(j["code"])
            wait = j.get("wait_reason") if j.get("reason") == "memory_timeout" else None
            detail = f" wait={wait}" if wait else ""
            print(f"=== {job} {j.get('reason', 'completed')}{detail} (exit={j['code']}) ===")
            return code
        if forward and j["child"]:
            forward = forward_input(store.state / "fifo" / j["child"])
        if timeout and store.child_state(j) == "WAIT_DEVICE":
            if deadline is None:
                deadline = clock() + timeout
            if clock() >= deadline:
                cancel_pending(store, job, "device_queue_timeout")
                timeout = 0
        time.sleep(0.1)


def format_bytes(value):
    for unit in ("GiB", "MiB", "KiB"):
        scale = size("1" + unit)
        if value >= scale:
            return f"{value / scale:.2f}".rstrip("0").rstrip(".") + " " + unit
    return f"{value} B"


def memory_summary(budget, used):
    try:
        limit = memory_budget(budget)
    except (ValueError, OSError):
        return "内存预算配置异常"
    total = format_bytes(limit)
    reserved = "未知" if used is None else format_bytes(used)
    remaining = "未知" if used is None else format_bytes(max(0, limit - used))
    if budget == "auto":
        total += "（自动）"
    available = "未知"
    try:
        with open("/proc/meminfo") as meminfo:
            for line in meminfo:
                if line.startswith("MemAvailable:"):
                    available = format_bytes(int(line.split()[1]) * 1024)
                    break
    except (OSError, ValueError, IndexError):
        pass
    return "\t".join((total, reserved, remaining, available))


def list_jobs(store, pattern=None, budget=None):
    unreadable = set()
    jobs = store.load_visible(unreadable)
    if budget is not None:
        # Use the same snapshot for both the configuration header and task rows.
        jobs = list(jobs)
        print(memory_summary(budget, None if unreadable else reserved_bytes(jobs)))
    for j in jobs:
        if pattern is not None:
            if pattern in j["command"] or pattern in j["prepare"]:
                print(j["id"])
            continue
        status = store.child_state(j)
        # A separate, machine-readable row lets --list reuse this snapshot.
        if status in ("STARTING", "RUNNING"):
            print("@" + j["child"], status)
        describe(j, status)


def memory_budget(value):
    """Use the same stable host limit for submission and scheduler admission."""
    if value == "auto":
        pages = os.sysconf("SC_PHYS_PAGES")
        page_size = os.sysconf("SC_PAGE_SIZE")
        if pages <= 0 or page_size <= 0:
            raise ValueError("cannot determine physical memory, set MEMORY_BUDGET")
        return min(pages * page_size // 8, 256 << 30)
    return 0 if value == "0" else size(value)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("state", type=Path)
    parser.add_argument("logs", type=Path)
    parser.add_argument(
        "op",
        choices="clean tick size recent list find check status cancel kill wait log".split(),
    )
    parser.add_argument("arg", nargs="?")
    parser.add_argument("--budget")
    parser.add_argument("--submit-limits", type=Path)
    parser.add_argument("--slots", type=int)
    parser.add_argument("--grace", type=int)
    parser.add_argument("--cleanup-grace", type=int)
    parser.add_argument("--lookahead", type=int, default=0)
    parser.add_argument("--emergency-order", action="store_true")
    parser.add_argument("--mode")
    parser.add_argument("--no-accounting", action="store_true")
    parser.add_argument("--paused", action="store_true")
    parser.add_argument("--docker-only", action="store_true")
    parser.add_argument("--timeout", type=int, default=0)
    args = parser.parse_args()
    store = StageStore(args.state, args.logs)
    if args.op in ("tick", "size"):
        if args.budget is None:
            parser.error("--budget is required")
        args.budget = memory_budget(args.budget)
    if args.op == "clean":
        from task_history import Cleanup

        return Cleanup(store, int(args.arg)).run(not args.no_accounting)
    elif args.op == "tick":
        from staging_scheduler import tick

        tick(
            store,
            budget=args.budget,
            slots=args.slots,
            mode=args.mode,
            grace=args.grace,
            cleanup_grace=args.cleanup_grace,
            lookahead=args.lookahead,
            order=sys.stdin if args.lookahead or args.emergency_order else (),
            paused=args.paused,
            docker_only=args.docker_only,
            submit_limits=args.submit_limits,
        )
    elif args.op == "size":
        requested = size(args.arg)
        if requested > args.budget:
            raise ValueError(f"请求 {requested} 字节超过整机预算 {args.budget} 字节")
    elif args.op == "recent":
        from task_history import recent

        recent(store)
    elif args.op == "list":
        list_jobs(store, budget=args.budget)
    elif args.op == "find":
        list_jobs(store, args.arg)
    elif ID.fullmatch(args.arg or ""):
        if args.op == "check":
            from staging_scheduler import check_child

            return 0 if check_child(store, args.arg) else 1
        return control(store, args.arg, args.op, args.timeout)
    else:
        raise ValueError("invalid task ID")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, KeyError, ValueError) as exc:
        sys.exit(f"task-submit staging: {exc}")
