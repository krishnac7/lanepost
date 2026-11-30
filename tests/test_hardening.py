"""Regression tests for the 0.1.x hardening pass: journal durability, secrets, artifacts, config walk,
atomic writes, fact cache robustness, Markdown escaping, transcript timestamps and packaging (stdlib only)."""
import contextlib
import errno
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HERE = ROOT / "src" / "lanepost"
sys.path.insert(0, str(HERE))
import console as c  # noqa: E402
import fact_cache as fc  # noqa: E402
import journal as j  # noqa: E402

POSIX = os.name != "nt"


def run_journal(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = j.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def run_fact(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = fc.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "core.autocrlf=false", *args], check=True, capture_output=True, text=True).stdout


@contextlib.contextmanager
def chdir(path):
    old = os.getcwd()
    os.chdir(str(path))
    try:
        yield
    finally:
        os.chdir(old)


def try_symlink(link, target):
    try:
        os.symlink(str(target), str(link))
    except (OSError, NotImplementedError) as e:
        raise unittest.SkipTest(f"symlinks unavailable here: {e}")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(os.path.realpath(self.tmp.name))
        self.root = self.dir / "state"
        self.old = {k: os.environ.get(k) for k in ("LANEPOST_JOURNAL_DIR", "LANEPOST_CACHE_DIR", "HOME", "USERPROFILE")}
        os.environ["LANEPOST_JOURNAL_DIR"] = str(self.root)
        os.environ["LANEPOST_CACHE_DIR"] = str(self.dir / "cache")
        self.brief = self.dir / "brief.md"
        self.brief.write_text("Goal: harden.\n")
        # cleanups run last-in first-out: anything a test registers later (an open fd) is released before
        # the directory is removed, which Windows requires
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


class TornLineTest(Base):
    def test_append_after_a_torn_line_starts_a_fresh_line(self):
        j.append("T1", "start", brief="b")
        with open(j.lane_file("T1"), "ab") as fh:
            fh.write(b'{"v": 1, "ev": "step", "what": "torn')  # a writer died mid-line
        j.append("T1", "step", what="after the crash")
        raw = j.lane_file("T1").read_bytes()
        self.assertIn(b'"torn\n{', raw)
        self.assertTrue(raw.endswith(b"\n"))
        whats = [e.get("what") for e in j.read("T1") if e["ev"] == "step"]
        self.assertEqual(whats, ["after the crash"])

    def test_no_extra_blank_line_when_the_file_ends_cleanly(self):
        j.append("T2", "start", brief="b")
        j.append("T2", "step", what="one")
        self.assertNotIn(b"\n\n", j.lane_file("T2").read_bytes())

    def test_short_writes_are_completed(self):
        real_write = os.write
        calls = []

        def short_write(fd, data):
            calls.append(len(data))
            return real_write(fd, bytes(data[:7]))

        with mock.patch.object(j.os, "write", side_effect=short_write):
            j.append("T3", "start", brief="x" * 100)
        self.assertGreater(len(calls), 5)
        self.assertEqual(j.read("T3")[0]["brief"], "x" * 100)


class FakeMsvcrt:
    LK_LOCK, LK_UNLCK = 1, 0

    def __init__(self, fail_with):
        self.fail_with = list(fail_with)
        self.calls = 0

    def locking(self, fd, mode, n):
        self.calls += 1
        if mode == self.LK_LOCK and self.fail_with:
            raise OSError(self.fail_with.pop(0), "busy")


class WindowsLockTest(Base):
    def _fd(self):
        fd = os.open(str(self.dir / "lockme"), os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, fd)
        return fd

    def test_busy_lock_is_retried_with_bounded_backoff(self):
        fake, sleeps = FakeMsvcrt([errno.EDEADLK, errno.EACCES]), []
        with mock.patch.object(j, "fcntl", None), mock.patch.object(j, "msvcrt", fake):
            j._lock_fd(self._fd(), sleep=sleeps.append)
        self.assertEqual(fake.calls, 3)
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(all(0 < s <= 2.0 for s in sleeps))

    def test_lock_gives_up_after_the_retry_budget_and_other_errors_raise_at_once(self):
        fake = FakeMsvcrt([errno.EDEADLK] * (j.LOCK_RETRIES + 2))
        with mock.patch.object(j, "fcntl", None), mock.patch.object(j, "msvcrt", fake):
            with self.assertRaises(OSError):
                j._lock_fd(self._fd(), sleep=lambda s: None)
        self.assertEqual(fake.calls, j.LOCK_RETRIES)
        fake2 = FakeMsvcrt([errno.EBADF])
        with mock.patch.object(j, "fcntl", None), mock.patch.object(j, "msvcrt", fake2):
            with self.assertRaises(OSError):
                j._lock_fd(self._fd(), sleep=lambda s: None)
        self.assertEqual(fake2.calls, 1)


