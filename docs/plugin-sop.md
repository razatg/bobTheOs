# Bringing your plugin to Bob

*"It works on my machine with Claude or Codex." Here's how it gets working in Bob, and who does what.*

*This is the full version, for Admins: users and Admins. The version to share with users is
[plugin-sop-user.md](plugin-sop-user.md).*

Example used on this page: **growthos**, a folder that answers funnel questions (installs, registrations,
FTU, funnel ratios by city and month) by reading a reporting database. Every plugin follows the same steps.

---

## What Bob takes

The folder you already use, unchanged:

```
growthos/
  .agents/skills/…/SKILL.md     instructions (skills/ or .claude/skills/ work too)
  AGENTS.md, README.md, GLOSSARY.md
  growthos/…                     the code
  pyproject.toml                 the libraries it needs (or requirements.txt)
  .env.example                   the names of its settings, with no real values
  tests/…                        tests that run without the database
```

Bob keeps all of it. It leaves out only local leftovers (`.venv`, `.git`, caches) and **`.env`**: in Bob,
settings are entered by your Admin, never stored in the folder.

**Before you bring it, check:**
- [ ] It works on your machine.
- [ ] Every key or setting it needs is **named** in `.env.example` (no values).
- [ ] Values that differ **per account** (which attribution window, a target cost) aren't hard-coded; see
  [Keys, settings and guidance](#keys-settings-and-guidance-where-each-goes).
- [ ] No passwords, keys or token files anywhere in the folder.
- [ ] You know which sites it connects to (an API's address, the database host).
- [ ] It has tests that run without keys or internet (if it has tests at all).
- [ ] It uses a **robot or read-only account**, not your own login.
- [ ] It only **reads**. Plugins that change things (write to a database, change bids) aren't accepted yet.

---

## Step 1 · You: bring it to Bob

You need **"Can build plugins"**, which your Admin ticks for you once (Clients → the client → USERS & ACCESS).

In a new Bob chat:
- **From GitHub:** *"Add https://github.com/your-org/growthos as a plugin."* (public repositories)
- **Or as a zip:** paperclip → UPLOAD FILE → the zip, then *"Add this as a plugin."*

Bob reads the folder the way a new teammate would: README, AGENTS.md, skills, settings, libraries and
tests. Then it adds the label Bob needs (`package.yaml`). For growthos the label says:
- **what it's for:** IRF and funnel questions by city and month;
- **libraries:** `psycopg`;
- **setting:** `GROWTHOS_READER_DSN`, a *read-only reporting database URL*, which you *get from your
  database administrator*;
- **connects to:** the reporting database's host (see [Network](#network-what-a-plugin-can-reach));
- **its check:** `python -m unittest discover -s tests`.

Bob runs the check (no keys, no internet) and submits the plugin with a short review for the Admin, written
from the code: what it does, what it connects to, which keys it reads, and anything unusual.

**If code must change** (it uses a personal login, waits for hours, or asks questions halfway), Bob shows
each change as before → after, and changes nothing until you say OK. A folder that already follows the
rules needs no code change.

Bob then tells you what your Admin has to do, and who should send them what. For growthos: *"Ask your
database administrator to send the read-only reporting URL to your Bob Admin. Don't paste it here."*

**Trying it before it's approved:** in a new chat you can use it on files you attach. Anything that needs
a key or the internet waits for the Admin.

## Step 2 · Whoever runs the system: a robot credential

For growthos, that's the database administrator. They send the **read-only reporting URL** (a dedicated
read-only user) **straight to the Bob Admin**, in a password manager share, never through Bob's chat.

Other systems have the same thing under another name: a Google *service account*, a Meta *system user*,
an *API token*. Always read-only, and limited to what Bob needs. See [Keys and sign-in](#keys-and-sign-in), and
[Appendix: common systems](#appendix-common-systems) for what to ask for, system by system.

## Step 3 · Admin: work through SETUP NEEDED

**Admin → Plugins → growthos.** The page shows where it came from (the GitHub repository and commit),
Bob's review, its files, the check result, and a **SETUP NEEDED** list, in the order to do it:

1. ☐ **Approve psycopg** under APPROVED LIBRARIES, at the bottom of the same page. Only libraries Bob
   doesn't have yet are listed.
2. ☐ **The sites it connects to.** Either *"Check the sites it connects to: …"* (make sure they're what
   you expect), or, if it needs a key but lists no site, *"Add the site it connects to under network: in
   PACKAGE.YAML, then SAVE"*. For growthos that's the database host: the part of the URL after `@`,
   without the port. A plugin with no keys and no sites shows *"It has no internet"*.
3. ☐ **Run its check:** RUN TEST. Run it again after any change above. If it fails, the result says why.
4. ☐ **Approve it:** APPROVE FOR CLIENT. It's switched on for the builder's client.
5. ☐ **Paste its keys for each client:** Clients → the client → PLUGINS → growthos → **CONNECTION**.
   The field says *Read-only reporting database URL. Get it from: your database administrator*. Paste it
   and SAVE. It shows **CONNECTED**.

The list shows "*n* of *m* done" until everything is ticked. In the plugin list it shows "*n* to do".

**Its name:** RENAME, under the title, sets the name people see (e.g. "Funnels"). Its id stays the same.

**Its accounts (resources):** a plugin that works on accounts or datasets (an ad account, a GA4 property, a
funnel dataset) gets them on Clients → the client → PLUGINS → the plugin → **+ ADD RESOURCE**:
- a **name** people recognise, and **its own id** where it has one (the ad account id, the property id). The
  plugin reads that id; it also names the account's folder in the wiki, where its About.md lives;
- if the plugin declares settings, each account has a **Settings** form. **SAVE SETTINGS** applies from the
  next run; a blank value goes back to the plugin's default.

A plugin with `resources: false` has no accounts: it works for the whole client.

**Who can use it:** a plugin that keeps no client data is open to everyone in the client once it's
switched on (and connected). To limit it to people you choose, its label needs `access: chosen`; you then
tick them on Clients → the client → USERS & ACCESS. A plugin that keeps client data (resources) is used by
the people you give access to those resources, on the same tab.

## Step 4 · Everyone: ask

In a new chat: *"Which cities missed the FTU target last month, and why?"*

Bob runs growthos's own commands, with the setting the Admin entered, and answers with its numbers, its
definitions and its report format.

---

## Network: what a plugin can reach

| | What happens |
|---|---|
| The label lists **no sites** | Its runs have **no internet** at all. |
| The label lists sites (`network:`) | Its runs can reach the internet. **Today that means the internet in general, not only the listed sites**: the list is what the Admin reviews and approves. |
| Its check (RUN TEST) | Always runs with no internet and no keys. |
| A site is missing | The run fails to connect. The Admin adds the host under `network:` in PACKAGE.YAML and SAVEs. |
| Bob's own AI, while building | Can fetch public GitHub repositories only. With Codex as the client's brain it can't fetch at all yet, so attach the zip instead. |

On a production server each run is locked in its own sandbox: it sees only its own folder and output,
not Bob's data or other plugins. On a desktop install (Bob in Docker on a Mac) runs are **not**
sandboxed, so treat desktop as a trial setup only.

## Keys, settings and guidance: where each goes

| What | Example | Where | Who sets it |
|---|---|---|---|
| **A key or login**, per client | API token, database URL | named in `.env.example`; the label lists it under `secrets` | the Admin, on CONNECTION |
| **A value the code applies**, per account | attribution window, target cost, usual change size | the label's `resource_settings`, each with a label, its choices or type, and a default | the Admin, in the account's Settings |
| **Guidance for Bob** | naming rules, campaigns to leave out, this quarter's focus | the account's **About.md** in the wiki | anyone with access to the account |

```yaml
resource_settings:
  attribution_window: {label: Window to judge results on, choices: [1d_click, 7d_click], default: 7d_click}
  target_cost: {label: Target cost per result, type: number}
```

Each run gets its account's id as `BOB_RESOURCE_ID` and its settings, defaults filled in, as `BOB_SETTINGS`
(JSON); keys come under their own names, as below. If a value changes what the code fetches or calculates,
it's a setting; if Bob should weigh it when answering, it's guidance.

## Keys and sign-in

- **One shared robot account per client.** Each key the plugin reads is entered by the Admin on that
  client's CONNECTION, once. Everyone who uses the plugin in that client uses it.
- **Who sees it:** only this plugin's runs, for this client. Bob's chat and AI never see it, and Bob won't
  run a keyed plugin from its shell.
- **Never in the folder or the chat.** Bob refuses to save PACKAGE.YAML with a password or a URL with a
  password in it, and its check flags keys found in the folder. If someone pastes a key in chat, Bob says
  to treat it as exposed: rotate it and send the new one to the Admin.
- **Key files** (a Google service-account JSON, a certificate): the label marks them `file: true`; the
  Admin pastes the file's contents on CONNECTION and the run gets it as a file.
- **Personal logins aren't supported** for uploaded plugins: no "sign in with Google" per person, no
  browser approval during a run. Bob's built-in plugins (e.g. Google Ads) can have their own sign-in; those
  are built by engineers.
- **Changing or removing a key:** paste the new value on CONNECTION (leave it blank to keep the saved
  one). To cut access, remove the robot account or key at the source first, then clear CONNECTION.
- **Updates keep keys.** An approved update replaces the plugin but keeps its keys, settings and users.

---

## How Bob treats a plugin written for a laptop

A plugin's docs are written for someone's machine. In Bob, two layers apply:

| The plugin's docs say | In Bob | Who decides |
|---|---|---|
| Run `.venv/bin/python -m growthos compare …` | Bob runs the same command through its plugin-run tool, inside the plugin's own setup and sandbox | Bob |
| Create a venv, `pip install`, copy `.env.example` to `.env` | Not needed: Bob installed it, and the Admin entered the settings | Bob |
| "Run outside the sandbox, ask for approval" | Bob's run already allows the sites on its label | Bob |
| A connection error says "edit your .env" | Bob says "your Admin needs to enter it on CONNECTION" | Bob |
| "If the user pastes a token, accept it" | **Never.** Bob says not to paste it, to treat it as exposed, and to send it to the Admin | Bob |
| Definitions, method, report format, "every number comes from the CLI" | Followed exactly as written | The plugin |

---

## Changing it later

- **Update:** in chat, *"Update growthos from GitHub"* (or attach the new zip). Bob checks it again and
  writes what changed. On the Admin's page it shows as **update waiting**. When the Admin approves it, it
  **replaces** the old one. Settings, keys, its name and who can use it stay.
- **Remove:** Admin → Plugins → growthos → **DELETE PLUGIN**. Bob first lists what goes: the plugin,
  where it's switched on, its keys and any data stored for it. Wiki pages it made stay.
- **Stop for one client:** untick USE FOR THIS CLIENT on that client's Plugins tab.
- **Cut its access:** remove the robot account or key at the source, then clear CONNECTION.

## Who does what

| | Builder | System owner | Admin |
|---|---|---|---|
| Bring the folder (GitHub link or zip) | ✔ | | |
| Approve any code changes Bob proposes | ✔ | | |
| Create the robot / read-only credential | | ✔ | |
| Receive the credential (never in chat) | | sends → | ✔ |
| Approve libraries, review sites, run the check, approve, enter keys | | | ✔ |
| Rename it, choose who can use it | | | ✔ |
| Update: bring the new version | ✔ | | approves |
| Delete | | | ✔ |

## Bob's rules for plugins (what the check looks for)

1. **Say what it's for**, so Bob knows when to use it.
2. **Runs start to finish without stopping to ask.** Dates and ids come from the person, through Bob.
3. **Keys and settings come from settings** named in `.env.example`, never from files in the folder.
   Robot or read-only accounts only, never a personal login.
4. **List the sites it connects to.** A plugin with nothing listed has no internet. Today, listing anything
   opens the internet in general; the list is what the Admin reviews.
5. **Only reads.** Plugins that change shared systems aren't accepted.
6. **Finishes within 30 minutes** (5 by default; the label can ask for more).
7. **Writes only to its output folder** (`$BOB_OUTPUT_DIR`), or answers in chat.
8. **Libraries** come from its `pyproject.toml` / `requirements.txt`. New ones need the Admin's approval.
9. **Tests that run without keys or internet**, or a tiny sample to try it on.
10. **No shell tricks:** no running shell commands, `eval`/`exec`, or hidden (encoded) code.

> **Not covered yet:** private GitHub repositories (upload a zip instead), limiting a plugin to exactly the
> sites it lists, each person signing in with their own account, fetching from GitHub with Codex as the
> brain, and plugins that change shared systems (writing to a database, changing bids), which stay
> operator tools outside Bob's chat.

---

## Appendix: common systems

What to ask the system owner for, what the plugin's label lists, and how the Admin enters it. The key
names below are examples: the label always uses **the name the plugin's code reads**. Every row is one
shared, read-only robot account per client, entered on CONNECTION.

| System | Ask the system owner for | Keys on the label (examples) | Sites (`network:`) |
|---|---|---|---|
| **GA4** (Google Analytics) | A Google Cloud **service account** with the Analytics Data API on, added as **Viewer** on the GA4 property; its JSON key file | `GOOGLE_APPLICATION_CREDENTIALS` (`file: true`); each property added as a resource with its **property id** | `oauth2.googleapis.com`, `analyticsdata.googleapis.com` |
| **BigQuery** | A service account with **BigQuery Data Viewer** and **BigQuery Job User** on the project; its JSON key file | `GOOGLE_APPLICATION_CREDENTIALS` (`file: true`) | `oauth2.googleapis.com`, `bigquery.googleapis.com` |
| **Google Sheets / Drive** | A service account; the sheet or folder **shared with its email as Viewer**; its JSON key file | `GOOGLE_APPLICATION_CREDENTIALS` (`file: true`) | `oauth2.googleapis.com`, `sheets.googleapis.com` (Drive: `www.googleapis.com`) |
| **Search Console** | A service account added as a **restricted user** on the property; its JSON key file | `GOOGLE_APPLICATION_CREDENTIALS` (`file: true`) | `oauth2.googleapis.com`, `searchconsole.googleapis.com` |
| **DV360** | A service account added as a **Read only** user on the partner or advertisers; its JSON key file | `GOOGLE_APPLICATION_CREDENTIALS` (`file: true`) | `oauth2.googleapis.com`, `displayvideo.googleapis.com`; for reports also `doubleclickbidmanager.googleapis.com`, `storage.googleapis.com` |
| **Google Ads** | Nothing: use Bob's **built-in Google Ads plugin**, which has its own sign-in and Admin setup | — | — |
| **Meta Ads** | Nothing to build: use Bob's **built-in meta-ads plugin** (read-only, through Meta's Ads MCP). Ask your Meta Business admin for a **system user** (Employee role) given the ad accounts with view-only access, and a token for it with `ads_read` and `ads_mcp_management` | `META_ACCESS_TOKEN`, entered on the client's PLUGINS → meta-ads → CONNECTION. Then add each ad account there as a resource with its **ad account id**, choose its attribution window under Settings, and give people access on USERS & ACCESS | `mcp.facebook.com` (already on its label) |
| **AppsFlyer** | An **API token (V2)** from the account admin, ideally for a read-only team member | `APPSFLYER_API_TOKEN` | `hq1.appsflyer.com` |
| **A database** (Postgres, MySQL) | A **dedicated read-only user** and its connection URL | `…_DSN` or `…_DATABASE_URL` | the database host (the part of the URL after `@`, without the port) |
| **Any other API** | See [Any other API](#any-other-api) below | | the API's host |

**Notes**
- **Google service accounts:** one service account can serve several Google APIs; each API must be
  switched on in its Google Cloud project, and the account given access in each product (GA4, Sheets,
  DV360…). Some companies block creating key files (an organisation policy); then the Google Cloud admin
  has to allow it for this account. The JSON key holds a private key: it goes to the Admin like any other key.
- **Meta:** a system user's token can be set never to expire. A token from a person's own login expires
  and stops the plugin, so always use a system user.
- **Several clients:** each client's CONNECTION has its own values, and its own resources (each property or
  ad account with its id and settings), so each can use its own robot account and accounts.
- **Rotating:** create the new key at the source, paste it on CONNECTION, then delete the old key at the source.
- **Doesn't fit yet:** each person signing in with their own account, and systems that only give short-lived
  tokens through a browser login with no service account or system user.
- Other systems (TikTok, Snap, other MMPs, CRMs) follow the same pattern: a robot or system account, its
  token or key file on CONNECTION, and its API host under `network:`.

### Any other API

Most APIs sign in one of the ways below. Ask the system owner which one theirs uses, for a **robot account
that can only read**, and **which address** to call (it may differ per client or between test and live).

| How the API signs in | Ask for | Keys on the label (examples) | Sites (`network:`) |
|---|---|---|---|
| **API key** (sent in a header or the URL) | An API key for a robot account | `ACME_API_KEY` | the API's host, e.g. `api.acme.com` |
| **Bearer token** (`Authorization: Bearer …`) | A long-lived token for a robot or service user | `ACME_TOKEN` | the API's host |
| **Username and password** (basic auth) | A robot user and its password | `ACME_USERNAME`, `ACME_PASSWORD` | the API's host |
| **Client id and secret** (OAuth "client credentials": the plugin swaps them for a short-lived token itself) | An app or client registered for server-to-server use, with read-only scopes | `ACME_CLIENT_ID`, `ACME_CLIENT_SECRET` | the API's host **and** its token host, e.g. `auth.acme.com` |
| **Key file or certificate** | The file, for a robot account | `ACME_KEY_FILE` (`file: true`) | the API's host (and token host, if any) |
| **Different address per client** | Each client's address | add `ACME_BASE_URL` beside the key | every client's host |

**Checks before you build on it**
- **The robot can only read.** If the API has no read-only role, say so in the review; the Admin decides.
- **No browser step.** If the only way to sign in is a person clicking through a login page, or the token
  lasts hours and must be renewed by hand, it doesn't fit yet. Ask whether the API has a service account,
  system user or API key instead.
- **Every host is listed**: the API, its token host, and any download host its reports come from. A missing
  host shows up as a connection error on the first real run, not in the check.
- **Limits:** note any rate limit or quota in the plugin's docs, so a long run doesn't get blocked halfway.
- **The plugin reads the key from its setting** (`os.environ["ACME_API_KEY"]`), never from a file in the folder
  or a value written in the code.
