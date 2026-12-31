"""Run the local CPU regression suite in parallel, with a private tree per job."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


ROOT = Path(__file__).resolve().parents[1]


def snapshot(dest):
    # Include edits to tracked files and staged additions. Never copy an
    # ignored runtime/, local configuration or the caller's Git directory.
    names = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
    for name in os.fsdecode(names).split("\0"):
        src = ROOT / name
        if name and src.is_file():
            (dest / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest / name, follow_symlinks=False)


def cases(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from cases(item)
        else:
            yield item.id()


def commands(source):
    # These staging tests use independent queue fixtures and spend most of
    # their time waiting for real daemon ticks. Balance them across workers.
    tests = source / "tests"
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(source))
    modules = sorted(tests.glob("test_*.py"))
    for module in sorted(modules, key=lambda p: not p.name.startswith("test_staging")):
        cmd = [sys.executable, "-B", "-m", "unittest"]
        if module.name in {"test_staging.py", "test_staging_edges.py"}:
            suite = unittest.defaultTestLoader.discover(str(tests), pattern=module.name)
            names = list(cases(suite))
            if not names or unittest.defaultTestLoader.errors:
                raise RuntimeError(f"Cannot discover {module.name}: {unittest.defaultTestLoader.errors}")
            for i in range(3):
                if names[i::3]:
                    yield f"{module.name} [{i + 1}/3]", cmd + names[i::3]
        else:
            yield module.name, cmd + ["discover", "-s", "tests", "-p", module.name]


def run(source, name, cmd):
    with tempfile.TemporaryDirectory(prefix="q") as tmp:
        work = Path(tmp) / "src"
        # The installer layout test checks its recorded revision against Git.
        if name == "test_layout.sh":
            # The standalone script also runs suites already discovered here.
            cmd = [*cmd, "--layout-only"]
            # TMPDIR may be on a different filesystem from the working tree.
            subprocess.run(["git", "clone", "-q", "--no-hardlinks", "--no-checkout",
                            ROOT, work], check=True)
        shutil.copytree(source, work, dirs_exist_ok=True, symlinks=True)
        env = dict(os.environ, TMPDIR=tmp, PYTHONDONTWRITEBYTECODE="1",
                   PYTHONPATH=os.pathsep.join((str(work), str(work / "tests"))))
        for key in ("TASKQUEUE_CONF", "TASKQUEUE_DEVICE_POOL", "TASKQUEUE_DEVICE_CONF",
                    "TASKQUEUE_INSIDE", "GITHUB_ACTIONS"):
            env.pop(key, None)
        return subprocess.run(cmd, cwd=work, env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace")


def run_group(source, jobs):
    failed = []
    for name, cmd in jobs:
        result = run(source, name, cmd)
        if result.returncode == 77 and name.endswith(".sh"):
            print(f"SKIP {name} {result.stdout.strip()}", flush=True)
        elif result.returncode:
            failed.append(name)
            print(f"FAIL {name}\n{result.stdout}", flush=True)
        else:
            summary = ""
            if ".py" in name:
                summary = next((s for s in result.stdout.splitlines() if s.startswith("Ran ")), "")
            print(f"PASS {name} {summary}".rstrip(), flush=True)
    return failed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("-j", "--jobs", type=int, default=min(5, os.cpu_count() or 1))
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("jobs must be positive")
    start = time.monotonic()
    failed = []
    with tempfile.TemporaryDirectory(prefix="queue-src-") as tmp:
        source = Path(tmp)
        snapshot(source)
        # Several shell fixtures use identical task IDs. The daemon scans
        # host /proc markers during cleanup even with separate state trees.
        shell = [(p.name, ["bash", str(p.relative_to(source))])
                 for p in sorted((source / "tests").glob("test_*.sh"))]
        python = list(commands(source))
        if not shell or not python:
            parser.error("expected Python and shell tests")
        # Keep the monitor daemon fixture in the same group as shell daemons.
        serial = [job for job in python if job[0] == "test_monitor_daemon.py"]
        groups = [shell + serial] + [[job] for job in python if job not in serial]
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            pending = [pool.submit(run_group, source, group) for group in groups]
            for future in as_completed(pending):
                failed.extend(future.result())
    print(f"{len(shell) + len(python)} jobs in {time.monotonic() - start:.1f}s, {len(failed)} failed")
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())
