# example-report — a Bob plugin

Start a new Bob plugin from this folder: copy it, rename it in `package.yaml` and `pyproject.toml`, and replace
the example command with yours. What every field means: `contract/ver_1.3.md` in Bob's repository; what to check
before you submit: `docs/plugin-sop-user.md` there.

## How to build a plugin

1. **A few good primitives; the agent writes the code that combines them.** Give the agent a small set of
   building blocks and let it write the code that joins them for each question, rather than one fixed command per
   job. The plugin's code keeps what must be exact: the platform's and the account's rules, and anything that
   changes the outside world. *For example, an ads plugin might offer a way to pull data, a small library to work
   on it, and a way to propose changes.*
2. **The agent decides what to get.** Where the plugin reads from a system, the agent says what it needs, in that
   system's own terms, and the plugin's code guards the request: read-only, within what the plugin allows, and
   bounded in size. Ready-made requests are examples, not the only way in. *For example, a query in the platform's
   query language, limited to a date range and a number of rows.*
3. **Work where the data is; show only what is chosen.** Filter, join and work out at the source or in the
   agent's code, not by passing data through the chat. Results move as files: what one step makes, the next step
   reads, so ids and existing values are never retyped. Plugins hand each other files the same way, never a call
   into each other's code. *For example, a table a script saved becomes the list of changes to propose; an image
   set one plugin makes, another takes.*
4. **Methods live on as code.** A default way of doing a job is tested code the agent can run as it is or adapt,
   kept with the plugin. What a single run worked out is not kept in the plugin; what is worth keeping goes into
   Bob's memory.
5. **Rules, not opinions.** The plugin refuses only what the system or the account does not allow. What to do and
   how is for the agent and the person. Thresholds in the docs are one way to look at it: the default the agent
   follows when the person gives no method of their own, never a reason to refuse.
6. **One path to live.** Nothing changes until the person has approved it. A change is first saved as one
   proposal, checked and named by its kind; the person approves that exact proposal; only then does the plugin
   make that change, and no other, refusing a proposal gone out of date. *(The contract calls the command that
   makes it `<kind>-apply`.)*
7. **Few, simple checks.** What the agent shows passes basic checks that fit it, not a large harness. *For
   example, a table of numbers: its totals match the data it came from, and its ratios are worked out again.*
8. **Short skill, depth on demand.** `SKILL.md` says what the plugin knows and where to look; the details and
   tested methods sit beside it, opened only when needed, and the skill names where each default method lives.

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
