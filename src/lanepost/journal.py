#!/usr/bin/env python3
"""journal: a durable step journal per lane, so any agent can take over a stopped lane (stdlib only).

A lane is one unit of delegated work, run by any tool (Claude Code, Codex, Cursor, a shell script).
The lane writes what it finished as it goes; when a model limit, crash or reboot stops it, a fresh
agent reads one compact pack instead of a transcript.

  journal.py start LANE --brief-file F [--node N] [--tool T] [--model M] [--tree DIR]
                        [--transcript PATH] [--heavy] [--stale-min 20]
      first call opens the journal; a later call on the same lane records a TAKEOVER (epoch + 1)
  journal.py step LANE "what" [--artifact PATH]... [--commit SHA] [--covers "brief item"] [--next "what comes next"] [--begin]
      a finished step. With --begin: a step about to start that has side effects (deploy, push,
      migration); it stays "in flight" until the next finished step, done or fail
  journal.py wait LANE "on what" [--owner] [--next "..."]     waiting on a gate/job, or on the owner
  journal.py note LANE "text"                                 an instruction received mid-run
  journal.py done LANE --result-file F
  journal.py fail LANE "why" | --error "why"
  journal.py resume-pack LANE [--json | --md] [--out PATH] [--max-steps 40] [--brief-chars 12000] [--no-git]
  journal.py import TRANSCRIPT [--format auto|claude-code|codex|gemini] [--lane NAME] [--stop-at-error] [--force] [--tail 8]
      build a journal from an existing agent transcript (Claude Code, Codex CLI, or Gemini CLI). --stop-at-error
      cuts at the first API error, which reproduces the lane as it stood when a limit stopped it
  journal.py heartbeat LANE --epoch N | peer-check LANE
  journal.py list [--json]

Store: one append-only JSONL file per lane in a per-machine directory outside every repository:
$LANEPOST_JOURNAL_DIR, else "journal": {"dir": ...} in the project config, else $LANEPOST_CACHE_DIR/journal
(~/.cache/lanepost/journal). Each event is one line written with a single append under an exclusive file
lock, so concurrent writers never interleave. Nothing is ever rewritten (import --force replaces a
whole imported file atomically).

Resume rule the pack states: finished steps are not redone; the in-flight step is UNCERTAIN and is
checked before anything is repeated; artifacts are re-checked on disk when the pack is printed. Every
step carries how far it is proven: [commit], [file exists], [file MISSING] or [reported] (the lane's
word only). --covers names the brief item a step finishes, so the pack can list what is covered.
Secrets: a value that looks like a credential is refused (exit 3) and nothing is written; the
importer redacts instead, because it copies text it did not write.
Exit: 0 | 1 unknown lane | 2 usage | 3 secret refused.
"""
import argparse
import errno
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # POSIX
    msvcrt = None

if __package__:
    from . import fact_cache  # secret patterns and the cache root are shared
else:  # run as a script: its own directory is already first on sys.path
    import fact_cache  # noqa: E402

SecretRefused = fact_cache.SecretRefused
BRIEF_MAX, RESULT_MAX, TEXT_MAX = 40000, 8000, 2000
ARTIFACT_HASH_MAX = 256 * 1024 * 1024  # artifacts larger than this are checked for presence, not hashed
LOCK_RETRIES = 8  # Windows byte-range lock: bounded backoff on top of msvcrt's own ~10 s of retries
CONFIG_NAMES = (".lanepost.json", "lanepost.json")
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
AGENT_TOOLS = {"Agent", "Task"}
COMMIT_RES = (re.compile(r"^\[[^\]\n]*?\b([0-9a-f]{7,40})\] (.+)$", re.M),
              re.compile(r"COMMITTED ([0-9a-f]{7,40})\b()"))
SIDE_EFFECT_VERBS = re.compile(r"^(write|add|create|fix|commit|apply|edit|update|restore|remove|delete|move|rename|install|deploy|push|merge|"
                               r"register|generate|render|build|patch|cut|import|publish|rebase|revert|stage|save|copy|record|file)\b", re.I)
TEST_RES = re.compile(r"(Ran \d+ tests? in [\d.]+s\s+(?:OK|FAILED[^\n]*)|\b\d+ (?:passed|failed)\b[^\n]{0,60}|All tests passed[^\n]{0,40}|"
                      r"(?m:^)\W{0,3}(?:PASS|FAIL)(?:ED)?\b[^\n]{0,60})")
LIMIT_RE = re.compile(r"limit|quota|429|rate.?limit|overloaded", re.I)
NOT_INSTRUCTIONS = ("<system-reminder>", "[Image:", "<local-command", "<command-")


class _Config(dict):
    """Dict preserving the resolved directory of the loaded config file."""

    def __init__(self, data, config_dir=None):
        super().__init__(data)
        self.config_dir = config_dir


def load_config(explicit=None, repo="."):
    if explicit:
        cand = Path(explicit).expanduser()
        if cand.is_file():
            try:
                data = json.loads(cand.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return _Config(data, cand.resolve().parent)
            except (OSError, ValueError):
                pass
        return {}
    cur = Path(repo).resolve()
    if cur.is_file():
        cur = cur.parent
    home = _home()
    for d in (cur, *cur.parents):
        if _world_writable(d):
            break  # /tmp, /var/tmp, a shared drop dir: anyone could have planted a config there
        for name in CONFIG_NAMES:
            cand = d / name
            if cand.is_file():
                try:
                    data = json.loads(cand.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return _Config(data, cand.resolve().parent)
                except (OSError, ValueError):
                    return {}
                return {}
        if (d / ".git").exists() or (home is not None and d == home):
            break  # never climb out of the repository, nor above the user's home
    return {}


def _home():
    try:
        return Path.home().resolve()
    except (OSError, RuntimeError, KeyError):
        return None


def _world_writable(d):
    if os.name == "nt":
        return False  # no POSIX mode bits; Windows ACLs are not inspected
    try:
        return bool(os.stat(d).st_mode & 0o002)
    except OSError:
        return False


def state_dir(cfg=None):
    env_dir = os.environ.get("LANEPOST_JOURNAL_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    d = None
    if isinstance(cfg, dict):
        d = cfg.get("journal_dir")
        if not d and isinstance(cfg.get("journal"), dict):
            d = cfg["journal"].get("dir")
    if not d:
        return fact_cache.cache_root() / "journal"
    p = Path(d).expanduser()
    if not p.is_absolute():
        base = getattr(cfg, "config_dir", None)
        if base is None and isinstance(cfg, dict):
            base = cfg.get("_config_dir")
        if base is not None:
            return (Path(base) / p).resolve()
    return p


def safe(lane):
    s = re.sub(r"[^A-Za-z0-9._-]", "_", str(lane)).strip(".")
    if not s:
        raise ValueError("lane name is empty")
    return s[:120]


def lane_file(lane, root=None):
    return (root or state_dir()) / (safe(lane) + ".jsonl")


def now_iso(t=None):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() if t is None else t))


def parse_ts(s):
    """Epoch seconds from an ISO timestamp (supports Z, offsets, fractional seconds); None when unreadable."""
    if not s:
        return None
    try:
        raw = str(s).strip()
        if raw.endswith(("Z", "z")):
            raw = raw[:-1] + "+00:00"
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError):
        return None


def _strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, dict):
        for x in v.values():
            yield from _strings(x)
    elif isinstance(v, (list, tuple)):
        for x in v:
            yield from _strings(x)


def check_secrets(fields):
    kinds = sorted({k for s in _strings(fields) for k in fact_cache.secret_kinds(s)})
    if kinds:
        raise SecretRefused("value looks like a secret (" + ", ".join(kinds) + "); nothing written")


def redact(text):
    for kind, pat in fact_cache.SECRET_PATTERNS.items():
        text = pat.sub(f"[REDACTED:{kind}]", text)
    return text


