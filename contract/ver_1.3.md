# Bob plugin contract · ver_1.3

The agreement between Bob and every plugin: what a plugin is, what its `package.yaml` says, how Bob runs it and
what a run is given. A plugin meets Bob **only** through this contract. It imports nothing of Bob's, so it can
live in its own repository and run unchanged wherever Bob runs it.

- **Versions.** Bob on ver_1.3 also runs ver_1.0 to ver_1.2 plugins; a major step would change what they rely on.
  Bob refuses a plugin written for a contract it doesn't speak.
- **What ver_1.3 changed:** a plugin hands Bob all it wants kept in `result.json`, now also a proposal and its
  changes (section 3). `wiki` and `BOB_WIKI_DIR` are gone: no plugin reads or writes wiki files. Bob searches the
  wiki itself and passes a plugin what it needs. An older plugin that still says `wiki:` runs without it.
- **What ver_1.2 added to ver_1.1:** a command's `needs: network`. A plugin that declares `network` marks each
  command that calls those hosts; every other command runs offline, wherever Bob runs it (on Bob, or on the
  computer of someone using Bob from their own Claude or Codex). Commands that make changes live always call out.
- **What ver_1.1 added to ver_1.0:** `python: pyproject.toml` (pinned libraries), a command's `about` and `args`,
  and the repository layout below (README.md, CHANGELOG.md and a `test`, which ver_1.0 plugins are only warned
  about).
- **Checked by** `contract/check.py` (`python -m contract.check <folder>`), the same checks Bob runs when a
  plugin is submitted, and by the GitHub Action `razatg/bobTheOs/contract@ver_1.3` on every push.
- **For plugin authors:** the checklist is `docs/plugin-sop-user.md`; the easiest start is `contract/template`.

## 1. What a plugin is

A GitHub repository, or a folder of one, or a zip, with `package.yaml` at its top. Bob takes it **as it is**: it
does not write a `package.yaml`, add files or change code. Bob pins what the Admin approved to one exact commit:
`https://github.com/OWNER/REPO@SHA`, with `:FOLDER` for a folder of a repository. A new commit or tag changes
nothing in Bob until an update is submitted and approved.

```
<plugin>/
├── package.yaml               required: this contract
├── pyproject.toml, uv.lock    its libraries, pinned (python: pyproject.toml)
├── run.py                     its entry point: python run.py <command> ...
├── tools/ ...                 its code
├── skills/<name>/SKILL.md     required, at least one: how Bob's agent uses it (frontmatter description)
├── AGENTS.md                  optional: its rules for the agent
├── knowledge/*.md             optional: pages it brings for Bob's memory (knowledge:)
├── tests/                     its test, with made-up fixtures only
├── README.md                  required from ver_1.1
├── CHANGELOG.md               required from ver_1.1: an entry (## <version>) for its version
└── .github/workflows/bob.yml  Bob's check on every push
```

Never in a plugin: passwords, keys, tokens or key files; client names, account ids or real client data; code of
Bob's or of another plugin.

## 2. package.yaml

```yaml
name: growthos                  # 2-40 lowercase letters, digits, dashes; unique; kept across updates
version: 3                      # its own release number: raise it for each release (CHANGELOG.md entry)
contract: ver_1.3               # the contract it was written for (not its version)
owner: growth-analytics
use_when: >-                    # when Bob should use it, in the words people would use
  IRF and funnel questions: installs, registrations, FTU, funnel ratios by city and month, target misses.
python: pyproject.toml          # or a list of library names (ver_1.0)
commands:
  funnel:
    run: python run.py funnel --out {data}
    about: Funnel ratios by city for a month, with the cities that missed their target
    needs: network             # it reads the reporting database (network, below)
    args:
      month: {type: text, about: "YYYY-MM; the last full month when left out"}
      city: {type: text, about: "one city, or every city when left out"}
  refresh: python run.py refresh   # a command may also be just the line it runs
test: python -m unittest discover -s tests
secrets:
  GROWTHOS_READER_DSN:
    label: Read-only reporting database URL
    get_from: Your database administrator (the dedicated read-only reporting user)
network: [reports.example-db.net]
resources: false
```

