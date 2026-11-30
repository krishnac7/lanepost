# Security Policy

## Reporting a Vulnerability

Please report suspected security vulnerabilities privately through GitHub's
Private Vulnerability Reporting form:

<https://github.com/krishnac7/lanepost/security/advisories/new>

Do not open a public GitHub issue for unpatched security bugs or secret leaks.
There is no staffed 24/7 response SLA; reports are triaged by the maintainer on
a best-effort basis.

## Security Model and Scope

`lanepost` is a local Python standard-library CLI with no background daemon, no
remote server, and no telemetry:

- **Journals and fact cache (`~/.cache/lanepost`):** Journals, resume packs,
  and cache metadata quote your briefs, commands, and paths. Heuristic secret
  refusal/redaction blocks common key patterns, but heuristic matching is not
  a substitute for access control — keep state and cache directories private.
- **`fact run`:** Caches successful command stdout locally keyed by declared
  `--input` dependencies, command arguments, and working directory. Do not use
  it for mutating commands or sensitive output (refused values can still appear
  on stdout).
- **`commit`:** Dry-run by default; requires explicit `--apply` and named
  paths, and refuses `.` or paths outside the repository root. Never amends,
  stashes, or pushes.
- **File locking:** Uses local filesystem locking (POSIX `fcntl` on macOS and
  Linux; `msvcrt` fallback on Windows).