def redact_deep(v):
    """redact() every string inside nested lists, tuples and dicts (keys included)."""
    if isinstance(v, str):
        return redact(v)
    if isinstance(v, dict):
        return {(redact(k) if isinstance(k, str) else k): redact_deep(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [redact_deep(x) for x in v]
    return v


_LOCK_BUSY = {errno.EACCES, errno.EDEADLK, getattr(errno, "EDEADLOCK", errno.EDEADLK)}


def _lock_fd(fd, sleep=time.sleep):
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_EX)
    elif msvcrt is not None:
        for attempt in range(LOCK_RETRIES):
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
                return
            except OSError as e:
                if e.errno not in _LOCK_BUSY or attempt == LOCK_RETRIES - 1:
                    raise
                sleep(min(2.0, 0.05 * 2 ** attempt))


def _unlock_fd(fd):
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    elif msvcrt is not None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def _anchor_artifacts(raws, tree, cwd=None):
    """Make relative artifact paths independent of the directory resume-pack later runs in.

    A path relative to the lane's tree stays relative (the tree anchors it). Anything else relative is
    pinned to an absolute path under the directory `step` ran in, so a pack printed from elsewhere checks
    the same file.
    """
    cwd = Path(cwd) if cwd else Path.cwd()
    out = []
    for raw in raws:
        p = Path(str(raw)).expanduser()
        if p.is_absolute():
            out.append(str(raw))
            continue
        if tree and ((Path(tree) / p).exists() or not (cwd / p).exists()):
            out.append(str(raw))
            continue
        out.append(str((cwd / p).resolve()))
    return out


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError(errno.EIO, "short write to the journal")
        view = view[n:]


def append(lane, ev, root=None, ts=None, **fields):
    """Append one event under an exclusive lock: safe with many writers, and never glued to a torn line."""
    fields = {k: v for k, v in fields.items() if v not in (None, [], "", {})}
    check_secrets([str(lane), fields])  # before anything touches the disk
    if ev == "step" and fields.get("artifacts") and "artifact_hashes" not in fields:
        tree = summarize(read(lane, root)).get("tree") if lane_file(lane, root).is_file() else None
        fields["artifacts"] = _anchor_artifacts(fields["artifacts"], tree)
        hashes = {}
        for raw in fields["artifacts"]:
            try:
                resolved = _resolve_artifact_path(raw, tree)
                if resolved.is_file():
                    digest = _sha256_file(resolved)
                    if digest:
                        hashes[raw] = digest
            except OSError:
                pass
        if hashes:
            fields["artifact_hashes"] = hashes
    rec = {"v": 1, "ts": ts or now_iso(), "ev": ev, "lane": str(lane), **fields}
    p = lane_file(lane, root)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
    fd = os.open(str(p), os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    locked = False
    try:
        _lock_fd(fd)
        locked = True
        if os.fstat(fd).st_size > 0:
            os.lseek(fd, -1, os.SEEK_END)
            last = os.read(fd, 1)
            os.lseek(fd, 0, os.SEEK_END)
            if last != b"\n":  # a writer died mid-line: end that line so this record parses on its own
                data = b"\n" + data
        _write_all(fd, data)
        os.fsync(fd)
    finally:
        if locked:
            try:
                _unlock_fd(fd)
            except OSError:
                pass
        os.close(fd)  # closing also releases POSIX flock
    return rec


def read(lane, root=None):
    out = []
    try:
        with open(lane_file(lane, root), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                try:
                    d = json.loads(line)
                except ValueError:
                    continue  # a torn line from a crash mid-write is skipped, never fatal
                if isinstance(d, dict) and d.get("ev"):
                    out.append(d)
    except OSError:
        pass
    return out


def lanes(root=None):
    root = root or state_dir()
    return sorted(p.stem for p in root.glob("*.jsonl")) if root.is_dir() else []


def summarize(events):
    """Fold a lane's events into its current picture."""
    s = {"lane": None, "epoch": 0, "state": "unknown", "steps": [], "notes": [], "trace": [], "inflight": None,
         "waiting": None, "last_error": None, "result": None, "next": None, "checks": [], "events": len(events)}
    for e in events:
        ev = e["ev"]
        s["lane"] = e.get("lane", s["lane"])
        s["last_ts"], s["last_ev"] = e.get("ts"), ev
        if e.get("next"):
            s["next"] = e["next"]
        if ev in ("start", "takeover"):
            s["epoch"] += 1
            for k in ("brief", "brief_file", "brief_sha", "node", "tool", "model", "tree", "transcript", "heavy",
                      "stale_min", "imported_from"):
                if e.get(k) is not None:
                    s[k] = e[k]
            s.setdefault("started", e.get("ts"))
            s["state"], s["waiting"] = "running", None
            if ev == "takeover":
                s["takeover_ts"] = e.get("ts")
        elif ev == "step":
            if e.get("status") == "begin":
                s["inflight"] = e
            else:
                s["steps"].append(e)
                s["inflight"] = None
            s["state"], s["waiting"] = "running", None
        elif ev == "wait":
            s["state"] = "waiting-owner" if e.get("kind") == "owner" else "waiting-gate"
            s["waiting"] = e
        elif ev == "note":
            {"trace": s["trace"], "check": s["checks"]}.get(e.get("kind"), s["notes"]).append(e)
        elif ev == "error":
            s["last_error"] = e
        elif ev == "done":
            s["state"], s["result"], s["inflight"], s["waiting"] = "done", e, None, None
        elif ev == "fail":
            s["state"], s["last_error"], s["waiting"] = "failed", e, None
    return s


def _age(ts, now=None):
    t = parse_ts(ts)
    if t is None:
        return "?"
    d = max(0, int((time.time() if now is None else now) - t))
    return f"{d}s" if d < 120 else f"{d // 60}m" if d < 7200 else f"{d // 3600}h" if d < 172800 else f"{d // 86400}d"


def _fmt_bytes(n):
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n / (1024 * 1024):.1f} MB"


def _resolve_artifact_path(path, tree=None):
    p = Path(path).expanduser()
    if not p.is_absolute() and tree:
        p = Path(tree) / p
    return p


def _sha256_file(path, max_bytes=None):
    """sha256 of a file, streamed; None when it is (or grows) larger than max_bytes (default 256 MB)."""
    limit = ARTIFACT_HASH_MAX if max_bytes is None else max_bytes
    h, seen = hashlib.sha256(), 0
    with open(path, "rb") as fh:
        if os.fstat(fh.fileno()).st_size > limit:
            return None
        for chunk in iter(lambda: fh.read(65536), b""):
            seen += len(chunk)
            if seen > limit:
                return None
            h.update(chunk)
    return h.hexdigest()


def _exists(path, tree):
    return _resolve_artifact_path(path, tree).exists()


def _git_root(path, tree):
    p = Path(path).expanduser()
    p = p if p.is_absolute() else (Path(tree) / p if tree else p.resolve())
    for d in p.parents:
        if (d / ".git").exists():
            return str(d)
    return None


def _commit_where(sha, roots):
    """'in <repo> on <branches>' for the first listed repository that holds the commit; None when none does."""
    for r in roots:
        try:
            if subprocess.run(["git", "-C", r, "cat-file", "-e", sha + "^{commit}"], capture_output=True, timeout=10).returncode:
                continue
            b = subprocess.run(["git", "-C", r, "branch", "-a", "--contains", sha, "--format=%(refname:short)"], capture_output=True, text=True, timeout=10)
            names = [x for x in b.stdout.split("\n") if x][:2]
            return f"in {r}" + (f" on {', '.join(names)}" if names else "")
        except (OSError, subprocess.SubprocessError):
            continue
    return None


def _check_artifact(raw_path, expected_sha, tree=None):
    p = _resolve_artifact_path(raw_path, tree)
    if not p.exists():
        return {"path": raw_path, "status": "MISSING", "expected_sha256": expected_sha, "actual_sha256": None}
    if expected_sha:
        if not p.is_file():
            return {"path": raw_path, "status": "CHANGED", "expected_sha256": expected_sha, "actual_sha256": None}
        try:
            actual_sha = _sha256_file(p)
        except OSError:
            return {"path": raw_path, "status": "CHANGED", "expected_sha256": expected_sha, "actual_sha256": None}
        # None: now past the hash cap, so it is not the file that was hashed at step time
        status = "OK" if actual_sha and actual_sha == expected_sha else "CHANGED"
        return {"path": raw_path, "status": status, "expected_sha256": expected_sha, "actual_sha256": actual_sha}
    return {"path": raw_path, "status": "EXISTS", "expected_sha256": None, "actual_sha256": None}


def _check_step_artifacts(steps, tree=None):
    all_checks = []
    per_step = []
    for idx, e in enumerate(steps, 1):
        hashes = e.get("artifact_hashes") if isinstance(e.get("artifact_hashes"), dict) else {}
        step_checks = []
        for a in e.get("artifacts") or []:
            chk = {"step": idx, **_check_artifact(a, hashes.get(a), tree)}
            all_checks.append(chk)
            step_checks.append(chk)
        per_step.append(step_checks)
    return all_checks, per_step


def resume_pack(lane, root=None, max_steps=40, brief_chars=12000, now=None, git=True):
    """(text, summary dict). The whole hand-over for a fresh agent."""
    events = read(lane, root)
    if not events:
        raise KeyError(lane)
    s = summarize(events)
    tree = s.get("tree")
    L = [f"RESUME PACK: lane {s['lane']} | journal {lane_file(lane, root)} | {s['events']} events | epoch {s['epoch']}"]
    how = {"running": "RUNNING (no terminal event recorded; verify worker presence)", "done": "DONE", "failed": "FAILED",
           "waiting-owner": "WAITING ON THE OWNER", "waiting-gate": "WAITING ON A GATE OR JOB"}.get(s["state"], s["state"])
    L.append(f"State: {how}; last event {s.get('last_ev')} at {s.get('last_ts')} ({_age(s.get('last_ts'), now)} ago)")
    L.append("Ran on: " + ", ".join(f"{k} {s[k]}" for k in ("node", "tool", "model", "tree") if s.get(k)) or "Ran on: unknown")
    if s.get("imported_from"):
        L.append(f"Source: imported from a transcript ({s['imported_from']}); steps are what the transcript proves, "
                 "not what the lane chose to record. Read the transcript only if this pack leaves a question open.")
    brief = s.get("brief") or ""
    L += ["", "== BRIEF (the original ask) =="]
    L.append(brief[:brief_chars] + (f"\n[brief cut at {brief_chars} of {len(brief)} characters; full text: "
                                    f"{s.get('brief_file') or 'the start event in the journal'}]" if len(brief) > brief_chars else ""))
    if s["notes"]:
        L += ["", "== LATER INSTRUCTIONS (they override the brief where they differ) =="]
        L += [f"- [{n.get('ts')}] {n.get('text', '')}" for n in s["notes"][-12:]]
    steps = s["steps"]
    artifact_checks, per_step_checks = _check_step_artifacts(steps, tree)
    s["artifact_checks"] = artifact_checks
    L += ["", f"== FINISHED STEPS ({len(steps)}; do not redo) =="]
    if len(steps) > max_steps:
        old = steps[:-max_steps]
        commits = [e["commit"] for e in old if e.get("commit")]
        L.append(f"(first {len(old)} steps folded" + (f"; their commits: {', '.join(commits)}" if commits else "") + ")")
    base = max(0, len(steps) - max_steps)
    missing = []
    changed = []
    roots = sorted({r for e in steps for a in e.get("artifacts") or [] for r in [_git_root(a, tree)] if r}
                   | ({_git_root(str(Path(tree) / "x"), None)} if tree else set()) - {None})
    for i, e in enumerate(steps[base:], base + 1):
        step_chks = per_step_checks[i - 1]
        arts = []
        for chk in step_chks:
            a, st = chk["path"], chk["status"]
            if st == "MISSING":
                arts.append(f"{a} (MISSING on this machine)")
                missing.append(a)
            elif st == "CHANGED":
                arts.append(f"{a} (CHANGED: sha256 mismatch)")
                changed.append(a)
            elif st == "OK":
                arts.append(f"{a} (OK)")
            else:
                arts.append(a)
        found = _commit_where(e["commit"], roots) if git and e.get("commit") and roots else None
        proof = (f"commit {found}" if found else "commit, NOT FOUND in the repositories listed under FIRST CHECKS" if git and roots else "commit") if e.get("commit") else "reported" if not arts else "file MISSING" if any(c["status"] == "MISSING" for c in step_chks) else "file CHANGED" if any(c["status"] == "CHANGED" for c in step_chks) else "file exists"
        L.append(f"{i}. [{proof}] [{e.get('ts')}] {e.get('what', '')}" + (f" | artifacts: {', '.join(arts)}" if arts else "")
                 + (f" | commit {e['commit']}" if e.get("commit") else "") + (f" | covers: {e['covers']}" if e.get("covers") else ""))
    if not steps:
        L.append("(none recorded)")
    else:
        L.append("Proof tags: [commit in <repo> on <branch>] found by git just now; [commit, NOT FOUND ...] look in other worktrees or nodes; "
                 "[commit] recorded, not looked up; [file exists] checked on this machine just now; [reported] only the lane's word.")
    covered = list(dict.fromkeys(e["covers"] for e in steps if e.get("covers")))
    L += ["", "== BRIEF ITEMS COVERED =="]
    L.append("; ".join(covered) if covered else "Not recorded: no step names the brief item it finishes. Map the steps to the brief's "
             "deliverables yourself before choosing what to do (a deliverable with no step and no commit is not done).")
    if s["checks"]:
        L += ["", "== TEST AND GATE RESULTS SEEN (latest last; a result proves only the command it came from) =="]
        L += [f"- [{c.get('ts')}] {c.get('text', '')}" for c in s["checks"][-6:]]
    L += ["", "== IN FLIGHT (uncertain: check whether it took effect; never redo blindly) =="]
    f = s["inflight"]
    L.append(f"[{f.get('ts')}] {f.get('what', '')}" if f else "(nothing was in flight)")
    if s["waiting"]:
        w = s["waiting"]
        L += ["", "== WAITING ==", f"[{w.get('ts')}] on {'the owner' if w.get('kind') == 'owner' else 'gate/job'}: {w.get('on', '')}"]
    L += ["", "== LAST ERROR =="]
    e = s["last_error"]
    L.append(f"[{e.get('ts')}] {e.get('why') or e.get('text') or ''}" if e else "(none recorded)")
    if s["trace"]:
        L += ["", "== LAST ACTIONS BEFORE THE STOP (oldest first) =="]
        L += [f"- {t.get('text', '')}" for t in s["trace"]]
    if s["result"]:
        L += ["", "== RESULT ==", s["result"].get("result", "")]
    L += ["", "== NEXT =="]
    if s["state"] != "done" and e and LIMIT_RE.search(str(e.get("why") or e.get("text") or "")):
        L.append("The stop was a model or plan limit, not a fault in the work. Any model may continue from this pack: use a different "
                 "model or tool now, or the same one after the reset the error names.")
    if s["state"] == "done":
        L.append("Nothing: the lane recorded done. Verify the result against the brief only if asked.")
    elif s["next"]:
        L.append(f"Recorded by the lane: {s['next']}")
    elif f:
        L.append(f"1. Find out whether the in-flight step took effect: \"{f.get('what', '')}\". 2. Then continue with the "
                 "first deliverable in the brief that no finished step covers.")
    else:
        L.append("Compare the brief's deliverables with the finished steps; do the first one that no step covers. "
                 "If every deliverable is covered, write the return the brief asks for and record done.")
    L += ["", "== FIRST CHECKS (before any edit) =="]
    for r in [x for x in roots if x != tree]:
        L.append(f"- git -C {r} status --short && git -C {r} log --oneline -5   (a repository the steps wrote into)")
    if tree:
        L.append(f"- git -C {tree} status --short && git -C {tree} log --oneline -5   (where the lane was started)")
    else:
        L.append("- the journal names no working tree: find it from the brief, then check its git status and log")
    if missing:
        L.append("- artifacts marked MISSING: confirm whether they live on another node or were never written")
    changed_all = [c for c in artifact_checks if c["status"] == "CHANGED"]
    if changed_all or changed:
        paths_txt = ", ".join(dict.fromkeys(c["path"] for c in changed_all))
        L.append(f"- WARNING: artifact(s) CHANGED since step completion ({paths_txt}): re-inspect before relying on them")
    env = "" if (root or state_dir()) == fact_cache.cache_root() / "journal" else f"LANEPOST_JOURNAL_DIR={root or state_dir()} "
    L.append(f"- take over with: {env}lanepost journal start {s['lane']} --tool <yours> --model <yours>   "
             "(records a takeover; then `step` after each finished item, `done --result-file F` at the end)")
    L.append("- anything this pack does not answer is UNKNOWN: check it, or ask one precise question; do not guess")
    t_path = s.get("transcript") or s.get("imported_from")
    if t_path:
        try:
            t_bytes = Path(t_path).stat().st_size
            idx = 3 if s.get("imported_from") else 2
            # Measure with a placeholder once, then substitute exact compressed size.
            probe_line = f"Transcript: {_fmt_bytes(t_bytes)} -> Resume pack: 000.0 KB"
            probe = "\n".join(L[:idx] + [probe_line] + L[idx:]) + "\n"
            p_bytes = len(probe.encode("utf-8"))
            ratio_str = f" ({t_bytes / max(1, p_bytes):.0f}x smaller)" if t_bytes >= 2 * max(1, p_bytes) else ""
            comp_line = f"Transcript: {_fmt_bytes(t_bytes)} -> Resume pack: {_fmt_bytes(p_bytes)}{ratio_str}"
            L.insert(idx, comp_line)
        except OSError:
            pass
    return "\n".join(L) + "\n", s


def _short_sha(sha):
    s = str(sha or "").strip()
    return s[:7] if len(s) > 12 else s


# a backslash matters only before ASCII punctuation (so C:\Users stays readable); brackets, parens and
# angle brackets are what links, autolinks and raw HTML are made of
_MD_SPECIAL = re.compile(r"(\\(?=[!-/:-@\[-`{-~]|$)|[\[\]()<>])")
_UNSAFE_SCHEME = re.compile(r"(?i)^\s*(?:javascript|data|vbscript)\s*:")
_URI_SCHEME = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]*):")


