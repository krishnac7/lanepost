#!/usr/bin/env python3
"""fact_cache: a tiny content-addressed store for derived facts (stdlib only, project-neutral).

A fact is valid for exactly the inputs it was derived from. The key is a digest of the declared
inputs, so a changed input is a different key: there is nothing to invalidate by hand.

Inputs (repeat --input):
  file:PATH          sha256 of the file's bytes (missing file = the word "absent")
  tree:REPO[:REV[:PATH]]  git tree hash of REV (default HEAD), optionally of PATH inside it
  dirty:REPO         digest of `git status --porcelain` plus the content hash of each listed file
                     (not a git repository = usage error, never a cache key)
  head:REPO          commit hash of HEAD
  str:TEXT           the text itself (an operation name, a flag)
Volatile facts (node load, queue state) have no hashable input: give --ttl SECONDS.

  fact_cache.py get NS NAME --input ...            prints the value, exit 0; miss = exit 1
  fact_cache.py put NS NAME --input ... [--ttl S]  value from stdin
  fact_cache.py run NS NAME --input ... [--ttl S] -- CMD...   memoise CMD's stdout (exit 0 only)
  fact_cache.py explain NS NAME --input ... [-- CMD...]   why get (or run with CMD) would hit or miss
  fact_cache.py stats | prune [--days 14]

Store: $LANEPOST_CACHE_DIR or ~/.cache/lanepost, one directory per namespace (<root>/<NS>/). Outside every repository, never committed.
Secrets: a value that looks like a credential is refused (exit 3) and never written.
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

SECRET_PATTERNS = {
    # a whole PEM private key block (any key type, ENCRYPTED too), through its END line or the end of the text
    "private-key": re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----(?:.*?-----END [A-Z0-9 ]*PRIVATE KEY-----|.*\Z)", re.S),
    "github-token": re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"),
    "provider-token": re.compile(r"(?<![A-Za-z0-9])sk-(?:proj-|ant-)?[A-Za-z0-9_-]{25,}"),
    "aws-access-key": re.compile(r"AKIA[A-Z0-9]{16}"),
    "google-api-key": re.compile(r"AIza[A-Za-z0-9_-]{30,}"),
    "slack-token": re.compile(r"xox[baprs]-[A-Za-z0-9-]{15,}"),
    "jwt": re.compile(r"eyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{12,}"),
    "bearer": re.compile(r"(?i)bearer\s+[A-Za-z0-9._-]{24,}"),
    # user:password@ in any scheme (https, postgres, redis, amqp, ssh, ...)
    "credential-url": re.compile(r"[\w+.-]+://[^:\s/@]+:[^@\s/]{6,}@"),
    "assignment": re.compile(r"""(?ix)(?:password|passwd|api[_-]?key|\w*token|\w*secret)\s*["']?\s*[:=]\s*["'][^"'\n]{8,}["']"""),
    # unquoted KEY=value (shell, .env, CLI flags): the key must END in the secret word, so token_count=... is not one;
    # $VAR, <placeholder>, {template} and [REDACTED:...] values are references, not secrets
    "env-assignment": re.compile(r"""(?i)(?<![A-Za-z0-9])[A-Za-z0-9_]*(?:password|passwd|api[_-]?key|token|secret(?:[_-]?key)?)"""
                                 r"""\s*=\s*(?!["'$<{\[])[^\s"'`]{8,}"""),
}
SECRET_PATHS = re.compile(r"(^|/)(\.env(\..*)?|secrets?|credentials?)(/|$)|\.(pem|p12|keystore|jks)$|"
                          r"service[-_]?account.*\.json$|(^|/)id_(rsa|ed25519)", re.I)


DIRTY_HASH_MAX = 2 * 1024 * 1024  # dirty files up to this size are hashed; larger ones use size and mtime
MARKER = ".fact_cache"  # only directories holding this file are listed or pruned


class SecretRefused(Exception):
    pass


def cache_root():
    return Path(os.environ.get("LANEPOST_CACHE_DIR") or Path.home() / ".cache" / "lanepost")


def secret_kinds(text):
    return [k for k, p in SECRET_PATTERNS.items() if p.search(text)]


def _git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return r.stdout.rstrip("\n") if r.returncode == 0 else "git-error:" + r.stderr.strip()[:80]


def _git_ok(repo, *args):
    """stdout of a git command that must succeed; ValueError (never a cache key) when it does not."""
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    except OSError as e:
        raise ValueError(f"git unavailable: {e}")
    if r.returncode != 0:
        msg = r.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ValueError(f"not a usable git repository: {repo} ({msg[0][:120] if msg else 'git failed'})")
    return r.stdout


def _sha(data):
    return hashlib.sha256(data if isinstance(data, bytes) else data.encode()).hexdigest()


