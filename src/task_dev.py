"""CPU-only development sessions. Only the unprivileged host client submits jobs."""
import contextlib
import errno
import fcntl
import json
import os
from pathlib import Path
import pty
import pwd
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import tty

APP = Path(__file__).resolve().parent
if __name__ == "__main__":
    sys.path.insert(0, str(APP))

import task_docker as docker
from task_ids import ID

CLIENT = APP / "task_dev_client.py"
SUBMIT = APP / ("task-submit" if (APP / "task-submit").is_file() else "task-submit.sh")
STOP = threading.Event()


def peer_uid(conn):
    return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]


def listener(path, uid=None):
    path.unlink(missing_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    sock.bind(str(path))
    path.chmod(0o600 if uid is not None else 0o666)
    if uid is not None:
        os.chown(path, uid, -1)
    sock.listen(16)
    return sock


def finish(conn, result):
    conn.sendall(b"x" + str(result if result >= 0 else 128 - result).encode())


def handle(conn, func, *args):
    with conn:
        conn.settimeout(10)
        try:
            result = func(conn, *args)
            finish(conn, result)
        except (ValueError, OSError, KeyError, RuntimeError, subprocess.TimeoutExpired) as error:
            try:
                conn.sendall(b"e[taskqueue] " + str(error).encode()[:4096] + b"\n")
                finish(conn, 125)
            except OSError:
                pass


def accept(sock, workers, func, *args):
    workers[:] = [thread for thread in workers if thread.is_alive()]
    conn, _ = sock.accept()
    if len(workers) >= 32:
        conn.close()
        return
    thread = threading.Thread(target=handle, args=(conn, func, *args))
    workers.append(thread)
    thread.start()


def request(conn):
    data, _, flags, _ = conn.recvmsg(65536)
    if flags & socket.MSG_TRUNC:
        raise ValueError("请求超过 64 KiB")
    try:
        pair = json.loads(data)
    except RecursionError:
        raise ValueError("无效的开发会话请求") from None
    if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[0], str):
        raise ValueError("无效的开发会话请求")
    return pair


def submission(args, image):
    """Allow only container jobs and ordinary queue operations. No host file options."""
    if not isinstance(args, list) or not all(isinstance(a, str) and "\0" not in a for a in args):
        raise ValueError("无效的提交参数")
    if args in (["--list"], ["--devices"]):
        return args
    if (len(args) == 2 and args[0] in ("--wait", "--status", "--log", "--kill", "--cancel", "--why")
            and ID.fullmatch(args[1])):
        return args
    i = 0
    while i < len(args) - 1:
        flag = args[i]
        if flag in ("--run", "--no-device"):
            i += 1
        elif flag in ("--device", "--device-num", "--max-time", "--timeout", "--env"):
            value = args[i + 1]
            if not value or value.startswith("--") or (flag == "--env" and "=" not in value):
                raise ValueError(f"{flag} 参数无效，环境变量请使用 --env KEY=VALUE")
            i += 2
        else:
            raise ValueError(f"开发容器不支持 {flag}")
    if i != len(args) - 1 or not args[i] or args[i].startswith("-"):
        raise ValueError("用法 task-submit --device auto --run 'python test.py'")
    return ["--docker", image, *args]