def _md(s, one_line=True):
    """Inert Markdown text: no link, autolink or raw HTML can be formed from it."""
    s = str(s if s is not None else "")
    if one_line:
        s = " ".join(s.split())
    return _MD_SPECIAL.sub(r"\\\1", s)


def _md_code(s):
    """A one-line code span; a backtick inside cannot close it early."""
    return "`" + " ".join(str(s if s is not None else "").split()).replace("`", "'") + "`"


def _md_link(label, target):
    """[label](target) for a local path; plain text when the target would be an unsafe or foreign URI."""
    t = str(target)
    m = _URI_SCHEME.match(t)
    if _UNSAFE_SCHEME.match(t) or (m and len(m.group(1)) > 1 and m.group(1).lower() not in ("file", "http", "https")):
        return _md(label)
    for ch, enc in ((" ", "%20"), ("(", "%28"), (")", "%29"), ("<", "%3C"), (">", "%3E")):
        t = t.replace(ch, enc)
    return f"[{_md(label)}]({t})"


def render_markdown_checkpoint(lane, summary, root=None):
    """Render a compact Markdown checkpoint from a lane summary dict. Recorded text is escaped, never markup."""
    s = summary or {}
    name = s.get("lane") or lane
    tree = s.get("tree")
    steps = s.get("steps") or []
    if "artifact_checks" in s:
        all_checks = list(s["artifact_checks"] or [])
        by_step = {}
        for chk in all_checks:
            by_step.setdefault(chk.get("step"), []).append(chk)
        per_step_checks = [by_step.get(idx, []) for idx in range(1, len(steps) + 1)]
    else:
        all_checks, per_step_checks = _check_step_artifacts(steps, tree)

    L = [f"# {_md(name)} checkpoint", ""]
    L.append(f"- **State:** {_md_code(s.get('state', 'unknown'))} (epoch {_md(s.get('epoch', 0))})")
    if s.get("last_ev") or s.get("last_ts"):
        L.append(f"- **Last event:** {_md_code(s.get('last_ev', '?'))} at {_md_code(s.get('last_ts', '?'))}")
    ctx = ", ".join(f"{k}={_md(s[k])}" for k in ("node", "tool", "model", "tree") if s.get(k))
    if ctx:
        L.append(f"- **Context:** {ctx}")
    L.append(f"- **Journal:** {_md_code(lane_file(name, root))}")

    changed = [c for c in all_checks if c.get("status") == "CHANGED"]
    if changed:
        items = []
        for c in changed:
            exp = (c.get("expected_sha256") or "")[:8]
            act = (c.get("actual_sha256") or "")[:8]
            suffix = f" ({exp} -> {act})" if exp and act else ""
            items.append(f"{_md_code(c['path'])}{_md(suffix)}")
        L += ["", f"> **WARNING — CHANGED artifacts:** {', '.join(items)}. Re-inspect before relying on them."]

    L += ["", "## Next action", ""]
    err = s.get("last_error")
    inflight = s.get("inflight")
    if s.get("state") != "done" and err and LIMIT_RE.search(str(err.get("why") or err.get("text") or "")):
        L.append("Model/plan limit stop; any model can resume from this checkpoint.")
    if s.get("state") == "done":
        L.append("Nothing: the lane recorded `done`. Verify the outcome against the brief only if asked.")
    elif s.get("next"):
        L.append(f"Recorded by the lane: {_md(s['next'])}")
    elif inflight:
        L.append(f"Verify whether the in-flight step took effect ({_md_code(inflight.get('what', ''))}), then continue with the next uncovered brief item.")
    else:
        L.append("Compare the brief against the finished steps and continue with the next uncovered deliverable.")

    L += ["", "## Waiting on", ""]
    w = s.get("waiting")
    if w:
        kind = "owner" if w.get("kind") == "owner" else "gate/job"
        L.append(f"- \\[{_md(w.get('ts', '?'))}\\] Waiting on **{kind}**: {_md(w.get('on', ''))}")
    else:
        L.append("(none)")

    L += ["", "## In progress", ""]
    if inflight:
        L.append(f"- \\[{_md(inflight.get('ts', '?'))}\\] {_md(inflight.get('what', ''))} *(uncertain — verify before redoing)*")
    else:
        L.append("(nothing in flight)")

    L += ["", "## Steps", ""]
    if not steps:
        L.append("(none recorded)")
    else:
        grouped = {}
        for idx, e in enumerate(steps, 1):
            group = e.get("covers") or "Uncovered"
            grouped.setdefault(group, []).append((idx, e, per_step_checks[idx - 1]))
        for group, entries in grouped.items():
            L.append(f"### {_md(group)}")
            L.append("")
            for idx, e, step_chks in entries:
                parts = [f"- [x] {_md_code(e.get('ts', '?'))} {_md(e.get('what', ''))}"]
                if e.get("commit"):
                    parts.append(f"commit {_md_code(_short_sha(e['commit']))}")
                if step_chks:
                    art_links = []
                    for chk in step_chks:
                        raw = chk["path"]
                        link = _md_link(raw, _resolve_artifact_path(raw, tree))
                        st = _md(chk["status"])
                        if st == "CHANGED":
                            exp = _md((chk.get("expected_sha256") or "")[:8])
                            act = _md((chk.get("actual_sha256") or "")[:8])
                            detail = f"CHANGED: {exp} -> {act}" if exp and act else "CHANGED"
                            art_links.append(f"{link} (**{detail}**)")
                        else:
                            art_links.append(f"{link} ({st})")
                    parts.append("artifacts: " + ", ".join(art_links))
                elif e.get("artifacts"):
                    art_links = [_md_link(a, _resolve_artifact_path(a, tree)) for a in e["artifacts"]]
                    parts.append("artifacts: " + ", ".join(art_links))
                L.append(" — ".join(parts))
            L.append("")
        if L[-1] == "":
            L.pop()

    L += ["", "## Last error", ""]
    if err:
        L.append(f"- \\[{_md(err.get('ts', '?'))}\\] {_md(err.get('why') or err.get('text') or '')}")
    else:
        L.append("(none recorded)")

    L += ["", "## Outcome", ""]
    res = s.get("result")
    if res and res.get("result"):
        L.append(_md(res["result"], one_line=False))  # multi-line block: line breaks kept, markup still inert
    else:
        L.append(f"State is {_md_code(s.get('state', 'unknown'))} (no final outcome recorded).")

    L += ["", "## Notes", ""]
    notes = s.get("notes") or []
    if notes:
        for n in notes[-12:]:
            L.append(f"- \\[{_md(n.get('ts', '?'))}\\] {_md(n.get('text', ''))}")
    else:
        L.append("(none recorded)")

    return "\n".join(L) + "\n"


