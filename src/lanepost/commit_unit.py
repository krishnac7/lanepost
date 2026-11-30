#!/usr/bin/env python3
"""commit_unit: one command for the shared-tree commit ritual (stdlib only, project-neutral).

  commit_unit.py -m "type(scope): subject" --trailer "Card: X-1" --paths a.py docs/b.md [--apply]

Dry run by default: it validates and prints what would be committed. With --apply it commits ONLY the
named paths (`git add -N` for new files, then `git commit --only -- paths`), so files other lanes left
staged or dirty in the same tree are never swept in. It never amends, stashes, pushes or uses add -A.
A busy index (index.lock) is retried with backoff instead of costing the lane a turn per retry.

Message check: the project's own checker runs on the exact message before anything is committed
(config "commit": {"check": ["bash", "scripts/check_msg.sh", "{msgfile}", "{paths}"]}); without
that config the repository's commit-msg hook is used when present. Config also takes
"required_trailers": ["Card"] and "default_trailers": ["Lane: x"]. Config file: see ctx_pack.py.
Exit: 0 ok (dry run or committed) | 1 refused | 2 usage.
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

CONFIG_NAMES = (".lanepost.json", "lanepost.json")


def run(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")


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


def build_message(subject, body, trailers):
    parts = [subject.strip()]
    if body and body.strip():
        parts.append(body.strip())
    if trailers:
        parts.append("\n".join(t.strip() for t in trailers))
    return "\n\n".join(parts) + "\n"


def _porcelain(repo, paths=None):
    """[(XY, path, rename_source_or_None)] from `git status --porcelain -z` (root-relative, unquoted)."""
    cmd = ["git", "-C", str(repo), "-c", "core.quotePath=false", "status", "--porcelain", "-z",
           "--untracked-files=all"]
    if paths is not None:
        cmd += ["--", *paths]
    r = subprocess.run(cmd, capture_output=True)
    fields = os.fsdecode(r.stdout).split("\0") if r.returncode == 0 else []
    out, i = [], 0
    while i < len(fields):
        rec = fields[i]
        i += 1
        if len(rec) < 4:
            continue
        xy, path, src = rec[:2], rec[3:], None
        if "R" in xy or "C" in xy:  # -z: the source path is the next NUL-separated field
            src = fields[i] if i < len(fields) else None
            i += 1
        out.append((xy, path, src))
    return out


def _source_status(xy):
    """Status shown for the source of a rename: it is deleted on the side(s) that renamed it."""
    return "".join("D" if c == "R" else " " for c in xy)


def status_of(repo, paths):
    """{path: XY} for everything git would commit under the named paths.

    A rename whose destination is named also brings its source, so `commit --only` records the
    source's deletion instead of leaving it staged as a deletion and the commit as a copy."""
    entries = _porcelain(repo, paths)
    st = {}
    for xy, path, src in entries:
        st[path] = xy
        if src and "R" in xy:
            st.setdefault(src, _source_status(xy))
    # With a pathspec git detects renames only among the named paths, so a named destination
    # alone shows as added. Look up the whole tree's renames only when something was added.
    if any("A" in xy for xy in st.values()):
        for xy, path, src in _porcelain(repo):
            if src and "R" in xy and path in st:
                st.setdefault(src, _source_status(xy))
    return st


def validate(repo, cfg, subject, trailers, paths):
    errs = []
    top = Path(run(repo, "rev-parse", "--show-toplevel").stdout.strip() or repo).resolve()
    if not subject.strip():
        errs.append("empty subject")
    for p in paths:
        full = (Path(p) if os.path.isabs(p) else Path(repo) / p).resolve()
        if full == top:
            errs.append(f"{p}: the whole repository is not a unit; name the files")
        elif top not in full.parents:
            errs.append(f"{p}: outside the repository")
    st = status_of(repo, paths) if not errs else {}
    if not errs and not st:
        errs.append("nothing to commit under the named paths")
    keys = {t.partition(":")[0].strip().lower() for t in trailers}
    for need in (cfg.get("commit") or {}).get("required_trailers") or []:
        if need.lower() not in keys:
            errs.append(f"missing trailer: {need}")
    for t in trailers:
        if ":" not in t or not t.partition(":")[2].strip():
            errs.append(f"not a trailer (want 'Key: value'): {t}")
    return errs, st


def hook_command(hook, msgfile):
    """argv that runs a hook the way git does. Windows cannot exec a script, and X_OK is always true
    there, so a hook with a shebang runs under Git for Windows' sh; anything else is not runnable."""
    if os.name != "nt":
        return [str(hook), msgfile]
    try:
        with open(hook, "rb") as fh:
            shebang = fh.read(2) == b"#!"
    except OSError:
        return None
    sh = shutil.which("sh") or shutil.which("bash")
    if not (shebang and sh):
        return None
    return [sh, str(hook).replace("\\", "/"), str(msgfile).replace("\\", "/")]  # no WindowsPath: testable anywhere


