"""lanepost: the dispatcher finds its tools through a symlink, from any directory, and discovers .lanepost.json."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HI = Path(__file__).resolve().parents[1] / "src" / "lanepost" / "cli.py"


def run(args, cwd, env=None):
    e = dict(os.environ, **(env or {}))
    return subprocess.run([sys.executable, *args], cwd=cwd, capture_output=True, text=True, env=e)


class HiTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.tmp.name))
        self.repo = self.root / "repo"
        (self.repo / "sub" / "deep").mkdir(parents=True)
        g = ["git", "-C", str(self.repo)]
        subprocess.run(g + ["init", "-q", "-b", "main"], check=True)
        subprocess.run(g + ["config", "core.autocrlf", "false"], check=True)  # Git for Windows defaults to true
        (self.repo / "a.txt").write_text("a\n")
        subprocess.run(g + ["add", "."], check=True)
        subprocess.run(g + ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-qm", "first"], check=True)
        self.env = {"LANEPOST_CACHE_DIR": str(self.root / "cache")}

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def field(out, key):
        """The value after `key` in `lanepost where` output (path spelling differs on Windows)."""
        return next(l[len(key):].strip() for l in out.splitlines() if l.startswith(key))

    def test_help_lists_commands_and_unknown_command_exits_2(self):
        r = run([str(HI)], self.root)
        self.assertEqual(r.returncode, 0)
        for word in ("lanepost ctx", "lanepost commit", "lanepost wait", "lanepost journal", "lanepost console"):
            self.assertIn(word, r.stdout)
        self.assertEqual(run([str(HI), "nope"], self.root).returncode, 2)

    def test_works_through_a_symlink_from_a_subdirectory(self):
        link = self.root / "bin" / "lanepost"
        link.parent.mkdir()
        try:
            link.symlink_to(HI)
        except (OSError, NotImplementedError) as e:  # Windows without symlink privilege
            self.skipTest(f"cannot create a symlink here: {e}")
        r = run([str(link), "ctx", "--op", "lane start"], self.repo / "sub" / "deep", self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("MISS", r.stderr)
        r2 = run([str(link), "ctx", "--op", "lane start"], self.repo / "sub" / "deep", self.env)
        self.assertIn("HIT", r2.stderr)
        self.assertEqual(r.stdout, r2.stdout)

    def test_where_reports_the_project_config_and_init_writes_one(self):
        r = run([str(HI), "where"], self.repo / "sub", self.env)
        self.assertIn("config:  none", r.stdout)
        self.assertTrue(os.path.samefile(self.field(r.stdout, "repo:"), self.repo), r.stdout)
        r = run([str(HI), "init"], self.repo / "sub", self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = json.loads((self.repo / ".lanepost.json").read_text())
        self.assertEqual(cfg["project"], "repo")
        self.assertEqual(run([str(HI), "init"], self.repo, self.env).returncode, 1)
        where = run([str(HI), "where"], self.repo / "sub", self.env).stdout
        self.assertTrue(os.path.samefile(self.field(where, "config:"), self.repo / ".lanepost.json"), where)

    def test_dot_config_wins_over_older_name_and_reaches_cwd_loading_tools(self):
        (self.repo / "lanepost.json").write_text(json.dumps({"journal": {"dir": str(self.root / "old")}}))
        (self.repo / ".lanepost.json").write_text(json.dumps({"journal": {"dir": str(self.root / "new")}}))
        (self.root / "brief.md").write_text("goal: g\n")
        r = run([str(HI), "journal", "start", "lane-a", "--brief-file", str(self.root / "brief.md")], self.repo / "sub" / "deep", self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(any((self.root / "new").iterdir()))
        self.assertFalse((self.root / "old").exists())

    def test_outside_a_repository_the_repo_free_tools_still_run(self):
        r = run([str(HI), "fact", "stats"], self.root, self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(run([str(HI), "ctx"], self.root, self.env).returncode, 2)

    def test_version_and_setup_ide_snippets(self):
        rv = run([str(HI), "--version"], self.root, self.env)
        self.assertEqual(rv.returncode, 0)
        self.assertIn("lanepost ", rv.stdout)
        rs = run([str(HI), "setup", "--ide", "all"], self.root, self.env)
        self.assertEqual(rs.returncode, 0, rs.stderr)
        for target in ("CLAUDE.md", "AGENTS.md", ".cursor/rules/lanepost.mdc", ".windsurfrules", "copilot-instructions.md"):
            self.assertIn(target, rs.stdout)
        rj = run([str(HI), "setup", "--ide", "codex", "--json"], self.root, self.env)
        self.assertEqual(rj.returncode, 0)
        self.assertIn("codex", json.loads(rj.stdout))


if __name__ == "__main__":
    unittest.main()