def _write_atomic(path, content):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = None
    try:
        # NamedTemporaryFile: an unpredictable name, created O_EXCL with mode 0600 before any content is written
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(target.parent),
                                         prefix=f".{target.name}.", suffix=".tmp", delete=False) as tf:
            tmp_path = tf.name
            tf.write(content)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp_path, str(target))
    except BaseException:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


# ---- importer -------------------------------------------------------------------------------------------

def _text_blocks(content):
    if isinstance(content, str):
        return [content]
    return [x.get("text", "") for x in content or [] if isinstance(x, dict) and x.get("type") == "text"]


def _result_text(x):
    c = x.get("content")
    if isinstance(c, list):
        c = "\n".join(y.get("text", "") for y in c if isinstance(y, dict))
    return str(c or "")


def _one_line(s, n):
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _utc_z(raw):
    """An ISO-8601 timestamp (Z, +05:30, fractional seconds) as UTC 'YYYY-MM-DDTHH:MM:SSZ'; None if unreadable."""
    t = parse_ts(raw)
    if t is not None:
        return now_iso(t)
    return (str(raw)[:19] + "Z") if raw else None


def read_claude_code(path, stop_at_error=False):
    """Normalised events from a Claude Code JSONL transcript (main session or subagent file).

    Yields dicts: {"k": "user"|"said"|"call"|"result"|"error"|"end", "ts": ..., ...}. A reader for another
    tool's transcript only has to yield the same shapes.
    """
    last_ts = None
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if '"message"' not in line:
                continue
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if d.get("type") not in ("user", "assistant"):
                continue
            m = d.get("message") or {}
            ts = last_ts = _utc_z(d.get("timestamp")) or last_ts or ""
            meta = {"ts": ts, "cwd": d.get("cwd"), "agent": d.get("agentId"), "model": m.get("model")}
            if d.get("isApiErrorMessage") or d.get("apiError"):
                yield {"k": "error", **meta, "text": _one_line(" ".join(_text_blocks(m.get("content"))) or d.get("error") or "API error", 400),
                       "status": d.get("apiErrorStatus"), "type": d.get("apiErrorType") or d.get("error")}
                if stop_at_error:
                    return
                continue
            c = m.get("content")
            if m.get("role") == "user":
                if isinstance(c, list):
                    for x in c:
                        if isinstance(x, dict) and x.get("type") == "tool_result":
                            yield {"k": "result", **meta, "id": x.get("tool_use_id"), "text": _result_text(x), "is_error": bool(x.get("is_error"))}
                for t in _text_blocks(c):
                    if t.strip():
                        yield {"k": "user", **meta, "text": t}
            elif isinstance(c, list):
                for x in c:
                    if not isinstance(x, dict):
                        continue
                    if x.get("type") == "text" and x.get("text", "").strip():
                        yield {"k": "said", **meta, "text": x["text"], "final": m.get("stop_reason") == "end_turn"}
                    elif x.get("type") == "tool_use":
                        yield {"k": "call", **meta, "id": x.get("id"), "name": x.get("name", ""), "input": x.get("input") or {}}


