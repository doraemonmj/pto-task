"""Full queue IDs, concurrent collision handling and FIFO in a private queue."""

from concurrent.futures import ThreadPoolExecutor
import subprocess
import time

from queue_paths import SRC
from task_ids import ID
from test_ci_lifecycle import QueueFixture


class TaskIds(QueueFixture):
    def cli(self, *args, code=0):
        p = subprocess.run(
            ["bash", SRC / "task-submit.sh", *args], cwd=self.root, env=self.env,
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(p.returncode, code, p.stderr)
        return p.stdout.strip()

    def reserve(self, generator):
        script = 'source "$1"; queue_new_id() { ' + generator + '; }; queue_reserve_id "$2" "$3"'
        return subprocess.run(
            ["bash", "-c", script, "_", SRC / "schedulers/_task_ids.sh", self.state, self.logs],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=10,
        )

    def test_concurrent_claim_has_one_winner(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(self.reserve, ["candidate=12290000abcd"] * 8))
        self.assertEqual([p.stdout for p in results if p.returncode == 0], ["12290000abcd\n"])
        self.assertEqual(sum(p.returncode == 1 and not p.stdout for p in results), 7)
        marker = self.state / "pending/.12290000abcd.task.tmp"
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(marker.parent.iterdir()), [marker])

    def test_retry_skips_live_and_retained_ids_without_overwriting(self):
        paths = [
            self.state / "pending/122900000000",
            self.state / "pending/stage_122900000001",
            self.state / "staging/children/122900000002",
            self.state / "staging/history/122900000003",
            self.state / "running/122900000004",
            self.state / "done/122900000005",
            self.logs / "122900000006.log",
            self.state / "archive/1229/122900000007.parent",
            self.state / "archive/1229/122900000008",
            self.state / "kill/122900000009",
            self.state / "usage/tasks/12290000000a.json",
            self.state / "pending/12290000000b.env",
            self.state / "staging/active/12290000000c",
            self.state / "archive/1229/12290000000d.log",
            self.state / "archive/1229/12290000000e.child",
            self.state / "fifo/12290000000f",
            self.logs / "122900000010.sh",
        ]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("retained")
        for index, path in enumerate(paths):
            with self.subTest(path=path):
                p = self.reserve(f'if (( i == 0 )); then candidate=1229{index:08x}; '
                                 'else candidate=1229ffffffff; fi')
                self.assertEqual(p.stdout, "1229ffffffff\n", p.stderr)
                (self.state / "pending/.1229ffffffff.task.tmp").unlink()
                self.assertEqual(path.read_text(), "retained")
        self.assertFalse(list((self.state / "pending").glob(".*.task.tmp")))

    def test_display_find_and_kill_use_the_real_id(self):
        task = self.cli("--no-device", "echo identify-this-command")
        self.assertRegex(task, r"^[0-9]{4}[0-9a-f]{8}$")
        pending = self.state / "pending" / task
        self.assertTrue(pending.is_file())
        self.assertEqual(self.cli("--find", "identify-this-command"), task)
        rows = self.cli("--list").splitlines()
        index = next(i for i, row in enumerate(rows) if task in row)
        self.assertIn("└─ echo identify-this-command", rows[index + 1])
        for bad in (task[:4] + "_" + task[4:], task[4:], task[:-1], task + ".env", "../" + task):
            self.assertIsNone(ID.fullmatch(bad))
            self.cli("--kill", bad, code=1)
            self.cli("--log", bad, code=1)
            self.assertTrue(pending.exists())
        self.cli("--kill", task)
        self.assertFalse(pending.exists())

    def test_similar_ids_do_not_share_cancellation_or_logs(self):
        first, second = "010100000000", "010100000001"
        for task in (first, second):
            path = self.state / "pending" / task
            path.write_text("COMMAND=echo pair\nDEVICE=none\n")
            path.with_suffix(".env").write_bytes(b"READY=1\0")
            (self.logs / (task + ".log")).write_text("output " + task + "\n")
        self.assertCountEqual(self.cli("--find", "echo pair").splitlines(), [first, second])
        self.cli("--kill", first)
        self.assertEqual(self.cli("--find", "echo pair"), second)
        self.assertEqual(self.cli("--log", second), "output " + second)
        self.assertTrue((self.state / "pending" / (second + ".env")).is_file())
        self.cli("--cancel", second)
        self.assertFalse(list((self.state / "pending").iterdir()))

    def test_ascii_ids_in_non_c_locales(self):
        locales = subprocess.check_output(["locale", "-a"], text=True).splitlines()
        for lang in ["C"] + [s for s in locales if s in ("en_US.utf8", "zh_CN.utf8")]:
            with self.subTest(lang=lang):
                self.env["LC_ALL"] = lang
                self.cli("--status", "0101abcdef01")
                for bad in ("0101ábcdef01", "０101abcdef01", "0101Abcdef01"):
                    self.assertIsNone(ID.fullmatch(bad))
                    self.cli("--status", bad, code=1)

    def test_fifo_across_year_and_id_change(self):
        ids = ["1231ffffffff", "task_20261231_235959_8", "0101ffffffff", "010100000000"]
        for task in ids:
            (self.state / "pending" / task).write_text("SUBMIT_USER=test\nCOMMAND=true\n")
            time.sleep(.02)
        for aging in (0, 1800):
            with self.config.open("a") as f:
                f.write(f"PRIORITY_AGING_SECONDS={aging}\n")
            listing = self.cli("--list")
            self.assertEqual(sorted(ids, key=listing.index), ids)
