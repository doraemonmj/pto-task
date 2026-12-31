"""Private queues and a fake Docker CLI. Never connect to an engine or device."""
import fcntl
import json
import os
from pathlib import Path
import pwd
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from queue_paths import REPO, SRC
import task_docker as docker
import task_dev
from test_ci_lifecycle import QueueFixture, fields


FAKE = r'''#!/usr/bin/python3
import json, os, sys, time
from pathlib import Path

root = Path(__file__).parent
action, *args = sys.argv[1:]
name = root / "name"
cid = "d" * 64
assert not any(k in os.environ for k in ("DOCKER_HOST", "TASK_DEVICE", "SECRET", "SAMPLE"))
if action == "create" and "--init" in args:
    uid = args[args.index("--user")+1].split(":")[0]
    cid = "a" + uid.zfill(63)
    (root / cid).write_text(json.dumps(args))
    for _ in range(200):
        if not (root / "delay-create").exists():
            break
        time.sleep(.05)
    print(cid)
elif action == "start" and args[-1].startswith("a"):
    import runpy
    args = json.loads((root / args[-1]).read_text())
    (root / "dev-args").write_text(json.dumps(args))
    mounts = [v for v in args if v.startswith("type=bind,")]
    def source(target):
        return next(v.split(",")[1][4:] for v in mounts if ",dst=" + target + "," in v)
    path = source("/run/task-submit.sock")
    submit = runpy.run_path(source("/usr/local/bin/task-submit"))["submit"]
    (root / "dev-open").touch()
    if os.getuid() == 0:
        uid, gid = map(int, args[args.index("--user")+1].split(":"))
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
    for line in sys.stdin:
        cwd, opts = json.loads(line)
        rc = submit(path, cwd, opts)
        print(f"returned {rc}", flush=True)
elif action == "create":
    (root / "creator").write_text(str(os.geteuid()))
    (root / "args").write_text(json.dumps(args))
    variables = Path(args[args.index("--env-file")+1]).read_text()
    (root / "variables").write_text(variables)
    if (root / "fail-create").exists():
        sys.exit(1)
    name.write_text(args[args.index("--name")+1])
    print(cid)
elif action == "ps":
    if (root / "unavailable").exists():
        sys.exit(1)
    if name.exists() and args[args.index("--filter")+1] == "label=org.pypto-tools.taskqueue=" + name.read_text():
        print(cid, name.read_text(), name.read_text())
    for path in root.glob("a" + "[0-9]" * 63):
        saved = json.loads(path.read_text())
        if args[args.index("--filter")+1] == "label=" + saved[saved.index("--label")+1]:
            identity = saved[saved.index("--name")+1]
            print(path.name, identity, identity)
elif action == "start":
    assert args[-1] == cid
    print("container output", flush=True)
    (root / "started").touch()
    if (root / "hold").exists():
        time.sleep(40)
    sys.exit(23)
elif action == "container":
    assert args[0] == "inspect" and args[-1] == cid
    print(json.dumps({"Status":"exited","ExitCode":23}))
elif action == "rm":
    if args[-1].startswith("a"):
        cid = args[-1]
        name = root / cid
    assert args == ["--force", "--volumes", cid]
    if (root / "fail-rm").exists():
        sys.exit(1)
    name.unlink()
else:
    sys.exit(2)
'''


