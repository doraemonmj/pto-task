"""Queue-owned Docker lifecycle. No shell, user Docker options or host environment."""
import fcntl
import grp
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from task_ids import ID

DOCKER = ("/usr/bin/docker", "--host=unix:///var/run/docker.sock")
CLIENT_ENV = {"PATH": "/usr/bin:/bin", "HOME": "/var/empty", "LC_ALL": "C"}
LABEL = "org.pypto-tools.taskqueue"
DEVICE_LIST = re.compile(r"(?:0|[1-9][0-9]*)(?:,(?:0|[1-9][0-9]*))*")
MAX_BYTES = 1024 * 1024


def check_image(image, allowed):
    if not allowed:
        raise ValueError("Docker 未启用，请管理员配置 DOCKER_IMAGES")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:/@-]{0,254}", image) or image not in allowed.split(","):
        raise ValueError("镜像未获准，请检查 DOCKER_IMAGES")


def read_file(path, owner):
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != owner or info.st_nlink != 1:
            raise ValueError("unsafe queue file")
        data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("queue file too large")
        return data


def environment(path, uid):
    """Only explicit KEY=VALUE records may cross into the container."""
    raw = read_file(path, uid)
    if raw and not raw.endswith(b"\0"):
        raise ValueError("incomplete Docker environment")
    lines = []
    for item in raw.split(b"\0")[:-1]:
        key, sep, value = item.partition(b"=")
        if (not sep or not re.fullmatch(rb"[A-Za-z_][A-Za-z0-9_]*", key)
                or key.startswith((b"ASCEND_", b"DOCKER_", b"TASK_", b"TASKQUEUE_", b"NPU_"))
                or b"\n" in value or b"\r" in value):
            raise ValueError("invalid or reserved Docker environment variable")
        lines.append(item + b"\n")
    return b"".join(lines)


