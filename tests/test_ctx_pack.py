"""Tests for tools/harness/ctx_pack.py: content, cache hit, and invalidation (stdlib only)."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "src" / "lanepost"
sys.path.insert(0, str(HERE))
import ctx_pack as cp

INDEX = """# Index

## 0) Load the guide

### Operation -> Required Guides map

| When you are doing | Load |
|---|---|
| **Bug fix** | `86_pitfalls.md` §2 and §3.1 + `docs/RUNBOOK.md` |
| **Release cut** | `90_release.md` |

## 1) Other
"""
GUIDE = "# 86\n\n## 1) Intro\ntext\n\n## 2) Sweep\na\nb\n\n## 3) Classes\n\n### 3.1 Data\nx\n\n### 3.2 UI\ny\n"


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                          check=True, capture_output=True, text=True).stdout.strip()


class CtxPackTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.env = dict(os.environ, LANEPOST_CACHE_DIR=str(root / "cache"))
        os.environ["LANEPOST_CACHE_DIR"] = str(root / "cache")
        self.repo = root / "repo"
        (self.repo / "sop").mkdir(parents=True)
        (self.repo / "docs" / "receipts").mkdir(parents=True)
        (self.repo / "lib").mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "core.autocrlf", "false")  # Git for Windows defaults to true
        (self.repo / "sop" / "index.md").write_text(INDEX, encoding="utf-8")  # has §: not cp1252-safe
        (self.repo / "sop" / "86_pitfalls.md").write_text(GUIDE)
        (self.repo / "sop" / "90_release.md").write_text("# 90\n\n## 1) Cut\n")
        (self.repo / "docs" / "RUNBOOK.md").write_text("# Runbook\n\n## Deploy\n")
        (self.repo / "docs" / "receipts" / "r1.md").write_text("round 1\nIMPORTANT fix-share: null check\n")
        (self.repo / "lib" / "a.py").write_text("x = 1\n")
        (self.repo / ".lanepost.json").write_text(json.dumps({
            "project": "demo", "base": "main",
            "guides": {"index": "sop/index.md", "heading": "Operation.*Guides", "dir": "sop"},
            "findings": {"paths": ["docs/receipts"]},
            "trailers": ["Card: <id>", "Evidence-Level: <a|b|c|d>"]}))
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", "base")
        git(self.repo, "checkout", "-q", "-b", "unit/fix-share")
        (self.repo / "lib" / "a.py").write_text("x = 2\n")
        git(self.repo, "commit", "-q", "-am", "change")

    def tearDown(self):
        os.environ.pop("LANEPOST_CACHE_DIR", None)
        self.tmp.cleanup()

    def run_pack(self, *args):
        r = subprocess.run([sys.executable, str(HERE / "ctx_pack.py"), "--repo", str(self.repo), *args],
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout, ("HIT" if "cache HIT" in r.stderr else "MISS")

    def test_headings_ranges(self):
        hs = {h[1]: (h[2], h[3]) for h in cp.headings(GUIDE)}
        self.assertEqual(hs["2) Sweep"], (6, 9))
        self.assertEqual(hs["3) Classes"], (10, 16))
        self.assertEqual(hs["3.1 Data"], (12, 14))

    def test_pack_content(self):
        out, state = self.run_pack("--op", "bug fix")
        self.assertEqual(state, "MISS")
        self.assertIn("project=demo  unit=fix-share", out)
        self.assertIn("branch unit/fix-share", out)
        self.assertIn("behind 0 ahead 1", out)
        self.assertIn("operation: Bug fix", out)
        self.assertIn("§2 L6-9  2) Sweep", out)
        self.assertIn("§3.1 L12-14  3.1 Data", out)
        self.assertIn("docs/RUNBOOK.md", out)
        self.assertNotIn("90_release", out)
        self.assertIn("  lib/a.py", out)
        self.assertIn("docs/receipts/r1.md  lines 2", out)
        self.assertIn("Evidence-Level: <a|b|c|d>", out)
        self.assertLess(len(out), 3000)

    def test_select_ops_exact_then_all_words(self):
        ops = {"commit": 1, "Proof build: bound to a commit": 2, "Any BUG FIX": 3, "Bug list review": 4}
        self.assertEqual(cp.select_ops(ops, ["commit"]), ["commit"])
        self.assertEqual(cp.select_ops(ops, ["bug fix"]), ["Any BUG FIX"])
        self.assertEqual(cp.select_ops(ops, ["nothing here"]), [])

    def test_ledger_files_are_not_outlined(self):
        p = self.repo / "ledger.md"
        p.write_text("".join(f"## row {i}\ntext\n" for i in range(60)))
        self.assertEqual(cp.outline(p), ["  121 lines, 60 sections: search it (grep -n), do not read it whole"])

    def test_list_ops(self):
        out, _ = self.run_pack("--list-ops")
        self.assertIn("Bug fix", out)
        self.assertIn("Release cut", out)

    def test_cache_hit_and_every_invalidation(self):
        args = ("--op", "bug fix")
        first, s1 = self.run_pack(*args)
        second, s2 = self.run_pack(*args)
        self.assertEqual((s1, s2), ("MISS", "HIT"))
        self.assertEqual(first, second)
        # 1. a guide changes in the working tree (uncommitted)
        g = self.repo / "sop" / "86_pitfalls.md"
        g.write_text(GUIDE.replace("## 2) Sweep\na\nb\n", "## 2) Sweep\na\nb\nc\nd\n"))
        out, s = self.run_pack(*args)
        self.assertEqual(s, "MISS")
        self.assertIn("§2 L6-11", out)
        self.assertEqual(self.run_pack(*args)[1], "HIT")
        # 2. the same dirty file changes again (same status line, new content)
        g.write_text(GUIDE.replace("## 2) Sweep\na\nb\n", "## 2) Sweep\na\nb\nc\nd\ne\nf\n"))
        self.assertEqual(self.run_pack(*args)[1], "MISS")
        g.write_text(g.read_text())  # rewritten with the same bytes: still a hit
        self.assertEqual(self.run_pack(*args)[1], "HIT")
        # 3. a commit changes the tree hash
        git(self.repo, "commit", "-q", "-am", "guide")
        self.assertEqual(self.run_pack(*args)[1], "MISS")
        self.assertEqual(self.run_pack(*args)[1], "HIT")
        # 4. a source file in scope changes
        (self.repo / "lib" / "a.py").write_text("x = 3\n")
        self.assertEqual(self.run_pack(*args)[1], "MISS")
        # 5. the config changes
        git(self.repo, "commit", "-q", "-am", "src")
        self.run_pack(*args)
        cfgp = self.repo / ".lanepost.json"
        cfg = json.loads(cfgp.read_text())
        cfg["trailers"].append("Lane: <name>")
        cfgp.write_text(json.dumps(cfg))
        out, s = self.run_pack(*args)
        self.assertEqual(s, "MISS")
        self.assertIn("Lane: <name>", out)
        # 6. different arguments are a different pack
        self.assertEqual(self.run_pack("--op", "release")[1], "MISS")
        # 7. the base branch moves
        self.run_pack(*args)
        git(self.repo, "branch", "-f", "main", "HEAD")
        self.assertEqual(self.run_pack(*args)[1], "MISS")

    def test_explain_and_no_config(self):
        out, _ = self.run_pack("--op", "bug fix", "--explain")
        self.assertIn("MISS: no entry", out)
        self.run_pack("--op", "bug fix")
        self.assertIn("HIT", self.run_pack("--op", "bug fix", "--explain")[0])
        (self.repo / ".lanepost.json").unlink()
        out, _ = self.run_pack("--op", "bug fix")
        self.assertIn("branch unit/fix-share", out)

    def test_broken_config_is_ignored_not_fatal(self):
        (self.repo / ".lanepost.json").write_text("{broken")
        out, _ = self.run_pack("--op", "bug fix")
        self.assertIn("branch unit/fix-share", out)

    def test_node_facts_use_ttl_not_the_pack_cache(self):
        cfgp = self.repo / ".lanepost.json"
        cfg = json.loads(cfgp.read_text())
        cfg["node"] = {"cmd": [sys.executable, "-c", "print('load 0.5')"], "ttl": 300}
        cfgp.write_text(json.dumps(cfg))
        a, _ = self.run_pack("--op", "bug fix")
        b, s = self.run_pack("--op", "bug fix")
        self.assertIn("NODE (TTL 300 s)\n  load 0.5", a)
        self.assertEqual(s, "HIT")
        self.assertIn("NODE (cached, TTL 300 s)\n  load 0.5", b)

    def test_no_project_names_in_the_tool(self):
        for f in HERE.glob("*.py"):
            self.assertNotRegex(f.read_text(encoding="utf-8").lower(), r"flutter|firebase", f.name)

    def test_linked_worktree_and_branch_switch_do_not_collide(self):
        wt = Path(self.tmp.name).resolve() / "wt2"
        git(self.repo, "worktree", "add", "-q", "-b", "unit/wt-two", str(wt), "HEAD")
        r1 = subprocess.run([sys.executable, str(HERE / "ctx_pack.py"), "--repo", str(self.repo), "--op", "bug fix"],
                            capture_output=True, text=True, env=self.env, check=True)
        r2 = subprocess.run([sys.executable, str(HERE / "ctx_pack.py"), "--repo", str(wt), "--op", "bug fix"],
                            capture_output=True, text=True, env=self.env, check=True)
        self.assertIn("branch unit/fix-share", r1.stdout)
        self.assertIn("branch unit/wt-two", r2.stdout)
        self.assertIn("MISS", r2.stderr)
        # Branch rename / switch on same commit also invalidates cache
        git(wt, "checkout", "-q", "-b", "unit/wt-renamed")
        r3 = subprocess.run([sys.executable, str(HERE / "ctx_pack.py"), "--repo", str(wt), "--op", "bug fix"],
                            capture_output=True, text=True, env=self.env, check=True)
        self.assertIn("branch unit/wt-renamed", r3.stdout)
        self.assertIn("MISS", r3.stderr)


if __name__ == "__main__":
    unittest.main()