class DockerQueue(QueueFixture):
    def setUp(self):
        super().setUp()
        self.app = self.root / "private/app"
        self.app.mkdir(parents=True)
        (self.app.parent / "state").symlink_to(self.state, target_is_directory=True)
        for file in ("task-daemon.sh", "npu_lock.sh", "task_identity.py", "task_ids.py",
                     "monitor.py", "daemon_log.py", "task_dev.py", "task_dev_client.py"):
            shutil.copy2(SRC / file, self.app / file)
        shutil.copytree(SRC / "schedulers", self.app / "schedulers")
        for file in (*SRC.glob("staging*.py"), SRC / "submit_limits.py", SRC / "task_staging.py"):
            shutil.copy2(file, self.app / file.name)
        self.fake = self.root / "docker"
        self.fake.write_text(FAKE)
        self.fake.chmod(0o755)
        # Only the private test copy can invoke the fake engine.
        source = (SRC / "task_docker.py").read_text()
        start = source.index("DOCKER = (")
        end = source.index("\n", start)
        source = source[:start] + f"DOCKER = ({str(self.fake)!r},)" + source[end:]
        source = source.replace('grp.getgrnam("HwHiAiUser").gr_gid', '8123')
        (self.app / "task_docker.py").write_text(source)
        self.env.update(SECRET="host-only", DOCKER_HOST="ignored", TASK_DEVICE="stale")
        with self.config.open("a") as config:
            config.write('AVAILABLE_DEVICES=2,5\nDOCKER_IMAGES="test:v1,other:v2"\n')

    def start(self, *flags):
        self.daemon = self.spawn(["bash", self.app / "task-daemon.sh", *flags])
        pid = self.state / "task-daemon.pid"
        self.wait_for(lambda: pid.exists() and pid.read_text().strip() == str(self.daemon.pid))

    def cli(self, *args, code=0):
        p = subprocess.run(["bash", SRC / "task-submit.sh", *args], env=self.env,
                           cwd=self.root, capture_output=True, timeout=15, text=True)
        self.assertEqual(p.returncode, code, p.stderr + p.stdout)
        return (p.stdout if code == 0 else p.stderr).strip()

    def submit_container(self, *args):
        return self.cli("--docker", "test:v1", *args, 'echo "$TASK_DEVICE"')

    def dev_session(self, user=None, *, live=False):
        account = pwd.getpwnam(user) if user else pwd.getpwuid(os.getuid())
        self.project = self.root / "projects" / account.pw_name
        (self.project / "test dir").mkdir(parents=True)
        if user:
            self.root.chmod(0o755)
            os.chown(self.project, account.pw_uid, account.pw_gid)
            for name in ("pending", "kill", "locks", "fifo"):
                (self.state / name).chmod(0o1777)
        # /tmp and the fixture are not an administrator-owned hierarchy. Only
        # the fake engine gets this exception. Keep the per-user check intact.
        helper = self.app / "task_docker.py"
        if any(p.stat().st_uid or p.stat().st_mode & 0o022 for p in (self.root, *self.root.parents)):
            helper.write_text(helper.read_text().replace("for directory in (base, *base.parents):",
                                                          "for directory in ():"))
        with self.config.open("a") as config:
            config.write(f"DOCKER_WORKSPACE_ROOT={shlex.quote(str(self.project.parent))}\n")
        if user:
            # setup.sh pre-creates this lock so the first submitter does not
            # make the second user's queue unwritable through their umask.
            lock = self.state / "locks/update-reservation.lock"
            lock.touch()
            lock.chmod(0o666)
        self.start(*(["--live-reload-v3"] if live else []))
        self.wait_for((self.state / "dev.sock").exists)
        return self.open_dev(user)

    def open_dev(self, user=None):
        prefix = ["runuser", "-u", user, "--"] if user else []
        self.output = self.root / f"dev-{user or 'local'}.log"
        (self.root / "dev-open").unlink(missing_ok=True)
        with self.output.open("w") as log:
            dev = subprocess.Popen([*prefix, "bash", SRC / "task-submit.sh", "--dev", "other:v2"],
                                   cwd=self.root, env=self.env, start_new_session=True,
                                   stdin=subprocess.PIPE, stdout=log, stderr=log)
        self.processes.append(dev)
        self.handles.append(dev.stdin)
        self.wait_for(lambda: (self.root / "dev-open").exists() or dev.poll() is not None)
        self.assertIsNone(dev.poll(), self.output.read_text())
        return dev

    def inside(self, dev, *opts, cwd="/workspace/test dir"):
        dev.stdin.write(json.dumps([cwd, list(opts)]).encode() + b"\n")
        dev.stdin.flush()

    def check_dev(self, user=None):
        dev = self.dev_session(user)
        args = json.loads((self.root / "dev-args").read_text())
        self.assertIn("--runtime=runc", args)
        self.assertNotIn("--group-add", args)
        self.assertNotIn("/var/run/docker.sock", " ".join(args))
        self.assertNotIn("--device", args)
        self.assertFalse(any((self.state / "running").iterdir()))
        self.assertFalse(any((self.state / "pending").iterdir()))
        self.assertFalse(any((self.state / "locks").glob("npu_device_*")))
        (self.root / "hold").touch()
        self.inside(dev, "--device", "auto", "--run", "python test.py")
        self.wait_for((self.root / "started").exists)
        job = next(p.name for p in (self.state / "running").iterdir() if task_dev.ID.fullmatch(p.name))
        record = fields(self.state / "running" / job)
        self.assertEqual(record["DOCKER_IMAGE"], "other:v2")
        self.assertEqual(record["SUBMIT_USER"], self.project.name)
        self.assertEqual(record["DEVICE"], "2")
        worker = json.loads((self.root / "args").read_text())
        self.assertIn("ASCEND_VISIBLE_DEVICES=2", worker)
        self.assertNotIn("task-submit.sock", " ".join(worker))
        self.assertEqual(worker[-2:], ["test dir", "python test.py"])
        if user:
            self.assertEqual((self.root / "creator").read_text(), "0")
        (self.root / "hold").unlink()
        self.cli("--kill", job)
        self.assertNotEqual(self.done(job)["EXIT_CODE"], "0")
        self.inside(dev, "--device", "2", "--run", "echo again")
        self.wait_for(lambda: "returned 23" in self.output.read_text())
        self.assertIsNone(dev.poll())
        self.assertFalse(any((self.state / "running").iterdir()))
        self.assertFalse((self.root / "name").exists())
        dev.stdin.close()
        self.assertEqual(dev.wait(timeout=5), 0, self.output.read_text())

    @unittest.skipUnless(os.geteuid() == 0, "run in an isolated root container")
    def test_root_daemon_dev_session(self):
        self.check_dev("nobody")

    @unittest.skipUnless(os.geteuid() == 0, "run in an isolated root container")
    def test_two_users_one_image_and_one_contended_card(self):
        with self.config.open("a") as config:
            config.write("MAX_CONCURRENT=2\n")
        first = self.dev_session("nobody")
        first_args = json.loads((self.root / "dev-args").read_text())
        account = pwd.getpwnam("daemon")
        project = self.project.parent / account.pw_name
        (project / "test dir").mkdir(parents=True)
        os.chown(project, account.pw_uid, account.pw_gid)
        second = self.open_dev(account.pw_name)
        second_args = json.loads((self.root / "dev-args").read_text())
        self.assertEqual(first_args[-1], second_args[-1])
        for field in ("--user", "--name", "--mount"):
            self.assertNotEqual(first_args[first_args.index(field)+1], second_args[second_args.index(field)+1])
        self.assertFalse(any((self.state / "running").iterdir()))
        (self.root / "hold").touch()
        self.inside(first, "--device", "2", "--run", "echo first")
        self.wait_for((self.root / "started").exists)
        running = next(p for p in (self.state / "running").iterdir() if task_dev.ID.fullmatch(p.name))
        self.assertEqual(fields(running)["SUBMIT_USER"], "nobody")
        self.inside(second, "--device", "2", "--run", "echo second")
        self.wait_for(lambda: "任务已提交" in self.output.read_text())
        pending = next(p for p in (self.state / "pending").iterdir() if task_dev.ID.fullmatch(p.name))
        self.assertEqual(fields(pending)["SUBMIT_USER"], account.pw_name)
        self.assertEqual(self.done(self.cli("--device", "5", "true"))["EXIT_CODE"], "0")
        self.assertTrue(pending.exists())
        (self.root / "hold").unlink()
        self.cli("--kill", running.name)
        self.assertNotEqual(self.done(running.name)["EXIT_CODE"], "0")
        self.assertEqual(self.done(pending.name)["EXIT_CODE"], "23")
        first.stdin.close()
        self.assertEqual(first.wait(timeout=8), 0)
        self.inside(second, "--device", "2", "--run", "echo again")
        self.wait_for(lambda: self.output.read_text().count("returned 23") == 2)
        second.stdin.close()
        self.assertEqual(second.wait(timeout=8), 0)

    def dev_listener(self):
        children = Path(f"/proc/{self.daemon.pid}/task/{self.daemon.pid}/children").read_text()
        for pid in children.split():
            try:
                cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            except FileNotFoundError:
                continue
            if str(self.app / "task_dev.py").encode() in cmd and b"serve" in cmd:
                return int(pid)

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_dev_survives_reload_and_listener_loss(self):
        dev = self.dev_session(live=True)
        (self.root / "hold").touch()
        self.inside(dev, "--device", "2", "--run", "echo first")
        self.wait_for((self.root / "started").exists)
        job = next(p.name for p in (self.state / "running").iterdir() if task_dev.ID.fullmatch(p.name))
        for reload in (True, False):
            listener = self.wait_for(self.dev_listener)
            if reload:
                subprocess.run([
                    "bash", "-ec", 'source "$1"; exec {fd}<"$2/.dispatch-lock.env"; flock -x "$fd"; '
                    'lock_scheduler_install "$2"; reload_installed_scheduler "$2" "$3" 12',
                    "_", REPO / "deploy/live-reload.sh", self.state / "running", str(self.daemon.pid),
                ], env=self.env, cwd=self.root, check=True, timeout=20)
            else:
                os.kill(listener, signal.SIGKILL)
            self.wait_for(lambda: self.dev_listener() not in (None, listener) and (self.state / "dev.sock").exists())
            self.assertIsNone(dev.poll())
            self.assertTrue((self.state / "running" / job).exists())
        (self.root / "hold").unlink()
        self.cli("--kill", job)
        self.assertNotEqual(self.done(job)["EXIT_CODE"], "0")
        self.inside(dev, "--device", "2", "--run", "echo after")
        self.wait_for(lambda: "returned 23" in self.output.read_text())
        dev.stdin.close()
        self.assertEqual(dev.wait(timeout=8), 0)
        self.assertFalse(list(self.state.glob("dev-*.sock")))

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_dev_cleanup_retries_after_engine_failure(self):
        dev = self.dev_session()
        marker = self.state / f"dev-{os.getuid()}.sock"
        container = self.root / ("a" + str(os.getuid()).zfill(63))
        blocked = self.root / "fail-rm"
        blocked.touch()
        dev.stdin.close()
        self.assertNotEqual(dev.wait(timeout=6), 0)
        self.assertTrue(marker.is_socket())
        self.assertTrue(container.exists())
        blocked.unlink()
        self.wait_for(lambda: not marker.exists())
        self.assertFalse(container.exists())

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_dev_disconnect_during_create_never_starts_a_container(self):
        dev = self.dev_session()
        dev.stdin.close()
        self.assertEqual(dev.wait(timeout=6), 0)
        (self.root / "dev-open").unlink()
        slow = self.root / "delay-create"
        slow.touch()
        client = self.spawn(["bash", SRC / "task-submit.sh", "--dev", "other:v2"])
        container = self.root / ("a" + str(os.getuid()).zfill(63))
        self.wait_for(container.exists)
        client.kill()
        client.wait(timeout=6)
        slow.unlink()
        self.wait_for(lambda: not list(self.state.glob("dev-*.sock")))
        self.assertFalse(container.exists())
        self.assertFalse((self.root / "dev-open").exists())

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_dev_uses_no_slot_then_reuses_one_card(self):
        self.check_dev()

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_dev_disconnect_cancels_inflight_run(self):
        dev = self.dev_session()
        (self.root / "hold").touch()
        self.inside(dev, "--device", "5", "--run", "sleep 99")
        self.wait_for((self.root / "started").exists)
        job = next(p.name for p in (self.state / "running").iterdir() if task_dev.ID.fullmatch(p.name))
        dev.kill()
        dev.wait(timeout=5)
        self.assertEqual(self.done(job)["CANCEL_REASON"], "client_lost")
        self.assertFalse((self.root / "name").exists())
        self.assertEqual(self.done(self.cli("--device", "5", "true"))["EXIT_CODE"], "0")

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_dev_request_waits_for_host_then_releases_without_leaving_shell(self):
        with self.config.open("a") as config:
            config.write("MAX_CONCURRENT=2\nSCHEDULER_MODE=pool_aware_reservation\n")
        dev = self.dev_session()
        native = self.cli("--device", "2", "touch host; while [ ! -f release ]; do sleep .1; done")
        self.wait_for((self.root / "host").exists)
        self.inside(dev, "--device", "2", "--run", "echo waiting")
        self.wait_for(lambda: "任务已提交" in self.output.read_text())
        self.assertEqual(self.done(self.cli("--device", "5", "true"))["EXIT_CODE"], "0")
        self.assertFalse((self.root / "started").exists())
        (self.root / "release").touch()
        self.assertEqual(self.done(native)["EXIT_CODE"], "0")
        self.wait_for(lambda: "returned 23" in self.output.read_text())
        self.assertIsNone(dev.poll())
        self.assertEqual(self.done(self.cli("--device", "2", "true"))["EXIT_CODE"], "0")
        dev.stdin.close()
        self.assertEqual(dev.wait(timeout=5), 0)

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_dev_disconnect_cancels_queued_run(self):
        dev = self.dev_session()
        native = self.cli("--device", "5", "touch host; while [ ! -f release ]; do sleep .1; done")
        self.wait_for((self.root / "host").exists)
        self.inside(dev, "--device", "5", "--run", "echo never")
        self.wait_for(lambda: "任务已提交" in self.output.read_text())
        task = next(p.name for p in (self.state / "pending").iterdir() if task_dev.ID.fullmatch(p.name))
        dev.kill()
        dev.wait(timeout=5)
        self.assertEqual(self.done(task)["CANCEL_REASON"], "client_lost")
        self.assertFalse((self.root / "started").exists())
        (self.root / "release").touch()
        self.assertEqual(self.done(native)["EXIT_CODE"], "0")

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_invalid_dev_requests_do_not_launch_jobs(self):
        self.cli("--dev", "test:v1", code=1)
        dev = self.dev_session()
        self.cli("--dev", "test:v1", "--device", "2", code=1)
        self.assertIn("已有开发会话", self.cli("--dev", "test:v1", code=125))
        self.assertIn("镜像未获准", self.cli("--dev", "unknown", code=125))
        self.inside(dev, "--device", "2", "--run", "true", cwd="/workspace/../tmp")
        self.inside(dev, "--docker", "test:v1", "--run", "true")
        self.inside(dev, "--env-file", "/tmp/file", "true")
        self.wait_for(lambda: self.output.read_text().count("returned 125") == 3)
        dev.stdin.close()
        self.assertEqual(dev.wait(timeout=5), 0)
        self.assertFalse((self.root / "args").exists())
        self.assertFalse(any((self.state / "done").iterdir()))

    def test_invalid_requests_never_enter_queue(self):
        for opts in (("--docker",), ("--docker", "--run"), ("--docker", "unlisted", "true"),
                     ("--docker", "test:v1", "--docker", "other:v2", "true"),
                     ("--docker", "test:v1", "--prepare", "x", "--memory", "1MiB", "true"),
                     ("--docker", "test:v1", "--freq", "100", "true"),
                     ("--docker", "test:v1", "--env", "ASCEND_VISIBLE_DEVICES=1", "true"),
                     ("--docker", "test:v1", "--env", "TASK_DEVICE=9", "true"),
                     ("--docker", "test:v1", "--env", "X=one\ntwo", "true")):
            with self.subTest(opts=opts):
                self.cli(*opts, code=1)
        with self.config.open("a") as config:
            config.write('DOCKER_IMAGES=""\n')
        self.env["DOCKER_IMAGES"] = "test:v1"
        self.assertIn("未启用", self.cli("--docker", "test:v1", "true", code=1))
        self.assertEqual(list((self.state / "pending").iterdir()), [])

    def test_daemon_rechecks_policy_and_never_runs_host_command(self):
        task = self.cli("--docker", "test:v1", "touch unexpected")
        path = self.state / "pending" / task
        self.assertTrue(fields(path)["COMMAND"].startswith("exit 126 # "))
        with self.config.open("a") as config:
            config.write('DOCKER_IMAGES=""\n')
        self.start()
        self.assertEqual(self.done(task)["EXIT_CODE"], "126")
        self.assertFalse((self.root / "unexpected").exists())
        self.assertFalse((self.root / "args").exists())

    def test_lease_without_a_running_record_still_blocks_dispatch(self):
        job = "1231a012beef"
        name = f"pto-{job}-" + "b" * 32
        (self.root / "name").write_text(name)
        marker = self.state / "running" / f".docker-{job}.env"
        marker.write_text(f"2\n{name}\n")
        offline = self.root / "unavailable"
        offline.touch()
        first = self.cli("--device", "2", "touch early")
        second = self.cli("--device", "5", "true")
        self.start()
        self.assertEqual(self.done(second)["EXIT_CODE"], "0")
        self.assertTrue((self.state / "pending" / first).exists())
        self.assertFalse((self.root / "early").exists())
        offline.unlink()
        self.assertEqual(self.done(first)["EXIT_CODE"], "0")
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / "name").exists())

    def test_docker_only_daemon_rejects_legacy_jobs_and_prepare(self):
        native = self.cli("--device", "2", "touch unexpected")
        cpu = self.cli("--no-device", "touch unexpected")
        staged = self.cli("--prepare", "touch unexpected", "--memory", "1MiB",
                          "--device", "2", "touch unexpected")
        with self.config.open("a") as config:
            config.write("DOCKER_ONLY=true\n")
        self.start()
        for task in (native, cpu):
            self.assertEqual(self.done(task)["EXIT_CODE"], "126")
        history = self.state / "staging/history" / staged
        self.wait_for(history.exists)
        self.assertEqual(json.loads(history.read_text())["reason"], "docker_required")
        self.assertFalse((self.root / "unexpected").exists())

    @unittest.skipUnless(os.geteuid() == 0, "run in an isolated root container")
    def test_root_daemon_launches_for_ordinary_user(self):
        account = pwd.getpwnam("nobody")
        self.root.chmod(0o755)
        for name in ("pending", "kill", "locks", "fifo"):
            (self.state / name).chmod(0o1777)
        with self.config.open("a") as config:
            config.write("DOCKER_ONLY=true\n")
        self.start()
        job = subprocess.check_output(
            ["runuser", "-u", "nobody", "--", "bash", SRC / "task-submit.sh",
             "--device", "2", "echo hello"], env=self.env, cwd=self.root, text=True, timeout=8,
        ).strip()
        self.assertEqual(self.done(job)["EXIT_CODE"], "23", self.read_log(job))
        self.assertEqual((self.root / "creator").read_text(), "0")
        args = json.loads((self.root / "args").read_text())
        self.assertEqual(args[args.index("--user")+1], f"{account.pw_uid}:{account.pw_gid}")

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_docker_only_client_uses_first_image_by_default(self):
        with self.config.open("a") as config:
            config.write("DOCKER_ONLY=true\n")
        self.start()
        self.assertIn("仅容器执行", self.cli("--list"))
        for args in (["--no-device"], ["--device", "2"]):
            task = self.cli(*args, "touch unexpected")
            result = self.done(task)
            self.assertEqual(result["DOCKER_IMAGE"], "test:v1")
            self.assertEqual(result["EXIT_CODE"], "23")
            self.assertFalse((self.root / "unexpected").exists())

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_contended_device_stays_reserved_through_failed_removal(self):
        # Capacity must be available so only the device conflict blocks work.
        with self.config.open("a") as config:
            config.write("MAX_CONCURRENT=4\n")
        blocked = self.root / "fail-rm"
        blocked.touch()
        self.start()
        first = self.submit_container("--device", "2")
        self.wait_for(lambda: "Docker rm failed" in self.read_log(first))
        with (self.state / "locks/npu_device_2.lock").open() as lock:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        native = self.cli("--device", "2", "touch ran")
        multi = self.submit_container("--device", "2,5")
        other = self.cli("--device", "5", "touch independent")
        self.assertEqual(self.done(other)["EXIT_CODE"], "0")
        self.assertTrue((self.root / "independent").exists())
        self.assertFalse((self.root / "ran").exists())
        for job in (native, multi):
            self.assertTrue((self.state / "pending" / job).is_file())
        blocked.unlink()
        self.assertEqual(self.done(first)["EXIT_CODE"], "23")
        self.assertEqual(self.done(native)["EXIT_CODE"], "0")
        self.assertTrue((self.root / "ran").exists())
        self.assertEqual(self.done(multi)["EXIT_CODE"], "23")

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_container_waits_for_host_job_on_either_requested_device(self):
        with self.config.open("a") as config:
            config.write("MAX_CONCURRENT=3\n")
        self.start()
        first = self.cli("--device", "5", "touch held; while [ ! -f release ]; do sleep .1; done")
        self.wait_for((self.root / "held").exists)
        second = self.submit_container("--device", "2,5")
        other = self.cli("--device", "2", "true")
        self.assertEqual(self.done(other)["EXIT_CODE"], "0")
        self.assertTrue((self.state / "pending" / second).is_file())
        self.assertFalse((self.root / "args").exists())
        (self.root / "release").touch()
        self.assertEqual(self.done(first)["EXIT_CODE"], "0")
        self.assertEqual(self.done(second)["EXIT_CODE"], "23")

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_cpu_job_has_no_assignment_or_inherited_environment(self):
        self.start()
        job = self.submit_container("--no-device", "--env", "SAMPLE=a=b")
        result = self.done(job)
        self.assertEqual(result["EXIT_CODE"], "23")
        self.assertEqual(result["DOCKER_IMAGE"], "test:v1")
        args = json.loads((self.root / "args").read_text())
        self.assertIn("--runtime=runc", args)
        self.assertNotIn("--group-add", args)
        self.assertIn(f"{os.getuid()}:{os.getgid()}", args)
        self.assertIn("--cap-drop=ALL", args)
        self.assertNotIn("--privileged", args)
        self.assertNotIn("--mount", args)
        self.assertEqual((self.root / "variables").read_text(), "SAMPLE=a=b\n")
        self.assertIn("container output", self.cli("--log", job))
        self.assertFalse((self.root / "name").exists())
        self.assertFalse(any((self.state / "running").iterdir()))

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_auto_devices_are_locked_until_cleanup(self):
        (self.root / "hold").touch()
        self.start()
        job = self.submit_container("--device", "auto", "--device-num", "2")
        self.wait_for((self.root / "started").exists)
        args = json.loads((self.root / "args").read_text())
        self.assertIn("--runtime=ascend", args)
        self.assertIn("ASCEND_VISIBLE_DEVICES=2,5", args)
        self.assertIn("TASK_DEVICE=2,5", args)
        self.assertEqual(args[-1], 'echo "$TASK_DEVICE"')
        self.assertIn("8123", args)
        for device in (2, 5):
            with (self.state / "locks" / f"npu_device_{device}.lock").open() as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.cli("--kill", job)
        self.assertNotEqual(self.done(job)["EXIT_CODE"], "0")
        self.assertFalse((self.root / "name").exists())

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_timeout_cleans_container(self):
        (self.root / "hold").touch()
        self.start()
        job = self.submit_container("--max-time", "2")
        self.wait_for((self.root / "started").exists)
        self.assertEqual(self.done(job)["CANCEL_REASON"], "device_timeout")
        self.assertFalse((self.root / "name").exists())

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_npu_timeout_cannot_be_disabled_and_cpu_has_no_docker_cap(self):
        with self.config.open("a") as config:
            config.write('DOCKER_MAX_TIME_HARD_CAP=2\nMAX_CONCURRENT=2\n')
            config.write(f'MAX_TIME_HARD_CAP_BY_USER="{pwd.getpwuid(os.getuid()).pw_name}=0"\n')
        (self.root / "hold").touch()
        self.start()
        with self.config.open("a") as config:
            config.write("DOCKER_MAX_TIME_HARD_CAP=0\n")
        self.daemon.send_signal(signal.SIGHUP)
        self.wait_for(lambda: "keeping previous Docker runtime cap" in self.read_log("taskqueue"))
        job = self.submit_container("--device", "2", "--max-time", "0")
        self.wait_for((self.root / "started").exists)
        self.assertEqual(fields(self.state / "running" / job)["EFFECTIVE_MAX_TIME"], "2")
        after = self.cli("--device", "2", "true")
        self.assertTrue((self.state / "pending" / after).exists())
        self.assertEqual(self.done(job)["CANCEL_REASON"], "device_timeout")
        self.assertEqual(self.done(after)["EXIT_CODE"], "0")
        (self.root / "started").unlink()
        cpu = self.submit_container("--no-device", "--max-time", "0")
        self.wait_for((self.root / "started").exists)
        self.assertEqual(fields(self.state / "running" / cpu)["EFFECTIVE_MAX_TIME"], "0")
        self.cli("--kill", cpu)
        self.assertNotEqual(self.done(cpu)["EXIT_CODE"], "0")

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_supervisor_loss_does_not_leave_an_unbounded_npu_job(self):
        (self.root / "hold").touch()
        self.start()
        job = self.submit_container("--device", "2", "--max-time", "0")
        self.wait_for((self.root / "started").exists)
        os.kill(int(fields(self.state / "running" / job)["RUN_TASK_PID"]), signal.SIGKILL)
        self.assertEqual(self.done(job)["CANCEL_REASON"], "supervisor_lost")
        self.assertFalse((self.root / "name").exists())

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_failed_create_and_unavailable_cleanup(self):
        failure = self.root / "fail-create"
        failure.touch()
        self.start()
        job = self.submit_container()
        self.assertEqual(self.done(job)["EXIT_CODE"], "125")
        self.assertFalse(any((self.state / "running").iterdir()))
        failure.unlink()
        blocked = self.root / "fail-rm"
        blocked.touch()
        job = self.submit_container("--device", "2")
        self.wait_for(lambda: "Docker rm failed" in self.read_log(job))
        self.assertTrue((self.state / "running" / job).exists())
        self.assertFalse((self.state / "done" / job).exists())
        self.assertTrue((self.root / "name").exists())
        blocked.unlink()
        self.assertNotEqual(self.done(job)["EXIT_CODE"], "0")
        self.assertFalse((self.root / "name").exists())

    def read_log(self, job):
        path = self.logs / (job + ".log")
        return path.read_text() if path.exists() else ""

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_docker_only_prefers_clean_cards_then_recovers_under_lock(self):
        with self.config.open("a") as config:
            config.write("DOCKER_ONLY=true\n")
        marker = self.state / "locks/aic-frequency/.aic-restore-2"
        marker.parent.mkdir()
        marker.touch()
        # Mock only the driver and root check in the private application.
        (self.app / "aic_frequency.py").write_text(f"""
import fcntl, os, runpy, sys
from unittest.mock import Mock
scope = runpy.run_path({str(SRC / 'aic_frequency.py')!r})
assert 'SECRET' not in os.environ and 'DOCKER_HOST' not in os.environ
driver = Mock()
driver.acl.aclInit.return_value = driver.acl.aclrtSetDevice.return_value = 0
driver.acl.aclFinalize.return_value = driver.acl.aclrtResetDevice.return_value = 0
def adjust(device, freq=None):
    assert device == 2 and freq is None
    with open({str(self.state / 'locks/npu_device_2.lock')!r}) as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('locked restore', flush=True)
        else:
            raise AssertionError('unlocked restore')
    if os.path.exists({str(self.root / 'fail-restore')!r}):
        raise RuntimeError('failed restore')
driver.adjust.side_effect = adjust
scope['main'].__globals__['A5Driver'] = lambda: driver
os.geteuid = lambda: 0
try:
    sys.exit(scope['main'](*sys.argv[1:]))
except RuntimeError as exc:
    print(exc)
    sys.exit(125)
""")
        self.start()
        failure = self.root / "fail-restore"
        failure.touch()
        failed = self.cli("--device", "2", "touch host-command")
        self.assertEqual(self.done(failed)["EXIT_CODE"], "125")
        self.assertIn("failed restore", self.read_log(failed))
        self.assertTrue(marker.exists())
        self.assertFalse((self.root / "creator").exists())
        clean = self.done(self.cli("--device", "auto", "true"))
        self.assertEqual((clean["DEVICE"], clean["EXIT_CODE"]), ("5", "23"))
        self.assertTrue(marker.exists())
        failure.unlink()
        both = self.cli("--device", "auto", "--device-num", "2", "touch host-command")
        self.assertEqual(self.done(both)["EXIT_CODE"], "23", self.read_log(both))
        log = self.read_log(both)
        self.assertLess(log.index("locked restore"), log.index("container output"))
        self.assertFalse(marker.exists())
        self.assertFalse((self.root / "host-command").exists())

    @unittest.skipIf(os.getuid() == 0, "requires ordinary submitter")
    def test_orphan_recovered_before_reuse_after_daemon_restart(self):
        (self.root / "hold").touch()
        self.start()
        job = self.submit_container("--device", "2")
        self.wait_for((self.root / "started").exists)
        record = self.state / "running" / job
        metadata = fields(record)
        outage = self.root / "unavailable"
        outage.touch()
        self.daemon.kill()
        self.daemon.wait(timeout=5)
        os.kill(int(metadata["RUN_TASK_PID"]), signal.SIGKILL)
        os.killpg(int(metadata["TASK_PID"]), signal.SIGKILL)
        self.start()
        self.wait_for(lambda: "Docker ps failed" in self.read_log(job))
        self.assertTrue(record.exists())
        self.assertFalse((self.state / "done" / job).exists())
        check = subprocess.run(["bash", SRC / "npu_lock.sh", "2", "-t", ".3", "--", "true"],
                               env=dict(self.env, TASKQUEUE_LOCK_STATE_DIR=str(self.state)),
                               capture_output=True, timeout=3)
        self.assertEqual(check.returncode, 125, check.stderr)
        outage.unlink()
        self.assertEqual(self.done(job)["EXIT_CODE"], "137")
        self.assertFalse((self.root / "name").exists())
        self.assertFalse(any((self.state / "running").iterdir()))