class SecretTest(Base):
    def test_new_secret_shapes_are_detected(self):
        pem = "-----BEGIN ENCRYPTED PRIVATE KEY-----\nMIIabc\nxyz\n-----END ENCRYPTED PRIVATE KEY-----"
        cases = {
            pem: "private-key",
            "-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjE\n(cut off)": "private-key",
            "github_pat_" + "A1b2_" * 6: "github-token",
            "postgres://app:hunter22pw@db.example.invalid/x": "credential-url",
            "redis://default:s3cretpass@cache:6379": "credential-url",
            "export DB_PASSWORD=correcthorse9": "env-assignment",
            "--api-key=abcdef123456": "env-assignment",
            "GITHUB_TOKEN=abcdefgh12345678": "env-assignment",
            "SECRET_KEY=notsosecret99": "env-assignment",
        }
        for text, kind in cases.items():
            self.assertIn(kind, fc.secret_kinds(text), text)

    def test_ordinary_text_is_not_a_secret(self):
        for text in ("token_count=12345678", "max_tokens=4096", "export TOKEN=$TOKEN", "PASSWORD=<your password>",
                     "API_KEY=[REDACTED:assignment]", "secret={{ secrets.X }}", "https://example.invalid/a:b@c",
                     "Ran 12 tests in 0.3s", "git commit --only -- a.py", "password policy: 12 chars"):
            self.assertEqual(fc.secret_kinds(text), [], text)

    def test_pem_block_is_redacted_whole_and_text_after_it_survives(self):
        text = "before\n-----BEGIN RSA PRIVATE KEY-----\nAAAA\nBBBB\n-----END RSA PRIVATE KEY-----\nafter"
        out = j.redact(text)
        self.assertNotIn("AAAA", out)
        self.assertNotIn("BBBB", out)
        self.assertIn("before", out)
        self.assertIn("after", out)
        unterminated = j.redact("x -----BEGIN EC PRIVATE KEY-----\nCCCC\nDDDD")
        self.assertNotIn("CCCC", unterminated)
        self.assertNotIn("DDDD", unterminated)

    def test_lane_name_is_checked_and_nothing_is_written(self):
        lane = "lane-ghp_" + "a" * 30
        code, _, err = run_journal("start", lane, "--brief-file", str(self.brief))
        self.assertEqual(code, 3, err)
        self.assertFalse(j.lane_file(lane).exists())
        with self.assertRaises(j.SecretRefused):
            j.append(lane, "note", text="fine")
        self.assertFalse(self.root.exists() and any(self.root.iterdir()))

    def test_import_redacts_strings_inside_lists_and_dicts(self):
        self.assertEqual(j.redact_deep({"k": ["ghp_" + "b" * 30, {"n": "AKIA" + "C" * 16}], "i": 3}),
                         {"k": ["[REDACTED:github-token]", {"n": "[REDACTED:aws-access-key]"}], "i": 3})
        tok = "github_pat_" + "Z" * 30
        t = self.dir / "t.jsonl"
        rows = [
            {"type": "user", "timestamp": "2026-01-01T10:00:00Z", "message": {"role": "user", "content": "write the file"}},
            {"type": "assistant", "timestamp": "2026-01-01T10:00:01Z", "message": {"role": "assistant", "model": "m",
             "content": [{"type": "tool_use", "id": "w1", "name": "Write", "input": {"file_path": f"/r/{tok}/notes.md"}}]}},
            {"type": "user", "timestamp": "2026-01-01T10:00:02Z", "message": {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "w1", "content": "ok"}]}},
        ]
        t.write_text("".join(json.dumps(r) + "\n" for r in rows))
        lane, _ = j.import_transcript(t, lane="IMP1")
        raw = j.lane_file(lane).read_text()
        self.assertNotIn(tok, raw)
        step = [e for e in j.read(lane) if e["ev"] == "step"][0]
        self.assertIn("[REDACTED:github-token]", step["artifacts"][0])