| Field | Meaning |
|---|---|
| `name`, `owner`, `use_when` | Who it is, who owns it, and when Bob picks it. `use_when` is required |
| `version` | Its release number, a whole number from 1. Each release raises it and adds a `CHANGELOG.md` entry |
| `contract` | `ver_1.2` (or an older one). Without it, Bob reads it as ver_1.0 |
| `python` | `pyproject.toml` (ver_1.1): its `[project] dependencies`, each pinned `name==version`, with a `uv.lock`. Or a list of names. Libraries Bob doesn't ship and that aren't on Bob's list (`kernel/catalog/libraries.yaml`) wait for the Admin's approval once. Installs use pre-built wheels only |
| `commands` | `name: <line it runs>`, or (ver_1.1) `name: {run, about, args, needs}`. A line is `python <script>.py ...` or `python -m <module> ...` in the plugin, with no shell symbols. `{data}` is the run's data folder; `{inputs.<name>}` a declared input's file |
| `about` (ver_1.1) | One sentence: what the command does. Bob's agent sees it; a tool made from the command says it |
| `needs` (ver_1.2) | `network`: the command calls the plugin's `network` hosts, so it runs where its keys and sign-ins are (Bob). Leave it out for commands that only work on files: they run with no network, wherever they run. With `network`, at least one command is marked |
| `args` (ver_1.1) | The options it takes, each passed as `--<name> <value>` (a `flag` as `--<name>`): `{type: text\|number\|choice\|flag, about, default, choices, required}`. Its `--help` must list each |
| `test` | The command that checks it, with no keys and no network: `python -m unittest discover -s tests`. Required from ver_1.1 for a plugin with commands |
| `timeout` | Seconds a command may run: 1 to 1800, default 300 |
| `secrets` | Keys and settings it reads, under the exact names its code reads: `NAME: label`, or `{label, get_from, file: true}` (`file`: the run gets a path to a file holding it). The Admin enters each per client. Names starting `BOB_`, `LD_`, `PYTHON`, `DYLD_` and system names are reserved |
| `sign_in` | Each person signs in to the service themselves: `{oauth2: {authorize_url, token_url, scopes, params}, app: {field: label \| {label, secret: true}}}`. The Admin enters the app once per environment; `client_id` and `client_secret` are required app fields |
| `network` | Host names it calls. None: its runs have no network. Only commands marked `needs: network` (and those that make changes live) get it |
| `binaries` | Programs it needs on the machine (`ffmpeg`) |
| `resources` | `false`: it needs no client data, and everyone in the client may use it once switched on. Default: it works on resources (accounts) the Admin adds |
| `access` | With `resources: false`: `everyone` (default) or `chosen` (only people the Admin ticks) |
| `resource_id` | `{label, pattern}`: each resource's own id, checked when the Admin adds it |
| `resource_settings`, `client_settings` | Values the Admin sets per resource, or once per client: `name: {label, type: number\|text\|choice, default, min, max, pattern, choices}`. A run gets them in `BOB_SETTINGS` |
| `inputs` | Files the Admin keeps per client (a rate card): `[{name, description}]`, used as `{inputs.<name>}` |
| `produces`, `accepts` | Kinds of work it makes (`analysis`, `proposal`, `review`, `creative`, `report`) and handoff files it makes or takes from other plugins |
| `knowledge` | Pages it brings for Bob's memory: `[{file: knowledge/x.md, kind: about\|metric\|client\|brand, title}]` |
| `analysis` | The command behind Bob's analysis tools (catalog, prepare, analyze, materialize, verify, publish, evidence) |
| `metrics` | `{command, names}`: what a decision may predict, and the command that measures it |
| `ledger` | `{command: proposal\|review}`: the type of a post whose turn ran the command |
| `writes`, `proposals` | What it changes, and the proposal kinds it makes (default `writes: none`). A plugin that changes things does so only in commands named `<kind>-apply` (section 3); each must be declared here, and declaring them without one is refused |

## 3. How Bob runs a command

- In the plugin's folder, read-only, as `<its python> <script> <options>`, with only the environment below
  (not the machine's). On Bob's server inside a sandbox (bubblewrap): the whole filesystem read-only and Bob's
  state hidden; only the resource's data folder writable; network only when `network:` lists hosts.
- Options: what the command's line says, then the options the agent passes (`--month 2026-11`).
- It must run start to finish without asking (no `input()`, no browser step) and within `timeout`.
- Output: what it prints is what Bob's agent reads (Markdown tables work best). Files it keeps go in its data
  folder. When it saves a table, it prints one sentence saying what the table is, the dates it covers, what one
  row is, its units and anything missing (Bob adds the rows and column names itself). Exit code 0 on success; a
  short error on stderr otherwise.
- **What it wants kept** (an analysis, a report, a proposal) it leaves as `result.json` in `BOB_RESULT_DIR`, with the
  files it lists beside it. Bob saves the page when the run succeeds, decides where, and records where it came from:
  `{"kind": "analysis", "title": "...", "body" or "body_file": ..., "files": ["chart.png"], "period": "..."}`.
- **Proposing changes** is the same with `"kind": "proposal"` and `"proposal": {"changes": [...], ...}`: the exact
  changes its apply command will make, and in `files` any file they need (also listed in `result.json`'s `files`).
  Bob saves the proposal, gives it its approval hash and tells the agent how to make it live. The plugin needs no
  hash, path or review page of its own.
- **Making changes.** Only its `<kind>-apply` commands change anything outside its data folder, and Bob runs them
  only through `bob_make_live`: after a person approved the exact proposal (its `plan_hash`), and only for someone
  with **READ & WRITE** access to that resource (checked at that moment). A run of an apply command any other way,
  by name or as its code (`python -m apply …`), is refused. The proposal arrives as `BOB_PROPOSAL_FILE`; the
  command reports what went live in `BOB_RESULT_DIR`. Every other command only reads.

## 4. What a run is given

| Variable | What it is |
|---|---|
| `BOB_DATA_DIR` (also `BOB_OUTPUT_DIR`, `HOME`) | This resource's data folder, writable, kept between runs |
| `BOB_INPUT_DIR` | Read-only: files handed to this run (from the person, or from another plugin) |
| `BOB_RESOURCE_ID`, `BOB_RESOURCE_NAME`, `BOB_RESOURCE_KEY` | The resource's own id (`resource_id`), its name, and Bob's id for it |
| `BOB_SETTINGS`, `BOB_GOALS` | JSON: its resource and client settings, and the resource's goals |
| `BOB_TODAY` | The date Bob treats as today, when Bob pins it (checks and evaluations); use it before the clock |
| `<NAME>` for each of `secrets` | The value the Admin entered (with `file: true`, a path to a file holding it) |
| `BOB_SECRETS_FILE` | All its secrets together, as JSON |
| `BOB_SIGN_IN_FILE` | With `sign_in:`: this person's own sign-in for the service, only while the run lasts |
| `BOB_PROPOSAL_FILE` | When making an approved proposal live: that proposal |
| `BOB_RESULT_DIR` | Where it may leave `result.json` for Bob's memory (section 3) |

## 5. What stays Bob's

Who may use a plugin and on which resources; keys and sign-ins; the client's wiki, ledger and decisions;
approvals and making changes live. A plugin never reaches these except through what a run is given.
