# Changelog

## 0.1.0

Initial public release. Python 3.9+ standard library only at runtime.

### Core CLI & Multi-IDE Handoffs
- `lanepost journal`: `start`, `takeover`, `step` (finished or in flight), `wait`, `note`, `done`, `fail` (`--error`/`--why` or positional), `heartbeat`, `peer-check`, `list`, and `resume-pack` (text, `--json`, `--md`, `--out PATH`, compression stats, and `artifact_checks`).
- Multi-IDE transcript import (`lanepost journal import --format auto|claude-code|codex|gemini`), `lanepost setup --ide` (Claude Code, Codex, Cursor, Windsurf, Antigravity, Copilot), and `lanepost --version`.
- `lanepost console`: priority-sorted lane overview (waiting on you, failed, stalled, waiting on a gate, running, done) in text, static self-contained `--html`, or `--json`.
- `lanepost wait`: single blocking wait call (`--file`, `--pattern`, `--fail-pattern`, `--pid`, 270s default timeout; exit `0` matched/exited, `1` failed, `75` timed out).
- `lanepost ctx` and `lanepost fact`: repository-state-cached context packs and content-addressed local command stdout cache (`get`, `put`, `run`, `explain ... -- CMD`, `stats`, `prune`).
- `lanepost commit` and `lanepost review-pack`: dry-run-by-default scoped commit helper enforcing repository message checks, plus diff range and open findings since the last reviewed commit.
- `lanepost where` and `lanepost init`.

### Durability, Security & Cross-Platform Hardening
- Journal durability: `append()` closes a torn trailing line before writing, completes short writes, and uses POSIX `fcntl` locking on macOS/Linux with bounded-backoff `msvcrt` byte-range locking on Windows.
- Secrets: refuses or redacts full PEM private-key blocks, `github_pat_` tokens, credentials in URLs (`scheme://user:pass@`), common API key shapes, and unquoted `KEY=value` assignments for password/passwd/api_key/token/secret across journals, lane names, fact records, and nested imported transcripts.
- Artifacts: `journal step --artifact` anchors relative paths at recording time, records SHA-256 digests (capped at 256 MB), and `resume-pack` verifies `OK` / `EXISTS` / `CHANGED` / `MISSING`.
- Config discovery: walks up from `Path(repo).resolve()` to `.git` (stopping at `$HOME` and never reading or crossing world-writable directories like `/tmp` or `/var/tmp`) for `.lanepost.json` / `lanepost.json`.
- Atomic writes everywhere (`console --html`, usage cache, `journal import`, `review-pack --mark-reviewed`) using unpredictable `0600` temp files and `os.replace`.
- `lanepost wait`: Windows `--pid` uses `OpenProcess`/`GetExitCodeProcess`; partial trailing lines match only on process exit or timeout.
- `lanepost commit`: handles `git mv` renames (source deletion + destination) and non-ASCII paths cleanly; `--retries 0` is safe.
- `lanepost fact`: `dirty:` outside a git repository raises an error instead of creating a key; malformed cache records are treated as misses; `file:` inputs hash in 64 KB chunks.
- `resume-pack --md`: escapes recorded text against injected links/autolinks/HTML and refuses `javascript:`/`data:` link targets; Claude Code UTC-offset timestamps normalize to UTC and models are captured from tool-only turns.
- Packaging & CI: package-relative imports, cross-platform CI matrix (Linux, macOS, Windows across Python 3.9, 3.12, 3.13), and interactive browser console demo at `/demo/`.
