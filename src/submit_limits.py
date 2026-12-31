"""Per-account submission limits shared by task-submit and pto-task."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
import fcntl
import os
from pathlib import Path
import pwd
import re
import stat
import sys
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from staging_store import ID as TASK_ID, StageStore, fields

SECOND = 1_000_000_000
MINUTE = 60 * SECOND
USER_TABLE = re.compile(r'\[users\.(?:([A-Za-z0-9_-]+)|"([A-Za-z0-9_.-]+\$?)")\]')
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")


@dataclass(frozen=True)
class Limits:
    enabled: bool = False
    max_submits_per_minute: int = 3
    max_pending: int = 6
    include_running: bool = True

    @property
    def denied(self):
        return self.enabled and -1 in (self.max_submits_per_minute, self.max_pending)

    @property
    def task_limit(self):
        label = "排队+运行上限" if self.include_running else "排队上限"
        value = f"{self.max_pending} 个" if self.max_pending else "不限"
        return f"{label}：{value}"

    def describe(self):
        if not self.enabled:
            return "不限流"
        if self.denied:
            return "禁止提交"
        rate = self.max_submits_per_minute
        frequency = f"{rate} 次/分钟" if rate else "提交频率不限"
        return f"{frequency}，{self.task_limit}"


def load_policy(path):
    # Python 3.9/3.10 have no tomllib. Accept only the documented TOML tables,
    # literal booleans and decimal integers, never shell expressions.
    sections = {}
    fields = None
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.partition("#")[0].strip()
        if not line:
            continue
        invalid = f"{path} 第 {number} 行配置无效或重复"
        user = USER_TABLE.fullmatch(line)
        if line == "[default]" or user:
            name = (user[1] or user[2]) if user else None
            if name in sections:
                raise ValueError(invalid)
            sections[name] = fields = {}
            continue
        key, _, value = map(str.strip, line.partition("="))
        if fields is None or key in fields:
            raise ValueError(invalid)
        if key in ("enabled", "include_running") and value in ("true", "false"):
            fields[key] = value == "true"
        elif (key in ("max_pending", "max_submits_per_minute")
              and re.fullmatch(r"-1|0|[1-9][0-9]{0,18}", value) and int(value) < 2**63):
            fields[key] = int(value)
        else:
            raise ValueError(invalid)
    base = Limits(**sections.pop(None, {}))
    return base, {user: replace(base, **params) for user, params in sections.items()}


def show_policy(base, users):
    if base.denied:
        print("默认禁止提交")
    elif base.enabled:
        rate = f"{base.max_submits_per_minute} 次/分钟" if base.max_submits_per_minute else "不限"
        print(f"开启\t提交频率：{rate}\t{base.task_limit}")
    else:
        print("关闭")
    if users:
        print("、".join(f"{user}（{limits.describe()}）" for user, limits in sorted(users.items())))


class LimitExceeded(Exception):
    pass


def check_access(uid, base, users):
    limits = users.get(pwd.getpwuid(uid).pw_name, base) if users else base
    if limits.denied:
        raise LimitExceeded("当前账号禁止提交任务")
    return limits


def owned_records(directory, uid, *, running=False):
    with os.scandir(directory) as files:
        for entry in files:
            if not TASK_ID.fullmatch(entry.name.removeprefix("stage_")):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:  # claimed or cancelled during the scan
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            owner = info.st_uid
            # The root daemon replaces a claimed task with a verified snapshot.
            # Pending and legacy user-owned files still count by actual owner.
            if running and owner == 0 and not info.st_mode & 0o022:
                from task_identity import parse_uid
                try:
                    saved = parse_uid(fields(Path(entry.path), owner).get("SUBMIT_UID"))
                except FileNotFoundError:
                    continue
                if saved is not None:
                    owner = saved
            if owner == uid:
                yield entry.name


def count_submissions(state, uid, include_running):
    store = StageStore(state)
    # Claims rename pending -> running. Scan in that order and deduplicate
    # by submission ID if the same job is visible in both passes.
    jobs = {
        name.removeprefix("stage_")
        for name in owned_records(store.pending, uid)
        if store.counts_pending(name)
    }
    if include_running:
        for task in owned_records(store.running, uid, running=True):
            # Completion is published just before the supervisor removes running/.
            if not TASK_ID.fullmatch(task) or (store.done / task).exists():
                continue
            # Live children have a reverse link. Ordinary jobs need no history lookup.
            jobs.add(store.parent_of(task) if (store.children / task).exists() else task)
    return len(jobs)


def reserve_submission(directory, rate, now):
    # Monotonic timestamps are shared across clients only within a single boot.
    prefix = f"at-{BOOT_ID.read_text().strip()}-"
    recent = []
    for marker in directory.glob("at-*"):
        if not marker.name.startswith(prefix):
            marker.unlink()
            continue
        timestamp = int(marker.name[len(prefix):])
        if timestamp <= now - MINUTE:
            marker.unlink()
        else:
            recent.append(timestamp)
    if len(recent) >= rate:
        # A hot edit may have lowered the ceiling below the current count.
        delay = sorted(recent)[-rate] + MINUTE - now
        seconds = (delay + SECOND - 1) // SECOND
        raise LimitExceeded(f"提交频率已达上限（{rate} 次/分钟），请在 {seconds} 秒后重试")
    marker = directory / f"{prefix}{now}"
    marker.touch(mode=0o600, exist_ok=False)
    return marker


def publish(state, task_id, queue_id=None):
    pending = state / "pending"
    queue_id = queue_id or task_id
    env = pending / (queue_id + ".env")
    (pending / f".{task_id}.env.tmp").rename(env)
    try:
        (pending / f".{task_id}.task.tmp").rename(pending / queue_id)
    except OSError:
        env.unlink()
        raise


@contextmanager
def user_lock(state, uid):
    # The locks parent is sticky and shared. Never follow another user's path.
    directory = state / "locks" / f"submit-{uid}"
    directory.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != uid or info.st_mode & 0o077:
            raise PermissionError(f"限流目录属主或权限异常：{directory}")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except OSError as exc:
            # flock(2) receives a descriptor, so the OS supplies no path.
            exc.filename = str(directory)
            raise
        yield directory
    finally:
        os.close(fd)


def admit(state, task_id, base, users, queue_id=None):
    uid = os.getuid()
    limits = check_access(uid, base, users)
    rate, cap = limits.max_submits_per_minute, limits.max_pending
    if not limits.enabled or not (rate or cap):
        return publish(state, task_id, queue_id)

    # The next client must see both the reservation and the published task.
    with user_lock(state, uid) as directory:
        if cap and count_submissions(state, uid, limits.include_running) >= cap:
            if limits.include_running:
                raise LimitExceeded(f"排队和运行任务总数已达上限（{cap} 个），请等待任务结束或取消排队任务")
            raise LimitExceeded(f"排队数量已达上限（{cap} 个），请等待任务开始运行或取消排队任务")
        marker = reserve_submission(directory, rate, time.monotonic_ns()) if rate else None
        try:
            publish(state, task_id, queue_id)
        except OSError:
            if marker:
                marker.unlink()
            raise


if __name__ == "__main__":
    try:
        policy = load_policy(Path(sys.argv[2]))
        if sys.argv[1] == "show":
            show_policy(*policy)
        elif sys.argv[1] == "check":
            # The daemon owns the claim. Never trust SUBMIT_USER or charge a second time.
            info = Path(sys.argv[3]).lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("无法验证任务文件属主")
            check_access(info.st_uid, *policy)
        elif sys.argv[1] == "submit" and TASK_ID.fullmatch(sys.argv[4]):
            task = sys.argv[4]
            queue_id = sys.argv[5] if len(sys.argv) > 5 else task
            if queue_id not in (task, "stage_" + task):
                sys.exit(2)
            admit(Path(sys.argv[3]), task, *policy, queue_id=queue_id)
        else:
            sys.exit(2)
    except LimitExceeded as exc:
        print(f"提交被限流：{exc}", file=sys.stderr)
        sys.exit(75)
    except OSError as exc:
        if not exc.filename:
            # Includes explicit ownership checks without a system errno.
            sys.exit(f"提交限流配置或状态异常：{exc}")
        path = Path(exc.filename)
        if path == Path(sys.argv[2]):
            action = "无法读取提交限流配置"
        elif sys.argv[1] == "submit" and Path(sys.argv[3]) / "locks" in path.parents:
            action = "无法访问用户限流状态"
        elif exc.filename2:
            action = "无法发布环境快照" if path.name.endswith(".env.tmp") else "无法发布任务文件"
        else:
            action = "无法访问队列状态"
        try:
            from queue_errors import describe
        except ImportError:
            sys.exit(f"错误: {action}，{exc}。请管理员检查 queue_errors.py 是否安装完整。")
        sys.exit(describe(action, exc))
    except (ValueError, KeyError) as exc:
        print(f"提交限流配置或状态异常：{exc}", file=sys.stderr)
        sys.exit(1)
