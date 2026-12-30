"""Admin-only, expiring emergency grants and individual pending-task boosts."""

import fcntl
import os
from pathlib import Path
import pwd
import re
import stat
import sys
import syslog
import tempfile
import time
from contextlib import ExitStack, contextmanager

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from staging_store import ID as TASK_ID, StageStore

TTL_NS = 30 * 60 * 1_000_000_000
EMERGENCY_DEFAULT_MINUTES = 5
EMERGENCY_MAX_MINUTES = 12 * 60


def pending_stamp(state, task_id):
    """Bind the decision to this publication, even if an ID is later reused."""
    try:
        info = (state / "pending" / task_id).lstat()
    except FileNotFoundError:
        return None
    store = StageStore(state)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (store.kills / task_id).exists():
        return None
    if (store.children / task_id).is_file():
        parent = store.parent_of(task_id)
        if any((store.kills / (prefix + parent)).exists() for prefix in ("cancel_", "stage_")):
            return None
    return info.st_ctime_ns


def ledger_lines(ledger):
    try:
        info = ledger.lstat()
    except FileNotFoundError:
        return []
    if not stat.S_ISREG(info.st_mode) or info.st_uid or info.st_mode & 0o022:
        raise ValueError(f"优先级记录权限异常: {ledger}")
    try:
        return ledger.read_text(encoding="ascii").splitlines()
    except FileNotFoundError:
        return []


def active_boosts(ledger, state, now):
    # File order is dispatch order. The scheduler matches these same fields
    # against its existing batched stat snapshot, without running Python.
    active = {}
    for line in ledger_lines(ledger):
        fields = line.split()
        if len(fields) != 3 or not TASK_ID.fullmatch(fields[0]):
            continue
        task_id, stamp, expiry = fields
        if not all(re.fullmatch(r"[1-9][0-9]{18}", n) for n in (stamp, expiry)):
            continue
        if int(expiry) > now and pending_stamp(state, task_id) == int(stamp):
            active[task_id] = (int(stamp), int(expiry))
    return active


def reorder(active, requested, action, now):
    """Keep the ordering policy independent of locks and storage."""
    if action == "unboost":
        for task_id in requested:
            if task_id not in active:
                raise ValueError(f"{task_id} 当前没有置顶")
        entries = {}
    else:
        entries = {task_id: (stamp, now + TTL_NS) for task_id, stamp in requested.items()}
    entries.update((i, v) for i, v in active.items() if i not in requested)
    return entries


def publish(ledger, entries):
    if not entries:
        ledger.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile("w", dir=ledger.parent, delete=False) as out:
        try:
            for key, (stamp, expiry) in entries.items():
                out.write(f"{key} {stamp} {expiry}\n")
            out.flush()
            os.fchmod(out.fileno(), 0o644)
            os.replace(out.name, ledger)
        finally:
            Path(out.name).unlink(missing_ok=True)


@contextmanager
def locked_ledger(ledger, state):
    if os.geteuid() != 0:
        raise PermissionError("只有 root 可以调整紧急队列或置顶任务")
    directory = ledger.parent.lstat()
    if not stat.S_ISDIR(directory.st_mode) or directory.st_uid or directory.st_mode & 0o022:
        raise ValueError("优先级记录目录必须由 root 管理且不可由其他用户写入")

    with ExitStack() as locks:
        # Serialize administrators, then publish between dispatch snapshots.
        lock = locks.enter_context((ledger.parent / ".priority.lock").open("a"))
        fcntl.flock(lock, fcntl.LOCK_EX)
        dispatch = state / "running" / ".dispatch-lock.env"
        if dispatch.exists():
            fcntl.flock(locks.enter_context(dispatch.open("rb")), fcntl.LOCK_EX)
        yield locks


