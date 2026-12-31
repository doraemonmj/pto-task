"""Explain actual scheduler decisions from the local daemon snapshot."""

from pathlib import Path
import re
import sys

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import monitor
from staging_store import StageStore
from task_ids import ID


PAUSES = {
    "maintenance": "维护中，暂停派发",
    "scheduler_upgrade": "调度器升级中，暂停派发",
    "scheduler_tick_failed": "本轮调度失败",
    "daemon_stopped": "调度器已停止",
    "scheduler_stalled": "调度循环超过 15 秒未推进",
    "snapshot_expired": "调度快照已过期",
    "snapshot_missing": "尚无调度快照",
    "permission_denied": "无权读取调度快照",
}
STAGING = {
    "preload_turn": "等待进入预加载窗口",
    "memory_budget": "等待释放预加载内存配额",
    "prepare_slots": "预加载并发已满",
    "admission_paused": "预加载准入暂停",
}
UNKNOWN = "等待调度器评估"


def snapshot(state):
    app = Path(__file__).resolve().parent
    path = monitor.public_path(app) if app.name == "app" else state / "monitor.json"
    data, _ = monitor.query(path, include_waits=True)
    scheduler = data["scheduler"]
    pause = ""
    if (state / "maintenance").exists():
        pause = PAUSES["maintenance"]
        try:
            if monitor.bounded_read(state / "maintenance", 4096).startswith(b"system-doctor-resource:"):
                pause = "资源守护已暂停派发"
        except (OSError, ValueError):
            pass
        if data.get("reason") in ("scheduler_stalled", "daemon_stopped"):
            pause += "，" + PAUSES[data["reason"]]
    elif not scheduler.get("dispatching") or data["status"] == "unavailable":
        pause = PAUSES.get(scheduler.get("reason") or data["reason"], "调度快照不可用")
    return data, pause


def decision(state, data, task, request, *, positions=None):
    record = data.get("_waits", {}).get(task)
    if not isinstance(record, list) or len(record) != 4:
        return UNKNOWN
    code, other, capacity, ctime = record
    if not all(isinstance(v, str) for v in (code, other, capacity)):
        return UNKNOWN
    try:
        if (state / "pending" / task).lstat().st_ctime_ns != ctime:
            return UNKNOWN
        if other != "-" and (not ID.fullmatch(other) or not (state / "pending" / other).is_file()):
            return UNKNOWN
    except OSError:
        return UNKNOWN
    if other != "-" and positions and other in positions:
        other = f"#{positions[other]}"
    if code == "concurrency":
        return f"并发已满（上限 {data['scheduler']['max_concurrent']}）"
    if code == "eight_card_limit":
        return "8 卡任务并发已满"
    if code == "priority" and other != "-":
        return f"等 {other} 先启动"
    if code == "reserved_concurrency_slot" and other != "-":
        return f"为 {other} 预留并发名额"
    if code == "reserved_pool_overlap" and other != "-":
        return f"{other} 预留池外可用卡不足"
    if code not in ("no_free_device", "device_in_use", "reservation_created"):
        return UNKNOWN
    suffix = "（已预留）" if code == "reservation_created" else ""
    if request == "auto" or request.startswith("auto:"):
        match = re.fullmatch(r"(pool|group):([0-9]{1,5})", capacity)
        if match and re.fullmatch(r"auto(:[1-9][0-9]{0,5})?", request):
            need = int(request.partition(":")[2] or "1")
            free = int(match[2])
            if need > free:
                group = "同组" if match[1] == "group" else ""
                brief = f"{group}还缺 {need - free} 卡{suffix}"
                if positions is None:
                    return f"{brief}，申请 {need} 卡，{group}可用 {free} 卡"
                return brief
        return "可用卡不足" + suffix
    return "指定卡被占用" + suffix


def explain(state, task):
    if not ID.fullmatch(task):
        raise ValueError("请使用完整任务 ID")
    data, pause = snapshot(state)
    store = StageStore(state)
    parent = store.parent_of(task)
    if (store.active / parent).exists() or store.request(parent).exists():
        job = store.read_job(parent)
        print(f"父任务 {parent}  阶段 {job['phase']}")
        if job["phase"] == "WAIT_MEMORY":
            return pause or STAGING.get(job.get("wait_reason"), UNKNOWN)
        if job["phase"] == "RELEASING":
            return "正在释放预加载资源"
        if job["phase"] == "STAGING" or store.child_state(job) == "WAIT_DATA":
            return "等待预加载数据" + ("，" + pause if pause else "")
        if job["child"]:
            task = job["child"]
            print(f"设备子任务 {task}")
    if (store.running / task).is_file():
        return "已进入运行阶段"
    if store.result(task).is_file() or store.parent_record(parent).is_file():
        return "任务已结束"
    path = store.pending / task
    if not path.is_file():
        raise ValueError("未找到任务")
    if pause:
        return pause
    meta = monitor.bounded_read(path, 1024 * 1024).decode(errors="replace")
    request = next((s[7:] for s in meta.splitlines() if s.startswith("DEVICE=")), "")
    print(f"调度策略 {data['scheduler']['mode']}  快照 {data['age_ms'] // 1000} 秒前")
    if re.fullmatch(r"[0-9]+(,[0-9]+)*", request):
        print(f"指定设备 {request}")
    return decision(state, data, task, request)


if __name__ == "__main__":
    try:
        print("任务", sys.argv[2])
        print(explain(Path(sys.argv[1]), sys.argv[2]))
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"无法查询排队原因（{error}）", file=sys.stderr)
        sys.exit(1)
