---
name: lanepost
description: Write, check, and resume a Lanepost step journal across coding agents and IDEs, compile compact resume packs, wait on background runs without polling, and manage local command fact caching. Use when starting, handing off, or recovering an interrupted coding-agent lane.
---

# Resume or record a Lanepost lane

`lanepost` is a Python CLI using the standard library only at runtime (`lanepost` /
`python3 -m lanepost.cli`) that keeps a file-locked append-only journal outside
your git repository.

## Resuming an existing lane

1. Run `lanepost journal resume-pack <lane>` (or `--json` for structured output).
2. Read the brief, epoch, finished steps (with commits/proof tags), any
   in-flight step, last error, and `NEXT`.
3. Verify changed files, commit SHAs, or artifacts in the repo before accepting a
   reported step.
4. Check whether an in-flight action took effect before retrying it: never redo
   a finished step blindly.
5. Check peer presence vs durable progress with `lanepost journal peer-check <lane>`.
   A heartbeat records transient activity only; it does not grant a lock or mark
   work complete.
6. Record takeover by running `lanepost journal start <lane> --tool <yours> --model <yours>`,
   then log finished steps as you work.

## Recording a new lane

1. Run `lanepost ctx --op "<operation>"` once to load branch, scope, guides,
   findings, and required commit trailers (if `.lanepost.json` is configured).
2. Write a short brief with the intended outcome and start the lane:
   `lanepost journal start <lane> --brief-file brief.md`
3. Mark in-flight intent before risky/long steps:
   `lanepost journal step <lane> "<action>" --begin`
4. Record completed steps with proof:
   `lanepost journal step <lane> "<what finished>" --commit <sha>`
5. Wait on background jobs with one blocking call instead of polling loops:
   `lanepost wait --file <log> --pattern '<done line>'` (exit `0` matched, `1` failed, `75` timed out).
6. Finish with `lanepost journal done <lane> --result-file result.txt` (`--result-file -` reads stdin) or record a failure with `lanepost journal fail <lane> --error "<reason>"` (also accepts `--why` or a positional reason).

## Importing a stopped session (Claude Code, Codex CLI, Gemini CLI)

```sh
lanepost journal import ~/.claude/projects/<project>/<session>.jsonl --lane <lane>
lanepost journal import ~/.codex/sessions/.../rollout-*.jsonl --format codex --lane <lane>
lanepost journal import ~/.gemini/tmp/<hash>/chats/session-*.json --format gemini --lane <lane>
lanepost journal resume-pack <lane>
```

## Print IDE handoff setup snippets

```sh
lanepost setup --ide all   # or claude-code | codex | cursor | windsurf | antigravity | copilot
```

## Safety and honesty rules

- Never place credentials, tokens, or private secrets in briefs, steps, or
  shared resume packs (`journal` and `fact` enforce heuristic secret refusal,
  and `import` redacts common patterns, but journals remain local private files).
- When only a sanitized resume pack is provided in chat, distinguish
  independently evidenced work from reported-only work and uncertain in-flight
  operations.
- `lanepost commit -m ... --paths ...` is dry-run by default; pass `--apply`
  only with explicit paths (never `.`).
