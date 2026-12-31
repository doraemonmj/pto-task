"""Opt-in A5 AI Core clock control for a single locked task."""
import ctypes as c
import grp
import os
import pwd
import re
import signal
import stat
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path


def mhz(value):
    if not re.fullmatch(r"[1-9][0-9]{0,4}", value) or int(value) > 65535:
        raise ValueError(f"invalid --freq value {value!r}")
    return int(value)


def levels(path, owner, user):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, encoding="utf-8") as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner
                or info.st_nlink != 1 or info.st_mode & 0o022):
            raise ValueError("unsafe frequency policy")
        rows = [line.partition("#")[0].strip() for line in stream]
    allowed = set()
    users = None
    for row in filter(None, rows):
        key, sep, value = row.partition("=")
        if not sep:
            allowed.update(mhz(item.strip()) for item in row.split(","))
            continue
        if key.strip() != "users" or users is not None:
            raise ValueError("invalid or duplicate frequency policy key")
        users = {item.strip() for item in value.split(",")} if value.strip() else set()
        if not all(re.fullmatch(r"[A-Za-z0-9_.-]+\$?", name) for name in users):
            raise ValueError("invalid frequency user list")
    if users is not None and user not in users:
        raise PermissionError("当前用户无调频权限")
    return sorted(allowed)


def check(value, allowed):
    freq = mhz(value)
    if freq not in allowed:
        choices = ", ".join(map(str, allowed)) + " MHz" if allowed else "disabled"
        raise ValueError(f"--freq {freq} unavailable (allowed: {choices})")
    return freq


class FrequencyConfig(c.Structure):
    # A5 ascend_hal_base.h, HAL_STRESS_ADJ_AIC = 0
    _fields_ = [("target", c.c_uint8), ("action", c.c_uint8),
                ("mhz", c.c_uint16), ("reserved", c.c_uint8 * 32)]


def verify(operation, rc):
    if rc != 0:
        raise RuntimeError(f"{operation} failed (rc={rc})")


class A5Driver:
    def __init__(self):
        driver = "/usr/local/Ascend/driver/lib64/driver"
        self.dsmi = c.CDLL(driver + "/libdrvdsmi_host.so")
        self.hal = c.CDLL(driver + "/libascend_hal.so")
        self.acl = c.CDLL("/usr/local/Ascend/cann/lib64/libascendcl.so", mode=c.RTLD_GLOBAL)
        self.setter = self.hal.halSetDeviceInfoByBuff
        self.setter.argtypes = [c.c_uint, c.c_int32, c.c_int32, c.c_void_p, c.c_int32]

    def check_board(self, device):
        board = subprocess.check_output(
            ["/usr/local/bin/npu-smi", "info", "-t", "board", "-i", str(device)],
            text=True, timeout=6)
        if not re.search(r"\bAscend950(?:DT|PR)\b", board):
            raise ValueError(f"device {device} is not a supported A5")

    def precheck(self, device, freq):
        physical = c.c_uint()
        verify("physical ID", self.dsmi.dsmi_get_phyid_from_logicid(device, c.byref(physical)))
        if physical.value != device:
            raise ValueError(f"unexpected physical ID for device {device}")
        if freq is None:
            return
        clocks = (c.c_uint * 2)()
        verify("AI Core clock", self.dsmi.dsmi_get_aicore_info(device, c.byref(clocks)))
        if freq > clocks[0]:
            raise ValueError(f"--freq {freq} exceeds device {device} rated clock {clocks[0]} MHz")

    def adjust(self, device, freq=None):
        # HAL low-power module 12, stress frequency selector 38. Restore the
        # driver's policy instead of trying to pin an observed idle frequency.
        config = FrequencyConfig(0, 3 if freq is None else 2, freq or 0)
        action = "restore" if freq is None else f"set {freq} MHz"
        message = f"device {device} AI Core {action}"
        verify(message, self.setter(device, 12, 38, c.byref(config), c.sizeof(config)))
        print("[taskqueue]", message, file=sys.stderr, flush=True)


def recovery_dir(state):
    # Shared installations may grant an operator write access to state via
    # ACLs. Keep markers in a daemon-owned directory under the sticky locks
    # directory, alongside the device locks, without changing existing ACLs.
    locks = state / "locks"
    for path in (state, locks):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("unsafe frequency recovery directory")
        if path == state and info.st_mode & 0o002:
            raise ValueError("unsafe frequency recovery directory")
        if path == locks and info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            raise ValueError("unsafe frequency lock directory")
    directory = locks / "aic-frequency"
    directory.mkdir(mode=0o755, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise ValueError("unsafe frequency recovery directory")
    return directory


def pending(marker):
    # Only the daemon writes these files in the protected recovery directory.
    # The device lock serializes creation, recovery and removal across jobs.
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return False
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or info.st_mode & 0o022):
        raise ValueError(f"unsafe frequency recovery marker: {marker}")
    return True


def restore(driver, device, marker):
    # Keep the marker until the driver acknowledges the restore. A later
    # owner must retry even if its own job didn't request a clock.
    try:
        driver.adjust(device)
    except RuntimeError as error:
        print(f"[taskqueue] {error}, retrying restore", file=sys.stderr, flush=True)
        time.sleep(0.05)
        driver.adjust(device)
    marker.unlink()