class ArtifactTest(Base):
    def test_relative_artifact_without_tree_verifies_from_another_directory(self):
        work, elsewhere = self.dir / "work", self.dir / "elsewhere"
        work.mkdir()
        elsewhere.mkdir()
        (work / "out.txt").write_text("v1")
        run_journal("start", "A1", "--brief-file", str(self.brief))
        with chdir(work):
            self.assertEqual(run_journal("step", "A1", "wrote out", "--artifact", "out.txt")[0], 0)
        step = j.read("A1")[-1]
        self.assertTrue(Path(step["artifacts"][0]).is_absolute())
        with chdir(elsewhere):
            s = json.loads(run_journal("resume-pack", "A1", "--json", "--no-git")[1])
            self.assertEqual(s["artifact_checks"][0]["status"], "OK")
            (work / "out.txt").write_text("v2")
            s = json.loads(run_journal("resume-pack", "A1", "--json", "--no-git")[1])
            self.assertEqual(s["artifact_checks"][0]["status"], "CHANGED")

    def test_tree_relative_stays_relative_and_cwd_relative_outside_the_tree_is_pinned(self):
        tree, cwd = self.dir / "tree", self.dir / "cwd"
        tree.mkdir()
        cwd.mkdir()
        (tree / "in_tree.txt").write_text("t")
        (cwd / "only_here.txt").write_text("c")
        run_journal("start", "A2", "--brief-file", str(self.brief), "--tree", str(tree))
        with chdir(cwd):
            run_journal("step", "A2", "two files", "--artifact", "in_tree.txt", "--artifact", "only_here.txt",
                        "--artifact", "nowhere.txt")
        arts = j.read("A2")[-1]["artifacts"]
        self.assertEqual(arts[0], "in_tree.txt")
        self.assertEqual(Path(arts[1]), (cwd / "only_here.txt").resolve())
        self.assertEqual(arts[2], "nowhere.txt")
        with chdir(self.dir):
            s = json.loads(run_journal("resume-pack", "A2", "--json", "--no-git")[1])
        self.assertEqual([x["status"] for x in s["artifact_checks"]], ["OK", "OK", "MISSING"])

    def test_hash_is_capped(self):
        big = self.dir / "big.bin"
        big.write_bytes(b"x" * 100)
        self.assertIsNone(j._sha256_file(big, max_bytes=50))
        self.assertEqual(j._sha256_file(big, max_bytes=100), hashlib.sha256(b"x" * 100).hexdigest())
        run_journal("start", "A3", "--brief-file", str(self.brief), "--tree", str(self.dir))
        with mock.patch.object(j, "ARTIFACT_HASH_MAX", 50):
            run_journal("step", "A3", "big file", "--artifact", "big.bin")
            self.assertNotIn("artifact_hashes", j.read("A3")[-1])
            s = json.loads(run_journal("resume-pack", "A3", "--json", "--no-git")[1])
            self.assertEqual(s["artifact_checks"][0]["status"], "EXISTS")
            # hashed while small, past the cap now: it cannot be the same file
            small = self.dir / "grows.bin"
            small.write_bytes(b"y" * 10)
            run_journal("step", "A3", "small file", "--artifact", "grows.bin")
            small.write_bytes(b"y" * 80)
            s = json.loads(run_journal("resume-pack", "A3", "--json", "--no-git")[1])
            self.assertEqual(s["artifact_checks"][-1]["status"], "CHANGED")


class ConfigWalkTest(Base):
    def _home(self, home):
        os.environ["HOME"] = str(home)
        os.environ["USERPROFILE"] = str(home)

    def test_walk_stops_at_home(self):
        home = self.dir / "home"
        (home / "proj" / "sub").mkdir(parents=True)
        self._home(home)
        (self.dir / ".lanepost.json").write_text(json.dumps({"journal_dir": "above-home"}))
        self.assertEqual(j.load_config(repo=home / "proj" / "sub"), {})
        (home / ".lanepost.json").write_text(json.dumps({"journal_dir": "in-home"}))
        self.assertEqual(j.load_config(repo=home / "proj" / "sub").get("journal_dir"), "in-home")

    @unittest.skipUnless(POSIX, "POSIX mode bits")
    def test_world_writable_directories_are_never_read_or_crossed(self):
        self._home(self.dir / "nohome")
        shared = self.dir / "shared"
        (shared / "mine").mkdir(parents=True)
        os.chmod(shared, 0o777)
        (shared / ".lanepost.json").write_text(json.dumps({"journal_dir": "planted"}))
        self.assertEqual(j.load_config(repo=shared / "mine"), {})
        self.assertEqual(j.load_config(repo=shared), {})
        (shared / "mine" / ".lanepost.json").write_text(json.dumps({"journal_dir": "mine"}))
        self.assertEqual(j.load_config(repo=shared / "mine").get("journal_dir"), "mine")