def _call_label(name, inp):
    if name == "Bash":
        return "ran: " + _one_line(inp.get("description") or inp.get("command", ""), 140)
    if name in WRITE_TOOLS:
        return f"{name.lower()} {inp.get('file_path') or inp.get('notebook_path') or ''}"
    if name in AGENT_TOOLS:
        return f"dispatched sub-agent: {_one_line(inp.get('description', ''), 100)}"
    return f"{name} " + _one_line(json.dumps({k: v for k, v in inp.items() if isinstance(v, (str, int))})[:160], 160)


def _extract_codex_text(content):
    if isinstance(content, str):
        return [content]
    out = []
    for x in content or []:
        if isinstance(x, dict) and x.get("type") in ("text", "input_text", "output_text"):
            if x.get("text"):
                out.append(x["text"])
    return out


def _parse_json_obj(raw):
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            d = json.loads(raw)
            return d if isinstance(d, dict) else {}
        except ValueError:
            return {}
    return {}


def _normalize_codex_call(name, raw_args):
    args = _parse_json_obj(raw_args)
    if name in ("shell", "shell_command", "exec_command", "local_shell"):
        cmd = args.get("command") or args.get("cmd") or raw_args or ""
        if isinstance(cmd, list):
            if len(cmd) >= 3 and cmd[0] in ("bash", "sh", "zsh", "/bin/bash", "/bin/sh") and cmd[1] in ("-c", "-lc"):
                cmd = cmd[2]
            else:
                cmd = " ".join(str(x) for x in cmd)
        return "Bash", {"command": str(cmd), "description": str(args.get("description") or cmd)}
    if name in ("apply_patch", "edit_file", "replace", "write_file"):
        fp = args.get("file_path") or args.get("path") or ""
        if not fp and isinstance(raw_args, str):
            m = re.search(r"^\*\*\* (?:Update|Add) File:\s*(.+)$", raw_args, re.M)
            if m:
                fp = m.group(1).strip()
        mapped = "Write" if name == "write_file" or (name == "apply_patch" and "*** Add File:" in str(raw_args)) else "Edit"
        return mapped, {"file_path": fp}
    return name, args


def _codex_output_text_and_err(raw):
    obj = _parse_json_obj(raw)
    if obj:
        text = str(obj.get("output") if obj.get("output") is not None else raw)
        meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else {}
        exit_code = meta.get("exit_code")
        is_err = (exit_code is not None and exit_code != 0) or bool(obj.get("error"))
        return text, is_err
    text = str(raw or "")
    m = re.search(r"(?m)^Exit code:\s*(\d+)", text)
    is_err = bool(m and int(m.group(1)) != 0)
    return text, is_err


