# package.yaml

The one file Bob needs beside a working folder. Example, for a folder that answers funnel questions from a
read-only database:

```yaml
name: growthos                   # lowercase letters, digits, dashes; unique; keep it on updates
owner: ana@example.com
use_when: >-                     # when Bob should use it, in one or two sentences
  IRF and funnel questions: installs, registrations, FTU, funnel ratios by city and month, target misses.
python: ["psycopg[binary]"]      # from pyproject.toml / requirements.txt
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
| `python` | Libraries to install. Ones not on Bob's list wait for the Admin's approval |
| `secrets` | `NAME: label`, or `NAME: {label, get_from, file: true}`. The Admin enters each per client; the run gets it as the setting `NAME` (with `file: true`, or a name ending in `_FILE`, a path to a file holding it). Also all together as JSON in `$BOB_SECRETS_FILE` |
| `network` | Host names it calls. None: no internet |
| `test` | Command for its own offline tests (no keys, no network). Without it, each `commands` entry is run once on sample data |
| `commands` | Optional named shortcuts: `pacing: python tools/pacing.py --plan tests/samples/plan.csv`. Without them Bob runs it as its docs say |
| `resources` / `inputs` | `resources: false` for most plugins. `inputs` only for a data file the Admin keeps per client (a rate card): `[{name: rates, description: Rate card CSV}]`, used in commands as `{inputs.rates}` |
| `produces`, `accepts` | Work it saves (`analysis`, `report`, ...) or Bob's handoff files it makes or takes (`image-set`, `creative`) |
| `timeout` | Seconds a run may take: 300 by default, at most 1800 |
| `binaries` | Programs it runs besides Python, e.g. `ffmpeg` |
| `access` | `everyone` (default) or `chosen`: only people the Admin ticks |

At run time Bob runs `python` (or `python3`, `.venv/bin/python`) with the plugin's own libraries, inside
its folder, with its settings, and `$BOB_OUTPUT_DIR` as the folder it may write to.

To have a run saved to the client's wiki, the code writes `result.json` in `$BOB_RESULT_DIR`:
`{"kind": "analysis", "title": "...", "body_file": "page.md", "files": ["chart.png"]}`.