class DockerPolicy(unittest.TestCase):
    def test_deadline_enforced_without_host_workers(self):
        now = int(time.clock_gettime(time.CLOCK_BOOTTIME) * 100)

        def run(deadline, command):
            return subprocess.run(["/bin/bash", "-p", "-c", docker.WORKLOAD, "task", str(deadline), ".", command],
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=5)

        # An already expired grant must never start the command.
        result = run(now-1, "echo unexpected")
        self.assertEqual((result.returncode, result.stdout), (124, b""))
        self.assertEqual(run(0, "exit 23").returncode, 23)
        self.assertEqual(run(now+3000, "exit 23").returncode, 23)
        later = int(time.clock_gettime(time.CLOCK_BOOTTIME) * 100) + 100
        result = run(later, "echo started; exec sleep 30")
        self.assertEqual(result.stdout, b"started\n")
        self.assertEqual(result.returncode, 137)

    def test_mismatched_ownership_prevents_removal(self):
        with patch.object(docker, "docker", return_value="a" * 64 + " task other") as engine:
            with self.assertRaises(ValueError):
                docker.remove("task", Path("unused"))
        self.assertEqual(engine.call_count, 1)

    def test_workspace_is_optional_and_bounded(self):
        account = pwd.getpwuid(os.getuid())
        self.assertEqual(docker.workspace("", account, "/"), ([], "."))
        with self.assertRaises(ValueError):
            docker.workspace("/", account, "/")

    def test_private_environment_revalidated(self):
        with tempfile.TemporaryDirectory() as temp:
            snapshot = Path(temp) / "env"
            for raw in (b"DOCKER_HOST=x\0", b"ASCEND_RUNTIME_OPTIONS=x\0", b"BAD", b"TEST=x\nY=y\0"):
                snapshot.write_bytes(raw)
                with self.assertRaises(ValueError):
                    docker.environment(snapshot, os.getuid())
            link = Path(temp) / "link"
            link.symlink_to(snapshot)
            with self.assertRaises(OSError):
                docker.environment(link, os.getuid())