def workspace(root, account, cwd):
    """Bind only a fixed admin-provisioned directory. Resolve the cwd inside it."""
    if not root:
        return [], "."
    base = Path(root)
    if (not base.is_absolute() or base == Path("/") or base.resolve(strict=True) != base
            or any(ch in root for ch in ',\"\r\n')
            or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*[$]?", account.pw_name)):
        raise ValueError("invalid DOCKER_WORKSPACE_ROOT")
    for directory in (base, *base.parents):
        info = directory.stat()
        if info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError("Docker workspace hierarchy must be administrator controlled")
    project = base / account.pw_name
    info = project.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != account.pw_uid:
        raise ValueError("missing or invalid Docker user workspace")
    relative = Path(cwd).relative_to(project)
    if ".." in relative.parts:
        raise ValueError("invalid Docker working directory")
    return ["--mount", f"type=bind,src={project},dst=/workspace,bind-recursive=disabled",
            "--workdir", "/workspace"], str(relative)


def base_args(account, mounts):
    args = ["--pull=never", "--restart=no", "--network=none", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--user", f"{account.pw_uid}:{account.pw_gid}",
            "--entrypoint=/bin/bash", *mounts]
    if mounts:
        args += ["--env", "HOME=/workspace"]
    return args


CPU_ARGS = ("--runtime=runc", "--env", "ASCEND_VISIBLE_DEVICES", "--env", "TASK_DEVICE")


# The clock is shared with the host. PID 1 enforces the remaining time even
# if the scheduler, lock holder and "docker start" client all disappear.
# Keep the actual user shell separate so its startup files run only after
# the guard is active. No devices or host paths are needed for this clock.
WORKLOAD = r'''
cd -- "$2" || exit 125
if [[ "$1" == 0 ]]; then
    exec /bin/bash -c "$3"
fi
read -r now _ < /proc/uptime && [[ "$now" =~ ^[0-9]+\.[0-9]{2}$ ]] || exit 125
left=$((10#$1 - 10#${now/./}))
(( left > 0 )) || exit 124
printf -v duration '%d.%02ds' "$((left / 100))" "$((left % 100))"
exec /usr/bin/timeout --foreground --signal=KILL "$duration" /bin/bash -c "$3"
'''


def settings(record, assigned, allowed, root, deadline):
    image = record["DOCKER_IMAGE"]
    check_image(image, allowed)
    account = pwd.getpwnam(record["SUBMIT_USER"])
    if not account.pw_uid or str(account.pw_uid) != record["SUBMIT_UID"]:
        raise ValueError("Docker requires a verified non-root submitter")
    prefix = f"exit 126 # --docker {image} "
    command = record["COMMAND"]
    if not command.startswith(prefix) or not command[len(prefix):].strip():
        raise ValueError("invalid Docker command")
    command = command[len(prefix):]
    mounts, cwd = workspace(root, account, record["WORK_DIR"])
    args = base_args(account, mounts) + ["--env", "TASKQUEUE_INSIDE=1"]
    if assigned:
        if deadline == "0":
            raise ValueError("Docker NPU job requires a deadline")
        devices = assigned.split(",")
        if (not DEVICE_LIST.fullmatch(assigned) or len(set(devices)) != len(devices)
                or record["DEVICE"] != assigned
                or sorted(devices) != sorted(os.environ.get("NPU_LOCKED_DEVICE", "").split(","))):
            raise ValueError("Docker allocation does not match locked devices")
        args += ["--runtime=ascend", "--group-add", str(grp.getgrnam("HwHiAiUser").gr_gid),
                 "--env", "ASCEND_VISIBLE_DEVICES=" + assigned, "--env", "TASK_DEVICE=" + assigned]
    else:
        if record["DEVICE"] not in ("", "none"):
            raise ValueError("unexpected Docker device request")
        args += CPU_ARGS
    if record.get("INTERACTIVE") == "1":
        args.append("--interactive")
    if not re.fullmatch(r"0|[1-9][0-9]{0,17}", deadline):
        raise ValueError("invalid Docker deadline")
    return args + [image, "-p", "-c", WORKLOAD, "task", deadline, cwd, command]


def docker(*args, pass_fds=()):
    result = subprocess.run([*DOCKER, *args], env=CLIENT_ENV, cwd="/", timeout=30,
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, pass_fds=pass_fds)
    if result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed ({result.returncode})")
    return result.stdout.decode().strip()


def lookup(name):
    # Only a successful enumeration can prove absence. A socket error, timeout
    # or ambiguous reply must leave the reservation in place.
    # A rename must not make a still-running container appear to be gone.
    line = docker("ps", "--all", "--no-trunc", "--filter", f"label={LABEL}={name}",
                  "--format", '{{.ID}} {{.Names}} {{.Label "' + LABEL + '"}}')
    if not line:
        return None
    cid, *identity = line.split()
    if not re.fullmatch("[0-9a-f]{64}", cid) or identity != [name, name]:
        raise ValueError("Docker container identity mismatch")
    return cid


def create(name, args, *, pass_fds=()):
    cid = docker("create", "--name", name, "--label", f"{LABEL}={name}", *args, pass_fds=pass_fds)
    if not re.fullmatch("[0-9a-f]{64}", cid) or lookup(name) != cid:
        raise RuntimeError("cannot confirm Docker container identity")
    return cid


def remove_container(name):
    cid = lookup(name)
    if cid:
        docker("rm", "--force", "--volumes", cid)
        if lookup(name):
            raise RuntimeError("Docker removal not confirmed")


def remove(name, marker):
    remove_container(name)
    marker.unlink()


def recover(marker, task):
    with marker.open("r") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        devices, name = stream.read(512).splitlines()
        if (devices != "none" and not DEVICE_LIST.fullmatch(devices)) or not re.fullmatch(
                rf"pto-{task}-[a-f0-9]{{32}}", name):
            raise ValueError("invalid Docker recovery record")
        remove(name, marker)


def run(state, task, marker, assigned, allowed, root, deadline):
    running = state / "running"
    data = read_file(running / task, os.geteuid())
    record = {}
    for line in data.split(b"\n"):
        key, sep, value = line.partition(b"=")
        if sep and key in (b"SUBMIT_USER", b"SUBMIT_UID", b"DEVICE", b"DOCKER_IMAGE",
                           b"COMMAND", b"WORK_DIR", b"INTERACTIVE"):
            if key.decode() in record:
                raise ValueError("duplicate Docker task field")
            record[key.decode()] = value.decode()
    args = settings(record, assigned, allowed, root, deadline)
    env_path = running / (task + ".env")
    variables = environment(env_path, int(record["SUBMIT_UID"]))
    env_path.unlink()
    name = f"pto-{task}-{secrets.token_hex(16)}"
    cancelled = False

    def cancel(signum, frame):
        nonlocal cancelled
        cancelled = True

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, cancel)
    kill = state / "kill" / task
    # Publish the identity before creating a stopped container. A crash
    # between create and start can never leave an untracked running workload.
    with tempfile.NamedTemporaryFile(dir=running, prefix=".docker-tmp-", delete=False) as lease:
        fcntl.flock(lease, fcntl.LOCK_EX)
        try:
            lease.write(f"{assigned or 'none'}\n{name}\n".encode())
            lease.flush()
            os.fchmod(lease.fileno(), 0o644)  # npu-lock users must see which cards are reserved.
            os.fsync(lease.fileno())
            os.link(lease.name, marker)
        finally:
            os.unlink(lease.name)
        try:
            if cancelled or kill.exists():
                return 143
            with tempfile.TemporaryFile() as env_file:
                env_file.write(variables)
                env_file.seek(0)
                fd = env_file.fileno()
                cid = create(name, ["--env-file", f"/proc/self/fd/{fd}", *args], pass_fds=(fd,))
            if cancelled or kill.exists():
                return 143
            print(f"[taskqueue] docker {record['DOCKER_IMAGE']} {cid[:12]} devices={assigned or 'none'}",
                  flush=True)
            start = [*DOCKER, "start", "--attach"]
            if record.get("INTERACTIVE") == "1":
                start.append("--interactive")
            with subprocess.Popen([*start, cid], env=CLIENT_ENV, cwd="/") as client:
                while client.poll() is None:
                    if cancelled or kill.exists():
                        client.kill()
                        return 143
                    try:
                        client.wait(.2)
                    except subprocess.TimeoutExpired:
                        pass
            if cancelled or kill.exists():
                return 143
            result = json.loads(docker("container", "inspect", "--format", "{{json .State}}", cid))
            code = result["ExitCode"]
            if result["Status"] != "exited" or type(code) is not int or not 0 <= code <= 255:
                raise RuntimeError("Docker workload did not finish normally")
            return code
        finally:
            # Keep the outer flock as long as this worker is alive. If the
            # worker is killed, the durable reservation takes over until the
            # supervisor (or a restarted daemon) confirms removal.
            delay = 1
            while True:
                try:
                    remove(name, marker)
                    break
                except (OSError, RuntimeError, subprocess.TimeoutExpired) as error:
                    reason = "engine timeout" if isinstance(error, subprocess.TimeoutExpired) else str(error)
                    print(f"[taskqueue] {reason}, retrying cleanup in {delay}s", file=sys.stderr)
                    time.sleep(delay)
                    delay = min(delay * 2, 15)


def main(action, *args):
    if action == "check":
        check_image(*args)
    elif action == "check-env":
        environment(Path(args[0]), os.getuid())
    else:
        state, task, *options = args
        if not ID.fullmatch(task):
            raise ValueError("invalid task ID")
        marker = Path(state) / "running" / f".docker-{task}.env"
        if action == "recover":
            recover(marker, task)
        elif action == "run":
            return run(Path(state), task, marker, *options)
        else:
            raise ValueError("unknown Docker operation")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(*sys.argv[1:]))
    except subprocess.TimeoutExpired as exc:
        print(f"[taskqueue] Docker {exc.cmd[2]} timed out", file=sys.stderr)
        sys.exit(125)
    except (OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f"[taskqueue] Docker: {exc}", file=sys.stderr)
        sys.exit(125)