def submit(conn, project, image, config):
    if os.geteuid() == 0 or peer_uid(conn) != os.getuid():
        raise ValueError("开发会话用户不匹配")
    cwd, raw = request(conn)
    args = submission(raw, image)
    relative = Path(cwd).relative_to("/workspace")
    if ".." in relative.parts:
        raise ValueError("请从 /workspace 内提交")
    directory = (project / relative).resolve(strict=True)
    if not directory.is_relative_to(project):
        raise ValueError("请从 /workspace 内提交")
    env = dict(PATH="/usr/bin:/bin", HOME=pwd.getpwuid(os.getuid()).pw_dir,
               LANG="C.UTF-8", TASKQUEUE_CONF=config, TASKQUEUE_DEV_PARENT=str(os.getpid()))
    with subprocess.Popen(["/bin/bash", str(SUBMIT), *args], env=env, cwd=directory,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as proc:
        streams = {proc.stdout: b"o", proc.stderr: b"e"}
        try:
            while streams or proc.poll() is None:
                ready = select.select([conn, *streams], [], [], .2)[0]
                if STOP.is_set() or conn in ready:
                    raise ConnectionError("开发会话已断开")
                for pipe in ready:
                    data = os.read(pipe.fileno(), 16384)
                    if data:
                        conn.sendall(streams[pipe] + data)
                    else:
                        del streams[pipe]
            return proc.returncode
        finally:
            if proc.poll() is None:
                # --run carries the waiter's identity, including a disconnect
                # before the shell has installed its cancellation handlers.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)


def terminal(conn, channel, interactive, broker, project, image, config):
    workers = []
    saved = termios.tcgetattr(0) if interactive else None
    original = {}
    try:
        def disconnect(signum, _):
            raise SystemExit(128 + signum)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            original[sig] = signal.signal(sig, disconnect)
        if interactive:
            def resize(*_):
                size = fcntl.ioctl(0, termios.TIOCGWINSZ, bytes(8))
                fcntl.ioctl(channel, termios.TIOCSWINSZ, size)
            original[signal.SIGWINCH] = signal.signal(signal.SIGWINCH, resize)
            resize()
            tty.setraw(0)
        inputs = [0, channel, conn, broker]
        result = 125
        while channel in inputs or conn in inputs:
            for fd in select.select(inputs, [], [])[0]:
                if fd is conn:
                    frame = conn.recv(65536)
                    if frame.startswith(b"e"):
                        write_all(2, frame[1:])
                        continue
                    if not frame.startswith(b"x"):
                        return 125
                    result = int(frame[1:])
                    inputs.remove(conn)
                elif fd == 0:
                    data = os.read(0, 8192)
                    if not data:
                        inputs.remove(0)
                        if not interactive:
                            with socket.socket(fileno=os.dup(channel)) as stream:
                                stream.shutdown(socket.SHUT_WR)
                        else:
                            return 125
                    else:
                        write_all(channel, data)
                elif fd == channel:
                    try:
                        data = os.read(channel, 16384)
                    except OSError as exc:
                        if exc.errno != errno.EIO:
                            raise
                        data = b""
                    if data:
                        write_all(1, data)
                    else:
                        inputs.remove(channel)
                        if 0 in inputs:
                            inputs.remove(0)
                else:
                    accept(broker, workers, submit, project, image, config)
        return result
    finally:
        STOP.set()
        for sig, handler in original.items():
            signal.signal(sig, handler)
        if saved:
            termios.tcsetattr(0, termios.TCSADRAIN, saved)


def write_all(fd, data):
    while data:
        data = data[os.write(fd, data):]


def connect(state, config, image):
    if os.getuid() == 0:
        raise ValueError("--dev 需要普通用户身份")
    interactive = os.isatty(0)
    with socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET) as conn:
        try:
            conn.connect(str(state / "dev.sock"))
        except (FileNotFoundError, ConnectionRefusedError):
            raise ValueError("开发会话服务未启动，请管理员核对服务版本和容器配置") from None
        if peer_uid(conn) not in (0, os.getuid()):
            raise ValueError("无效的开发会话服务")
        conn.sendall(json.dumps([image, interactive]).encode())
        data, fds, _, _ = socket.recv_fds(conn, 65536, 2)
        if len(fds) != 2 or not data.startswith(b"d"):
            raise ValueError(data[1:].decode().strip() or "开发会话启动失败")
        with socket.socket(fileno=fds[0]) as broker, os.fdopen(fds[1], "rb", buffering=0) as channel:
            return terminal(conn, channel.fileno(), interactive, broker, Path(data[1:].decode()), image, config)


def session_name(state, uid):
    info = state.stat()
    return f"pto-dev-{info.st_dev:x}-{info.st_ino:x}-{uid}"


