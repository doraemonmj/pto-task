"""Full queue IDs, concurrent collision handling and FIFO in a private queue."""

from concurrent.futures import ThreadPoolExecutor
import subprocess
import time

from task_ids import ID
from test_ci_lifecycle import QueueFixture, REPO


class TaskIds(QueueFixture):
    def cli(self, *args, code=0):
        p = subprocess.run(
            ["bash", REPO / "task-submit.sh", *args], cwd=self.root, env=self.env,
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(p.returncode, code, p.stderr)
        return p.stdout.strip()

    def reserve(self, generator):
        script = 'source "$1"; queue_new_id() { ' + generator + '; }; queue_reserve_id "$2" "$3"'
        return subprocess.run(
            ["bash", "-c", script, "_", REPO / "schedulers/_task_ids.sh", self.state, self.logs],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=10,
        )

    def test_concurrent_claim_has_one_winner(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(self.reserve, ["candidate=1229_0000abcd"] * 8))
        self.assertEqual([p.stdout for p in results if p.returncode == 0], ["1229_0000abcd\n"])
        self.assertEqual(sum(p.returncode == 1 and not p.stdout for p in results), 7)
        marker = self.state / "pending/.1229_0000abcd.task.tmp"
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(marker.parent.iterdir()), [marker])

    def test_retry_skips_live_and_retained_ids_without_overwriting(self):
        paths = [
            self.state / "pending/1229_00000000",
            self.state / "pending/stage_1229_00000001",
            self.state / "staging/children/1229_00000002",
            self.state / "staging/history/1229_00000003",
            self.state / "running/1229_00000004",
            self.state / "done/1229_00000005",
            self.logs / "1229_00000006.log",
            self.state / "archive/1229/1229_00000007.parent",
            self.state / "archive/1229/1229_00000008",
            self.state / "kill/1229_00000009",
            self.state / "usage/tasks/1229_0000000a.json",
            self.state / "pending/1229_0000000b.env",
            self.state / "staging/active/1229_0000000c",
            self.state / "archive/1229/1229_0000000d.log",
            self.state / "archive/1229/1229_0000000e.child",
            self.state / "fifo/1229_0000000f",
            self.logs / "1229_00000010.sh",
        ]
        for path in paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("retained")
        for index, path in enumerate(paths):
            with self.subTest(path=path):
                p = self.reserve(f'if (( i == 0 )); then candidate=1229_{index:08x}; '
                                 'else candidate=1229_ffffffff; fi')
                self.assertEqual(p.stdout, "1229_ffffffff\n", p.stderr)
                (self.state / "pending/.1229_ffffffff.task.tmp").unlink()
                self.assertEqual(path.read_text(), "retained")
        self.assertFalse(list((self.state / "pending").glob(".*.task.tmp")))

    def test_display_find_and_kill_use_the_real_id(self):
        task = self.cli("--no-device", "echo identify-this-command")
        self.assertRegex(task, r"^[0-9]{4}_[0-9a-f]{8}$")
        pending = self.state / "pending" / task
        self.assertTrue(pending.is_file())
        self.assertEqual(self.cli("--find", "identify-this-command"), task)
        row = next(line for line in self.cli("--list").splitlines() if task in line)
        self.assertIn("echo identify-this-command", row)
        for bad in (task[5:], task[:-1], task + ".env", "../" + task):
            self.assertIsNone(ID.fullmatch(bad))
            self.cli("--kill", bad, code=1)
            self.cli("--log", bad, code=1)
            self.assertTrue(pending.exists())
        self.cli("--kill", task)
        self.assertFalse(pending.exists())

    def test_similar_ids_do_not_share_cancellation_or_logs(self):
        first, second = "0101_00000000", "0101_00000001"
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
                self.cli("--status", "0101_abcdef01")
                for bad in ("0101_ábcdef01", "０101_abcdef01", "0101_Abcdef01"):
                    self.assertIsNone(ID.fullmatch(bad))
                    self.cli("--status", bad, code=1)

    def test_fifo_across_year_and_id_change(self):
        ids = ["1231_ffffffff", "task_20261231_235959_8", "0101_ffffffff", "0101_00000000"]
        for task in ids:
            (self.state / "pending" / task).write_text("SUBMIT_USER=test\nCOMMAND=true\n")
            time.sleep(.02)
        for aging in (0, 1800):
            with self.config.open("a") as f:
                f.write(f"PRIORITY_AGING_SECONDS={aging}\n")
            listing = self.cli("--list")
            self.assertEqual(sorted(ids, key=listing.index), ids)