def read_codex(path, stop_at_error=False):
    """Normalised events from a Codex CLI rollout JSONL transcript."""
    last_ts = None
    cwd, agent, model = None, None, None
    last_user_text = None
    last_said_text = None
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                d = json.loads(line)
            except ValueError:
                continue
            if not isinstance(d, dict):
                continue
            ts = (d.get("timestamp") or last_ts or "")
            if ts:
                last_ts = ts
            dtype = d.get("type")
            p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
            if dtype == "session_meta":
                cwd = p.get("cwd") or cwd
                agent = p.get("id") or agent
                model = p.get("model") or p.get("model_provider") or model
                continue
            if dtype == "turn_context":
                cwd = p.get("cwd") or cwd
                model = p.get("model") or model
                continue
            meta = {"ts": ts, "cwd": cwd, "agent": agent, "model": model, "tool": "codex"}
            if dtype == "response_item":
                pt = p.get("type")
                if pt == "message":
                    text = "\n".join(_extract_codex_text(p.get("content"))).strip()
                    if not text:
                        continue
                    role = p.get("role")
                    if role == "user":
                        last_user_text = text
                        yield {"k": "user", **meta, "text": text}
                    elif role == "assistant":
                        last_said_text = text
                        yield {"k": "said", **meta, "text": text, "final": False}
                elif pt in ("function_call", "custom_tool_call"):
                    raw_args = p.get("arguments") if "arguments" in p else p.get("input")
                    name, inp = _normalize_codex_call(p.get("name", ""), raw_args)
                    yield {"k": "call", **meta, "id": p.get("call_id"), "name": name, "input": inp}
                elif pt in ("function_call_output", "custom_tool_call_output"):
                    text, is_err = _codex_output_text_and_err(p.get("output"))
                    yield {"k": "result", **meta, "id": p.get("call_id"), "text": text, "is_error": is_err}
            elif dtype == "event_msg":
                pt = p.get("type")
                if pt == "user_message":
                    msg = str(p.get("message") or "").strip()
                    if msg and msg != last_user_text:
                        last_user_text = msg
                        yield {"k": "user", **meta, "text": msg}
                elif pt == "task_complete":
                    msg = str(p.get("last_agent_message") or last_said_text or "completed").strip()
                    yield {"k": "said", **meta, "text": msg, "final": True}
                elif pt in ("error", "turn_aborted") or p.get("error"):
                    err_txt = p.get("message") or p.get("reason") or p.get("error") or pt or "error"
                    yield {"k": "error", **meta, "text": _one_line(err_txt, 400), "type": pt}
                    if stop_at_error:
                        return


def _gemini_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(x.get("text") or "") for x in content if isinstance(x, dict) and x.get("text"))
    return ""


def _gemini_tool_result(tc):
    disp = tc.get("resultDisplay")
    if isinstance(disp, str) and disp.strip():
        return disp
    res = tc.get("result")
    if isinstance(res, str):
        return res
    if isinstance(res, list):
        parts = []
        for item in res:
            if isinstance(item, dict):
                fr = item.get("functionResponse")
                if isinstance(fr, dict) and isinstance(fr.get("response"), dict):
                    resp = fr["response"]
                    parts.append(str(resp.get("output") or resp.get("error") or json.dumps(resp)))
                else:
                    parts.append(str(item.get("text") or json.dumps(item)))
            elif isinstance(item, str):
                parts.append(item)
        return "\n".join(parts)
    if isinstance(res, dict):
        return str(res.get("output") or res.get("error") or json.dumps(res))
    return ""


def _normalize_gemini_call(name, args):
    args = args if isinstance(args, dict) else {}
    if name in ("run_shell_command", "shell", "bash"):
        return "Bash", {"command": str(args.get("command") or ""), "description": str(args.get("description") or args.get("command") or "")}
    if name in ("write_file", "create_file"):
        return "Write", {"file_path": str(args.get("file_path") or args.get("path") or "")}
    if name in ("replace", "edit_file", "update_file"):
        return "Edit", {"file_path": str(args.get("file_path") or args.get("path") or "")}
    return name, args


def read_gemini(path, stop_at_error=False):
    """Normalised events from a Gemini CLI JSON session file."""
    text = Path(path).read_text(encoding="utf-8", errors="replace").strip()
    if not text:
        return
    try:
        data = json.loads(text)
    except ValueError:
        return
    if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
        return
    agent = data.get("sessionId")
    last_ts = data.get("startTime") or ""
    msgs = data["messages"]
    for i, m in enumerate(msgs):
        if not isinstance(m, dict):
            continue
        ts = m.get("timestamp") or last_ts or ""
        if ts:
            last_ts = ts
        meta = {"ts": ts, "agent": agent, "model": m.get("model"), "tool": "gemini"}
        mtype = m.get("type")
        if mtype == "user":
            t = _gemini_text(m.get("content")).strip()
            if t:
                yield {"k": "user", **meta, "text": t}
        elif mtype == "gemini":
            tcs = [tc for tc in (m.get("toolCalls") or []) if isinstance(tc, dict)]
            for idx, tc in enumerate(tcs):
                cid = tc.get("id") or f"tc-{i}-{idx}"
                cname, cinp = _normalize_gemini_call(tc.get("name", ""), tc.get("args"))
                yield {"k": "call", **meta, "id": cid, "name": cname, "input": cinp}
                status = tc.get("status")
                if tc.get("result") is not None or status in ("success", "error", "failed", "cancelled"):
                    is_err = status in ("error", "failed", "cancelled")
                    yield {"k": "result", **meta, "id": cid, "text": _gemini_tool_result(tc), "is_error": is_err}
            txt = _gemini_text(m.get("content")).strip()
            if txt:
                has_more = i + 1 < len(msgs)
                is_final = (not tcs) and (not has_more) and m.get("finishReason") in (None, "STOP")
                yield {"k": "said", **meta, "text": txt, "final": is_final}
        elif mtype == "error" or m.get("error"):
            err_txt = _gemini_text(m.get("content")) or str(m.get("error") or "error")
            yield {"k": "error", **meta, "text": _one_line(err_txt, 400), "type": m.get("type") or "error"}
            if stop_at_error:
                return


def detect_transcript_format(path):
    """Sniff transcript format: 'codex', 'gemini', or 'claude-code'."""
    p = Path(path)
    try:
        with open(p, encoding="utf-8", errors="replace") as fh:
            head = fh.read(32768).lstrip()
    except OSError:
        return "claude-code"
    for line in head.splitlines()[:30]:
        line = line.strip()
        if not line:
            continue
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if isinstance(d, dict):
            if d.get("type") in ("session_meta", "response_item", "event_msg", "turn_context") and "payload" in d:
                return "codex"
            if "message" in d and d.get("type") in ("user", "assistant"):
                return "claude-code"
    if head.startswith("{"):
        try:
            full = json.loads(p.read_text(encoding="utf-8", errors="replace"))
            if isinstance(full, dict) and isinstance(full.get("messages"), list):
                return "gemini"
        except (OSError, ValueError):
            pass
    return "gemini" if p.suffix.lower() == ".json" else "claude-code"


READERS = {
    "claude-code": read_claude_code,
    "codex": read_codex,
    "gemini": read_gemini,
}


