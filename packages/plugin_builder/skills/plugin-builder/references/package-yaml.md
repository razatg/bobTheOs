# package.yaml

What a plugin's `package.yaml` says, to read one and explain its problems (its author writes it; Bob's full
contract is `contract/ver_1.3.md` in Bob's repository). Example, for a plugin that answers funnel questions from
a read-only database:

```yaml
name: growthos                   # lowercase letters, digits, dashes; unique; keep it on updates
contract: ver_1.3                # the kernel contract it was written for
owner: ana@example.com
use_when: >-                     # when Bob should use it, in one or two sentences
  IRF and funnel questions: installs, registrations, FTU, funnel ratios by city and month, target misses.
python: pyproject.toml           # its libraries, pinned, from its pyproject.toml
secrets:                         # every key or setting the code reads, under the name it reads
  GROWTHOS_READER_DSN:
    label: Read-only reporting database URL
    get_from: Your database administrator (the dedicated read-only reporting user, sslmode=verify-full)
network: [ep-example.ap-southeast-1.aws.neon.tech]   # hosts it calls
test: python -m unittest discover -s tests            # its own offline tests
resources: false                 # its data is fetched or brought each time, not stored for the client
```

| Field | Meaning |
|---|---|
| `name`, `owner`, `use_when` | Identity, and when Bob picks it |
| `contract` | The kernel contract it was written for: `ver_1.3` (or an older one). Bob refuses one it doesn't speak. Not the plugin's own `version` |
| `python` | `pyproject.toml` (ver_1.1): its `[project]` dependencies, each pinned `name==version`. Or a list of names. Ones not on Bob's list wait for the Admin's approval |
| `secrets` | `NAME: label`, or `NAME: {label, get_from, file: true}`. The Admin enters each per client; the run gets it as the setting `NAME` (with `file: true`, or a name ending in `_FILE`, a path to a file holding it). Also all together as JSON in `$BOB_SECRETS_FILE` |
| `network` | Host names it calls. None: no internet |
| `test` | Command for its own offline tests (no keys, no network). Without it, each `commands` entry is run once on sample data |
| `commands` | Optional named shortcuts: `pacing: python tools/pacing.py --plan tests/samples/plan.csv`, or (ver_1.1) `pacing: {run, about, args}`: what it does and the `--options` it takes. Without them Bob runs it as its docs say |
| `resources` / `inputs` | `resources: false` for most plugins. `inputs` only for a data file the Admin keeps per client (a rate card): `[{name: rates, description: Rate card CSV}]`, used in commands as `{inputs.rates}` |
| `produces`, `accepts` | Work it saves (`analysis`, `report`, ...) or Bob's handoff files it makes or takes (`image-set`, `creative`) |
| `timeout` | Seconds a run may take: 300 by default, at most 1800 |
| `binaries` | Programs it runs besides Python, e.g. `ffmpeg` |
| `access` | `everyone` (default) or `chosen`: only people the Admin ticks |
| `sign_in` | When each person must sign in to the service themselves (OAuth 2), not share one key: `{oauth2: {authorize_url, token_url, scopes, params}, app: {client_id: label, client_secret: label, NAME: {label, secret: true}}}`. The Admin enters the `app` fields once; each person signs in from Agent Info. Their runs get the app fields and `refresh_token` as JSON in `$BOB_SIGN_IN_FILE`. Use `secrets` instead when one key serves everyone |

At run time Bob runs `python` (or `python3`, `.venv/bin/python`) with the plugin's own libraries, inside
its folder, with its settings, and `$BOB_OUTPUT_DIR` as the folder it may write to.

To have a run saved to the client's wiki, the code writes `result.json` in `$BOB_RESULT_DIR`:
`{"kind": "analysis", "title": "...", "body_file": "page.md", "files": ["chart.png"]}`. A proposal to change
something is `{"kind": "proposal", "title": "...", "body": "...", "proposal": {"changes": [...]}}`: Bob saves it, has it
approved and hands it to the plugin's `<kind>-apply` command. A plugin never reads or writes wiki files.
