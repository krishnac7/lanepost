<!-- Paste into AGENTS.md (or CLAUDE.md, .cursorrules, GEMINI.md) in a repository using lanepost. -->

## Cross-Agent Checkpoints & Handoffs

Keep a compact durable step journal outside the repository using `lanepost`:

```sh
lanepost ctx --op "<operation>"
lanepost journal start <lane> --brief-file brief.md
lanepost journal step <lane> "<what finished>" --commit <sha>
lanepost wait --file <log> --pattern '<done line>'
```

- When resuming an interrupted lane, run `lanepost journal resume-pack <lane>`
  first and verify any in-flight step before retrying it.
- Check `lanepost console` to see lanes waiting on a human gate, running,
  stalled, or failed.
- Never put credentials or secrets into briefs, journal steps, or `fact` keys.
