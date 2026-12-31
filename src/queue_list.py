"""Two-line queue entries. Read queue metadata once, in the scheduler's order."""

from datetime import datetime
from functools import lru_cache
from itertools import islice
import json
from pathlib import Path
import pwd
import re
import sys
import time
import unicodedata

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from queue_wait import STAGING, decision, snapshot
from staging import memory_summary
from staging_store import RECORD_ERRORS, StageStore, fields, read, reserved_bytes
from task_history import recent_paths
from task_ids import ID, RECORD


def clean(text):
    return "".join(c if c.isprintable() else " " for c in str(text))


def cells(c):
    if unicodedata.combining(c):
        return 0
    return 2 if unicodedata.east_asian_width(c) in ("W", "F") else 1


def width(text):
    return sum(map(cells, text))


def take(text, limit):
    for i, c in enumerate(text):
        limit -= cells(c)
        if limit < 0:
            return text[:i]
    return text


def command_line(command, limit):
    text = clean(command).strip() or "—"
    if text.startswith("exit 126 # --docker "):
        text = text.removeprefix("exit 126 # ")
    match = re.fullmatch(r'npu-lock [0-9,]+ (?:-- bash )?-c "(.*)"', text)
    text = match[1] if match else re.sub(r"^npu-lock [0-9,]+ -- ", "", text)
    if limit < 4:
        return "…"
    if width(text) > limit:
        left = (limit - 3) * 3 // 5
        text = take(text, left) + "..." + take(text[::-1], limit - 3 - left)[::-1]
    return text


def table(title, labels, rows, columns, indent=2, *, inline=False):
    print(f"\n{title}")
    if not rows:
        print("  （无）")
        return
    sizes = [width(label) for label in labels]
    for values, _ in rows:
        for i, value in enumerate(values):
            sizes[i] = max(sizes[i], min(columns, width(value)))

    def line(values):
        return "  ".join(v + " " * (n - width(v)) for v, n in zip(values, sizes)).rstrip()

    print(line(labels) + ("  命令摘要" if inline else ""))
    for values, command in rows:
        row = line(values)
        if inline:
            prefix = row + " " * (sizes[-1] - width(values[-1]) + 2)
            print(prefix + command_line(command, columns - width(prefix)))
        else:
            print(row)
            print(" " * indent + "└─ " + command_line(command, columns - indent - 3))


def timestamp(value):
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError, OSError, OverflowError, AttributeError):
        return None


def duration(seconds, precise=False):
    if seconds is None:
        return "—"
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m" + (f"{seconds % 60}s" if precise else "")
    return f"{seconds // 3600}h{seconds % 3600 // 60}m"


def remaining(record, elapsed):
    value = record.get("EFFECTIVE_MAX_TIME", record.get("STAGE_MAX_TIME", ""))
    if not re.fullmatch("[0-9]{1,19}", value) or elapsed is None:
        return "—"
    seconds = int(value)
    return "不限时" if not seconds else duration(seconds - elapsed)


def devices(value):
    if value in ("", "none"):
        return "CPU" if value else "—"
    if value == "auto":
        return "1卡"
    if re.fullmatch("auto:[0-9]+", value):
        return value[5:] + "卡"
    return "卡" + clean(value)