def update(action, ledger, state, ids):
    if action not in ("boost", "unboost") or not ids:
        raise ValueError("请指定 boost 或 unboost 和至少一个任务 ID")
    if len(set(ids)) != len(ids) or not all(TASK_ID.fullmatch(i) for i in ids):
        raise ValueError("任务 ID 格式错误或重复")
    with locked_ledger(ledger, state) as locks:
        requested = {}
        for task_id in ids:
            stamp = pending_stamp(state, task_id)
            if stamp is None:
                raise ValueError(f"{task_id} 不在 Pending 队列或已请求取消")
            # The CLI cancel path and legacy daemons lock this same inode.
            fd = os.open(state / "pending" / task_id, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            locks.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if os.fstat(fd).st_ctime_ns != stamp or pending_stamp(state, task_id) != stamp:
                raise ValueError(f"{task_id} 的排队状态已变化，请重试")
            requested[task_id] = stamp

        now = time.time_ns()
        active = active_boosts(ledger, state, now)
        publish(ledger, reorder(active, requested, action, now))

    # Logging should not hold up the next dispatch.
    actor = os.environ.get("SUDO_USER", "root")
    syslog.openlog("pto-task", facility=syslog.LOG_AUTHPRIV)
    for task_id in ids:
        syslog.syslog(syslog.LOG_NOTICE, f"admin={actor} priority={action} task={task_id}")


def emergency(action, ledger, state, aging, args):
    if not args or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", args[0]):
        raise ValueError("请指定一个有效的用户名")
    user, *options = args
    grant = action == "emergency-grant"
    minutes = EMERGENCY_DEFAULT_MINUTES
    if options:
        if (not grant or len(options) != 2 or options[0] != "--minutes"
                or not re.fullmatch(r"[1-9][0-9]{0,2}", options[1])
                or int(options[1]) > EMERGENCY_MAX_MINUTES):
            raise ValueError(f"仅 grant 可指定 --minutes，时长为 1 到 {EMERGENCY_MAX_MINUTES} 分钟")
        minutes = int(options[1])
    if grant:
        if int(aging) <= 0:
            raise ValueError("PRIORITY_AGING_SECONDS=0 已关闭优先排序")
        try:
            pwd.getpwnam(user)
        except KeyError:
            raise ValueError(f"用户 {user} 不存在") from None

    with locked_ledger(ledger, state):
        # Match priority_load_emergency. Do not renew a grant by replaying a
        # command, and never carry a permanent or future grant into a rewrite.
        now = int(time.time())
        active = {}
        for line in ledger_lines(ledger):
            match = re.fullmatch(r"([A-Za-z0-9_][A-Za-z0-9_.-]*) ([1-9][0-9]{9}) ([1-9][0-9]{9})", line)
            if match:
                name, start, expiry = match.groups()
                if int(start) <= now < int(expiry) <= int(start) + EMERGENCY_MAX_MINUTES * 60:
                    active[name] = (int(start), int(expiry))
        if grant:
            if user in active:
                raise ValueError(f"{user} 已有紧急授权，不能续期")
            until = now + minutes * 60
            active[user] = (now, until)
        else:
            if user not in active:
                raise ValueError(f"{user} 当前没有紧急授权")
            _, until = active.pop(user)
        publish(ledger, active)

    actor = os.environ.get("SUDO_USER", "root")
    syslog.openlog("pto-task", facility=syslog.LOG_AUTHPRIV)
    syslog.syslog(syslog.LOG_NOTICE, f"admin={actor} priority={action} user={user} expiry={until}")
    if grant:
        print(f"已开启 {user} 的紧急队列权限，{minutes} 分钟后自动失效")
    else:
        print(f"已撤销 {user} 的紧急队列权限")


def main(action, path, state_dir, aging, *ids):
    ledger, state = Path(path), Path(state_dir)
    if action in ("emergency-grant", "emergency-revoke"):
        return emergency(action, ledger, state, aging, ids)
    if action == "list":
        for rank, (task_id, (_, expiry)) in enumerate(
            active_boosts(ledger, state, time.time_ns()).items(), 1
        ):
            until = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(expiry // 10**9))
            print(f"置顶 #{rank}  {task_id}  到期 {until}")
        return
    if action == "boost" and int(aging) <= 0:
        raise ValueError("PRIORITY_AGING_SECONDS=0 已关闭优先队列")
    update(action, ledger, state, ids)
    print("已置顶（最长 30 分钟）" if action == "boost" else "已撤销置顶", *ids)


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except (ValueError, OSError) as exc:
        sys.exit(f"错误: {exc}")