class AtomicWriteTest(Base):
    def test_console_html_and_usage_cache_do_not_follow_a_planted_predictable_temp(self):
        victim = self.dir / "victim.txt"
        victim.write_text("keep me")
        out = self.dir / "page.html"
        try_symlink(out.with_name(f".{out.name}.{os.getpid()}.tmp"), victim)
        self.root.mkdir(parents=True)
        try_symlink(self.root / f".usage_cache.{os.getpid()}.tmp", victim)
        tr = self.dir / "t.jsonl"
        tr.write_text(json.dumps({"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 1, "output_tokens": 2}}}) + "\n")
        j.append("C1", "start", brief="b", transcript=str(tr))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(c.main(["--html", str(out)]), 0)
        self.assertEqual(victim.read_text(), "keep me")
        self.assertIn("<!doctype html>", out.read_text())
        self.assertTrue((self.root / ".usage_cache.json").is_file())
        leftovers = [p.name for p in list(self.dir.iterdir()) + list(self.root.iterdir())
                     if p.name.endswith(".tmp") and not p.is_symlink()]
        self.assertEqual(leftovers, [])

    def test_import_writes_through_a_private_unpredictable_temp(self):
        t = self.dir / "t.jsonl"
        t.write_text(json.dumps({"type": "user", "timestamp": "2026-01-01T10:00:00Z",
                                 "message": {"role": "user", "content": "go"}}) + "\n")
        victim = self.dir / "victim.txt"
        victim.write_text("keep me")
        self.root.mkdir(parents=True)
        try_symlink(j.lane_file("IMP2").with_suffix(f".{os.getpid()}.tmp"), victim)
        j.import_transcript(t, lane="IMP2")
        self.assertEqual(victim.read_text(), "keep me")
        if POSIX:
            self.assertEqual(oct(j.lane_file("IMP2").stat().st_mode & 0o777), "0o600")

    def test_write_atomic_creates_the_temp_private_before_writing(self):
        modes = []
        real = tempfile.NamedTemporaryFile

        def spy(*a, **kw):
            f = real(*a, **kw)
            modes.append(os.stat(f.name).st_mode & 0o777)
            return f

        with mock.patch.object(j.tempfile, "NamedTemporaryFile", side_effect=spy):
            j._write_atomic(self.dir / "o.txt", "secret-ish plaintext")
        self.assertEqual(len(modes), 1)
        if POSIX:
            self.assertEqual(modes[0], 0o600)


class FactCacheRobustnessTest(Base):
    def test_explain_understands_run_commands(self):
        cmd = [sys.executable, "-c", "print('hi')"]
        code, out, _ = run_fact("explain", "ns", "n", "--input", "str:a", "--", *cmd)
        self.assertEqual(code, 0)
        self.assertIn("MISS", out)
        self.assertIn("run -- CMD", out)
        self.assertEqual(run_fact("run", "ns", "n", "--input", "str:a", "--", *cmd)[1].strip(), "hi")
        code, out, _ = run_fact("explain", "ns", "n", "--input", "str:a", "--", *cmd)
        self.assertIn("HIT", out)
        other = run_fact("explain", "ns", "n", "--input", "str:a", "--", sys.executable, "-c", "print('other')")[1]
        self.assertIn("MISS", other)

    def test_dirty_outside_a_repository_is_an_error_not_a_key(self):
        plain = self.dir / "plain"
        plain.mkdir()
        with self.assertRaises(ValueError):
            fc.resolve_input(f"dirty:{plain}")
        self.assertEqual(run_fact("get", "ns", "n", "--input", f"dirty:{plain}")[0], 2)
        self.assertEqual(list((self.dir / "cache").rglob("*.json")) if (self.dir / "cache").exists() else [], [])

    def test_dirty_sees_renames_and_utf8_names(self):
        repo = self.dir / "repo"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        (repo / "a.txt").write_text("one\n")
        git(repo, "add", "a.txt")
        git(repo, "commit", "-q", "-m", "one")
        git(repo, "mv", "a.txt", "é b.txt")
        k1 = fc.resolve_input(f"dirty:{repo}")
        (repo / "é b.txt").write_text("two\n")
        k2 = fc.resolve_input(f"dirty:{repo}")
        self.assertNotEqual(k1, k2)
        raw = subprocess.run(["git", "-C", str(repo), "-c", "core.quotePath=false", "status", "--porcelain", "-z"],
                             check=True, capture_output=True).stdout
        self.assertEqual([p for _, p in fc._porcelain_paths(raw)], ["é b.txt", "a.txt"])

    def test_malformed_records_are_misses(self):
        key, _, p, _ = fc._load("ns", "n", ["str:x"])
        p.parent.mkdir(parents=True, exist_ok=True)
        for bad in ("{}", "[]", '{"value": 1}', '{"value": 1, "created_at": "yesterday"}', '{"value": 1, "created_at": 1, "ttl": "x"}'):
            p.write_text(bad)
            self.assertIsNone(fc.get("ns", "n", ["str:x"]), bad)
            self.assertIn("MISS", fc.explain("ns", "n", ["str:x"]))
        v, hit = fc.memo("ns", "n", ["str:x"], lambda: "fresh")
        self.assertEqual((v, hit), ("fresh", False))
        self.assertEqual(fc.get("ns", "n", ["str:x"]), "fresh")

    def test_tree_input_accepts_a_windows_drive_path(self):
        calls = []
        with mock.patch.object(fc, "_git", side_effect=lambda repo, *a: calls.append((repo, a)) or "h"):
            fc.resolve_input("tree:C:\\work\\repo:HEAD:src")
            fc.resolve_input("tree:D:/work/repo")
            fc.resolve_input("tree:/srv/repo:main")
        self.assertEqual(calls, [("C:\\work\\repo", ("rev-parse", "HEAD:src")),
                                 ("D:/work/repo", ("rev-parse", "HEAD^{tree}")),
                                 ("/srv/repo", ("rev-parse", "main^{tree}"))])

    def test_file_inputs_are_streamed(self):
        f = self.dir / "big.bin"
        data = os.urandom(200_000)
        f.write_bytes(data)
        with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("whole file read")):
            self.assertEqual(fc.resolve_input(f"file:{f}"), hashlib.sha256(data).hexdigest())


class MarkdownTest(Base):
    def test_recorded_text_cannot_inject_links_html_or_lines(self):
        summary = {
            "lane": "M[1](javascript:x)", "state": "running", "epoch": 1, "tree": None,
            "steps": [{"ts": "t`s", "what": "did [click](javascript:alert(1))\n## injected heading",
                       "covers": "item\n# H1", "artifacts": ["javascript:alert(1)", "data:text/html,<b>x</b>", "/tmp/a (1).txt"]}],
            "notes": [{"ts": "n", "text": "<script>alert(1)</script>\nnext"}],
            "next": "go <javascript:alert(2)>", "waiting": None, "inflight": None,
            "last_error": {"ts": "e", "why": "boom\n- fake bullet"}, "result": {"result": "line1\n[x](data:text/html,y)"},
        }
        md = j.render_markdown_checkpoint("M1", summary)
        self.assertNotRegex(md, r"\]\(\s*(?:javascript|data):")
        self.assertNotRegex(md, r"(?<!\\)<(?:script|javascript:|b>)")  # every < is escaped: no HTML, no autolink
        self.assertNotRegex(md, r"(?m)^## injected heading")
        self.assertNotRegex(md, r"(?m)^# H1")
        self.assertNotRegex(md, r"(?m)^- fake bullet")
        self.assertNotRegex(md, r"(?m)^next")
        self.assertIn("did \\[click\\]\\(javascript:alert\\(1\\)\\) ## injected heading", md)
        self.assertIn("[/tmp/a \\(1\\).txt](", md)
        self.assertIn("a%20%281%29.txt)", md)
        self.assertEqual(j._md("C:\\work\\x.txt"), "C:\\work\\x.txt")
        self.assertEqual(j._md("a\\[b"), "a\\\\\\[b")
        self.assertIn("line1\n", md)  # the outcome block keeps its line breaks
        self.assertIn("`t's`", md)

    def test_unsafe_link_targets_become_plain_text(self):
        for target in ("javascript:alert(1)", " JavaScript:alert(1)", "data:text/html;base64,AAA", "vbscript:x", "ftp://h/x"):
            self.assertNotIn("](", j._md_link("label", target), target)
        self.assertEqual(j._md_link("a.txt", "/abs/a.txt"), "[a.txt](/abs/a.txt)")
        self.assertIn("](C:\\", j._md_link("a", "C:\\work\\a.txt"))


class ClaudeCodeImportTest(Base):
    def _write(self, rows):
        t = self.dir / "cc.jsonl"
        t.write_text("".join(json.dumps(r) + "\n" for r in rows))
        return t

    def test_timestamps_with_offsets_become_utc(self):
        t = self._write([
            {"type": "user", "timestamp": "2026-01-01T15:30:00+05:30", "message": {"role": "user", "content": "go"}},
            {"type": "assistant", "timestamp": "2026-01-01T15:31:00.123456+05:30",
             "message": {"role": "assistant", "model": "m", "content": [{"type": "text", "text": "ok"}]}},
        ])
        evs = list(j.read_claude_code(t))
        self.assertEqual([e["ts"] for e in evs], ["2026-01-01T10:00:00Z", "2026-01-01T10:01:00Z"])
        self.assertEqual(j._utc_z("2026-01-01T10:00:00.5Z"), "2026-01-01T10:00:00Z")

    def test_model_is_captured_when_the_only_assistant_turn_called_tools_then_crashed(self):
        t = self._write([
            {"type": "user", "timestamp": "2026-01-01T10:00:00Z", "message": {"role": "user", "content": "deploy"}},
            {"type": "assistant", "timestamp": "2026-01-01T10:00:01Z", "message": {"role": "assistant", "model": "model-tools",
             "content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "deploy", "description": "Deploy"}}]}},
            {"type": "assistant", "timestamp": "2026-01-01T10:00:02Z", "isApiErrorMessage": True,
             "message": {"role": "assistant", "model": "<synthetic>", "content": [{"type": "text", "text": "limit"}]}},
        ])
        lane, _ = j.import_transcript(t, lane="CC1")
        start = j.read(lane)[0]
        self.assertEqual(start["model"], "model-tools")


class PackagingTest(unittest.TestCase):
    def test_package_imports_are_relative_and_leave_sys_path_alone(self):
        code = ("import sys; before = list(sys.path)\n"
                "import lanepost.journal, lanepost.console, lanepost.ctx_pack, lanepost.cli, lanepost.fact_cache\n"
                "assert lanepost.journal.fact_cache is lanepost.fact_cache\n"
                "assert lanepost.console.journal is lanepost.journal\n"
                "assert sys.path == before, set(sys.path) ^ set(before)\n"
                "assert 'journal' not in sys.modules and 'fact_cache' not in sys.modules\n"
                "print('ok')")
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"))
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=str(ROOT / "tests"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.strip(), "ok")
        r = subprocess.run([sys.executable, "-m", "lanepost", "--version"], capture_output=True, text=True, env=env, cwd=str(ROOT / "tests"))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("lanepost "))

    def test_release_metadata_readme_images_and_workflows(self):
        py = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        self.assertRegex(py, r"(?m)^authors = \[")
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotRegex(readme, r"!\[[^\]]*\]\((?!https://)")
        self.assertIn("https://raw.githubusercontent.com/krishnac7/lanepost/main/docs/assets/showcase/", readme)
        for img in re.findall(r"raw\.githubusercontent\.com/krishnac7/lanepost/main/(docs/assets/showcase/[^)\s]+)", readme):
            self.assertTrue((ROOT / img).is_file(), img)
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("windows-latest", ci)
        pub = (ROOT / ".github" / "workflows" / "publish-pypi.yml").read_text(encoding="utf-8")
        self.assertLess(pub.index("python -m unittest discover -s tests"), pub.index("python -m build"))
        self.assertRegex(pub, r"if: github\.event_name == 'release'\s*\n\s*uses: pypa/gh-action-pypi-publish")


if __name__ == "__main__":
    unittest.main()