def recover_sessions(state):
    # The socket is also the recovery record. The session supervisor holds
    # the per-UID lock across startup, client disconnect and engine cleanup.
    for path in state.glob("dev-*.sock"):
        match = re.fullmatch(r"dev-([1-9][0-9]{0,9})\.sock", path.name)
        if not match or STOP.is_set():
            continue
        uid = int(match[1])
        try:
            with (state / f"dev-{uid}.lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                if path.exists():
                    docker.remove_container(session_name(state, uid))
                    path.unlink(missing_ok=True)
        except (OSError, ValueError, RuntimeError, subprocess.TimeoutExpired) as error:
            print(f"[taskqueue] retrying development cleanup for uid {uid}: {error}", file=sys.stderr)


def daemon_alive(fd):
    # An open procfs file binds to the original process across exec, even
    # when a different process later reuses the numeric PID.
    try:
        fields = os.pread(fd, 4096, 0).rsplit(b") ", 1)[-1].split()
        return bool(fields) and fields[0] not in (b"Z", b"X")
    except OSError:
        return False


def launch(conn, state, daemon_fd, allowed, root):
    uid = peer_uid(conn)
    if not uid:
        raise ValueError("--dev 需要普通用户身份")
    image, interactive = request(conn)
    if STOP.is_set() or not daemon_alive(daemon_fd):
        raise ValueError("开发会话服务正在停止")
    if type(interactive) is not bool or (state / "maintenance").exists():
        raise ValueError("当前无法启动开发会话")
    docker.check_image(image, allowed)
    account = pwd.getpwuid(uid)
    project = Path(root) / account.pw_name
    mounts, _ = docker.workspace(root, account, str(project))
    if not mounts:
        raise ValueError("--dev 需要 DOCKER_WORKSPACE_ROOT")
    # The session endpoint is created under daemon control. Pass its listening
    # descriptor to the original user. Root never processes container commands.
    path = state / f"dev-{uid}.sock"
    name = session_name(state, uid)
    with (state / f"dev-{uid}.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("已有开发会话，请先退出") from None
        docker.remove_container(name)
        with listener(path, uid) as broker:
            args = ["--rm", "--init", *docker.base_args(account, mounts),
                    *docker.CPU_ARGS, "--interactive",
                    "--mount", f"type=bind,src={path},dst=/run/task-submit.sock,readonly",
                    "--mount", f"type=bind,src={CLIENT},dst=/usr/local/bin/task-submit,readonly"]
            if interactive:
                args.append("--tty")
            try:
                # A slow create can outlive its client. Only this supervisor
                # can start the stopped container after verifying its ID.
                cid = docker.create(name, [*args, image])
                if STOP.is_set() or not daemon_alive(daemon_fd) or select.select([conn], [], [], 0)[0]:
                    return 125
                if interactive:
                    outer, inner = pty.openpty()
                else:
                    left, right = socket.socketpair()
                    outer, inner = left.detach(), right.detach()
                with os.fdopen(outer, "rb", 0) as master, os.fdopen(inner, "rb", 0) as slave:
                    socket.send_fds(conn, [b"d" + str(project).encode()], [broker.fileno(), master.fileno()])
                    proc = subprocess.Popen([*docker.DOCKER, "start", "--attach", "--interactive", cid],
                                            stdin=slave, stdout=slave, stderr=slave,
                                            cwd="/", env=docker.CLIENT_ENV, start_new_session=True)
                try:
                    while proc.poll() is None:
                        if STOP.is_set() or not daemon_alive(daemon_fd) or select.select([conn], [], [], .2)[0]:
                            return 125
                    return proc.returncode
                finally:
                    if proc.poll() is None:
                        proc.kill()
                        proc.wait()
            finally:
                # Leave the socket for the periodic sweep on engine failure.
                docker.remove_container(name)
                path.unlink(missing_ok=True)


def serve(state, parent, allowed, root):
    signal.signal(signal.SIGTERM, lambda *_: STOP.set())
    path = state / "dev.sock"
    workers = []
    sweep = None
    next_sweep = 0
    with (state / "dev-listener.lock").open("a") as guard, open(f"/proc/{int(parent)}/stat", "rb") as daemon:
        # Serialize socket replacement during an in-place scheduler upgrade.
        fcntl.flock(guard, fcntl.LOCK_EX)
        if os.getppid() != int(parent) or STOP.is_set():
            return
        with listener(path) as sock:
            try:
                while os.getppid() == int(parent) and not STOP.is_set():
                    workers[:] = [worker for worker in workers if worker.poll() is None]
                    if time.monotonic() >= next_sweep and (sweep is None or not sweep.is_alive()):
                        sweep = threading.Thread(target=recover_sessions, args=(state,), daemon=True)
                        sweep.start()
                        next_sweep = time.monotonic() + 3
                    if not select.select([sock], [], [], .5)[0]:
                        continue
                    conn, _ = sock.accept()
                    with conn:
                        if len(workers) >= 32:
                            continue
                        # An accepted session follows the daemon, not this
                        # replaceable listener. Keep the accepted peer UID.
                        workers.append(subprocess.Popen(
                            [sys.executable, "-I", "-B", "-S", __file__, "session", str(state),
                             str(daemon.fileno()), allowed, root],
                            stdin=conn, pass_fds=(daemon.fileno(),)))
            finally:
                STOP.set()
                path.unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        action, state, *options = sys.argv[1:]
        if action == "serve":
            serve(Path(state).resolve(strict=True), *options)
        elif action == "session":
            signal.signal(signal.SIGTERM, lambda *_: STOP.set())
            handle(socket.socket(fileno=0), launch, Path(state), int(options[0]), *options[1:])
        elif action == "connect":
            sys.exit(connect(Path(state).resolve(strict=True), *options))
        else:
            raise ValueError("unknown operation")
    except (OSError, ValueError) as exc:
        print(f"task-submit --dev: {exc}", file=sys.stderr)
        sys.exit(125)