def run_locked(driver, devices, freq, workload, state, cancelled=lambda: 0):
    markers = {d: state / f".aic-restore-{d}" for d in devices}
    dirty = {d for d in devices if pending(markers[d])}
    if freq is None:
        devices = [d for d in devices if d in dirty]
    # Only independent board queries run concurrently. Join all workers
    # before calling the shared driver or establishing any ACL context.
    if len(devices) > 1:
        with ThreadPoolExecutor(max_workers=min(len(devices), 4)) as pool:
            list(pool.map(driver.check_board, devices))
    elif devices:
        driver.check_board(devices[0])
    else:
        return workload()
    for device in devices:
        driver.precheck(device, freq)
    if signum := cancelled():
        return 128 + signum
    # All fast restores must finish before the first slow aclrtResetDevice.
    with ExitStack() as cleanup, ExitStack() as restores:
        verify("aclInit", driver.acl.aclInit(None))
        cleanup.callback(lambda: verify("aclFinalize", driver.acl.aclFinalize()))
        for device in devices:
            if signum := cancelled():
                return 128 + signum
            verify("aclrtSetDevice", driver.acl.aclrtSetDevice(device))
            cleanup.callback(lambda d=device: verify("aclrtResetDevice", driver.acl.aclrtResetDevice(d)))
            # Cancellation may have arrived while the driver opened a context.
            if signum := cancelled():
                return 128 + signum
            marker = markers[device]
            if device in dirty:
                restore(driver, device, marker)
            if freq is not None:
                # Even SIGKILL between the HAL call and its return leaves
                # evidence that this device still needs a restore.
                marker.touch(mode=0o600, exist_ok=False)
                restores.callback(restore, driver, device, marker)
                driver.adjust(device, freq)
        if freq is not None:
            return workload()
    # A recovery-only job runs with normal clocks and no controller context.
    return workload()


def locked_devices(assigned):
    if os.geteuid() != 0:
        raise PermissionError("--freq requires the root task daemon")
    devices = assigned.split(",")
    if (not all(re.fullmatch(r"0|[1-9][0-9]{0,8}", d) for d in devices)
            or sorted(devices) != sorted(os.environ.get("NPU_LOCKED_DEVICE", "").split(","))):
        raise ValueError("frequency request does not match the device locks")
    return list(map(int, devices))


def recover_for_docker(assigned, program, *args):
    # Only the daemon's Docker/sampler argv is passed here. Never read the
    # workload or its environment on the host. Drop driver paths before exec.
    devices = locked_devices(assigned)
    state = recovery_dir(Path(os.environ["TASKQUEUE_LOCK_STATE_DIR"]))
    env = {key: os.environ[key] for key in (
        "TASKQUEUE_LOCK_STATE_DIR", "TASKQUEUE_TASK_ID", "NPU_LOCKED_DEVICE")}
    env.update(PATH="/usr/bin:/bin", TASKQUEUE_INSIDE="1", TASK_DEVICE=assigned)

    def execute():
        os.execvpe(program, [program, *args], env)

    return run_locked(A5Driver(), devices, None, execute, state)


def launch(path, value, assigned, owner, mode):
    devices = locked_devices(assigned)
    # Empty value means recover a previous job on behalf of the scheduler.
    # No permission to select a frequency is needed to restore defaults.
    freq = check(value, levels(path, 0, owner)) if value else None
    state = recovery_dir(Path(os.environ["TASKQUEUE_LOCK_STATE_DIR"]))
    account = pwd.getpwnam(owner)
    credentials = {}
    if mode == "HwHiAiUser" and account.pw_uid != 0:
        groups = set(os.getgrouplist(owner, account.pw_gid))
        groups.add(grp.getgrnam("HwHiAiUser").gr_gid)
        credentials = dict(user=account.pw_uid, group=account.pw_gid, extra_groups=list(groups))
    elif mode not in ("root", "HwHiAiUser"):
        raise ValueError("invalid execution mode")

    # Only the unprivileged child receives the submitted environment. Neither
    # the lock wrapper nor the driver process sources any part of the payload.
    with os.fdopen(3, "rb") as payload:
        command, *items = os.fsdecode(payload.read()).split("\0")
    env = dict(item.split("=", 1) for item in items if item)
    env.update(TASK_DEVICE=assigned, NPU_LOCKED_DEVICE=os.environ["NPU_LOCKED_DEVICE"])
    if freq is not None:
        env["TASK_FREQ_MHZ"] = str(freq)
    else:
        env.pop("TASK_FREQ_MHZ", None)

    cancelled = 0
    child = None

    def cancel(signum, frame):
        nonlocal cancelled
        cancelled = signum
        if child is not None:
            child.terminate()

    def execute():
        nonlocal child
        if cancelled:
            return 128 + cancelled
        child = subprocess.Popen(["/bin/bash", "-c", command], env=env, **credentials)
        if cancelled:
            child.terminate()
        code = child.wait()
        return code if code >= 0 else 128 - code

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, cancel)
    return run_locked(A5Driver(), devices, freq, execute, state, lambda: cancelled)


def main(action, path, *args):
    if action == "recover-for-docker":
        return recover_for_docker(path, *args)
    if action == "run":
        return launch(path, *args)
    try:
        allowed = levels(path, os.stat(os.path.dirname(path)).st_uid, pwd.getpwuid(os.getuid()).pw_name)
    except PermissionError as exc:
        if action != "show" or exc.errno is not None:
            raise
        print(exc)
        return 0
    if action == "show":
        print("、".join(map(str, allowed)) + " MHz（默认不调频）" if allowed else "关闭")
    elif action == "check":
        check(args[0], allowed)
    else:
        raise ValueError("unknown frequency operation")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(*sys.argv[1:]))
    except (OSError, ValueError, RuntimeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
        print(f"[taskqueue] --freq: {exc}", file=sys.stderr)
        sys.exit(125)
