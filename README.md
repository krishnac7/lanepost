# lanepost

Continue interrupted work across IDEs.

> **Live demo:** [Interactive console demo](https://lanepost.krishnac7.com/demo/) · **Docs & LLM index:** [Lanepost Pages](https://lanepost.krishnac7.com/) · [`llms.txt`](llms.txt)

A step journal, resume packs and a console for work you hand to coding agents. Python standard library
only at runtime: no server, no database, no runtime dependencies.

Status: 0.1.0 release. Read "Limits" before you rely on it.

## Quick start (10 seconds)

1. **Try in browser (zero install):** [Interactive console & handoff demo](https://lanepost.krishnac7.com/demo/)
2. **Give it to your coding agent (1 line):**
   ```bash
   npx skills add krishnac7/lanepost
   ```
   Or tell your agent: `"Read https://lanepost.krishnac7.com/llms-full.txt and set up lanepost for this repo."`
3. **Install the CLI (`v0.1.0`):**
   ```bash
   python3 -m pip install "git+https://github.com/krishnac7/lanepost.git@v0.1.0"
   ```

![Lanepost static lane console sorting waiting-on-you, gates, running jobs, and done lanes](https://raw.githubusercontent.com/krishnac7/lanepost/main/docs/assets/showcase/01-lane-console.png)

<details>
<summary>More feature previews: compact resume pack handoff, running-job peer-check &amp; stdlib-only CLI flow</summary>

![Contrast between a multi-megabyte raw transcript and a compact Lanepost resume pack](https://raw.githubusercontent.com/krishnac7/lanepost/main/docs/assets/showcase/02-resume-pack-handoff.png)

![Peer presence vs durable checkpoint check and blocking wait command](https://raw.githubusercontent.com/krishnac7/lanepost/main/docs/assets/showcase/03-running-job-peer-check.png)

![Python standard-library journal lifecycle, content-addressed fact cache, and safe commit workflow](https://raw.githubusercontent.com/krishnac7/lanepost/main/docs/assets/showcase/04-zero-dep-cli-flow.png)

</details>

## The problem

You hit a usage limit halfway through a real task, or a coding agent crashes mid-run. Switching models or moving to another IDE usually means paying the handoff tax: digging through multi-megabyte transcripts, re-explaining the whole session by hand, or letting the next agent redo work that already finished.

lanepost keeps a small journal outside the repository while the work happens. Each piece of delegated
work is a "lane". When a lane stops, `lanepost journal resume-pack` prints a compact handoff for another model to read: the brief, the finished steps with their commits, the step that was in flight, and
what was waiting on a person.

## CLI walkthrough

Install `v0.1.0` from GitHub (or download `lanepost-0.1.0-py3-none-any.whl` from the [v0.1.0 GitHub release](https://github.com/krishnac7/lanepost/releases/tag/v0.1.0)):

```sh
python3 -m pip install "git+https://github.com/krishnac7/lanepost.git@v0.1.0"
```

After installing, try an interrupted test run in a temporary journal:

```sh
demo=$(mktemp -d)
cd "$demo"
export LANEPOST_JOURNAL_DIR="$demo/journal"
printf '%s\n' 'Check the existing build before starting another.' > brief.md
lanepost journal start demo-build --brief-file brief.md
lanepost journal step demo-build 'Started the full test suite' --begin
lanepost journal resume-pack demo-build
```

The pack shows the brief and the step that was still in progress. Give it to the
next coding agent so it can check the existing job before restarting the suite.

Already have a stopped Claude Code, Codex CLI, or Gemini CLI session and no journal? Import it (`--format auto|claude-code|codex|gemini`):

```sh
lanepost journal import ~/.claude/projects/<project>/<session>.jsonl --lane fix-login
lanepost journal import ~/.codex/sessions/.../rollout-*.jsonl --format codex --lane fix-login
lanepost journal import ~/.gemini/tmp/<hash>/chats/session-*.json --format gemini --lane fix-login
lanepost journal resume-pack fix-login
```

To make an agent keep the journal itself, put these lines at the top of the brief you give it:

```
Run `lanepost ctx --op "<operation>"` once and work from it.
After each finished item: lanepost journal step <lane> "<what finished>" --commit <sha>
Wait with `lanepost wait --file <log> --pattern '<done line>'`, at most 3 times, then stop and say what you are waiting for.
```

### Use with AI Coding Agents

Install the agent skill across Claude Code, Codex, Cursor, Windsurf, Gemini CLI, or Antigravity:

```sh
npx skills add krishnac7/lanepost
```

Or print copy-paste setup snippets for your IDE (`claude-code`, `codex`, `cursor`, `windsurf`, `antigravity`, `copilot`, or `all`):

```sh
lanepost setup --ide all
```

Or copy `SKILL.md` directly without Node:

```sh
mkdir -p .agents/skills/lanepost
curl -fsSL https://raw.githubusercontent.com/krishnac7/lanepost/main/skills/lanepost/SKILL.md \
  -o .agents/skills/lanepost/SKILL.md
```

See [`skills/lanepost/AGENTS_SNIPPET.md`](skills/lanepost/AGENTS_SNIPPET.md) for a drop-in `AGENTS.md` / `CLAUDE.md` block, and [`llms.txt`](https://lanepost.krishnac7.com/llms.txt) / [`llms-full.txt`](https://lanepost.krishnac7.com/llms-full.txt) for machine-readable docs.

## Commands

| Command | What it does |
|---|---|
| `lanepost journal` | `start`, `step` (records artifact SHA-256), `wait`, `note`, `done`, `fail` (`--error`/`--why`), `heartbeat`, `peer-check`, `resume-pack` (`--md`, `--out`, `--json`, `artifact_checks`, compression stats), `import` (`--format auto\|claude-code\|codex\|gemini`), `list` |
| `lanepost console` | Every lane on one screen: waiting on you, running, stalled, done, failed. Text, `--html FILE` (static, no external resources) or `--json` |
| `lanepost wait` | Blocks until a pattern appears in a file, a process exits or 270 seconds pass, then prints one short line. Exit 0 matched, 1 failed, 75 timed out |
| `lanepost ctx` | A context pack for one operation: branch, base and merge-base facts, files in scope, the guide sections your config names (as line ranges), earlier findings, the commit trailers the project requires. Cached by repository state |
| `lanepost fact` | The small content-addressed cache behind `ctx`: `get`, `put`, `run`, `explain`, `stats`, `prune` |
| `lanepost commit` | Commits only the paths you name, after running the project's own message check. Dry run by default. Never amends, stashes, pushes or adds everything |
| `lanepost review-pack` | The range to review since the last reviewed commit and the open findings |
| `lanepost setup` | Print copy-paste handoff setup snippets for Claude Code, Codex, Cursor, Windsurf, Antigravity, or Copilot (`--ide`) |
| `lanepost where`, `lanepost init`, `lanepost --version` | Show the tools, the project config and the cache; write a starter `.lanepost.json`; print version |

Configuration is one optional file, `.lanepost.json` (or `lanepost.json`), discovered by walking up from the current directory to the `.git` root (never above `$HOME`, and never through a world-writable directory such as `/tmp`). Both `"journal_dir"` and `{"journal": {"dir": ...}}` resolve relative paths against the config file's directory (`LANEPOST_JOURNAL_DIR` always wins). Every key is optional and
every command runs without it. `lanepost.example.json` shows all keys.

## What we measured

The following are historical reports dated 2026-11-29 from one person and one private repository.
The raw transcripts and per-run receipts are not included in this repository and were not revalidated
in the local audit. These figures do not establish provider-token or billing savings.

**Resume packs (three real interrupted sessions).** Three real stopped lanes produced compiled resume packs between 7 KB and 20 KB. The largest of those three raw transcripts was 2.8 MB.

**Controlled release-handoff trial.** In a separate controlled handoff test from the same 2026-11-29 notes, a fresh agent given a 1,828-byte Lanepost resume pack answered all 6 concrete handoff questions in ~12 seconds, whereas a fresh agent told only "the build started" left all 6 unanswered.

**Why `wait` defaults to 270 seconds.** The historical report assumed a five-minute prompt-cache window. This is not a
provider-independent guarantee. In one day (501 lanes) there were 185 gaps longer than that inside lanes, and after them
42.35 million tokens of context were written to the cache again instead of being read from it. We have
measured the problem, not yet the effect of the fix.

**Context pack speed.** On a loaded 10-core machine: 2.5 seconds on a cache miss, 0.23 seconds on a hit,
3.3 KB of output.

**Context pack and commit helper, A/B.** Three small tasks, each run twice with the same cheap model:
arm A with a plain brief ("find the project's rules yourself"), arm B told to run `ctx` first and to commit
with `commit`. Twelve runs in all. Mean of two runs per cell:

| Task | Arm | Input tokens processed | Output tokens | Seconds | Correct |
|---|---|---|---|---|---|
| Review one commit with a planted bug | A plain | 578,418 | 2,314 | 15.5 | 2 of 2 found it |
| | B with the tools | 699,934 | 2,983 | 21.5 | 2 of 2 found it |
| Fix the finding, test, commit | A plain | 952,602 | 5,817 | 40.0 | 2 of 2 |
| | B with the tools | 1,048,273 | 3,659 | 32.5 | 2 of 2 |
| Write a facts file and commit it | A plain | 516,171 | 3,721 | 21.5 | facts right 2 of 2; commit message refused by the project's checker 2 of 2 |
| | B with the tools | 682,713 | 2,700 | 20.0 | 2 of 2, message accepted |

What this shows: **the context pack did not save tokens on small tasks.** Arm B processed 19% more input
tokens in total. The earlier report attributed this to the additional tool turn and a large standing context;
the aggregate table alone cannot establish that cause or separate billable cache reads and writes. Arm B wrote 21%
fewer output tokens and its commits passed the project's message check every time (4 of 4) where the plain
arm's passed 2 of 4.

What it does not show: anything about long lanes, where rediscovering repository facts is repeated many
times; anything statistically firm (two runs per cell); or anything on another repository or model. A larger public, reproducible trial remains outstanding.

## Local cache usage and limits

```sh
lanepost fact run demo summary --input file:input.txt --ttl 60 -- python3 -c "print('synthetic result')"
lanepost fact explain demo summary --input file:input.txt -- python3 -c "print('synthetic result')"
```

`fact run` caches successful stdout, not provider prompts or tokens. Put all options before the required
`--` separator. A `fact run` hit is keyed on the command's argument vector, its working directory, the
namespace, the fact name and the declared `--input`s; the environment is not keyed, so declare any other
dependency (scripts, configuration, tool versions, environment-derived values) with `--input`. A hit skips execution, including side effects. Failures are not
cached; successful stderr is not replayed. Concurrent misses can execute twice. Do not use it for
mutating commands or sensitive output: refused values can still be printed to stdout. Secret matching
is heuristic; names and input specifications are metadata, not redacted storage. Keep the cache private.
Relative file inputs depend on the working directory; use absolute paths. Dirty files above 2 MiB use
size and mtime. Malformed cache records are treated as misses. `fact explain ... -- CMD` explains a
`fact run` lookup. A local cache hit is not evidence of provider-token savings.

### What a command cache hit proves

A matching command uses the same working directory, argument vector, namespace, fact name and declared inputs. Supply scripts, configuration and tool versions as inputs when they affect output. A command whose inputs change while it runs returns its stdout without caching it. The last computed named fact remains available through `fact get`. Old records created without a command identity cannot satisfy a `fact run` lookup.

This is a local action cache. Bazel likewise identifies reusable work from the command and its declared inputs and environment. Provider-side prompt caching instead reuses eligible prompt prefixes and reports cached input tokens. Local command reuse can avoid a subprocess. It makes no prediction about model-token usage. [Bazel remote caching](https://bazel.build/remote/caching) · [OpenAI prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching)

## How it compares

Read these first; one of them may be what you want.

- [cli-continues](https://github.com/yigitkonur/cli-continues) and
  [deja-vu](https://github.com/vshulcz/deja-vu) build a handoff from the transcript the tool already
  wrote. They need nothing from the agent and cover many more tools than lanepost does.
- Claude Code and Codex both resume their own sessions and show their own usage.

lanepost is the small, file-only option: a journal written during the run that separates finished steps
from the one in flight, a pack a different vendor's model can read, and one console over locally available journals and heartbeat files. Remote aggregation must
be arranged separately. If you only ever use one tool, its own resume is enough.

## Limits

- The journal is only as good as the habit of writing it. An agent that never calls `journal step` leaves
  an empty journal. `import` rebuilds one from a transcript (`--format auto|claude-code|codex|gemini`).
- Cursor transcript databases are not imported yet, and nothing here launches an agent.
- A resumed agent is told not to redo finished steps; nothing enforces it.
- Cross-platform Python 3.9+ stdlib (`fcntl` locking on macOS/Linux; `msvcrt` fallback on Windows). Appends rely on a local file
  system.
- Token totals come from a transcript when one is recorded. There are no dollar figures.
- Secrets: the journal and the fact cache refuse values that match common key patterns, and the importer
  redacts them. Treat journals and packs as private anyway: they quote your briefs and paths.
- One maintainer, one day of real use when this was written.

## Development

```sh
python3 -m unittest discover -s tests      # nothing to install
```

Licence: Apache-2.0.

### Checking a peer before taking over

An active worker can emit a local signal with `lanepost journal heartbeat design --epoch 1`.
Run `lanepost journal peer-check design` to compare the last observed signal with the
last durable checkpoint before coordinating a handoff. Quiet intervals can include long
tests. A signal cannot grant a lock, prove the worker is still alive, or finish work.
After takeover, the new epoch starts without a prior worker signal. Keeping transient
worker presence separate from durable checkpoint state ensures a quiet heartbeat
never overwrites or fakes completed work.