def import_transcript(path, lane=None, root=None, stop_at_error=False, force=False, tail=8, reader=None, fmt="auto"):
    """Build a journal from a transcript. Returns (lane, counts)."""
    path = Path(path)
    resolved_fmt = detect_transcript_format(path) if fmt == "auto" else fmt
    if reader is None:
        if resolved_fmt not in READERS:
            raise ValueError(f"unknown transcript format: {resolved_fmt}")
        reader = READERS[resolved_fmt]
    default_tool = resolved_fmt if fmt != "auto" or reader is not read_claude_code else "claude-code"
    recs, pending, trace, first = [], {}, [], None
    n = {"steps": 0, "commands": 0, "notes": 0, "errors": 0}
    said_final = None

    def add(ev, ts, **f):
        f = {k: redact_deep(v) for k, v in f.items() if v not in (None, [], "")}
        recs.append({"v": 1, "ts": ts, "ev": ev, "lane": None, **f})

    for e in reader(path, stop_at_error):
        k = e["k"]
        if first is None:
            first = e
        if k == "user":
            t = e["text"]
            if t.lstrip().startswith(NOT_INSTRUCTIONS):
                continue
            if not any(r["ev"] == "start" for r in recs):
                add("start", e["ts"], brief=t[:BRIEF_MAX], brief_sha=hashlib.sha256(t.encode()).hexdigest()[:12],
                    tool=e.get("tool") or default_tool, tree=e.get("cwd"), model=e.get("model"),
                    transcript=str(path.resolve()), imported_from=str(path))
            elif not t.lstrip().startswith(NOT_INSTRUCTIONS):
                add("note", e["ts"], text=_one_line(t, TEXT_MAX))
                n["notes"] += 1
            said_final = None
        elif k == "said":
            trace.append(("said", e["ts"], "SAID: " + _one_line(e["text"], 500)))
            said_final = e if e.get("final") else None
            for r in recs:
                if r["ev"] == "start" and e.get("model") and e["model"] != "<synthetic>" and not r.get("model"):
                    r["model"] = e["model"]
        elif k == "call":
            pending[e["id"]] = e
            said_final = None
            # a turn that only called tools (and then crashed) still names the model that ran it
            for r in recs:
                if r["ev"] == "start" and e.get("model") and e["model"] != "<synthetic>" and not r.get("model"):
                    r["model"] = e["model"]
        elif k == "result":
            c = pending.pop(e["id"], None)
            if not c:
                continue
            name, inp, res = c["name"], c["input"], e["text"]
            label = _call_label(name, inp)
            commits = [(m.group(1), _one_line(m.group(2).strip(" .:"), 120)) for rx in COMMIT_RES for m in rx.finditer(res)] if name == "Bash" else []
            if name in WRITE_TOOLS and not e["is_error"]:
                add("step", e["ts"], what=label.split(" ")[0] + " " + Path(label.split(" ", 1)[1]).name, artifacts=[label.split(" ", 1)[1]])
                n["steps"] += 1
            elif commits:
                uniq = dict(commits)
                for i, (sha, subj) in enumerate(uniq.items(), 1):
                    many = f" (commit {i} of {len(uniq)} made by this one command)" if len(uniq) > 1 and not subj else ""
                    add("step", e["ts"], what="committed: " + (subj or label[5:]) + many, commit=sha)
                    n["steps"] += 1
            elif name in AGENT_TOOLS and not e["is_error"]:
                body = re.split(r"report follows:\s*", res, maxsplit=1)[-1].replace("```", " ")  # drop a hand-back preamble
                add("step", e["ts"], what=label + f" -> returned: {_one_line(body, 200)}")
                n["steps"] += 1
            elif name == "SendMessage" and not e["is_error"]:
                add("step", e["ts"], what=f"sent a message to {inp.get('to', '?')}: {_one_line(inp.get('summary') or inp.get('message') or '', 200)}")
                n["steps"] += 1
            elif name == "Bash" and not e["is_error"] and SIDE_EFFECT_VERBS.match(str(inp.get("description") or "")):
                add("step", e["ts"], what=label + "   (from its description; effect not proven)")
                n["steps"] += 1
            else:
                n["commands"] += 1
                if e["is_error"]:
                    add("error", e["ts"], text=f"{label} -> {_one_line(res, 300)}")
            if name == "Bash":
                found = TEST_RES.findall(res)
                if found:
                    add("note", e["ts"], kind="check", text=f"{label[5:]} -> {_one_line(found[-1], 120)}")
            trace.append(("did", e["ts"], f"DID: {label} -> {'ERROR ' if e['is_error'] else ''}{_one_line(res, 160)}"))
        elif k == "error":
            said_final = None
            add("error", e["ts"], text=" ".join(str(x) for x in (e.get("type"), e.get("status"), e.get("text")) if x))
            n["errors"] += 1
    if not any(r["ev"] == "start" for r in recs):
        raise ValueError(f"{path}: no user message found; not a transcript this reader understands")
    last_ts = recs[-1]["ts"]
    for kind, ts, text in trace[-tail:] if tail else []:
        add("note", ts, kind="trace", text=text)
    for c in pending.values():  # asked for, never answered: the step in flight
        add("step", c["ts"], status="begin", what=_call_label(c["name"], c["input"]))
    if said_final and not pending:
        add("done", said_final["ts"], result=said_final["text"][:RESULT_MAX])
    lane = lane or (first or {}).get("agent") or path.stem
    for r in recs:
        r["lane"] = lane
    recs.sort(key=lambda r: 0 if r["ev"] == "start" else 1)  # stable: start first, the rest in file order
    p = lane_file(lane, root)
    if p.exists() and not force:
        raise FileExistsError(f"{p} exists; use --force to replace an imported journal")
    _write_atomic(p, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))  # 0600 before any byte
    n["last_ts"] = last_ts
    return lane, n


def transcript_usage(path):
    """Token totals from a transcript (Claude Code, Codex CLI, or Gemini CLI). {} when absent."""
    fmt = detect_transcript_format(path)
    if fmt == "gemini":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return {}
        turns, out_tot, in_tot, peak = 0, 0, 0, 0
        for m in data.get("messages") or []:
            tok = m.get("tokens") if isinstance(m, dict) else None
            if not isinstance(tok, dict):
                continue
            turns += 1
            ctx = (tok.get("input", 0) or 0) + (tok.get("cached", 0) or 0)
            out = (tok.get("output", 0) or 0) + (tok.get("thoughts", 0) or 0)
            in_tot += ctx
            out_tot += out
            peak = max(peak, ctx)
        return {"turns": turns, "out": out_tot, "in": in_tot, "peak_ctx": peak} if turns else {}
    if fmt == "codex":
        turns, peak = 0, 0
        last_total = None
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if '"token_count"' not in line:
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        continue
                    p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
                    if p.get("type") != "token_count":
                        continue
                    info = p.get("info") if isinstance(p.get("info"), dict) else {}
                    last_u = info.get("last_token_usage") if isinstance(info.get("last_token_usage"), dict) else {}
                    tot_u = info.get("total_token_usage") if isinstance(info.get("total_token_usage"), dict) else {}
                    if last_u or tot_u:
                        turns += 1
                    if last_u:
                        ctx = (last_u.get("input_tokens", 0) or 0) + (last_u.get("cached_input_tokens", 0) or 0)
                        peak = max(peak, ctx)
                    if tot_u:
                        last_total = tot_u
        except OSError:
            return {}
        if not last_total and not turns:
            return {}
        u = last_total or {}
        in_tot = (u.get("input_tokens", 0) or 0) + (u.get("cached_input_tokens", 0) or 0)
        out_tot = (u.get("output_tokens", 0) or 0) + (u.get("reasoning_output_tokens", 0) or 0)
        return {"turns": turns, "out": out_tot, "in": in_tot, "peak_ctx": peak or in_tot}
    by = {}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"usage"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                m = d.get("message") or {}
                u = m.get("usage") if isinstance(m, dict) else None
                if not isinstance(u, dict):
                    continue
                ctx = u.get("input_tokens", 0) + u.get("cache_creation_input_tokens", 0) + u.get("cache_read_input_tokens", 0)
                out = u.get("output_tokens", 0)
                mid = m.get("id") or d.get("uuid")
                if mid not in by or out >= by[mid][1]:  # streamed lines repeat a message's usage
                    by[mid] = (ctx, out)
    except OSError:
        return {}
    if not by:
        return {}
    return {"turns": len(by), "out": sum(o for _, o in by.values()), "in": sum(c for c, _ in by.values()),
            "peak_ctx": max(c for c, _ in by.values())}


