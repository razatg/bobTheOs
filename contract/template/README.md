# example-report — a Bob plugin

Start a new Bob plugin from this folder: copy it, rename it in `package.yaml` and `pyproject.toml`, and replace
the example command with yours. What every field means: `contract/ver_1.3.md` in Bob's repository; what to check
before you submit: `docs/plugin-sop-user.md` there.

## How to build a plugin

1. **Code for what must be exact, the agent for the thinking.** The plugin's code pulls the data, holds the
   platform's and the account's rules, and makes changes live. Analysis is a short script the agent writes for
   each question, with a small library the plugin gives it, not a fixed command per report.
2. **No saved scripts or recipes.** A run's script is thrown away. What is worth keeping goes into Bob's memory
   or a saved page, not into the plugin.
3. **Rules, not opinions.** A command refuses only what the platform or the account does not allow. What to
   change and how is for the agent and the person. Thresholds in the docs are one way to look at it: the default
   the agent follows in full when the person gives no method of their own, never a reason for a command to refuse.
4. **One path to live.** A `<kind>-propose` command checks a change and saves it as one proposal that names its
   kind. The person approves that exact proposal, and `<kind>-apply` makes only that change, refusing another
   kind's proposal or a change gone out of date.
5. **Plugins work together through files.** One plugin hands another a file (an image set, a creative), never a
   call into its code.
6. **Few, simple checks.** A table the agent shows passes basic checks first (totals add up, ratios recomputed),
   not a large harness.
7. **Short skill, depth on demand.** `SKILL.md` says what the data is and where to look; the details go in
   `references/` and tested `examples/` that the agent opens only when it needs them. The skill names where each
   default method lives, so the agent can find it.

The example below is deliberately tiny and has one fixed command; a real plugin follows the points above.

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
