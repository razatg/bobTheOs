# example-report — a Bob plugin

Start a new Bob plugin from this folder: copy it, rename it in `package.yaml` and `pyproject.toml`, and replace
the example command with yours. What every field means: `contract/ver_1.1.md` in Bob's repository; what to check
before you submit: `docs/plugin-sop-user.md` there.

## What it does

`summarise` reads a CSV with `date` and `value` columns and prints the rows, total and average, overall or for
one period (`--period 2026-11-01..2026-11-30`). It saves `summary.json` in Bob's data folder.

## Layout

| Path | What it is |
|---|---|
| `package.yaml` | the contract with Bob: name, version, commands, settings, keys it needs, hosts it calls |
| `pyproject.toml`, `uv.lock` | its libraries, pinned |
| `run.py` | the one entry point: `python run.py <command> ...` |
| `tools/` | its code; it imports nothing of Bob's |
| `skills/<name>/SKILL.md` | how Bob's agent uses it |
| `tests/` | its test, with made-up data in `tests/fixtures/` |
| `CHANGELOG.md` | what changed in each version |
| `.github/workflows/bob.yml` | Bob's check on every push |

## Check it

```bash
python -m unittest discover -s tests
```

On GitHub, `.github/workflows/bob.yml` runs Bob's own check on every push and pull request.