# ---- CLI ------------------------------------------------------------------------------------------------

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--config")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("start", allow_abbrev=False)
    p.add_argument("lane")
    p.add_argument("--brief-file", help="path to a file containing the lane brief")
    for flag in ("--node", "--tool", "--model", "--tree", "--transcript"):
        p.add_argument(flag)
    p.add_argument("--heavy", action="store_true")
    p.add_argument("--stale-min", type=float)
    p = sub.add_parser("step")
    p.add_argument("lane")
    p.add_argument("what")
    p.add_argument("--artifact", action="append", default=[])
    p.add_argument("--commit")
    p.add_argument("--covers")
    p.add_argument("--next")
    p.add_argument("--begin", action="store_true")
    p = sub.add_parser("wait")
    p.add_argument("lane")
    p.add_argument("on")
    p.add_argument("--owner", action="store_true")
    p.add_argument("--next")
    p = sub.add_parser("note")
    p.add_argument("lane")
    p.add_argument("text")
    p = sub.add_parser("fail")
    p.add_argument("lane")
    p.add_argument("text", nargs="?")
    p.add_argument("--error", "--why", dest="error_opt", help="reason the lane stopped or failed")
    p = sub.add_parser("done")
    p.add_argument("lane")
    p.add_argument("--result-file", required=True)
    p = sub.add_parser("resume-pack")
    p.add_argument("lane")
    p.add_argument("--json", action="store_true")
    p.add_argument("--md", action="store_true", help="render a Markdown checkpoint")
    p.add_argument("--out", help="write output atomically to PATH instead of stdout")
    p.add_argument("--max-steps", type=int, default=40)
    p.add_argument("--brief-chars", type=int, default=12000)
    p.add_argument("--no-git", action="store_true", help="do not look commits up in the repositories")
    p = sub.add_parser("import")
    p.add_argument("transcript")
    p.add_argument("--format", choices=("auto", "claude-code", "codex", "gemini"), default="auto")
    p.add_argument("--lane")
    p.add_argument("--stop-at-error", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--tail", type=int, default=8)
    p = sub.add_parser("heartbeat", help="record a worker signal for the current journal epoch")
    p.add_argument("lane")
    p.add_argument("--epoch", type=int, required=True)
    p = sub.add_parser("peer-check", help="show the last worker signal separately from durable progress")
    p.add_argument("lane")
    p = sub.add_parser("list")
    p.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    root = state_dir(load_config(a.config))
    try:
        if a.cmd == "start":
            prior = read(a.lane, root)
            if a.brief_file == "-":
                brief = sys.stdin.read()
                brief_file = None
            elif a.brief_file:
                brief = Path(a.brief_file).read_text(encoding="utf-8", errors="replace")
                brief_file = str(Path(a.brief_file).resolve())
            else:
                brief = None
                brief_file = None
            if not prior and brief is None:
                print("journal: the first start of a lane needs --brief-file", file=sys.stderr)
                return 2
            f = {"brief": brief[:BRIEF_MAX] if brief is not None else None, "brief_file": brief_file,
                 "brief_sha": hashlib.sha256(brief.encode()).hexdigest()[:12] if brief is not None else None,
                 "node": a.node or socket.gethostname().split(".")[0], "tool": a.tool, "model": a.model,
                 "tree": str(Path(a.tree).resolve()) if a.tree else None, "transcript": a.transcript,
                 "heavy": True if a.heavy else None, "stale_min": a.stale_min, "pid": os.getpid()}
            append(a.lane, "takeover" if prior else "start", root, **f)
            print(f"journal: {'takeover of' if prior else 'started'} {a.lane} (epoch {summarize(read(a.lane, root))['epoch']}) -> {lane_file(a.lane, root)}")
            return 0
        if a.cmd == "import":
            lane, n = import_transcript(a.transcript, a.lane, root, a.stop_at_error, a.force, a.tail, fmt=a.format)
            print(f"journal: imported {lane}: {n['steps']} steps, {n['commands']} other commands folded, {n['notes']} later "
                  f"instructions, {n['errors']} API errors -> {lane_file(lane, root)}")
            return 0
        if a.cmd == "list":
            rows = [summarize(read(x, root)) for x in lanes(root)]
            if a.json:
                print(json.dumps([{k: r.get(k) for k in ("lane", "state", "epoch", "node", "tool", "last_ts")} | {"steps": len(r["steps"])} for r in rows], indent=1))
            else:
                for r in rows:
                    print(f"{r['state']:<14}{r['lane']:<44}{len(r['steps']):>4} steps  {r.get('last_ts')}")
            return 0
        if not read(a.lane, root):
            print(f"journal: no journal for lane {a.lane} in {root}", file=sys.stderr)
            return 1
        if a.cmd in ("heartbeat", "peer-check"):
            summary = summarize(read(a.lane, root))
            epoch = summary["epoch"]
            signal = root / f"{safe(a.lane)}.epoch-{epoch}.signal"
            if a.cmd == "heartbeat":
                if a.epoch != epoch or summary["state"] != "running":
                    print("journal: signal requires the current running epoch", file=sys.stderr)
                    return 1
                # The filename binds the observation to its epoch even when takeover races touch.
                signal.touch(mode=0o600)
                return 0
            try:
                last_signal = now_iso(signal.stat().st_mtime)
            except FileNotFoundError:
                last_signal = None
            checkpoint = summary["steps"][-1] if summary["steps"] else {}
            print(json.dumps({"lane": a.lane, "epoch": epoch, "state": summary["state"],
                              "last_signal": last_signal, "last_checkpoint": checkpoint.get("what"),
                              "checkpoint_at": checkpoint.get("ts")}, indent=2))
            return 0
        if a.cmd == "step":
            append(a.lane, "step", root, what=a.what[:TEXT_MAX], artifacts=a.artifact, commit=a.commit, covers=a.covers, next=a.next,
                   status="begin" if a.begin else None)
        elif a.cmd == "wait":
            append(a.lane, "wait", root, on=a.on[:TEXT_MAX], kind="owner" if a.owner else "gate", next=a.next)
        elif a.cmd == "note":
            append(a.lane, "note", root, text=a.text[:TEXT_MAX])
        elif a.cmd == "fail":
            if a.error_opt is not None and a.text is not None:
                print("journal: give a positional reason or --error, not both", file=sys.stderr)
                return 2
            reason = a.error_opt if a.error_opt is not None else a.text
            if not reason:
                print("journal: fail requires a reason (positional or --error)", file=sys.stderr)
                return 2
            append(a.lane, "fail", root, why=reason[:TEXT_MAX])
        elif a.cmd == "done":
            if a.result_file == "-":
                res_text = sys.stdin.read()
                res_file = None
            else:
                res_text = Path(a.result_file).read_text(encoding="utf-8", errors="replace")
                res_file = str(Path(a.result_file).resolve())
            append(a.lane, "done", root, result=res_text[:RESULT_MAX], result_file=res_file)
        elif a.cmd == "resume-pack":
            if a.json and a.md:
                print("journal: choose --json or --md, not both", file=sys.stderr)
                return 2
            text, s = resume_pack(a.lane, root, a.max_steps, a.brief_chars, git=not a.no_git)
            if a.json:
                out_text = json.dumps(s, indent=1) + "\n"
            elif a.md:
                out_text = render_markdown_checkpoint(a.lane, s, root=root)
            else:
                out_text = text
            if a.out:
                _write_atomic(a.out, out_text)
                print(f"journal: wrote {a.out}")
            else:
                print(out_text, end="")
        return 0
    except SecretRefused as e:
        print(f"journal: REFUSED: {e}", file=sys.stderr)
        return 3
    except (OSError, ValueError) as e:
        print(f"journal: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
