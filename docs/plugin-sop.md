# Bob plugin guide

How plugins are built, checked, shared and kept up to date in Bob: for the people who build them, the
Admins who approve them, and anyone who owns an account a plugin reads from.

---

## 1. What a plugin is

A plugin teaches Bob one job, such as DV360 pacing, a funnel report or a rate-card check. It can have three parts:

- **Skills:** written instructions telling Bob when to use the plugin, what to run, how to read the
  result and what to say. Every plugin has at least one.
- **Commands** (optional): small Python scripts for anything that must be computed. Bob runs them; it
  never runs a plugin's code any other way.
- **Knowledge** (optional): reference pages, such as metric definitions, that go into the client's wiki.

A plugin never writes Bob's memory itself. It leaves a result, and Bob saves it to the wiki with its
sources (see section 7).

## 2. Two ways to build one

| | **Plugin Builder (in chat)** | **Upload (Admin)** |
|---|---|---|
| Who | Anyone the Admin ticked "Can build plugins" for | The Admin |
| How | Tell Bob what you want and attach scripts, notes or sample exports. Bob rewrites them into a plugin, tests it and submits it | Zip the plugin folder: Admin → Plugins → Upload |
| Result | A **personal** plugin, usable in the builder's own chats in that client | A **draft**; the Admin runs the test, then GO LIVE |

Plugin Builder **rewrites**; it never copies pasted code as is. It leaves out anything that runs shell
commands, uses `eval`/`exec`, decodes hidden code, reads files it wasn't given, or contains a password or key.

### Asking Plugin Builder well

Say:
- what the plugin is for, in one sentence;
- two or three real questions it should answer (these become its test questions);
- where its data comes from (section 4);
- whether it should later fetch from an API (section 8).

Then attach what you have. Attachments can be scripts, notes, CSV, JSON, YAML or a zip.

## 3. The folder

```
<name>/
  package.yaml              what the plugin is and what it needs (section 5)
  skills/<skill>/SKILL.md   one skill per job; long reference material in skills/<skill>/references/
  tools/<script>.py         commands' scripts
  tests/questions.yaml      questions: [ ... ]   the test questions
  tests/samples/<file>.csv  small sample files for data brought each time
  data/<input>/<file>.csv   sample files for data stored for the client (only with inputs)
  knowledge/<page>.md       optional reference pages for the wiki
  AGENTS.md                 optional rules for its subject (definitions, conventions)
```

An upload keeps only these files. Anything else is ignored, including virtualenvs, caches and macOS metadata.

## 4. Where the data comes from (decide this first)

| | **Brought each time** (most plugins) | **Stored for the client** |
|---|---|---|
| Examples | This week's delivery report, a campaign plan, an API fetch | A rate card, a city list, a mapping the Admin keeps current |
| package.yaml | `resources: false`, no `inputs` | `inputs:` (resources is true by default) |
| Commands take | Files as options (`--plan`, `--report`), defaulting to `tests/samples/` | `{inputs.<name>}`, the client's stored file |
| Admin sets up | Nothing per client | A **resource** per client on the client's Plugins tab, holding the files |
| Who can use it | Everyone in the client, or only chosen people (`access: chosen`) | Per resource, on USERS & ACCESS |

In chat, a file the person attaches always wins over a sample or stored file, because it comes later on the
command line.

## 5. package.yaml

**Brought each time:**

```yaml
name: dv360-pacing                 # lowercase letters, digits, dashes; unique
version: 1                         # Bob sets this on each upload
owner: ana@example.com
use_when: >-                       # when Bob should pick this plugin, in one or two sentences
  DV360 pacing questions: compare a delivery report with the campaign plan.
python: [pandas]                   # libraries the scripts import
resources: false
commands:
  pacing: python tools/pacing.py --plan tests/samples/plan.csv --report tests/samples/report.csv --output-dir {data}
produces: [analysis]               # analysis, proposal, review, creative, report
```

**Stored for the client:**

```yaml
inputs:
  - name: rates
    description: Rate card (CSV)
commands:
  check: python tools/check.py --rates {inputs.rates}
```

**All fields:**

