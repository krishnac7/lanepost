"""Tests for tools/harness/console.py (stdlib only)."""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "lanepost"))
import console as c
import journal as j

NOW = j.parse_ts("2026-01-01T12:00:00Z")


def ts(minutes_ago):
    return j.now_iso(NOW - minutes_ago * 60)


def run(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = c.main(list(argv))
    return code, out.getvalue()


class ConsoleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.root = self.dir / "journal"
        self.old = os.environ.get("LANEPOST_JOURNAL_DIR")
        os.environ["LANEPOST_JOURNAL_DIR"] = str(self.root)
        a = lambda lane, ev, m, **f: j.append(lane, ev, self.root, ts=ts(m), **f)  # noqa: E731
        a("ask", "start", 90, brief="b", node="n1", tool="codex")
        a("ask", "wait", 30, on="approve the <prod> deploy", kind="owner")
        a("broke", "start", 80, brief="b", node="n2")
        a("broke", "fail", 70, why="gate red twice")
        a("quiet", "start", 200, brief="b", node="n1")
        a("quiet", "step", 100, what="wrote spec")
        a("gate", "start", 50, brief="b")
        a("gate", "wait", 40, on="remote gate run 12")
        a("busy", "start", 20, brief="b", node="n3", model="m1")
        a("busy", "step", 3, what="implemented parser", commit="abc1234")
        a("patient", "start", 300, brief="b", stale_min=600)
        a("fin", "start", 500, brief="b")
        a("fin", "done", 400, result="RESULT: shipped\nmore")
        a("old", "start", 5000, brief="b")
        a("old", "done", 4000, result="long ago")

    def tearDown(self):
        os.environ.pop("LANEPOST_JOURNAL_DIR", None) if self.old is None else os.environ.__setitem__("LANEPOST_JOURNAL_DIR", self.old)
        self.tmp.cleanup()

    def test_states_and_order_waiting_on_you_first(self):
        rows = c.collect(self.root, now=NOW)
        self.assertEqual({r["lane"]: r["state"] for r in rows},
                         {"ask": "waiting-owner", "broke": "failed", "quiet": "stalled", "gate": "waiting-gate", "busy": "running",
                          "patient": "running", "fin": "done", "old": "done"})
        self.assertEqual([r["lane"] for r in rows][:5], ["ask", "broke", "quiet", "gate", "busy"])
        self.assertEqual(c.collect(self.root, now=NOW, stale_min=1)[2]["state"], "stalled")   # busy: 3 min without a step
        text = c.render_text(rows, NOW)
        self.assertLess(text.index("WAITING ON YOU (1)"), text.index("FAILED (1)"))
        self.assertLess(text.index("STALLED (1)"), text.index("WAITING ON A GATE (1)"))
        for want in ("8 lanes: 1 waiting on you, 1 failed, 1 stalled, 1 waiting on a gate, 2 running, 2 done", "approve the <prod> deploy",
                     "failed: gate red twice", "implemented parser", "n1/codex", "RESULT: shipped more", "(1 done lanes older than 24 h not listed)"):
            self.assertIn(want, text)
        self.assertNotIn("long ago", text)

    def test_empty_owner_section_is_stated_and_no_journals_is_not_an_error(self):
        os.environ["LANEPOST_JOURNAL_DIR"] = str(self.dir / "none")
        code, out = run("--now", ts(0))
        self.assertEqual(code, 0)
        self.assertIn("no lanes recorded", out)
        self.assertIn("WAITING ON YOU (0): nothing", out)
        self.assertEqual(run("--now", "yesterday")[0], 2)

    def test_html_is_self_contained_escaped_and_theme_aware(self):
        out = self.dir / "console.html"
        self.assertEqual(run("--html", str(out), "--now", ts(0))[0], 0)
        page = out.read_text()
        self.assertIn("approve the &lt;prod&gt; deploy", page)
        self.assertNotIn("<prod>", page)
        self.assertIn("prefers-color-scheme:dark", page)
        self.assertIn('name="viewport"', page)
        self.assertFalse(re.search(r"https?://|<script|<link|@import|url\(", page))          # nothing external, no script
        self.assertLess(page.index("WAITING ON YOU"), page.index("FAILED"))

    def test_json_and_tokens_from_a_recorded_transcript(self):
        t = self.dir / "t.jsonl"
        t.write_text("".join(json.dumps({"type": "assistant", "message": {"id": f"m{i}", "usage": {
            "input_tokens": 100, "cache_read_input_tokens": 1900 * (i + 1), "output_tokens": 600}}}) + "\n" for i in range(3)))
        j.append("busy", "takeover", self.root, ts=ts(2), transcript=str(t))
        code, out = run("--json", "--now", ts(0))
        d = json.loads(out)
        busy = next(r for r in d["lanes"] if r["lane"] == "busy")
        self.assertEqual((busy["tokens"]["out"], busy["tokens"]["peak_ctx"], busy["epoch"]), (1800, 5800, 2))
        self.assertEqual(d["counts"]["waiting-owner"], 1)
        self.assertIn("2k out, 6k ctx", c.render_text(c.collect(self.root, now=NOW), NOW))
        self.assertTrue((self.root / ".usage_cache.json").is_file())
        self.assertIsNone(next(r for r in c.collect(self.root, now=NOW, tokens=False) if r["lane"] == "busy")["tokens"])
        self.assertEqual(c.fmt_tokens(None), "-")

    def test_heartbeat_adapter_adds_lanes_and_revives_a_journal_lane(self):
        hb = self.dir / "hb"
        hb.mkdir()
        w = lambda name, **d: (hb / f"{name}.json").write_text(json.dumps(d))  # noqa: E731
        w("hb-run", lane="hb-run", state="running", updated_at=ts(2), host="n9", last_action="building", step=2, total=5)
        w("hb-stale", lane="hb-stale", state="running", updated_at=ts(40), ttl_min=15)
        w("hb-own", lane="hb-own", state="held", updated_at=ts(5), waiting_on="NEEDS_BOSS sign-off")
        w("hb-gate", lane="hb-gate", state="waiting", updated_at=ts(5), waiting_on="gate slot")
        w("quiet", lane="quiet", state="running", updated_at=ts(1), host="n1")
        (hb / "junk.json").write_text("{not json")
        rows = {r["lane"]: r for r in c.collect(self.root, hb, NOW, owner_words=("boss",))}
        self.assertEqual([rows[k]["state"] for k in ("hb-run", "hb-stale", "hb-own", "hb-gate", "quiet")],
                         ["running", "stalled", "waiting-owner", "waiting-gate", "running"])
        self.assertEqual((rows["hb-run"]["last"], rows["hb-run"]["node"]), ("building (2/5)", "n9"))
        self.assertEqual((rows["quiet"]["source"], rows["quiet"]["age_s"], rows["quiet"]["last"]), ("journal+heartbeat", 60, "wrote spec"))
        cfg = self.dir / ".lanepost.json"
        cfg.write_text(json.dumps({"console": {"heartbeats_dir": str(hb), "owner_words": ["boss"]}}))
        self.assertIn("hb-own", run("--config", str(cfg), "--now", ts(0))[1].split("FAILED")[0])

    def test_html_creates_parent_dir_and_honors_zero_stale_min(self):
        nested = self.dir / "nested" / "sub" / "console.html"
        code, _ = run("--html", str(nested), "--stale-min", "0", "--now", ts(0))
        self.assertEqual(code, 0)
        self.assertTrue(nested.is_file())
        code, out = run("--json", "--stale-min", "0", "--now", ts(0))
        self.assertEqual(code, 0)
        quiet = next(r for r in json.loads(out)["lanes"] if r["lane"] == "quiet")
        self.assertEqual(quiet["state"], "stalled")


if __name__ == "__main__":
    unittest.main()
