#!/usr/bin/env python3
"""review_pack: the brief a reviewer needs, assembled by a script (stdlib only, project-neutral).

  review_pack.py [--unit NAME] [--base main] [--head HEAD] [--since SHA] [--findings FILE ...]
  review_pack.py --unit NAME --mark-reviewed        record HEAD as reviewed (run after each round)

Round 1 prints the whole unit (merge-base..head). Later rounds are DIFF-ONLY: the range since the
last reviewed commit, the files that changed in it, and the findings still open with their class,
so the reviewer does not rediscover scope or re-read what was already reviewed.

Reviewed commits are remembered per repository and unit in $LANEPOST_CACHE_DIR/review/ (default
~/.cache/lanepost/review/). Findings are read from --findings files, else from tracked files under
config "findings": {"paths": [...]} that mention the unit. A finding line is one matching
"open_regex" and not "closed_regex"; "class_regex" pulls its class. Config file: see ctx_pack.py.
Read-only except --mark-reviewed. Exit 0; 2 on usage.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CONFIG_NAMES = (".lanepost.json", "lanepost.json")
OPEN_RE = r"🔴|🟡|\b(BLOCKER|IMPORTANT|Important|NIT|Nit|HIGH|MEDIUM|P[0-3])\b"
CLOSED_RE = r"(?i)✅|\b(fixed|resolved|closed|withdrawn|refuted|not a finding|no findings)\b"
CLASS_RE = r"(?i)\bclass[:=]?\s+`?([A-Za-z0-9_.-]+)|\b(D-?\d+[a-z]?)\b"


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.stdout.rstrip("\n") if r.returncode == 0 else ""


def load_config(repo, explicit=None):
    for name in ([explicit] if explicit else CONFIG_NAMES):
        p = Path(name) if explicit else Path(repo) / name
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except ValueError as e:
                print(f"{Path(__file__).stem}: ignoring unreadable config {p}: {e}", file=sys.stderr)
                return {}
    return {}


def state_path(repo, unit):
    root = Path(os.environ.get("LANEPOST_CACHE_DIR") or Path.home() / ".cache" / "lanepost") / "review"
    common = str(Path(git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve())
    return root / hashlib.sha256(common.encode()).hexdigest()[:12] / (re.sub(r"[^A-Za-z0-9_.-]", "_", unit) + ".json")


def load_state(repo, unit):
    p = state_path(repo, unit)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"reviewed": []}


def mark_reviewed(repo, unit, sha, now=None):
    st = load_state(repo, unit)
    if not st["reviewed"] or st["reviewed"][-1]["sha"] != sha:
        st["reviewed"].append({"sha": sha, "at": int(now or time.time())})
    p = state_path(repo, unit)
    p.parent.mkdir(parents=True, exist_ok=True)
    # Unpredictable temp name in the same directory, then an atomic rename over the state file.
    fh = tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(p.parent), prefix=p.name + ".",
                                     suffix=".tmp", delete=False)
    try:
        with fh:
            fh.write(json.dumps(st))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(fh.name, str(p))
    except BaseException:
        try:
            os.unlink(fh.name)
        except OSError:
            pass
        raise
    return len(st["reviewed"])


def open_findings(repo, files, cfg, cap=20):
    f = cfg.get("findings") or {}
    is_open = re.compile(f.get("open_regex") or OPEN_RE)
    closed = re.compile(f.get("closed_regex") or CLOSED_RE)
    klass = re.compile(f.get("class_regex") or CLASS_RE)
    rows = []
    for name in files:
        p = Path(name) if os.path.isabs(name) else Path(repo) / name
        try:
            lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for i, line in enumerate(lines, 1):
            if is_open.search(line) and not closed.search(line) and len(line.strip()) > 12:
                m = klass.search(line)
                c = next((g for g in m.groups() if g), "") if m else ""
                rows.append(f"  {name}:{i}  [{c or 'class not named'}]  {line.strip()[:150]}")
    extra = len(rows) - cap
    return rows[:cap] + ([f"  (+{extra} more)"] if extra > 0 else [])


def findings_files(repo, unit, cfg, explicit):
    if explicit:
        return list(explicit)
    paths = (cfg.get("findings") or {}).get("paths") or []
    if not paths or not unit:
        return []
    return git(repo, "grep", "-l", "-I", "-F", "-e", unit, "--", *paths).splitlines()[:15]


def build(repo, cfg, unit, base, head, since, findings, max_files=40):
    head_sha = git(repo, "rev-parse", head)
    mb = git(repo, "merge-base", base, head)
    st = load_state(repo, unit)
    since = since or (st["reviewed"][-1]["sha"] if st["reviewed"] else None)
    rnd = len(st["reviewed"]) + 1
    out = [f"REVIEW PACK  unit={unit}  round={rnd}  head={head_sha[:9]}  base={base} {git(repo, 'rev-parse', '--short', base)}"]
    if since and git(repo, "rev-parse", since) == head_sha:
        return "\n".join(out + ["NOTHING NEW: head is the last reviewed commit; no review is needed."])
    if since:
        start = git(repo, "rev-parse", since)
        out.append(f"scope: DIFF-ONLY since last reviewed {start[:9]} (do not re-review earlier commits)")
        if subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", start, head_sha]).returncode != 0:
            out.append(f"  history was rewritten since then: compare with  git range-diff {base} {start[:9]} {head_sha[:9]}")
            log_range = f"{mb}..{head_sha}"
        else:
            log_range = f"{start}..{head_sha}"
    else:
        start = mb
        out.append(f"scope: FIRST REVIEW, whole unit since merge-base {mb[:9]}")
        log_range = f"{mb}..{head_sha}"
    commits = git(repo, "log", "--format=%h %s", log_range).splitlines()
    out.append(f"commits ({len(commits)}):")
    out += [f"  {c[:110]}" for c in commits[:15]] + ([f"  (+{len(commits) - 15} more)"] if len(commits) > 15 else [])
    stat = [l.split("\t") for l in git(repo, "diff", "--numstat", start, head_sha).splitlines()]
    add = sum(int(s[0]) for s in stat if s[0].isdigit())
    rem = sum(int(s[1]) for s in stat if s[1].isdigit())
    out.append(f"files ({len(stat)}, +{add} -{rem}):")
    out += [f"  +{s[0]:<5}-{s[1]:<5}{s[2]}" for s in stat[:max_files]]
    if len(stat) > max_files:
        out.append(f"  (+{len(stat) - max_files} more: git diff --stat {start[:9]} {head_sha[:9]})")
    files = findings_files(repo, unit, cfg, findings)
    rows = open_findings(repo, files, cfg)
    out.append(f"open findings (from {len(files)} file(s)):")
    out += rows or ["  none recorded"]
    out += ["read the change with:", f"  git -C {repo} diff {start[:9]} {head_sha[:9]}",
            f"after the round:  lanepost review-pack --unit {unit} --mark-reviewed"]
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--unit")
    ap.add_argument("--base")
    ap.add_argument("--head", default="HEAD")
    ap.add_argument("--since")
    ap.add_argument("--findings", nargs="*")
    ap.add_argument("--mark-reviewed", action="store_true")
    ap.add_argument("--config")
    a = ap.parse_args(argv)
    repo = git(a.repo, "rev-parse", "--show-toplevel")
    if not repo:
        print(f"review_pack: not a git repository: {a.repo}", file=sys.stderr)
        return 2
    cfg = load_config(repo, a.config)
    unit = a.unit or (git(repo, "branch", "--show-current") or "").split("/")[-1]
    if not unit:
        print("review_pack: give --unit (detached HEAD)", file=sys.stderr)
        return 2
    if a.mark_reviewed:
        sha = git(repo, "rev-parse", a.head)
        n = mark_reviewed(repo, unit, sha)
        print(f"review_pack: {unit} round {n} reviewed at {sha[:9]}")
        return 0
    print(build(repo, cfg, unit, a.base or cfg.get("base") or "main", a.head, a.since, a.findings))
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # a finding's emoji must not crash a cp1252 pipe on Windows
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(errors="replace")
    sys.exit(main())
