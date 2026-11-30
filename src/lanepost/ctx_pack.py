#!/usr/bin/env python3
"""ctx_pack: the brief a lane reads at start instead of rediscovering it (stdlib only, project-neutral).

  ctx_pack.py --op "bug fix" [--op ...] [--unit NAME] [--card ID] [--paths P ...] [--repo DIR]
  ctx_pack.py --list-ops            operations found in the project's guide index
  ctx_pack.py --explain ...         why the cached pack is, or is not, valid

Prints a compact summary: the guides the operation requires with LINE RANGES of the
sections named (read those ranges, not the files), branch / worktree / base facts, the files in
scope, earlier findings that mention the unit, the commit trailer template, and node facts.

Cache: ~/.cache/lanepost/ctx/ (see fact_cache.py), keyed by the git tree hash, HEAD, the base tip, a digest
of uncommitted state, the hashes of the config and the guide index, and the arguments. Any of those
changing normally produces a different key. Only declared inputs are covered; large dirty files
use metadata and unusual Git filenames have limitations. Node facts are volatile: TTL only.

Per-project config (JSON), first found of: --config, .lanepost.json, lanepost.json:
  {"project": "name", "base": "main",
   "guides": {"index": "docs/index.md", "heading": "Operation.*Guides", "dir": "docs"},
   "operations": {"release": ["docs/RELEASE.md#3"]},
   "findings": {"paths": ["docs/receipts"], "max": 12},
   "trailers": ["Card: <id>", "Evidence-Level: <a|b|c|d>"],
   "scratch": {"root": "/big/disk/scratch"},
   "node": {"cmd": ["python3", "scripts/sweep.py"], "ttl": 120, "max_lines": 12}}
Every key is optional; with no config the pack still carries the git facts and the scope.
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

if __package__:
    from . import fact_cache
else:  # run as a script: POSIX puts its real directory first on sys.path; Windows (symlink) may not
    _here = str(Path(__file__).resolve().parent)
    if _here not in sys.path:
        sys.path.insert(0, _here)
    import fact_cache  # noqa: E402

CONFIG_NAMES = (".lanepost.json", "lanepost.json")
_HEAD = re.compile(r"^(#{1,4})\s+(.*\S)\s*$")
_NUM = re.compile(r"^(?:§\s*)?(\d+(?:\.\d+)*[a-z]?)(?=[).:\s]|$)")
_SECREF = re.compile(r"(?:§|\bsection\s+|#)\s*(\d+(?:\.\d+)*[a-z]?)", re.I)


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.stdout.rstrip("\n") if r.returncode == 0 else ""


def load_config(repo, explicit=None):
    for name in ([explicit] if explicit else CONFIG_NAMES):
        p = Path(name) if explicit else Path(repo) / name
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8")), p
            except ValueError as e:
                print(f"ctx_pack: ignoring unreadable config {p}: {e}", file=sys.stderr)
                return {}, p
    return {}, None


def headings(text):
    """[(level, title, start_line, end_line)] with 1-based inclusive ranges; fenced code is skipped."""
    lines, rows, fence = text.splitlines(), [], False
    for i, line in enumerate(lines, 1):
        if line.lstrip().startswith("```"):
            fence = not fence
        m = None if fence else _HEAD.match(line)
        if m:
            rows.append([len(m.group(1)), m.group(2), i, len(lines)])
    for i, row in enumerate(rows):
        for nxt in rows[i + 1:]:
            if nxt[0] <= row[0]:
                row[3] = nxt[2] - 1
                break
    return [tuple(r) for r in rows]


def outline(path, sections=(), max_rows=10):
    """Lines describing where to read in one guide: the named sections, else its top headings."""
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return [f"  MISSING {path}"]
    hs, total = headings(text), text.count("\n") + 1
    out = []
    for want in sections:
        hit = [h for h in hs if (_NUM.match(h[1]) or [None, None])[1] == want]
        if hit:
            h = min(hit, key=lambda x: x[0])
            out.append(f"  §{want} L{h[2]}-{h[3]}  {h[1][:70]}")
        else:
            out.append(f"  §{want} not found as a heading: grep -n '{want}' the file")
    if not sections:
        tops = [h for h in hs if h[0] <= 2 and not (h[2] <= 2 and h[3] >= total - 1)]
        if len(tops) > 4 * max_rows:  # a ledger, not a guide: an outline would not help
            out.append(f"  {total} lines, {len(tops)} sections: search it (grep -n), do not read it whole")
        else:
            out += [f"  L{h[2]}-{h[3]}  {h[1][:70]}" for h in tops[:max_rows]]
            if len(tops) > max_rows:
                out.append(f"  (+{len(tops) - max_rows} more sections; {total} lines in all)")
        if not tops:
            out.append(f"  L1-{total}  (no sections)")
    return out


def parse_operations(index_text, heading_re):
    """{operation: [(guide_token, [sections])]} from the markdown table under the matching heading."""
    hs = headings(index_text)
    lines = index_text.splitlines()
    span = next(((h[2], h[3]) for h in hs if re.search(heading_re, h[1], re.I)), None)
    ops = {}
    if not span:
        return ops
    for line in lines[span[0]:span[1]]:
        if not line.startswith("|") or re.match(r"^\|\s*[-:]+", line):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 2:
            continue
        name = re.sub(r"[*`]", "", cells[0]).strip()
        parts = re.split(r"`([^`]+)`", " | ".join(cells[1:]))
        guides = []
        for i in range(1, len(parts), 2):
            tok = parts[i]
            if re.search(r"\.md(#.*)?$", tok) and " " not in tok:
                frag = tok.partition("#")[2]
                secs = _SECREF.findall("#" + frag) if frag else []
                secs += _SECREF.findall(parts[i + 1] if i + 1 < len(parts) else "")
                guides.append((tok.partition("#")[0], list(dict.fromkeys(secs))[:6]))
        if name and guides and not name.lower().startswith("when you are"):
            ops[name] = guides
    return ops


def select_ops(ops, queries):
    """An exact name wins alone; otherwise the operations (at most 2) that contain every query word."""
    chosen = []
    for q in queries:
        exact = [n for n in ops if n.lower() == q.lower().strip()]
        if exact:
            chosen += exact
            continue
        words = [w for w in re.findall(r"[a-z0-9]+", q.lower()) if len(w) > 1]
        full = [n for n in ops if words and all(re.search(rf"\b{re.escape(w)}", n.lower()) for w in words)]
        chosen += sorted(full, key=len)[:2]
    return list(dict.fromkeys(chosen))


def resolve_guide(repo, guide_dir, token):
    for cand in (Path(repo) / token, Path(repo) / guide_dir / token):
        if cand.is_file():
            return cand
    return Path(repo) / guide_dir / token


def scope_files(repo, base, paths, cap=40):
    if paths:
        files = list(paths)
    else:
        files = git(repo, "diff", "--name-only", f"{base}...HEAD").splitlines() if base else []
        files += [l[3:].split(" -> ")[-1] for l in git(repo, "status", "--porcelain").splitlines()]
        files = list(dict.fromkeys(f for f in files if f))
    extra = len(files) - cap
    return files[:cap] + ([f"(+{extra} more: git diff --name-only {base}...HEAD)"] if extra > 0 else [])


def prior_findings(repo, terms, paths, cap=12):
    terms = [t for t in terms if t]
    if not terms or not paths:
        return []
    args = ["grep", "-n", "-I", "-i", "-F"]
    for t in terms:
        args += ["-e", t]
    sparse = git(repo, "config", "--get", "core.sparseCheckout") == "true"
    hits = git(repo, *args, *(["HEAD"] if sparse else []), "--", *paths).splitlines()
    per_file = {}
    for h in hits:
        if sparse:  # a sparse checkout lacks the files on disk: search the committed tree
            h = h.partition(":")[2]
        f, _, rest = h.partition(":")
        per_file.setdefault(f, []).append(rest.partition(":")[0])
    rows = [f"  {f}  lines {','.join(ls[:6])}{' ...' if len(ls) > 6 else ''}" for f, ls in list(per_file.items())[:cap]]
    if len(per_file) > cap:
        rows.append(f"  (+{len(per_file) - cap} more files)")
    return rows


def trailer_template(repo, cfg):
    if cfg.get("trailers"):
        return list(cfg["trailers"])
    keys = []
    for line in git(repo, "log", "-5", "--format=%(trailers:only,unfold)").splitlines():
        k = line.partition(":")[0].strip()
        if k and k not in keys:
            keys.append(k)
    return [f"{k}: <value>" for k in keys]


def build(repo, cfg, ops_q, unit, card, paths):
    repo = Path(git(repo, "rev-parse", "--show-toplevel") or repo)
    base = cfg.get("base") or "main"
    branch = git(repo, "branch", "--show-current") or "(detached)"
    mb = git(repo, "merge-base", base, "HEAD")
    counts = git(repo, "rev-list", "--left-right", "--count", f"{base}...HEAD").split()
    status = git(repo, "status", "--porcelain").splitlines()
    wts = git(repo, "worktree", "list", "--porcelain").count("worktree ")
    linked = git(repo, "rev-parse", "--git-dir") != git(repo, "rev-parse", "--git-common-dir")
    out = [f"CTX PACK  project={cfg.get('project') or repo.name}  unit={unit or '-'}  card={card or '-'}",
           "", "FACTS",
           f"  repo {repo}  ({'linked worktree' if linked else 'primary checkout'}; {wts} worktrees)",
           f"  branch {branch}  head {git(repo, 'rev-parse', '--short', 'HEAD')}  tree {git(repo, 'rev-parse', '--short', 'HEAD^{tree}')}",
           f"  base {base} {git(repo, 'rev-parse', '--short', base) or 'absent'}  merge-base {mb[:9] or '-'}"
           + (f"  behind {counts[0]} ahead {counts[1]}" if len(counts) == 2 else ""),
           f"  uncommitted {len(status)} paths" + (f" (first: {', '.join(s[3:] for s in status[:4])})" if status else "")]
    g = cfg.get("guides") or {}
    ops = {}
    if g.get("index"):
        idx = repo / g["index"]
        if idx.is_file():
            ops = parse_operations(idx.read_text(encoding="utf-8", errors="replace"), g.get("heading") or "operation")
    for name, refs in (cfg.get("operations") or {}).items():
        ops[name] = [(r.partition("#")[0], _SECREF.findall("#" + r.partition("#")[2]) if "#" in r else []) for r in refs]
    out += ["", "GUIDES (read only these line ranges: sed -n 'A,Bp' FILE)"]
    chosen = select_ops(ops, ops_q)
    if not ops_q:
        out.append("  no --op given; list them with --list-ops")
    elif not chosen:
        out.append(f"  no operation matches {ops_q}; list them with --list-ops")
    merged = {}
    for name in chosen:
        out.append(f"  operation: {name[:110]}")
        for tok, secs in ops[name]:
            merged.setdefault(tok, [])
            merged[tok] += [s for s in secs if s not in merged[tok]]
    for tok, secs in merged.items():
        p = resolve_guide(repo, g.get("dir") or ".", tok)
        if not p.is_file():
            out.append(f" {tok}  (not in this checkout; sparse? read it with: git show HEAD:<path>)")
            continue
        out.append(f" {p.relative_to(repo).as_posix()}")
        out += outline(p, secs)
    out += ["", "SCOPE FILES"] + ([f"  {f}" for f in scope_files(repo, base if mb else None, paths)] or ["  none"])
    f = cfg.get("findings") or {}
    rows = prior_findings(repo, [unit, card], f.get("paths") or [], f.get("max") or 12)
    out += ["", "PRIOR FINDINGS mentioning the unit or card (tracked files only)"] + (rows or ["  none found"])
    out += ["", "COMMIT TRAILERS (commit by path; never amend, never add -A)"] + [f"  {t}" for t in trailer_template(repo, cfg)]
    return "\n".join(out), ops


def scratch_facts(cfg):
    """Where heavy scratch goes, with free space read now (never cached)."""
    root = (cfg.get("scratch") or {}).get("root")
    if not root:
        return ""
    import shutil

    def free(p):
        try:
            return f"{shutil.disk_usage(p).free / 2 ** 30:.0f} GiB free"
        except OSError:
            return "not mounted"
    return (f"\n\nSCRATCH\n  heavy scratch (repo copies, build output, mutants): {root} ({free(root)}); boot disk {free('/')}"
            "\n  one copy, mutate in place, delete at the end; never one repository copy per mutant or per ref")


def node_facts(repo, cfg):
    n = cfg.get("node") or {}
    if not n.get("cmd"):
        return ""

    def run():
        r = subprocess.run(n["cmd"], cwd=str(repo), capture_output=True, text=True, timeout=n.get("timeout", 30))
        return "\n".join(("  " + l)[:160] for l in r.stdout.splitlines()[: n.get("max_lines", 12)])
    try:
        text, hit = fact_cache.memo("node", "facts", [f"str:{repo}", "str:" + " ".join(n["cmd"])], run, n.get("ttl", 120))
    except (OSError, subprocess.SubprocessError) as e:
        return f"\n\nNODE\n  unavailable: {e}"
    return f"\n\nNODE ({'cached, ' if hit else ''}TTL {n.get('ttl', 120)} s)\n{text}"


def cache_inputs(repo, cfg_path, cfg, args):
    base = cfg.get("base") or "main"
    branch = git(repo, "branch", "--show-current") or "DETACHED"
    inputs = [f"tree:{repo}", f"head:{repo}", f"dirty:{repo}",
              f"str:repo={Path(repo).resolve()}",
              f"str:branch={branch}",
              "str:base=" + git(repo, "rev-parse", base),
              "str:args=" + json.dumps([sorted(args.op), args.unit, args.card, sorted(args.paths or [])])]
    if cfg_path:
        inputs.append(f"file:{cfg_path}")
    idx = (cfg.get("guides") or {}).get("index")
    if idx:
        inputs.append(f"file:{Path(repo) / idx}")
    return inputs


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--op", action="append", default=[])
    ap.add_argument("--unit")
    ap.add_argument("--card")
    ap.add_argument("--paths", nargs="*")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--config")
    ap.add_argument("--list-ops", action="store_true")
    ap.add_argument("--explain", action="store_true")
    ap.add_argument("--no-cache", action="store_true")
    a = ap.parse_args(argv)
    repo = git(a.repo, "rev-parse", "--show-toplevel")
    if not repo:
        print(f"ctx_pack: not a git repository: {a.repo}", file=sys.stderr)
        return 2
    cfg, cfg_path = load_config(repo, a.config)
    if a.unit is None:
        a.unit = (git(repo, "branch", "--show-current") or "").split("/")[-1] or None
    if a.list_ops:
        _, ops = build(repo, cfg, [], None, None, [])
        print("\n".join(f"{i:3d}  {n[:120]}" for i, n in enumerate(ops, 1)) or "no operations found (set guides.index in the config)")
        return 0
    inputs = cache_inputs(repo, cfg_path, cfg, a)
    if a.explain:
        print(fact_cache.explain("ctx", "pack", inputs))
        return 0
    text = None if a.no_cache else fact_cache.get("ctx", "pack", inputs)
    hit = text is not None
    if not hit:
        text, _ = build(repo, cfg, a.op, a.unit, a.card, a.paths)
        if not a.no_cache:
            try:
                fact_cache.put("ctx", "pack", inputs, text)
            except fact_cache.SecretRefused as e:
                print(f"ctx_pack: not cached: {e}", file=sys.stderr)
    print(text + scratch_facts(cfg) + node_facts(repo, cfg))
    print(f"ctx_pack: cache {'HIT' if hit else 'MISS'} ({fact_cache.cache_root() / 'ctx'})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    for _s in (sys.stdout, sys.stderr):  # non-ASCII guide titles must not crash a cp1252 pipe on Windows
        if hasattr(_s, "reconfigure"):
            _s.reconfigure(errors="replace")
    sys.exit(main())
