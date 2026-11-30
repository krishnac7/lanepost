#!/usr/bin/env python3
"""lanepost: one command for the lane tools (stdlib only, project-neutral).

    lanepost ctx --op "<operation>"          the brief a lane reads first (cached by repository state)
    lanepost fact get|put|run|stats|prune    the fact cache behind it
    lanepost commit -m ... --paths ...       one command for the commit ritual
    lanepost review-pack --unit ...          what a reviewer needs, and only what changed since the last review
    lanepost wait --file F --pattern P       one blocking call instead of a polling loop
    lanepost journal start|step|wait|done|resume-pack|list    the lane's durable step journal
    lanepost console                         every lane on one screen, what waits on a person first
    lanepost setup --ide <name|all>          print copy-paste IDE handoff configuration snippets
    lanepost where                           where the tools, the project config and the cache are
    lanepost init                            write a starter .lanepost.json at the repository root
    lanepost --version                       print the installed lanepost version

Works from any directory and through symbolic links: the tools are found next to this file's real
path. The project config is the first of `.lanepost.json`, `lanepost.json` at the repository root
(found from the current directory); every key is optional and every tool runs without one. `lanepost <tool> --help` shows the tool's own options.
"""
import importlib
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(os.path.realpath(__file__)).parent

TOOLS = {"ctx": "ctx_pack", "fact": "fact_cache", "commit": "commit_unit", "review-pack": "review_pack", "wait": "wait_for", "journal": "journal", "console": "console", "setup": "setup_ide"}
ALIASES = {"review": "review-pack", "context": "ctx", "cache": "fact"}
CONFIG_NAMES = (".lanepost.json", "lanepost.json")
# tools whose loader looks in the current directory, not the repository root: hand them the path
CWD_CONFIG_TOOLS = {"journal", "console"}
STARTER = {
    "base": "main",
    "operations": {"lane start": [], "commit": [], "review": []},
    "trailers": [],
    "commit": {"required_trailers": []},
}


def repo_root(start="."):
    r = subprocess.run(["git", "-C", str(start), "rev-parse", "--show-toplevel"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def find_config(root):
    if root:
        for name in CONFIG_NAMES:
            p = root / name
            if p.is_file():
                return p
    return None


def cache_root():
    return Path(os.environ.get("LANEPOST_CACHE_DIR") or Path.home() / ".cache" / "lanepost")


def where():
    root = repo_root()
    cfg = find_config(root)
    print(f"tools:   {HERE}")
    print(f"repo:    {root or 'not inside a git repository'}")
    print(f"config:  {cfg or 'none (defaults; `lanepost init` writes a starter .lanepost.json)'}")
    print(f"cache:   {cache_root()}")
    return 0


def init():
    root = repo_root()
    if not root:
        print("lanepost init: not inside a git repository", file=sys.stderr)
        return 2
    existing = find_config(root)
    if existing:
        print(f"lanepost init: config already present, left alone: {existing}", file=sys.stderr)
        return 1
    target = root / ".lanepost.json"
    target.write_text(json.dumps(dict(STARTER, project=root.name), indent=2) + "\n", encoding="utf-8")
    print(target)
    return 0


def _version():
    try:
        from importlib.metadata import PackageNotFoundError, version
        return version("lanepost")
    except Exception:
        pass
    init_file = HERE / "__init__.py"
    if init_file.is_file():
        for line in init_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("__version__"):
                return line.split("=", 1)[1].strip().strip("\"'")
    return "0.1.0"


def main(argv=None):
    if argv is None:  # the real command line: a non-ASCII line must not crash a cp1252 pipe on Windows
        for s in (sys.stdout, sys.stderr):
            if hasattr(s, "reconfigure"):
                s.reconfigure(errors="replace")
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__.strip())
        return 0
    if argv[0] in ("-V", "--version", "version"):
        print(f"lanepost {_version()}")
        return 0
    name = ALIASES.get(argv[0], argv[0])
    rest = argv[1:]
    if name == "where":
        return where()
    if name == "init":
        return init()
    if name not in TOOLS:
        print(f"lanepost: unknown command '{argv[0]}'. Commands: {', '.join(sorted(TOOLS))}, where, init", file=sys.stderr)
        return 2
    if name in CWD_CONFIG_TOOLS and "--config" not in rest and not any(a.startswith("--config=") for a in rest):
        cfg = find_config(repo_root())
        if cfg:
            rest = ["--config", str(cfg)] + rest
    # inside the package: relative import, sys.path untouched. As a script (python cli.py, or a symlink to
    # it) POSIX puts this file's real directory first on sys.path, but Windows does not resolve the symlink.
    if __package__:
        mod = importlib.import_module("." + TOOLS[name], __package__)
    else:
        if str(HERE) not in sys.path:
            sys.path.insert(0, str(HERE))
        mod = importlib.import_module(TOOLS[name])
    sys.argv = [f"lanepost {name}"] + rest
    return mod.main(rest)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BrokenPipeError:
        sys.exit(0)
