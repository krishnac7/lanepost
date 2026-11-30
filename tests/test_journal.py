"""Tests for tools/harness/journal.py (stdlib only)."""
import contextlib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1] / "src" / "lanepost"
sys.path.insert(0, str(HERE))
import journal as j


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = j.main(list(argv))
    return code, out.getvalue(), err.getvalue()


def line(**d):
    return json.dumps(d) + "\n"


def transcript(path, with_error=True, finish=False):
    """A small Claude Code style subagent transcript."""
    def a(content, ts, stop=None, **extra):
        return line(type="assistant", agentId="abc123", timestamp=ts, cwd="/repo",
                    message={"role": "assistant", "model": "model-x", "id": "m" + ts, "content": content, "stop_reason": stop,
                             "usage": {"input_tokens": 10, "cache_read_input_tokens": 990, "output_tokens": 50}}, **extra)

    def u(content, ts):
        return line(type="user", agentId="abc123", timestamp=ts, cwd="/repo", message={"role": "user", "content": content})

    def tr(i, text, err=False):
        return [{"type": "tool_result", "tool_use_id": i, "content": text, "is_error": err}]
    rows = [
        u("Build the widget. Write notes.md, commit, then deploy.", "2026-01-01T10:00:00.000Z"),
        line(type="api-request", agentId="abc123", params={"model": "model-x"}),
        a([{"type": "text", "text": "Reading the code first."},
           {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls", "description": "List files"}}], "2026-01-01T10:00:05.000Z"),
        u(tr("t1", "a.py\nb.py"), "2026-01-01T10:00:06.000Z"),
        a([{"type": "tool_use", "id": "t2", "name": "Write", "input": {"file_path": "/repo/notes.md", "content": "x"}}], "2026-01-01T10:01:00.000Z"),
        u(tr("t2", "File created"), "2026-01-01T10:01:01.000Z"),
        a([{"type": "tool_use", "id": "t3", "name": "Bash", "input": {"command": "git commit -m x", "description": "Commit notes"}}], "2026-01-01T10:02:00.000Z"),
        u(tr("t3", "[main 1a2b3c4] docs: add notes\n 1 file changed"), "2026-01-01T10:02:01.000Z"),
        a([{"type": "tool_use", "id": "t5", "name": "Bash", "input": {"command": "python3 -m unittest", "description": "Run the tests"}},
           {"type": "tool_use", "id": "t6", "name": "SendMessage", "input": {"to": "main", "summary": "query file is ready"}}], "2026-01-01T10:02:10.000Z"),
        u(tr("t5", "....\nRan 9 tests in 0.2s\n\nOK") + tr("t6", "sent"), "2026-01-01T10:02:12.000Z"),
        u("Also skip the staging deploy; production only.", "2026-01-01T10:02:30.000Z"),
        a([{"type": "text", "text": "Now deploying to production."},
           {"type": "tool_use", "id": "t4", "name": "Bash", "input": {"command": "deploy --prod", "description": "Deploy to production"}}], "2026-01-01T10:03:00.000Z"),
    ]
    if with_error:
        rows.append(a([{"type": "text", "text": "You have hit your usage limit."}], "2026-01-01T10:03:10.000Z",
                      isApiErrorMessage=True, apiErrorStatus=429, apiErrorType="rate_limit"))
    if finish:
        rows += [u(tr("t4", "deployed"), "2026-01-01T12:00:00.000Z"),
                 a([{"type": "text", "text": "RESULT: all done."}], "2026-01-01T12:00:05.000Z", stop="end_turn")]
    Path(path).write_text("".join(rows))


class JournalTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.root = self.dir / "state"
        self.old = {k: os.environ.get(k) for k in ("LANEPOST_JOURNAL_DIR", "LANEPOST_CACHE_DIR")}
        os.environ["LANEPOST_JOURNAL_DIR"] = str(self.root)
        self.brief = self.dir / "brief.md"
        self.brief.write_text("Goal: ship the thing.\n1. write the spec\n2. commit\n3. deploy\n")

    def tearDown(self):
        for k, v in self.old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def test_start_rejects_abbreviated_brief_option(self):
        with self.assertRaises(SystemExit) as error:
            run("start", "A", "--brief", "this is a sentence")
        self.assertEqual(error.exception.code, 2)
        self.assertFalse(j.lane_file("A", self.root).exists())

    def test_peer_check_separates_signal_from_checkpoint_and_takeover(self):
        run("start", "A", "--brief-file", str(self.brief))
        run("step", "A", "saved source")
        before = j.lane_file("A", self.root).read_bytes()
        self.assertEqual(run("heartbeat", "A", "--epoch", "1")[0], 0)
        self.assertEqual(j.lane_file("A", self.root).read_bytes(), before)
        peer = json.loads(run("peer-check", "A")[1])
        self.assertEqual(peer["last_checkpoint"], "saved source")
        self.assertEqual(peer["epoch"], 1)
        self.assertTrue(peer["last_signal"])
        run("start", "A")
        self.assertNotEqual(run("heartbeat", "A", "--epoch", "1")[0], 0)
        self.assertIsNone(json.loads(run("peer-check", "A")[1])["last_signal"])
        run("done", "A", "--result-file", str(self.brief))
        self.assertNotEqual(run("heartbeat", "A", "--epoch", "2")[0], 0)
        self.assertEqual(json.loads(run("peer-check", "A")[1])["state"], "done")

    def test_lifecycle_and_resume_pack_names_done_inflight_error_and_next(self):
        art = self.dir / "spec.md"
        art.write_text("spec")
        self.assertEqual(run("start", "L1", "--brief-file", str(self.brief), "--node", "n1", "--tool", "codex", "--tree", str(self.dir))[0], 0)
        self.assertEqual(run("step", "L1", "wrote the spec", "--artifact", str(art), "--artifact", "gone.md", "--commit", "abc1234", "--covers", "item 1")[0], 0)
        run("step", "L1", "ran the unit tests")
        run("note", "L1", "owner: use the blue variant")
        run("step", "L1", "deploy to production", "--begin")
        run("fail", "L1", "model limit reached")
        code, pack, _ = run("resume-pack", "L1")
        self.assertEqual(code, 0)
        for want in ("Goal: ship the thing.", "1. [commit] [", "wrote the spec", "2. [reported] [", "covers: item 1", "== BRIEF ITEMS COVERED ==\nitem 1",
                     "model or plan limit", "commit abc1234", "gone.md (MISSING on this machine)",
                     "use the blue variant", "IN FLIGHT", "deploy to production", "model limit reached", "FAILED",
                     "Find out whether the in-flight step took effect", f"git -C {self.dir.resolve()} status"):
            self.assertIn(want, pack)
        self.assertNotIn(str(art) + " (MISSING", pack)
        self.assertEqual(j.summarize(j.read("L1"))["state"], "failed")

    def test_takeover_bumps_epoch_and_keeps_the_brief_and_explicit_next_wins(self):
        run("start", "L2", "--brief-file", str(self.brief))
        run("step", "L2", "one", "--next", "run the gate, then commit")
        code, out, _ = run("start", "L2", "--model", "other-model")
        self.assertIn("takeover of L2 (epoch 2)", out)
        s = j.summarize(j.read("L2"))
        self.assertEqual((s["epoch"], s["model"], s["state"]), (2, "other-model", "running"))
        pack = run("resume-pack", "L2")[1]
        self.assertIn("Goal: ship the thing.", pack)
        self.assertIn("Recorded by the lane: run the gate, then commit", pack)
        self.assertEqual(run("start", "L3")[0], 2)            # first start needs a brief
        self.assertEqual(run("step", "nope", "x")[0], 1)       # unknown lane

    def test_commits_are_looked_up_in_the_trees_the_lane_wrote_into(self):
        repo = self.dir / "repo"
        repo.mkdir()
        g = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.com", *a],  # noqa: E731
                                      check=True, capture_output=True, text=True).stdout.strip()
        g("init", "-q", "-b", "trunk")
        (repo / "a.txt").write_text("a")
        g("add", "a.txt")
        g("commit", "-q", "-m", "one")
        sha = g("rev-parse", "--short", "HEAD")
        run("start", "L10", "--brief-file", str(self.brief), "--tree", str(repo))
        run("step", "L10", "added a", "--artifact", "a.txt", "--commit", sha)
        run("step", "L10", "claimed", "--commit", "deadbeef")
        pack = run("resume-pack", "L10")[1]
        self.assertIn(f"1. [commit in {repo.resolve()} on trunk] [", pack)
        self.assertIn("2. [commit, NOT FOUND in the repositories listed under FIRST CHECKS] [", pack)
        self.assertIn(f"LANEPOST_JOURNAL_DIR={self.root} lanepost journal start L10", pack)
        self.assertIn("2. [commit] [", run("resume-pack", "L10", "--no-git")[1])

    def test_wait_states_done_and_long_brief_is_cut_with_a_pointer(self):
        self.brief.write_text("B" * 9000)
        run("start", "L4", "--brief-file", str(self.brief))
        run("wait", "L4", "approval of the deploy", "--owner")
        self.assertEqual(j.summarize(j.read("L4"))["state"], "waiting-owner")
        run("wait", "L4", "remote gate run")
        self.assertEqual(j.summarize(j.read("L4"))["state"], "waiting-gate")
        pack = run("resume-pack", "L4", "--brief-chars", "100")[1]
        self.assertIn("brief cut at 100 of 9000", pack)
        self.assertIn(str(self.brief.resolve()), pack)
        res = self.dir / "result.md"
        res.write_text("RESULT: shipped")
        run("done", "L4", "--result-file", str(res))
        pack = run("resume-pack", "L4")[1]
        self.assertIn("RESULT: shipped", pack)
        self.assertIn("Nothing: the lane recorded done", pack)

    def test_secret_values_are_refused_and_nothing_is_written(self):
        run("start", "L5", "--brief-file", str(self.brief))
        before = j.lane_file("L5").read_text()
        code, _, err = run("step", "L5", "set key ghp_" + "a" * 30)
        self.assertEqual(code, 3)
        self.assertIn("REFUSED", err)
        self.assertEqual(j.lane_file("L5").read_text(), before)
        self.brief.write_text('password = "hunter2hunter2"')
        self.assertEqual(run("start", "L6", "--brief-file", str(self.brief))[0], 3)
        self.assertFalse(j.lane_file("L6").exists())

    def test_concurrent_writers_never_interleave_and_a_torn_line_is_skipped(self):
        run("start", "L7", "--brief-file", str(self.brief))
        code = ("import sys; sys.path.insert(0, %r); import journal as j\n"
                "for i in range(25): j.append('L7', 'step', what='w%%s-%%d ' %% (sys.argv[1], i) + 'x' * 3000)\n" % str(HERE))
        procs = [subprocess.Popen([sys.executable, "-c", code, str(n)], env=dict(os.environ)) for n in range(6)]
        self.assertEqual([p.wait() for p in procs], [0] * 6)
        raw = j.lane_file("L7").read_text().splitlines()
        self.assertEqual(len(raw), 151)
        self.assertEqual(len([json.loads(x) for x in raw]), 151)        # every line is whole JSON
        with open(j.lane_file("L7"), "a") as fh:
            fh.write('{"v": 1, "ev": "step", "what": "torn')
        self.assertEqual(len(j.summarize(j.read("L7"))["steps"]), 150)
        if os.name != "nt":  # POSIX mode bits
            self.assertEqual(oct(j.lane_file("L7").stat().st_mode & 0o777), "0o600")

    def test_many_steps_fold_but_keep_their_commits(self):
        run("start", "L8", "--brief-file", str(self.brief))
        for i in range(12):
            run("step", "L8", f"item {i}", "--commit", f"c0ffee{i:02d}")
        pack = run("resume-pack", "L8", "--max-steps", "3")[1]
        self.assertIn("first 9 steps folded; their commits: c0ffee00", pack)
        self.assertIn("12. [", pack)
        self.assertNotIn("item 2 ", pack)

    def test_state_dir_comes_from_config_when_no_env(self):
        os.environ.pop("LANEPOST_JOURNAL_DIR")
        cfg = self.dir / ".lanepost.json"
        cfg.write_text(json.dumps({"journal": {"dir": str(self.dir / "cfgstate")}}))
        self.assertEqual(run("--config", str(cfg), "start", "L9", "--brief-file", str(self.brief))[0], 0)
        self.assertTrue((self.dir / "cfgstate" / "L9.jsonl").is_file())
        os.environ["LANEPOST_CACHE_DIR"] = str(self.dir / "cache")
        self.assertEqual(j.state_dir(), self.dir / "cache" / "journal")

    def test_import_stopped_transcript_gives_steps_commit_note_error_and_inflight(self):
        t = self.dir / "agent-abc123.jsonl"
        transcript(t)
        code, out, _ = run("import", str(t), "--stop-at-error")
        self.assertEqual(code, 0, out)
        s = j.summarize(j.read("abc123"))
        self.assertEqual([e["what"] for e in s["steps"]], ["write notes.md", "committed: docs: add notes", "sent a message to main: query file is ready"])
        self.assertEqual([c["text"] for c in s["checks"]], ["Run the tests -> Ran 9 tests in 0.2s OK"])
        self.assertEqual((s["steps"][0]["artifacts"], s["steps"][1]["commit"]), (["/repo/notes.md"], "1a2b3c4"))
        self.assertEqual((s["state"], s["model"], s["tree"], s["tool"]), ("running", "model-x", "/repo", "claude-code"))
        self.assertEqual(s["inflight"]["what"], "ran: Deploy to production")
        self.assertIn("rate_limit 429 You have hit your usage limit.", s["last_error"]["text"])
        self.assertEqual([n["text"] for n in s["notes"]], ["Also skip the staging deploy; production only."])
        pack = run("resume-pack", "abc123")[1]
        for want in ("Build the widget.", "imported from a transcript", "1. [file MISSING] [", "2. [commit] [", "Not recorded: no step names the brief item",
                     "TEST AND GATE RESULTS SEEN", "Any model may continue from this pack", "SAID: Now deploying to production.", "DID: ran: List files",
                     "ran: Deploy to production", "usage limit"):
            self.assertIn(want, pack)
        self.assertEqual(run("import", str(t))[0], 2)                       # will not clobber without --force
        self.assertEqual(j.transcript_usage(t), {"turns": 6, "out": 300, "in": 6000, "peak_ctx": 1000})

    def test_import_finished_transcript_is_done_and_secrets_are_redacted(self):
        t = self.dir / "t.jsonl"
        transcript(t, finish=True)
        with open(t, "a") as fh:
            fh.write(line(type="user", timestamp="2026-01-01T12:01:00.000Z", message={"role": "user", "content": "token ghp_" + "b" * 30}))
        self.assertEqual(run("import", str(t), "--lane", "fin")[0], 0)
        s = j.summarize(j.read("fin"))
        self.assertEqual(s["inflight"], None)
        self.assertNotIn("ghp_bbbb", j.lane_file("fin").read_text())
        self.assertIn("[REDACTED:github-token]", j.lane_file("fin").read_text())
        t2 = self.dir / "t2.jsonl"
        transcript(t2, with_error=False, finish=True)
        run("import", str(t2), "--lane", "fin2")
        s = j.summarize(j.read("fin2"))
        self.assertEqual((s["state"], s["result"]["result"]), ("done", "RESULT: all done."))
        bad = self.dir / "bad.jsonl"
        bad.write_text("not json\n")
        self.assertEqual(run("import", str(bad))[0], 2)

    def test_fail_error_flag_timestamps_stdin_and_compression_stats(self):
        # stdin --brief-file - and --result-file -
        old_stdin = sys.stdin
        try:
            sys.stdin = io.StringIO("Goal from stdin\n")
            self.assertEqual(run("start", "STDIN1", "--brief-file", "-")[0], 0)
            sys.stdin = io.StringIO("Done from stdin\n")
            self.assertEqual(run("done", "STDIN1", "--result-file", "-")[0], 0)
        finally:
            sys.stdin = old_stdin
        s = j.summarize(j.read("STDIN1"))
        self.assertEqual((s["brief"], s["result"]["result"]), ("Goal from stdin\n", "Done from stdin\n"))

        # fail --error alias and invalid combos
        run("start", "FAIL1", "--brief-file", str(self.brief))
        self.assertEqual(run("fail", "FAIL1", "--error", "quota hit")[0], 0)
        self.assertEqual(j.summarize(j.read("FAIL1"))["last_error"]["why"], "quota hit")
        self.assertEqual(run("fail", "FAIL1")[0], 2)
        self.assertEqual(run("fail", "FAIL1", "pos", "--error", "opt")[0], 2)

        # parse_ts offsets/fractional seconds + future _age clamp
        t_utc = j.parse_ts("2026-06-01T12:00:00Z")
        t_off = j.parse_ts("2026-06-01T17:30:00.250+05:30")
        self.assertIsNotNone(t_utc)
        self.assertAlmostEqual(t_off, t_utc + 0.25, places=3)
        self.assertEqual(j._age("2026-06-01T12:05:00Z", now=t_utc), "0s")

        # compression stats line when transcript exists
        tr = self.dir / "big.jsonl"
        transcript(tr, finish=True)
        run("import", str(tr), "--lane", "COMP1")
        pack = run("resume-pack", "COMP1")[1]
        self.assertIn("Transcript: ", pack)
        self.assertIn("-> Resume pack:", pack)

    def test_import_codex_and_gemini_transcripts(self):
        codex_tr = self.dir / "rollout-codex.jsonl"
        codex_rows = [
            line(type="session_meta", timestamp="2026-05-01T10:00:00Z", payload={"id": "cx-1", "cwd": "/repo", "model": "gpt-5-codex"}),
            line(type="turn_context", timestamp="2026-05-01T10:00:01Z", payload={"cwd": "/repo", "model": "gpt-5-codex"}),
            line(type="response_item", timestamp="2026-05-01T10:00:02Z", payload={"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Fix bug and commit."}]}),
            line(type="event_msg", timestamp="2026-05-01T10:00:02Z", payload={"type": "user_message", "message": "Fix bug and commit."}),
            line(type="response_item", timestamp="2026-05-01T10:00:05Z", payload={"type": "custom_tool_call", "call_id": "c1", "name": "apply_patch", "input": "*** Begin Patch\n*** Update File: /repo/app.py\n*** End Patch"}),
            line(type="response_item", timestamp="2026-05-01T10:00:06Z", payload={"type": "custom_tool_call_output", "call_id": "c1", "output": "Updated /repo/app.py"}),
            line(type="response_item", timestamp="2026-05-01T10:00:08Z", payload={"type": "function_call", "call_id": "c2", "name": "shell", "arguments": json.dumps({"command": ["bash", "-lc", "git commit -m fix"], "description": "Commit fix"})}),
            line(type="response_item", timestamp="2026-05-01T10:00:09Z", payload={"type": "function_call_output", "call_id": "c2", "output": json.dumps({"output": "[main deadbeef] fix: edge case\n", "metadata": {"exit_code": 0}})}),
            line(type="event_msg", timestamp="2026-05-01T10:00:10Z", payload={"type": "token_count", "info": {"last_token_usage": {"input_tokens": 200, "cached_input_tokens": 800, "output_tokens": 40}, "total_token_usage": {"input_tokens": 500, "cached_input_tokens": 1500, "output_tokens": 120, "reasoning_output_tokens": 30}}}),
            line(type="event_msg", timestamp="2026-05-01T10:00:12Z", payload={"type": "task_complete", "last_agent_message": "Codex finished."}),
        ]
        codex_tr.write_text("".join(codex_rows))
        code, _, err = run("import", str(codex_tr), "--lane", "codex-lane")
        self.assertEqual(code, 0, err)
        cs = j.summarize(j.read("codex-lane"))
        self.assertEqual((cs["tool"], cs["model"], cs["state"]), ("codex", "gpt-5-codex", "done"))
        self.assertEqual(cs["notes"], [])  # duplicate user_message was deduped
        self.assertEqual([e["what"] for e in cs["steps"]], ["edit app.py", "committed: fix: edge case"])
        self.assertEqual(j.transcript_usage(codex_tr), {"turns": 1, "out": 150, "in": 2000, "peak_ctx": 1000})

        gem_tr = self.dir / "session-gem.json"
        gem_tr.write_text(json.dumps({
            "sessionId": "gem-7",
            "startTime": "2026-05-02T08:00:00.000Z",
            "messages": [
                {"id": "1", "timestamp": "2026-05-02T08:00:01Z", "type": "user", "content": "Write tests and run."},
                {"id": "2", "timestamp": "2026-05-02T08:00:10Z", "type": "gemini", "model": "gemini-2.5-pro", "content": "Writing test file.",
                 "tokens": {"input": 100, "cached": 400, "output": 50, "thoughts": 10},
                 "toolCalls": [
                     {"id": "g1", "name": "write_file", "args": {"file_path": "/repo/test_x.py"}, "status": "success", "result": "wrote"},
                     {"id": "g2", "name": "run_shell_command", "args": {"command": "pytest", "description": "Run tests"}, "status": "executing"},
                 ]},
            ],
        }))
        code, _, err = run("import", str(gem_tr), "--lane", "gem-lane")
        self.assertEqual(code, 0, err)
        gs = j.summarize(j.read("gem-lane"))
        self.assertEqual((gs["tool"], gs["model"], gs["state"]), ("gemini", "gemini-2.5-pro", "running"))
        self.assertEqual([e["what"] for e in gs["steps"]], ["write test_x.py"])
        self.assertEqual(gs["inflight"]["what"], "ran: Run tests")
        self.assertEqual(j.transcript_usage(gem_tr), {"turns": 1, "out": 60, "in": 500, "peak_ctx": 500})

    def test_parent_config_discovery_relative_journal_dir_and_env_override(self):
        os.environ.pop("LANEPOST_JOURNAL_DIR")
        # Outer .lanepost.json above .git must NOT be crossed into.
        outer = self.dir / "outer"
        repo = outer / "repo"
        sub = repo / "sub" / "deep"
        sub.mkdir(parents=True)
        (repo / ".git").mkdir()
        (outer / ".lanepost.json").write_text(json.dumps({"journal_dir": "outer-state"}))
        self.assertEqual(j.load_config(repo=sub), {})

        # Relative top-level journal_dir in repo/.lanepost.json resolves against repo/.
        (repo / ".lanepost.json").write_text(json.dumps({"journal_dir": "./rel-journal"}))
        cfg = j.load_config(repo=sub)
        self.assertEqual(cfg, {"journal_dir": "./rel-journal"})
        self.assertEqual(j.state_dir(cfg), (repo / "rel-journal").resolve())

        # Nested journal.dir in lanepost.json (when .lanepost.json absent) and ~ expansion.
        (repo / ".lanepost.json").unlink()
        (repo / "lanepost.json").write_text(json.dumps({"journal": {"dir": "../shared-j"}}))
        cfg2 = j.load_config(repo=sub)
        self.assertEqual(j.state_dir(cfg2), (outer / "shared-j").resolve())

        # Plain dict callers still work cleanly with ~ and absolute paths.
        self.assertEqual(j.state_dir({"journal_dir": "~/my-j"}), Path("~/my-j").expanduser())
        self.assertEqual(j.state_dir({"journal": {"dir": str(self.dir / "abs-j")}}), self.dir / "abs-j")

        # LANEPOST_JOURNAL_DIR env still wins over config.
        os.environ["LANEPOST_JOURNAL_DIR"] = str(self.dir / "env-wins")
        self.assertEqual(j.state_dir(cfg2), self.dir / "env-wins")

    def test_markdown_checkpoint_stdout_and_atomic_out_file(self):
        art_ok = self.dir / "ok.txt"
        art_ok.write_text("hello")
        run("start", "MD1", "--brief-file", str(self.brief), "--node", "n1", "--tool", "codex", "--tree", str(self.dir))
        full_sha = "0123456789abcdef0123456789abcdef01234567"
        run("step", "MD1", "built parser", "--artifact", str(art_ok), "--commit", full_sha, "--covers", "Parser work")
        run("step", "MD1", "checked docs", "--artifact", "missing.md", "--next", "finish tests")
        run("note", "MD1", "prefer stdlib only")
        run("step", "MD1", "run integration", "--begin")
        run("wait", "MD1", "owner sign-off", "--owner")
        run("fail", "MD1", "rate limit hit")

        code, md, err = run("resume-pack", "MD1", "--md")
        self.assertEqual(code, 0, err)
        for want in (
            "# MD1 checkpoint",
            "## Next action",
            "Recorded by the lane: finish tests",
            "## Waiting on",
            "## In progress",
            "run integration",
            "## Steps",
            "### Parser work",
            "### Uncovered",
            "commit `0123456`",
            f"[{art_ok}]({art_ok}) (OK)",
            f"[missing.md]({self.dir.resolve() / 'missing.md'}) (MISSING)",
            "## Last error",
            "rate limit hit",
            "## Outcome",
            "## Notes",
            "prefer stdlib only",
        ):
            self.assertIn(want, md)

        # --md --out writes atomically and leaves no leftover temp files.
        out_file = self.dir / "checkpoints" / "md1.md"
        code2, msg, err2 = run("resume-pack", "MD1", "--md", "--out", str(out_file))
        self.assertEqual(code2, 0, err2)
        self.assertIn(str(out_file), msg)
        self.assertEqual(out_file.read_text(encoding="utf-8"), md)
        self.assertEqual([p.name for p in out_file.parent.iterdir()], ["md1.md"])

        # --json and --md together are rejected.
        self.assertEqual(run("resume-pack", "MD1", "--json", "--md")[0], 2)

    def test_artifact_sha256_capture_and_integrity_checks(self):
        f_ok = self.dir / "keep.txt"
        f_chg = self.dir / "edit.txt"
        f_del = self.dir / "drop.txt"
        f_ok.write_text("alpha")
        f_chg.write_text("before")
        f_del.write_text("gone soon")

        run("start", "HASH1", "--brief-file", str(self.brief), "--tree", str(self.dir))
        code, _, err = run(
            "step", "HASH1", "created artifacts",
            "--artifact", "keep.txt",
            "--artifact", str(f_chg),
            "--artifact", "drop.txt",
            "--artifact", "never-existed.txt",
        )
        self.assertEqual(code, 0, err)

        events = j.read("HASH1")
        hashes = events[-1]["artifact_hashes"]
        self.assertEqual(hashes["keep.txt"], hashlib.sha256(b"alpha").hexdigest())
        self.assertEqual(hashes[str(f_chg)], hashlib.sha256(b"before").hexdigest())
        self.assertEqual(hashes["drop.txt"], hashlib.sha256(b"gone soon").hexdigest())
        self.assertNotIn("never-existed.txt", hashes)

        # Legacy step without artifact_hashes still gets EXISTS when present on disk.
        f_leg = self.dir / "legacy.txt"
        f_leg.write_text("legacy")
        with open(j.lane_file("HASH1"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"v": 1, "ts": j.now_iso(), "ev": "step", "lane": "HASH1",
                                 "what": "legacy step", "artifacts": ["legacy.txt"]}) + "\n")

        # Mutate edit.txt and delete drop.txt after step completion.
        f_chg.write_text("after")
        f_del.unlink()

        code_j, out_j, _ = run("resume-pack", "HASH1", "--json")
        self.assertEqual(code_j, 0)
        summary = json.loads(out_j)
        by_path = {c["path"]: c for c in summary["artifact_checks"]}
        self.assertEqual(by_path["keep.txt"]["status"], "OK")
        self.assertEqual(by_path[str(f_chg)]["status"], "CHANGED")
        self.assertEqual(by_path[str(f_chg)]["expected_sha256"], hashlib.sha256(b"before").hexdigest())
        self.assertEqual(by_path[str(f_chg)]["actual_sha256"], hashlib.sha256(b"after").hexdigest())
        self.assertEqual(by_path["drop.txt"]["status"], "MISSING")
        self.assertEqual(by_path["never-existed.txt"]["status"], "MISSING")
        self.assertEqual(by_path["legacy.txt"]["status"], "EXISTS")

        txt = run("resume-pack", "HASH1")[1]
        self.assertIn("keep.txt (OK)", txt)
        self.assertIn(f"{f_chg} (CHANGED: sha256 mismatch)", txt)
        self.assertIn("WARNING: artifact(s) CHANGED", txt)
        self.assertIn("drop.txt (MISSING on this machine)", txt)

        md = run("resume-pack", "HASH1", "--md")[1]
        self.assertIn("WARNING — CHANGED artifacts", md)
        self.assertIn("CHANGED:", md)
        self.assertIn("(OK)", md)
        self.assertIn("(MISSING)", md)
        self.assertIn("(EXISTS)", md)


if __name__ == "__main__":
    unittest.main()
