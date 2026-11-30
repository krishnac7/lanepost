# Contributing

Bug reports with a failing command, exit code, and sanitized journal or resume
pack excerpt are the most useful contribution. Never include credentials, tokens,
or private repository secrets in issues or pull requests.

## Running the suite

```sh
python3 -m unittest discover -s tests -v
```

No virtual environment or third-party test runner is needed.

## Rules for changes

- **Python standard library only at runtime:** `lanepost` uses Python 3.9+
  standard library modules only (`dependencies = []` in `pyproject.toml`). Do
  not add runtime third-party packages.
- **Fail closed on secrets and paths:** Preserve heuristic secret refusal/redaction
  in `journal` and `fact`, and keep `commit` scoped to explicit repository paths
  with dry-run as the default.
- **Keep transient signals separate from checkpoints:** Heartbeats record
  presence; only durable step/done/fail events change work state.
- **Tests required:** New behaviour needs a test under `tests/`. Bug fixes need
  a regression test that fails before the fix.
- **Update Limits:** Any new constraint or platform caveat goes in `README.md`
  under Limits in the same change.

## Pull Request Checklist

- [ ] `python3 -m unittest discover -s tests -v` passes
- [ ] Python standard library only at runtime (no third-party runtime dependencies added)
- [ ] New or fixed behaviour covered by tests
- [ ] `README.md` Limits updated if user-visible behaviour changed