def _sha_file(path, chunk=65536):
    """sha256 of a file's bytes, streamed in 64 KB chunks (never the whole file in memory)."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(chunk), b""):
            h.update(block)
    return h.hexdigest()


def _porcelain_paths(raw):
    """Paths from `git status --porcelain -z` output: (record, path) for each entry, both sides of a rename."""
    out, fields, i = [], raw.decode("utf-8", "surrogateescape").split("\0"), 0
    while i < len(fields):
        rec = fields[i]
        i += 1
        if len(rec) < 4:
            continue
        xy, path = rec[:2], rec[3:]
        out.append((rec, path))
        if "R" in xy or "C" in xy:  # the next field is the rename/copy source
            if i < len(fields) and fields[i]:
                out.append((xy + " " + fields[i], fields[i]))
            i += 1
    return out


def resolve_input(spec):
    """One declared input -> the string that goes into the key. Never returns file content."""
    kind, _, rest = spec.partition(":")
    if kind == "file":
        if SECRET_PATHS.search(rest):
            raise SecretRefused(f"input path looks like a secret store: {rest}")
        p = Path(rest)
        return _sha_file(p) if p.is_file() else "absent"
    if kind == "tree":
        drive = ""
        if re.match(r"[A-Za-z]:[\\/]", rest):  # C:\repo or C:/repo: the drive colon is not a separator
            drive, rest = rest[:2], rest[2:]
        repo, _, tail = rest.partition(":")
        repo = drive + repo
        rev, _, path = tail.partition(":")
        rev = rev or "HEAD"
        return _git(repo or ".", "rev-parse", f"{rev}:{path}" if path else f"{rev}^{{tree}}")
    if kind == "head":
        return _git(rest or ".", "rev-parse", "HEAD")
    if kind == "dirty":
        repo = Path(rest or ".")
        top = Path(_git_ok(repo, "rev-parse", "--show-toplevel").decode("utf-8", "surrogateescape").strip())
        raw = _git_ok(repo, "-c", "core.quotePath=false", "status", "--porcelain", "-z", "--untracked-files=all")
        parts = [raw.decode("utf-8", "surrogateescape")]
        for rec, rel in _porcelain_paths(raw):
            f = top / rel
            try:
                st = f.stat()
                if f.is_file() and st.st_size <= DIRTY_HASH_MAX:
                    parts.append(f"{rec}:{_sha_file(f)}")   # content: a rewrite to the same bytes is no change
                else:
                    parts.append(f"{rec}:{st.st_size}:{st.st_mtime_ns}")
            except OSError:
                parts.append(f"{rec}:gone")
        return _sha("\n".join(parts))
    if kind == "str":
        return rest
    raise ValueError(f"unknown input kind: {spec}")


def resolve(inputs):
    return {spec: resolve_input(spec) for spec in sorted(set(inputs))}


def digest(name, resolved):
    return _sha(json.dumps({"name": name, "inputs": resolved}, sort_keys=True))


def _path(ns, key):
    if ns in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.-]+", ns):
        raise ValueError(f"bad namespace: {ns}")
    return cache_root() / ns / key[:2] / f"{key}.json"


def _load(ns, name, inputs, resolved=None, action=None):
    if resolved is None:
        resolved = resolve(inputs)
    key = digest(name, resolved) if action is None else _sha(json.dumps(
        ["run-v1", name, resolved, action], sort_keys=True))
    p = _path(ns, key)
    rec = None
    if p.is_file():
        try:
            rec = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            rec = None
    if not _well_formed(rec):
        rec = None  # a truncated, hand-edited or foreign record ({} included) is a miss, never a KeyError
    return key, resolved, p, rec


def _well_formed(rec):
    if not isinstance(rec, dict) or "value" not in rec:
        return False
    created, ttl = rec.get("created_at"), rec.get("ttl")
    if isinstance(created, bool) or not isinstance(created, (int, float)):
        return False
    return ttl is None or (isinstance(ttl, (int, float)) and not isinstance(ttl, bool))


def _expired(rec, now=None):
    ttl = rec.get("ttl")
    return ttl is not None and (now or time.time()) - rec["created_at"] > ttl


def get(ns, name, inputs, now=None):
    """The stored value, or None on a miss (absent, unreadable or past its TTL)."""
    _, _, _, rec = _load(ns, name, inputs)
    if rec is None or _expired(rec, now):
        return None
    return rec["value"]


def put(ns, name, inputs, value, ttl=None, now=None):
    return _store(ns, name, _load(ns, name, inputs), value, ttl, now)


def _store(ns, name, snapshot, value, ttl=None, now=None):
    """Store `value` (any JSON value). Raises SecretRefused when it looks like a credential."""
    text = value if isinstance(value, str) else json.dumps(value)
    kinds = secret_kinds(text)
    if kinds:
        raise SecretRefused("value looks like a secret (" + ", ".join(kinds) + "); not cached")
    key, resolved, p, _ = snapshot
    p.parent.mkdir(parents=True, exist_ok=True)
    (cache_root() / ns / MARKER).touch()
    rec = {"name": name, "inputs": resolved, "created_at": now or time.time(), "ttl": ttl, "value": value}
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), suffix=".tmp")
    with os.fdopen(fd, "w") as fh:
        json.dump(rec, fh)
    os.replace(tmp, p)
    return key


def memo(ns, name, inputs, fn, ttl=None):
    """(value, hit). Calls fn() only on a miss. A refused secret is returned uncached."""
    snapshot = _load(ns, name, inputs)
    rec = snapshot[3]
    if rec is not None and not _expired(rec):
        return rec["value"], True
    v = fn()
    if snapshot[1] == resolve(inputs):
        try:
            _store(ns, name, snapshot, v, ttl)
        except SecretRefused:
            pass
    return v, False


def run_action(cmd, cwd=None):
    """The key part that names a memoised command (argv and directory, hashed: no plaintext kept)."""
    return _sha(json.dumps([cwd or os.getcwd(), list(cmd)]))


def explain(ns, name, inputs, now=None, cmd=None):
    """Why get (or, with cmd, `run ... -- CMD`) would hit or miss."""
    key, resolved, p, rec = _load(ns, name, inputs, action=run_action(cmd) if cmd else None)
    now = now or time.time()
    out = [f"fact {ns}/{name}" + ("  (run -- CMD)" if cmd else ""), f"key  {key[:16]}  ({p})"]
    for spec, val in resolved.items():
        out.append(f"  input {spec} -> {val[:16]}")
    if rec is None:
        out.append("MISS: no entry for these inputs (an input changed, or it was never stored)")
    else:
        age = now - rec["created_at"]
        if _expired(rec, now):
            out.append(f"MISS: entry is {age:.0f} s old, TTL {rec['ttl']} s")
        else:
            ttl = "no TTL (valid while the inputs are unchanged)" if rec.get("ttl") is None \
                else f"TTL {rec['ttl']} s, {rec['ttl'] - age:.0f} s left"
            out.append(f"HIT: every declared input digests to the stored key; age {age:.0f} s; {ttl}")
    return "\n".join(out)


def _namespaces():
    return sorted(p for p in cache_root().glob("*") if p.is_dir() and (p / MARKER).exists())


def stats():
    rows = []
    for ns in _namespaces():
        files = list(ns.rglob("*.json"))
        rows.append(f"{ns.name:<16} {len(files):6d} entries {sum(f.stat().st_size for f in files) / 1024:9.1f} KiB")
    return "\n".join(rows) or "empty"


def prune(days=14, now=None):
    cut, n = (now or time.time()) - days * 86400, 0
    for ns in _namespaces():
        for f in ns.rglob("*.json"):
            if f.stat().st_mtime < cut:
                f.unlink()
                n += 1
    return n


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("get", "put", "run", "explain"):
        s = sub.add_parser(c)
        s.add_argument("ns")
        s.add_argument("name")
        s.add_argument("--input", action="append", default=[])
        if c in ("put", "run"):
            s.add_argument("--ttl", type=float)
    sub.add_parser("stats")
    sub.add_parser("prune").add_argument("--days", type=float, default=14)
    argv = list(sys.argv[1:] if argv is None else argv)
    tail = []
    if "--" in argv:  # everything after the first -- is the command to memoise
        cut = argv.index("--")
        argv, tail = argv[:cut], argv[cut + 1:]
    a = ap.parse_args(argv)
    try:
        if a.cmd == "stats":
            print(stats())
        elif a.cmd == "prune":
            print(f"removed {prune(a.days)} entries")
        elif a.cmd == "explain":
            print(explain(a.ns, a.name, a.input, cmd=tail or None))
        elif a.cmd == "get":
            v = get(a.ns, a.name, a.input)
            if v is None:
                return 1
            sys.stdout.write(v if isinstance(v, str) else json.dumps(v))
        elif a.cmd == "put":
            put(a.ns, a.name, a.input, sys.stdin.read(), a.ttl)
        elif a.cmd == "run":
            cmd = tail
            if not cmd:
                ap.error("run needs a command after --")
            # Hash argv without storing its plaintext in metadata.
            action = run_action(cmd)
            resolved = resolve(a.input)
            snapshot = _load(a.ns, a.name, a.input, resolved, action)
            record = snapshot[3]
            if record is not None and not _expired(record):
                v = record["value"]
            else:
                r = subprocess.run(cmd, capture_output=True, text=True)
                if r.returncode != 0:
                    sys.stdout.write(r.stdout)
                    sys.stderr.write(r.stderr)
                    return r.returncode
                v = r.stdout
                if resolved == resolve(a.input):
                    try:
                        _store(a.ns, a.name, snapshot, v, a.ttl)
                        # Preserve get/explain for the last named value. Run never
                        # reads this command-independent record, including old caches.
                        named = _load(a.ns, a.name, a.input, resolved)
                        _store(a.ns, a.name, named, v, a.ttl)
                    except SecretRefused as e:
                        print(f"fact_cache: {e}", file=sys.stderr)
            sys.stdout.write(v)
    except SecretRefused as e:
        print(f"fact_cache: refused: {e}", file=sys.stderr)
        return 3
    except ValueError as e:
        print(f"fact_cache: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
