"""Tests for tools/harness/fact_cache.py (stdlib only)."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "lanepost"))
import fact_cache as fc


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        os.environ["LANEPOST_CACHE_DIR"] = str(self.root / "cache")
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("one\n")
        git(self.repo, "add", "a.txt")
        git(self.repo, "commit", "-q", "-m", "one")

    def tearDown(self):
        os.environ.pop("LANEPOST_CACHE_DIR", None)
        self.tmp.cleanup()


class StoreTest(Base):
    def test_hit_then_file_change_misses(self):
        f = self.repo / "a.txt"
        inputs = [f"file:{f}"]
        self.assertIsNone(fc.get("t", "fact", inputs))
        fc.put("t", "fact", inputs, {"n": 1})
        self.assertEqual(fc.get("t", "fact", inputs), {"n": 1})
        f.write_text("two\n")
        self.assertIsNone(fc.get("t", "fact", inputs))
        f.write_text("one\n")  # content-addressed: the old content is the old key again
        self.assertEqual(fc.get("t", "fact", inputs), {"n": 1})

    def test_tree_and_dirty_inputs(self):
        tree, dirty = [f"tree:{self.repo}"], [f"dirty:{self.repo}"]
        fc.put("t", "x", tree, "v")
        fc.put("t", "y", dirty, "v")
        (self.repo / "a.txt").write_text("edited\n")  # uncommitted: tree same, dirty differs
        self.assertEqual(fc.get("t", "x", tree), "v")
        self.assertIsNone(fc.get("t", "y", dirty))
        git(self.repo, "commit", "-q", "-am", "two")
        self.assertIsNone(fc.get("t", "x", tree))

    def test_name_and_namespace_are_part_of_the_key(self):
        fc.put("t", "a", ["str:1"], "v")
        self.assertIsNone(fc.get("t", "b", ["str:1"]))
        self.assertIsNone(fc.get("u", "a", ["str:1"]))
        self.assertIsNone(fc.get("t", "a", ["str:2"]))

    def test_ttl(self):
        fc.put("t", "load", ["str:node1"], "0.4", ttl=60, now=1000)
        self.assertEqual(fc.get("t", "load", ["str:node1"], now=1059), "0.4")
        self.assertIsNone(fc.get("t", "load", ["str:node1"], now=1061))
        self.assertIn("MISS: entry is 61 s old, TTL 60", fc.explain("t", "load", ["str:node1"], now=1061))
        self.assertIn("HIT", fc.explain("t", "load", ["str:node1"], now=1010))
        self.assertIn("MISS: no entry", fc.explain("t", "other", ["str:node1"]))

    def test_secrets_are_never_written(self):
        for bad in ("-----BEGIN RSA PRIVATE KEY-----\nabc", "token ghp_" + "a" * 30,
                    'api_key = "abcdefgh12345678"', "AKIA" + "A" * 16):
            with self.assertRaises(fc.SecretRefused):
                fc.put("t", "s", ["str:1"], bad)
        self.assertEqual(list((self.root / "cache").rglob("*.json")), [])
        with self.assertRaises(fc.SecretRefused):
            fc.resolve_input("file:/x/secrets/key.json")
        with self.assertRaises(fc.SecretRefused):
            fc.resolve_input("file:/x/.env")

    def test_memo_calls_once(self):
        calls = []
        fn = lambda: calls.append(1) or "v"
        self.assertEqual(fc.memo("t", "m", ["str:1"], fn), ("v", False))
        self.assertEqual(fc.memo("t", "m", ["str:1"], fn), ("v", True))
        self.assertEqual(len(calls), 1)

    def test_prune_only_touches_marked_namespaces(self):
        fc.put("t", "a", ["str:1"], "v")
        other = self.root / "cache" / "research" / "run.json"
        other.parent.mkdir(parents=True)
        other.write_text("{}")
        os.utime(other, (1, 1))
        for f in (self.root / "cache" / "t").rglob("*.json"):
            os.utime(f, (1, 1))
        self.assertEqual(fc.prune(days=1), 1)
        self.assertTrue(other.exists())


class CliTest(Base):
    def run_cli(self, *args, stdin=None):
        return subprocess.run([sys.executable, str(Path(fc.__file__)), *args], input=stdin,
                              capture_output=True, text=True, env=dict(os.environ))

    def test_run_distinguishes_commands_and_ignores_legacy_named_values(self):
        self.run_cli("put", "t", "route", stdin="legacy")
        def call(value):
            return self.run_cli("run", "t", "route", "--", sys.executable, "-c",
                                "import sys;print(sys.argv[1])", value).stdout
        self.assertEqual(call("first"), "first\n")
        self.assertEqual(call("second"), "second\n")
        self.assertEqual(call("first"), "first\n")

    def test_changed_input_during_command_is_never_published_under_new_digest(self):
        f = self.root / "input.txt"
        f.write_text("before")
        cmd = [sys.executable, "-c", "from pathlib import Path;import sys;"
               "p=Path(sys.argv[1]);print(p.read_text());p.write_text('after')", str(f)]
        args = ["run", "t", "route", "--input", "file:" + str(f), "--", *cmd]
        self.assertEqual(self.run_cli(*args).stdout, "before\n")
        self.assertEqual(self.run_cli(*args).stdout, "after\n")

    def test_run_memoises_a_command_and_skips_failures(self):
        marker = self.root / "count"
        cmd = ["--", sys.executable, "-c", f"open(r'{marker}','a').write('x'); print('out')"]
        a = self.run_cli("run", "t", "c", "--input", "str:1", *cmd)
        b = self.run_cli("run", "t", "c", "--input", "str:1", *cmd)
        self.assertEqual((a.stdout, b.stdout, marker.read_text()), ("out\n", "out\n", "x"))
        bad = self.run_cli("run", "t", "f", "--input", "str:1", "--", sys.executable, "-c", "import sys; sys.exit(4)")
        self.assertEqual(bad.returncode, 4)
        self.assertEqual(self.run_cli("get", "t", "f", "--input", "str:1").returncode, 1)

    def test_put_refuses_secret_exit_3(self):
        r = self.run_cli("put", "t", "s", "--input", "str:1", stdin="password: 'hunter2hunter2'")
        self.assertEqual(r.returncode, 3)
        self.assertEqual(self.run_cli("get", "t", "s", "--input", "str:1").returncode, 1)

    def test_run_honors_inputs_and_ttl_after_name(self):
        cmd = ["--", sys.executable, "-c", "print('fresh')"]
        self.assertEqual(self.run_cli("run", "t", "x", "--input", "str:one", *cmd).returncode, 0)
        self.assertEqual(self.run_cli("get", "t", "x", "--input", "str:one").stdout, "fresh\n")
        self.assertEqual(self.run_cli("get", "t", "x", "--input", "str:two").returncode, 1)
        self.assertEqual(self.run_cli("run", "t", "short", "--ttl", "0", *cmd).returncode, 0)
        self.assertEqual(self.run_cli("get", "t", "short").returncode, 1)

    def test_dot_namespaces_are_rejected(self):
        for ns in (".", ".."):
            self.assertEqual(self.run_cli("put", ns, "x", stdin="synthetic").returncode, 2)


if __name__ == "__main__":
    unittest.main()