def check_message(repo, cfg, msgfile, files):
    """(ok, output, what ran). The project's checker, else the commit-msg hook, else nothing."""
    check = (cfg.get("commit") or {}).get("check")
    if check:
        cmd = []
        for part in check:
            cmd += files if part == "{paths}" else [part.replace("{msgfile}", msgfile)]
    else:
        hooks = run(repo, "rev-parse", "--git-path", "hooks").stdout.strip()
        hook = Path(hooks if os.path.isabs(hooks) else Path(repo) / hooks) / "commit-msg"
        if not (hook.is_file() and os.access(hook, os.X_OK)):
            return True, "", "none (no checker configured, no commit-msg hook)"
        cmd = hook_command(hook, msgfile)
        if cmd is None:
            return True, "", "none (commit-msg hook is not runnable here: no shebang or no sh)"
    r = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.returncode == 0, (r.stdout + r.stderr).strip(), " ".join(cmd[:3])


def commit(repo, msgfile, paths, new_files, retries=6, sleep=time.sleep):
    """(returncode, output, attempts). Retries only when another process holds the index lock."""
    added, out = False, ""
    retries = max(1, int(retries))
    for attempt in range(1, retries + 1):
        r = None
        if new_files and not added:
            r = run(repo, "add", "-N", "--", *new_files)
            added = r.returncode == 0
        if added or not new_files:
            r = run(repo, "commit", "-F", msgfile, "--only", "--", *paths)
        out = (r.stdout + r.stderr).strip()
        if r.returncode == 0:
            return 0, out, attempt
        if "index.lock" not in out:
            break
        sleep(min(8.0, 0.5 * 2 ** (attempt - 1)))
    if added:  # leave no intent-to-add entries behind after a refused commit
        run(repo, "reset", "-q", "--", *new_files)
    return 1, out, attempt


def main(argv=None, sleep=time.sleep):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-m", "--message", required=True, help="subject line")
    ap.add_argument("--body", default="")
    ap.add_argument("--body-file")
    ap.add_argument("--trailer", action="append", default=[])
    ap.add_argument("--paths", nargs="+", required=True)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--config")
    ap.add_argument("--retries", type=int, default=6)
    a = ap.parse_args(argv)
    top = run(a.repo, "rev-parse", "--show-toplevel").stdout.strip()
    if not top:
        print(f"commit_unit: not a git repository: {a.repo}", file=sys.stderr)
        return 2
    cfg = load_config(top, a.config)
    if a.body_file:
        try:
            body = Path(a.body_file).read_text(encoding="utf-8")
        except OSError as e:
            print(f"commit_unit: cannot read --body-file {a.body_file}: {e}", file=sys.stderr)
            return 2
    else:
        body = a.body
    have = {t.partition(":")[0].strip().lower() for t in a.trailer}
    trailers = a.trailer + [t for t in (cfg.get("commit") or {}).get("default_trailers") or []
                            if t.partition(":")[0].strip().lower() not in have]
    errs, st = validate(a.repo, cfg, a.message, trailers, a.paths)
    msg = build_message(a.message, body, trailers)
    fd, msgfile = tempfile.mkstemp(suffix=".commitmsg")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:  # git reads UTF-8, LF
            fh.write(msg)
        files = sorted(st)
        ok, out, what = (True, "", "skipped") if errs else check_message(top, cfg, msgfile, files)
        if not ok:
            errs.append(f"message check failed ({what}):\n{out}")
        print(f"commit_unit: {len(files)} file(s) on {run(top, 'branch', '--show-current').stdout.strip() or 'detached HEAD'}")
        for f in files[:30]:
            print(f"  {st[f]} {f}")
        if len(files) > 30:
            print(f"  (+{len(files) - 30} more)")
        staged = [f for f in run(top, "diff", "--cached", "--name-only").stdout.splitlines() if f not in st]
        if staged:
            print(f"  note: {len(staged)} other staged path(s) stay staged and are NOT in this commit (first: {staged[0]})")
        print("  message check: " + (what if ok else "FAILED"))
        if errs:
            for e in errs:
                print(f"REFUSED: {e}", file=sys.stderr)
            return 1
        if not a.apply:
            print("--- message ---\n" + msg + "--- end ---\nDRY RUN ok. Re-run with --apply to commit.")
            return 0
        new = [f for f in files if st[f] == "??"]
        rc, out, attempts = commit(top, msgfile, files, new, a.retries, sleep)
        if rc != 0:
            print(f"REFUSED by git after {attempts} attempt(s):\n{out}", file=sys.stderr)
            return 1
        sha = run(top, "rev-parse", "--short", "HEAD").stdout.strip()
        print(f"COMMITTED {sha} ({len(files)} file(s), {attempts} attempt(s)). Undo: git revert {sha}")
        return 0
    finally:
        os.unlink(msgfile)


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # a non-ASCII filename must not crash a cp1252 pipe on Windows
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(errors="replace")
    sys.exit(main())
