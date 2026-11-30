"""Tests for commit_unit.py, review_pack.py and wait_for.py (stdlib only, throwaway repositories)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1] / "src" / "lanepost"
sys.path.insert(0, str(HERE))
import commit_unit as cu
import review_pack as rp
import wait_for as wf


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


class RepoCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        os.environ["LANEPOST_CACHE_DIR"] = str(root / "cache")
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "t")
        git(self.repo, "config", "user.email", "t@t")
        git(self.repo, "config", "core.autocrlf", "false")  # Git for Windows defaults to true
        (self.repo / "a.txt").write_text("one\n")
        (self.repo / "other.txt").write_text("one\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")

    def tearDown(self):
        os.environ.pop("LANEPOST_CACHE_DIR", None)
        self.tmp.cleanup()


class CommitUnitTest(RepoCase):
    def cu(self, *args, sleep=lambda s: None):
        return cu.main(["--repo", str(self.repo), *args], sleep=sleep)

    def test_dry_run_commits_nothing(self):
        (self.repo / "a.txt").write_text("two\n")
        head = git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(self.cu("-m", "fix: a", "--paths", "a.txt"), 0)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), head)

    def test_apply_commits_only_named_paths_including_new_files(self):
        (self.repo / "a.txt").write_text("two\n")
        (self.repo / "new.txt").write_text("n\n")
        (self.repo / "other.txt").write_text("someone else's edit\n")
        (self.repo / "staged.txt").write_text("another lane staged this\n")
        git(self.repo, "add", "staged.txt")
        rc = self.cu("-m", "fix: a", "--trailer", "Card: X-1", "--paths", "a.txt", "new.txt", "--apply")
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(git(self.repo, "show", "--name-only", "--format=", "HEAD").split()), ["a.txt", "new.txt"])
        self.assertIn("Card: X-1", git(self.repo, "log", "-1", "--format=%B"))
        status = git(self.repo, "status", "--porcelain")
        self.assertIn("M other.txt", status)      # untouched
        self.assertIn("A  staged.txt", status)    # still staged, not committed

    def test_refusals(self):
        self.assertEqual(self.cu("-m", "x", "--paths", "a.txt", "--apply"), 1)          # nothing to commit
        (self.repo / "a.txt").write_text("two\n")
        self.assertEqual(self.cu("-m", "x", "--paths", ".", "--apply"), 1)              # whole repo
        self.assertEqual(self.cu("-m", "x", "--paths", "../elsewhere", "--apply"), 1)   # outside
        self.assertEqual(self.cu("-m", "x", "--trailer", "no-colon", "--paths", "a.txt"), 1)
        (self.repo / ".lanepost.json").write_text(json.dumps({"commit": {"required_trailers": ["Card"]}}))
        self.assertEqual(self.cu("-m", "x", "--paths", "a.txt", "--apply"), 1)
        self.assertEqual(git(self.repo, "log", "--oneline").count("\n"), 0)

    def test_configured_check_and_default_trailers(self):
        check = self.repo / "check.py"
        check.write_text("import sys\nsys.exit(0 if 'Changelog:' in open(sys.argv[1]).read() else 1)\n")
        (self.repo / ".lanepost.json").write_text(json.dumps({"commit": {
            "check": [sys.executable, "check.py", "{msgfile}", "{paths}"], "default_trailers": ["Lane: demo"]}}))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "tooling")
        (self.repo / "a.txt").write_text("two\n")
        self.assertEqual(self.cu("-m", "fix: a", "--paths", "a.txt", "--apply"), 1)
        self.assertEqual(self.cu("-m", "fix: a", "--trailer", "Changelog: none (test)", "--paths", "a.txt", "--apply"), 0)
        body = git(self.repo, "log", "-1", "--format=%B")
        self.assertIn("Lane: demo", body)
        self.assertIn("Changelog: none (test)", body)

    @unittest.skipIf(os.name == "nt" and not (shutil.which("sh") or shutil.which("bash")), "no sh for hooks")
    def test_commit_msg_hook_is_used_when_no_check_is_configured(self):
        hook = self.repo / ".git" / "hooks" / "commit-msg"
        hook.parent.mkdir(exist_ok=True)
        # bytes, not write_text: a CRLF shell script fails on Windows
        hook.write_bytes(b"#!/bin/sh\ngrep -q '^Card:' \"$1\" || { echo 'need Card' >&2; exit 1; }\n")
        hook.chmod(0o755)
        (self.repo / "a.txt").write_text("two\n")
        self.assertEqual(self.cu("-m", "fix: a", "--paths", "a.txt"), 1)
        self.assertEqual(self.cu("-m", "fix: a", "--trailer", "Card: X", "--paths", "a.txt"), 0)

    def test_index_lock_is_retried_and_intent_to_add_is_undone_on_failure(self):
        (self.repo / "new.txt").write_text("n\n")
        lock = self.repo / ".git" / "index.lock"
        lock.write_text("")
        naps = []

        def nap(s):
            naps.append(s)
            if len(naps) == 2:
                lock.unlink()
        self.assertEqual(self.cu("-m", "add: new", "--paths", "new.txt", "--apply", sleep=nap), 0)
        self.assertEqual(naps, [0.5, 1.0])
        (self.repo / "new2.txt").write_text("n\n")
        hook = self.repo / ".git" / "hooks" / "pre-commit"
        hook.parent.mkdir(exist_ok=True)
        hook.write_bytes(b"#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        self.assertEqual(self.cu("-m", "add: new2", "--paths", "new2.txt", "--apply"), 1)
        self.assertIn("?? new2.txt", git(self.repo, "status", "--porcelain"))

    def test_subdirectory_repo_paths_and_missing_body_file(self):
        sub = self.repo / "pkg" / "sub"
        sub.mkdir(parents=True)
        (sub / "f.py").write_text("v1\n")
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "sub")
        (sub / "f.py").write_text("v2\n")
        (sub / "new.py").write_text("n\n")
        rc = cu.main(["--repo", str(sub), "-m", "fix: sub", "--paths", "f.py", "new.py", "--apply"])
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(git(self.repo, "show", "--name-only", "--format=", "HEAD").split()), ["pkg/sub/f.py", "pkg/sub/new.py"])
        err = Path(self.tmp.name) / "missing_body.txt"
        self.assertEqual(self.cu("-m", "fix: a", "--body-file", str(err), "--paths", "a.txt"), 2)

    def test_rename_commits_source_deletion_too(self):
        git(self.repo, "mv", "a.txt", "renamed.txt")
        st = cu.status_of(self.repo, ["renamed.txt"])
        self.assertEqual(st, {"renamed.txt": "A ", "a.txt": "D "})
        self.assertEqual(self.cu("-m", "refactor: rename", "--paths", "renamed.txt", "--apply"), 0)
        changed = git(self.repo, "show", "--no-renames", "--name-status", "--format=", "HEAD").splitlines()
        self.assertEqual(sorted(changed), ["A\trenamed.txt", "D\ta.txt"])
        self.assertEqual(git(self.repo, "status", "--porcelain"), "")   # nothing left staged
        self.assertEqual(sorted(git(self.repo, "ls-tree", "--name-only", "HEAD").split()), ["other.txt", "renamed.txt"])

    def test_rename_with_both_paths_named_parses_nul_records(self):
        git(self.repo, "mv", "a.txt", "b.txt")
        self.assertEqual(cu.status_of(self.repo, ["a.txt", "b.txt"]), {"b.txt": "R ", "a.txt": "D "})

    def test_non_ascii_path_round_trips_unquoted(self):
        name = "\u00e9 file.txt"
        (self.repo / name).write_text("n\n", encoding="utf-8")
        self.assertEqual(cu.status_of(self.repo, [name]), {name: "??"})
        self.assertEqual(self.cu("-m", "add: accent", "--paths", name, "--apply"), 0)
        tree = subprocess.run(["git", "-C", str(self.repo), "ls-tree", "-z", "--name-only", "HEAD"],
                              capture_output=True, check=True).stdout.decode("utf-8").split("\0")
        self.assertIn(name, tree)

    def test_non_ascii_subject_is_committed_as_utf8(self):
        (self.repo / "a.txt").write_text("two\n")
        self.assertEqual(self.cu("-m", "fix: caf\u00e9 \u00a7 2", "--paths", "a.txt", "--apply"), 0)
        subject = subprocess.run(["git", "-C", str(self.repo), "log", "-1", "--format=%s"],
                                 capture_output=True, check=True).stdout.decode("utf-8").strip()
        self.assertEqual(subject, "fix: caf\u00e9 \u00a7 2")

    def test_hook_command_runs_scripts_through_sh_on_windows(self):
        hook = Path(self.tmp.name) / "commit-msg"
        hook.write_bytes(b"#!/bin/sh\nexit 0\n")
        if os.name != "nt":
            self.assertEqual(cu.hook_command(hook, "m.txt"), [str(hook), "m.txt"])
        with mock.patch.object(cu.os, "name", "nt"), \
                mock.patch.object(cu.shutil, "which", side_effect=lambda n: "/fake/bin/sh" if n == "sh" else None):
            self.assertEqual(cu.hook_command(hook, "m.txt"), ["/fake/bin/sh", hook.as_posix(), "m.txt"])
            hook.write_bytes(b"MZ not a script")
            self.assertIsNone(cu.hook_command(hook, "m.txt"))
        with mock.patch.object(cu.os, "name", "nt"), mock.patch.object(cu.shutil, "which", return_value=None):
            hook.write_bytes(b"#!/bin/sh\nexit 0\n")
            self.assertIsNone(cu.hook_command(hook, "m.txt"))

    def test_retries_zero_is_clamped_to_one_attempt(self):
        (self.repo / "a.txt").write_text("two\n")
        self.assertEqual(self.cu("-m", "fix: a", "--retries", "0", "--paths", "a.txt", "--apply"), 0)
        (self.repo / "a.txt").write_text("three\n")
        (self.repo / ".git" / "index.lock").write_text("")
        msg = Path(self.tmp.name) / "msg"
        msg.write_text("fix: a\n")
        rc, out, attempts = cu.commit(self.repo, str(msg), ["a.txt"], [], retries=0, sleep=lambda s: None)
        self.assertEqual((rc, attempts), (1, 1))
        self.assertIn("index.lock", out)


class ReviewPackTest(RepoCase):
    def setUp(self):
        super().setUp()
        git(self.repo, "checkout", "-q", "-b", "unit/share")
        (self.repo / "a.txt").write_text("two\n")
        git(self.repo, "commit", "-q", "-am", "feat: first")
        self.first = git(self.repo, "rev-parse", "HEAD")

    def test_first_round_then_diff_only(self):
        out = rp.build(self.repo, {}, "share", "main", "HEAD", None, None)
        self.assertIn("round=1", out)
        self.assertIn("FIRST REVIEW", out)
        self.assertIn("a.txt", out)
        self.assertEqual(rp.mark_reviewed(self.repo, "share", self.first), 1)
        self.assertIn("NOTHING NEW", rp.build(self.repo, {}, "share", "main", "HEAD", None, None))
        (self.repo / "b.txt").write_text("b\n")
        git(self.repo, "add", "b.txt")
        git(self.repo, "commit", "-q", "-m", "fix: round 1 findings")
        out = rp.build(self.repo, {}, "share", "main", "HEAD", None, None)
        self.assertIn("round=2", out)
        self.assertIn(f"DIFF-ONLY since last reviewed {self.first[:9]}", out)
        self.assertIn("b.txt", out)
        self.assertNotIn("a.txt", out)
        self.assertIn("commits (1):", out)

    def test_open_findings_with_class(self):
        (self.repo / "review.md").write_text(
            "# review of share\n"
            "🔴 Important class: D3b lib/a.dart:10 null deref on empty list\n"
            "🔴 Important lib/b.dart:4 missing guard FIXED in abc123\n"
            "🟡 Nit naming of helper in lib/c.dart\n", encoding="utf-8")
        out = rp.build(self.repo, {}, "share", "main", "HEAD", None, ["review.md"])
        self.assertIn("review.md:2  [D3b]", out)
        self.assertIn("review.md:4  [class not named]", out)
        self.assertNotIn("review.md:3", out)

    def test_rewritten_history_is_flagged(self):
        rp.mark_reviewed(self.repo, "share", self.first)
        git(self.repo, "commit", "-q", "--amend", "-m", "feat: first, reworded")
        (self.repo / "a.txt").write_text("three\n")
        git(self.repo, "commit", "-q", "-am", "fix: more")
        out = rp.build(self.repo, {}, "share", "main", "HEAD", None, None)
        self.assertIn("history was rewritten", out)
        self.assertIn("a.txt", out)

    def test_cli(self):
        r = subprocess.run([sys.executable, str(HERE / "review_pack.py"), "--repo", str(self.repo)],
                           capture_output=True, text=True, env=dict(os.environ))
        self.assertEqual(r.returncode, 0)
        self.assertIn("unit=share", r.stdout)
        self.assertIn("lanepost review-pack --unit share --mark-reviewed", r.stdout)

    def test_mark_reviewed_is_atomic_and_leaves_no_temp(self):
        self.assertEqual(rp.mark_reviewed(self.repo, "share", self.first), 1)
        self.assertEqual(rp.mark_reviewed(self.repo, "share", "f" * 40), 2)
        state = rp.state_path(self.repo, "share")
        self.assertEqual(os.listdir(state.parent), [state.name])
        self.assertEqual(len(json.loads(state.read_text())["reviewed"]), 2)
        with mock.patch.object(rp.os, "replace", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                rp.mark_reviewed(self.repo, "share", "e" * 40)
        self.assertEqual(os.listdir(state.parent), [state.name])         # temp cleaned up on error
        self.assertEqual(len(json.loads(state.read_text())["reviewed"]), 2)  # old state intact


class WaitForTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / "job.out"

    def tearDown(self):
        self.tmp.cleanup()

    def test_already_finished(self):
        self.log.write_text("step 1\nEXIT=0\n")
        state, _, line = wf.wait(str(self.log), r"^EXIT=", timeout=5, interval=0.01)
        self.assertEqual((state, line), ("MATCHED", "EXIT=0"))

    def test_matches_when_the_line_arrives(self):
        self.log.write_text("step 1\n")
        def append():
            with self.log.open("a") as fh:
                fh.write("EXIT=0\n")
        t = threading.Timer(0.2, append)
        t.start()
        state, secs, _ = wf.wait(str(self.log), r"^EXIT=", timeout=5, interval=0.02)
        t.join()
        self.assertEqual(state, "MATCHED")
        self.assertLess(secs, 3)

    def test_fail_pattern_timeout_and_pid(self):
        self.log.write_text("Traceback (most recent call last)\n")
        self.assertEqual(wf.wait(str(self.log), r"^EXIT=", r"Traceback", timeout=1, interval=0.01)[0], "FAILED")
        self.log.write_text("working\n")
        self.assertEqual(wf.wait(str(self.log), r"^EXIT=", timeout=0.05, interval=0.01)[0], "TIMEOUT")
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertEqual(wf.wait(pid=p.pid, timeout=1, interval=0.01)[0], "EXITED")

    def test_cli_exit_codes_and_tail(self):
        self.log.write_text("\n".join(f"line {i}" for i in range(50)) + "\nEXIT=0\n")
        r = subprocess.run([sys.executable, str(HERE / "wait_for.py"), "--file", str(self.log), "--pattern", "^EXIT=",
                            "--tail", "2"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0)
        self.assertEqual(r.stdout.splitlines(), ["WAIT MATCHED after 0 s: EXIT=0", "  line 49", "  EXIT=0"])
        r = subprocess.run([sys.executable, str(HERE / "wait_for.py"), "--file", str(self.log), "--pattern", "^NEVER",
                            "--timeout", "0.1", "--interval", "0.02"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 75)

    def test_truncation_reset_pid_exit_drain_and_nonpositive_pid(self):
        # Non-positive PID must never kill(0/neg) and CLI rejects <= 0
        self.assertFalse(wf.pid_alive(0))
        self.assertFalse(wf.pid_alive(-1))
        bad_pid = subprocess.run([sys.executable, str(HERE / "wait_for.py"), "--pid", "0"], capture_output=True, text=True)
        self.assertEqual(bad_pid.returncode, 2)

        # Truncation resets offset cleanly
        self.log.write_text("x" * 200 + "\n")
        def rewrite():
            time.sleep(0.05)
            self.log.write_text("EXIT=0\n")
        t = threading.Thread(target=rewrite)
        t.start()
        state, _, line = wf.wait(str(self.log), r"^EXIT=", timeout=3, interval=0.02)
        t.join()
        self.assertEqual((state, line), ("MATCHED", "EXIT=0"))

        # Final drain reads late line when process exits
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.05)"])
        p.wait()
        self.log.write_text("DONE_NOW\n")
        self.assertEqual(wf.wait(str(self.log), r"^DONE_NOW$", pid=p.pid, timeout=1, interval=0.01)[0], "MATCHED")

    def fake_time(self, on_sleep=None):
        now = [0.0]

        def sleep(s):
            now[0] += s
            if on_sleep:
                on_sleep(now[0])
        return (lambda: now[0]), sleep

    def test_partial_line_is_not_matched_before_its_newline(self):
        self.log.write_bytes(b"EXIT=0")              # the writer has not finished the line yet
        appended = []

        def finish_line(_):
            if not appended:
                appended.append(1)
                with self.log.open("ab") as fh:
                    fh.write(b"1\n")              # the real line is EXIT=01
        clock, sleep = self.fake_time(finish_line)
        state, _, line = wf.wait(str(self.log), r"^EXIT=0$", timeout=3, interval=1, clock=clock, sleep=sleep)
        self.assertEqual((state, line), ("TIMEOUT", ""))

    def test_unterminated_tail_matches_on_final_pass(self):
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.log.write_bytes(b"step\nEXIT=0")      # process exited without a final newline
        self.assertEqual(wf.wait(str(self.log), r"^EXIT=0$", pid=p.pid, timeout=5, interval=0.01)[:3:2],
                         ("MATCHED", "EXIT=0"))
        clock, sleep = self.fake_time()
        state, _, line = wf.wait(str(self.log), r"^EXIT=0$", timeout=2, interval=1, clock=clock, sleep=sleep)
        self.assertEqual((state, line), ("MATCHED", "EXIT=0"))   # final pass before TIMEOUT

    def test_crlf_and_split_utf8_lines(self):
        self.log.write_bytes(b"EXIT=0\r\n")
        self.assertEqual(wf.wait(str(self.log), r"^EXIT=0$", timeout=1, interval=0.01)[:3:2], ("MATCHED", "EXIT=0"))
        data = "caf\u00e9 done\n".encode("utf-8")
        self.log.write_bytes(data[:4])                 # cut inside the two-byte character

        def rest(_):
            with self.log.open("ab") as fh:
                fh.write(data[4:])
        clock, sleep = self.fake_time(rest)
        state, _, line = wf.wait(str(self.log), "^caf\u00e9 done$", timeout=5, interval=1, clock=clock, sleep=sleep)
        self.assertEqual((state, line), ("MATCHED", "caf\u00e9 done"))

    @unittest.skipUnless(os.name == "nt", "real Windows kernel query")
    def test_pid_alive_on_real_windows(self):
        self.assertTrue(wf.pid_alive(os.getpid()))
        p = subprocess.Popen([sys.executable, "-c", "pass"])
        p.wait()
        self.assertFalse(wf.pid_alive(p.pid))

    def test_pid_alive_uses_kernel_query_on_windows(self):
        with mock.patch.object(wf, "_pid_alive_nt", return_value=True) as nt, \
                mock.patch.object(wf.os, "name", "nt"), \
                mock.patch.object(wf.os, "kill", side_effect=AssertionError("os.kill must not run on nt")):
            self.assertTrue(wf.pid_alive(4242))
            self.assertFalse(wf.pid_alive(0))
        nt.assert_called_once_with(4242)

    def test_pid_alive_nt_branch_with_fake_kernel32(self):
        try:
            from ctypes import wintypes  # noqa: F401  (needed by the branch under test)
        except (ImportError, ValueError):
            self.skipTest("ctypes.wintypes unavailable on this platform")

        class Kernel32:
            def __init__(self, handle, last_error=0, exit_code=259, query_ok=True):
                self.handle, self.last_error, self.exit_code, self.query_ok = handle, last_error, exit_code, query_ok
                self.opened, self.closed = [], []

            def OpenProcess(self, access, inherit, pid):
                self.opened.append((access, inherit, pid))
                return self.handle

            def GetLastError(self):
                return self.last_error

            def GetExitCodeProcess(self, handle, ref):
                ref._obj.value = self.exit_code
                return self.query_ok

            def CloseHandle(self, handle):
                self.closed.append(handle)
                return 1

        k = Kernel32(handle=77)
        self.assertTrue(wf._pid_alive_nt(10, kernel32=k))
        self.assertEqual((k.opened, k.closed), ([(0x1000, False, 10)], [77]))
        k = Kernel32(handle=77, exit_code=0)
        self.assertFalse(wf._pid_alive_nt(10, kernel32=k))
        self.assertEqual(k.closed, [77])
        k = Kernel32(handle=77, query_ok=False)
        self.assertFalse(wf._pid_alive_nt(10, kernel32=k))
        self.assertEqual(k.closed, [77])
        self.assertTrue(wf._pid_alive_nt(10, kernel32=Kernel32(handle=0, last_error=5)))    # access denied: exists
        self.assertFalse(wf._pid_alive_nt(10, kernel32=Kernel32(handle=0, last_error=87)))  # invalid parameter: gone


if __name__ == "__main__":
    unittest.main()
