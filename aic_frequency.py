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
from contextlib import ExitStack


def mhz(value):
    if not re.fullmatch(r"[1-9][0-9]{0,4}", value) or int(value) > 65535:
        raise ValueError(f"invalid --freq value {value!r}")
    return int(value)


def levels(path, owner):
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
    return sorted({mhz(item.strip()) for row in rows if row for item in row.split(",")})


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

    def precheck(self, device, freq):
        board = subprocess.check_output(
            ["/usr/local/bin/npu-smi", "info", "-t", "board", "-i", str(device)],
            text=True, timeout=6)
        if not re.search(r"\bAscend950(?:DT|PR)\b", board):
            raise ValueError(f"device {device} is not a supported A5")
        physical = c.c_uint()
        verify("physical ID", self.dsmi.dsmi_get_phyid_from_logicid(device, c.byref(physical)))
        if physical.value != device:
            raise ValueError(f"unexpected physical ID for device {device}")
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


def run_locked(driver, devices, freq, workload):
    for device in devices:
        driver.precheck(device, freq)
    with ExitStack() as cleanup:
        verify("aclInit", driver.acl.aclInit(None))
        cleanup.callback(lambda: verify("aclFinalize", driver.acl.aclFinalize()))
        for device in devices:
            verify("aclrtSetDevice", driver.acl.aclrtSetDevice(device))
            cleanup.callback(lambda d=device: verify("aclrtResetDevice", driver.acl.aclrtResetDevice(d)))
            cleanup.callback(driver.adjust, device)
            driver.adjust(device, freq)
        return workload()


def launch(path, value, assigned, owner, mode):
    if os.geteuid() != 0:
        raise PermissionError("--freq requires the root task daemon")
    devices = assigned.split(",")
    if (not all(re.fullmatch(r"0|[1-9][0-9]{0,8}", d) for d in devices)
            or sorted(devices) != sorted(os.environ.get("NPU_LOCKED_DEVICE", "").split(","))):
        raise ValueError("frequency request does not match the device locks")
    freq = check(value, levels(path, 0))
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
    env.update(TASK_DEVICE=assigned, NPU_LOCKED_DEVICE=os.environ["NPU_LOCKED_DEVICE"],
               TASK_FREQ_MHZ=str(freq))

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
    return run_locked(A5Driver(), list(map(int, devices)), freq, execute)


def main(action, path, *args):
    if action == "run":
        return launch(path, *args)
    allowed = levels(path, os.stat(os.path.dirname(path)).st_uid)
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