| Field | Set by | Meaning |
|---|---|---|
| `name`, `owner`, `use_when` | author | Identity, and when Bob uses the plugin |
| `version` | Bob | Increases on every upload or submit |
| `python` | author | Libraries; must be on Bob's approved list (section 9) |
| `commands` | author | `name: python tools/x.py ...`. `{data}` is a folder the command may write to. `{inputs.<name>}` is a stored input |
| `inputs` | author | Stored client data (section 4) |
| `resources` | author | `false` when data is brought each time |
| `produces` | author | What its saved work is: a work kind, or a handoff type (`image-set`, `creative`) |
| `accepts` | author | Handoff files it takes from other plugins (`image-set`, `creative`) |
| `knowledge` | author | Pages for the wiki: `{file: knowledge/x.md, kind: about/metric/client/brand, title: ...}` |
| `timeout` | author | Seconds a command may run: 300 by default, at most 1800 |
| `binaries` | author | Programs it needs, such as `ffmpeg`; the check fails if they are missing |
| `secrets` | **Admin** | Keys it may use, written as `name: label`; values are entered per client (section 8) |
| `network` | **Admin** | The only sites it may call |
| `access` | **Admin** | `everyone` (default) or `chosen`; only with `resources: false` |

## 6. Writing the script

- Use `argparse` with plain options (`--plan`, `--report`). Then the last value given wins, so a file
  attached in chat replaces the sample.
- Print the answer to stdout, or write files to `--output-dir {data}` (also `$BOB_DATA_DIR`).
- Keep it short and readable. One script per job is fine.
- Read only the files you are given. Read keys only from `BOB_SECRETS_FILE` (section 8).
- **Limits for every run:** the timeout, 8 GB of memory, 2 GB per file and 1024 open files. There is no
  internet unless the Admin allowed sites.

## 7. Saving work to the wiki (optional)

To have a run saved as a wiki page, the script writes `result.json` in `$BOB_RESULT_DIR`:

```json
{"kind": "analysis", "title": "DV360 pacing, week 47", "body_file": "page.md",
 "files": ["chart.png"], "editable": false}
```

- `kind` is one of `produces`.
- Use `body` for short text, or `body_file` for a Markdown file in the result folder.
- `files` are attached to the page, and links to them in the page keep working.

Bob writes the page with its sources (the plugin, the resource, the chat and the person), keeps
the old version in history, and lists it in the wiki's Index.

## 8. Plugins that call an API

**Author (or Plugin Builder):**
1. Build it on files first (section 4), so it works and tests with no key.
2. Add the API as a **fetch step** that writes the same CSV the analysis reads. That keeps the maths in one path.
3. Read keys only from the secrets file:

   ```python
   path = os.environ.get("BOB_SECRETS_FILE")
   secrets = json.loads(Path(path).read_text()) if path else {}
   key = secrets.get("service_account")     # no key: use the files given
   ```

4. Never put a key in code, in a file or in chat. Tell the Admin which keys (name and label) and which sites the plugin needs.

**Account owner (Google, Meta, an MMP):**
1. Create a **system user, service account or API token** for Bob, not a personal login. Make it
   read-only and limited to the accounts Bob needs.
2. Send the key **straight to the Bob Admin** in a password manager share. Never send it through Bob's chat, Slack or email.

**Admin:**
1. Admin → Plugins → the plugin → PACKAGE.YAML: add `secrets` and `network`, then SAVE.
2. Share it (section 10).
3. Admin → Clients → the client → Plugins → the plugin → **CONNECTION**: paste each key and SAVE. The
   status shows **CONNECTED**. Each client has its own keys. To rotate a key, paste the new one; leaving a
   field blank keeps the old one.

**Examples:**

| API | `secrets` | `network` |
|---|---|---|
| Meta Ads | `access_token: Meta system-user token` | `graph.facebook.com` |
| GA4 | `service_account: GA4 service account JSON` | `oauth2.googleapis.com`, `analyticsdata.googleapis.com` |
| DV360 | `service_account: DV360 service account JSON` | `oauth2.googleapis.com`, `displayvideo.googleapis.com`, `doubleclickbidmanager.googleapis.com` |
| AppsFlyer | `api_token: AppsFlyer API token` | `hq1.appsflyer.com` |
| Internal API | `api_key: Internal API key`, `base_url: API address` | the service's host |

