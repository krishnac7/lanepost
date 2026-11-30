#!/usr/bin/env python3
"""setup_ide: print copy-paste IDE and coding-agent handoff snippets for lanepost (stdlib only)."""
import argparse
import json
import sys

HANDOFF_CORE = """\
When starting, checkpointing, or handing off work in this repository:
1. Check existing work first: `lanepost journal list` and `lanepost journal resume-pack <lane>`.
2. Start a lane with a brief (`lanepost journal start <lane> --brief-file - <<'EOF' ... EOF`), or take over an existing lane (`lanepost journal start <lane> --tool <tool> --model <model>`).
3. Record risky/side-effecting actions before running (`lanepost journal step <lane> "<action>" --begin`) and finished checkpoints with proof (`lanepost journal step <lane> "<what>" --commit <sha>`).
4. Finish cleanly (`lanepost journal done <lane> --result-file -` or `lanepost journal fail <lane> --error "<reason>"`).
5. Never copy secrets into journals or resume packs."""

IDES = {
    "claude-code": {
        "target": "CLAUDE.md (or .claude/settings.json skill install: npx skills add krishnac7/lanepost)",
        "snippet": "## Lanepost Handoff\n" + HANDOFF_CORE,
    },
    "codex": {
        "target": "AGENTS.md (plus Codex rollout import: lanepost journal import ~/.codex/sessions/.../rollout-*.jsonl --format codex)",
        "snippet": "## Lanepost Handoff\n" + HANDOFF_CORE,
    },
    "cursor": {
        "target": ".cursor/rules/lanepost.mdc",
        "snippet": "---\ndescription: Keep durable step journals and compact resume packs with lanepost\nalwaysApply: true\n---\n\n" + HANDOFF_CORE,
    },
    "windsurf": {
        "target": ".windsurfrules (or .windsurf/rules/lanepost.md)",
        "snippet": "# Lanepost Handoff\n" + HANDOFF_CORE,
    },
    "antigravity": {
        "target": "~/.gemini/antigravity/skills/lanepost/ (or AGENTS.md / session import: lanepost journal import ~/.gemini/tmp/<hash>/chats/session-*.json --format gemini)",
        "snippet": "## Lanepost Handoff\n" + HANDOFF_CORE,
    },
    "copilot": {
        "target": ".github/copilot-instructions.md",
        "snippet": "## Lanepost Handoff\n" + HANDOFF_CORE,
    },
}


def render_setup(ide):
    targets = list(IDES) if ide == "all" else [ide]
    blocks = []
    for name in targets:
        entry = IDES[name]
        blocks.append(f"=== {name} -> {entry['target']} ===\n{entry['snippet']}")
    return "\n\n".join(blocks) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--ide", choices=tuple(IDES) + ("all",), default="all",
                    help="IDE or agent target to print a handoff snippet for")
    ap.add_argument("--json", action="store_true", help="emit snippets as JSON")
    a = ap.parse_args(argv)
    if a.json:
        keys = list(IDES) if a.ide == "all" else [a.ide]
        print(json.dumps({k: IDES[k] for k in keys}, indent=2))
        return 0
    print(render_setup(a.ide), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