@lru_cache(maxsize=512)
def username(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def metadata(path, *, pending=False):
    try:
        st = path.lstat()
        record = fields(path, st.st_uid if pending else None)
        user = username(st.st_uid) if pending else record.get("SUBMIT_USER", "未知")
        return record, clean(user), st.st_mtime
    except FileNotFoundError:
        return None
    except RECORD_ERRORS:
        print(f"无法读取任务 {path.name}，本次列表可能不完整", file=sys.stderr)
        return None


def running_rows(store, children, now):
    for path in sorted(store.running.glob("*")):
        if not RECORD.fullmatch(path.name):
            continue
        entry = metadata(path)
        if entry is None:
            continue
        record, user, _ = entry
        start = timestamp(record.get("START_TIME"))
        elapsed = now - start if start is not None else None
        info = remaining(record, elapsed)
        if path.name in children:
            info += " " + children[path.name]
        if (store.state / "usage/tasks" / (path.name + ".json")).is_file():
            from device_usage import describe, read_snapshot
            try:
                info += "  " + clean(describe(read_snapshot(store.state, path.name)))
            except RECORD_ERRORS:
                info += "  采样未知"
        yield (path.name, user, duration(elapsed), devices(record.get("DEVICE", "")), info), record.get("COMMAND", "")


def pending_rows(store, names, counts, children, now, data, pause, detailed):
    emergency, boosts, priority = counts
    positions = {task: rank for rank, task in enumerate(names, 1)}
    for task, rank in positions.items():
        entry = metadata(store.pending / task, pending=True)
        if entry is None:
            continue
        record, user, modified = entry
        request = record.get("DEVICE", "")
        tag = ""
        if rank <= emergency:
            tag = f"[紧急 #{rank}] "
        elif rank <= priority:
            tag = f"[优先 #{rank - emergency}] "
            if rank <= emergency + boosts:
                tag += "[应急置顶] "
        row = (f"#{rank}", task, user, duration(now - modified), devices(request))
        if rank <= detailed:
            reason = pause or decision(store.state, data, task, request, positions=positions)
            if task in children:
                reason += " " + children[task]
            row += (tag + reason,)
        elif tag:
            row = (*row[:-1], row[-1] + " " + tag.strip())
        yield row, record.get("COMMAND", "")


def completed_rows(store, now):
    for path in recent_paths(store):
        if path.parent == store.history:
            try:
                job = json.loads(read(path))
                if job["id"] != path.name or not isinstance(job["command"], str):
                    raise ValueError("invalid parent")
                user, command, code = clean(job["user"]), job["command"], str(job["code"])
                start, finish = timestamp(job.get("device_start")), timestamp(job.get("device_finish"))
                modified = path.stat().st_mtime
                tag = " [父任务]" + (f" [{clean(job['reason'])}]" if job.get("reason") else "")
            except RECORD_ERRORS:
                print(f"无法读取父任务 {path.name}", file=sys.stderr)
                continue
        else:
            entry = metadata(path)
            if entry is None:
                continue
            record, user, modified = entry
            command, code, tag = record.get("COMMAND", ""), record.get("EXIT_CODE", "?"), ""
            start, finish = timestamp(record.get("START_TIME")), timestamp(record.get("FINISH_TIME"))
        elapsed = finish - start if None not in (start, finish) and finish >= start else None
        status = "成功" if code == "0" else "exit=" + clean(code)
        yield (path.name, user, duration(elapsed, True), status + tag, duration(now - modified) + " 前"), command


def summary(data, pause, running, pending):
    status = pause or ("调度正常" if data["status"] == "ok" else "监控数据不完整")
    parts = [status]
    counts = data["summary"]
    if data["status"] != "unavailable" and counts["total"] is not None:
        parts.append(f"NPU 已用 {counts['allocated']}/{counts['total']}")
        parts.append(f"空闲 {counts['free']}")
    parts += [f"运行 {running}", f"排队 {pending}"]
    if data.get("age_ms") is not None:
        parts.append(f"快照 {data['age_ms'] // 1000} 秒前")
    return "  │  ".join(parts)


def main():
    state, budget, width_arg, expand, ordered, *args = sys.argv[1:]
    full = expand == "1"
    columns = max(40, min(int(width_arg), 512)) if re.fullmatch("[0-9]{1,4}", width_arg) else 100
    store = StageStore(Path(state))
    data, pause = snapshot(store.state)
    now = time.time()
    unreadable = set()
    jobs = list(store.load_visible(unreadable))
    # The shell reads this first line to render its existing configuration section.
    print(memory_summary(budget, None if unreadable else reserved_bytes(jobs)))
    children, stages = {}, []
    for job in jobs:
        phase = store.child_state(job)
        child = job["child"]
        if child and ID.fullmatch(child):
            children[child] = f"[{phase} parent={job['id']}]"
        status = phase
        if job["phase"] == "WAIT_MEMORY" and job.get("wait_reason"):
            wait = clean(job["wait_reason"])
            status = pause or (STAGING.get(wait, "等待调度器评估") + f" (wait={wait})")
        if child:
            status += f"  child={clean(child)}"
            if phase == "DONE":
                status += f"  exit={clean(job.get('child_exit', '-'))}"
        if job.get("reason"):
            status += "  " + clean(job["reason"])
        stages.append(((job["id"], clean(job.get("user", "未知")), clean(job["phase"]),
                        clean(job.get("memory", "")), status), job.get("prepare", "")))
    names = [s for s in sys.stdin.buffer.read().decode(errors="replace").split("\0") if RECORD.fullmatch(s)]
    running = list(running_rows(store, children, now))
    detailed = len(names) if full else 5
    pending = list(pending_rows(store, names, map(int, args), children, now, data, pause, detailed))
    if ordered != "1":
        print("优先队列顺序暂不可用，序号仅表示当前显示顺序")
    print(summary(data, pause, len(running), len(pending)))
    if (store.state / "maintenance").is_file():
        try:
            note = read(store.state / "maintenance").decode(errors="replace").splitlines()
            if note:
                print("维护原因  " + clean(note[0]))
        except RECORD_ERRORS:
            pass
    table("运行中", ("任务 ID", "用户", "已运行", "设备", "剩余时限"), running, columns)
    labels = ("序号", "任务 ID", "用户", "等待", "申请")
    table("排队中", labels + ("主要原因",), [row for row in pending if len(row[0]) == 6], columns, 6)
    compact = [row for row in pending if len(row[0]) == 5]
    if compact:
        table("后续排队", labels, compact, columns, inline=True)
    if stages:
        table("预加载", ("父任务 ID", "用户", "阶段", "内存", "状态"), stages, columns)
    done = list(islice(completed_rows(store, now), 20 if full else 4))
    table("最近完成", ("任务 ID", "用户", "用时", "结果", "完成于"),
          done if full else done[:3], columns, inline=True)
    if not full and (compact or len(done) > 3):
        print("\n用 task-submit --list --all 展开排队详情和最近 20 条完成记录。")
    if data["status"] != "unavailable" and data["devices"]:
        print("\n设备占用")
        by_owner = {}
        for card in data["devices"]:
            owner = card.get("allocation") or {}
            label = clean(owner.get("user") or "未知用户") if card["state"] == "allocated" else {
                "free": "空闲", "reserved": "预留", "disabled": "停用", "unknown": "未知",
                "external": "外部占用", "error": "异常",
            }.get(card["state"], "未知")
            by_owner.setdefault(label, []).append(card["id"])
        print("  ".join(f"{owner} [{','.join(ids)}]" for owner, ids in by_owner.items()))
    print()


if __name__ == "__main__":
    main()