**Google service account (DV360, GA4, Sheets):**
1. In Google Cloud: enable the APIs, create a service account with no project roles, and create a JSON
   key for it. If key creation is blocked, the org admin must allow it.
2. In the product: add the service account's email as a **read-only** user on the chosen accounts.
3. Send the JSON to the Bob Admin. The whole file is pasted into one field.

**Not covered:** each user signing in with their own account, APIs that issue only short-lived
browser-login tokens, and approval of single calls (an allowed site can be called on any URL).

## 9. Libraries

Bob ships with pandas, numpy, pyyaml, pillow, requests, python-dateutil and others. It also has an
approved list, which includes openpyxl, xlrd, matplotlib, scipy, tabulate, pyarrow, google-auth and
google-api-python-client. The Admin can approve more under Admin → Plugins → APPROVED LIBRARIES.
Installs use prebuilt packages only.

## 10. Lifecycle

```
Plugin Builder:  submit ─▶ personal (builder's chats) ─▶ Admin: MAKE AVAILABLE TO CLIENT ─▶ live
Upload:          draft ─▶ RUN TEST ─▶ tested ─▶ GO LIVE ─▶ live (switch on per client)
```

- **Personal:** only its builder can use it, in that client's chats, starting from a new chat. It has no
  internet and no keys even if it declares them. When there is no key, it works on files.
- **Admin review:** the plugin page shows what it is for, checks, files, commands, libraries and
  PACKAGE.YAML. The Admin can edit PACKAGE.YAML before sharing; a personal plugin stays personal after the edit.
- **Live:** switched on per client under Admin → Clients → the client → Plugins → USE FOR THIS CLIENT.
  - A stored-data plugin then needs a resource; give people access on USERS & ACCESS.
  - A brought-each-time plugin with `access: chosen` needs people ticked.

## 11. New versions

- Change the plugin, keep the same `name`, and submit or upload again. The version number goes up.
- The live version keeps working until the Admin shares or publishes the new one.
- A new version **keeps the Admin's `secrets`, `network` and `access`** from the live version, unless it
  sets its own. The plugin page notes "Kept from live vN".
- Keys pasted on CONNECTION belong to the client and plugin, so they carry over too.
- A live version can't be edited; changes always go into a new version.

## 12. Admin checklist

- [ ] Does what it is for and its test questions make sense?
- [ ] Checks are clean and the test passed.
- [ ] Libraries are expected; nothing unexpected was ignored or kept.
- [ ] Is the data brought each time or stored? Does that match `resources`/`inputs`?
- [ ] If it uses an API: `secrets` and `network` are added, the hosts belong to that service, and the key
      came directly from the account owner as a read-only system or service account.
- [ ] Who should use it: everyone, chosen people, or per resource?
- [ ] Share it, connect it, and ask one of its test questions in a new chat.

## 13. Troubleshooting

| You see | Why | Fix |
|---|---|---|
| "no data added yet — ask your Admin" | A stored-data plugin has no resource for this client | Add a resource, or make it `resources: false` if its data is brought each time |
| Bob says the plugin isn't available | It isn't switched on, or the person has no access | Switch it on for the client, tick the person, or give resource access |
| Bob can't build plugins | The person isn't ticked for "Can build plugins" | Admin → Clients → USERS & ACCESS |
| "not connected for this client (missing: …)" | The key isn't entered | CONNECTION on the client's Plugins tab |
| "not on Bob's approved library list" | A library outside the list | Approve it under APPROVED LIBRARIES, or use another |
| API calls fail | The site isn't in `network`, the key lacks access, or the API isn't enabled | Check `network`, the account's read access and the API setting |
| A personal plugin doesn't fetch | Personal plugins never get keys or internet | Share it, then connect it |

## 14. Cutting access

- **To an API:** delete the key at the provider, or remove the system user or service account there, then
  clear CONNECTION.
- **To a plugin:** untick USE FOR THIS CLIENT, untick people, or remove resource access.
