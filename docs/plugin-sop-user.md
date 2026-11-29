# Bringing your plugin to Bob

*"It works on my machine with Claude or Codex." Here's how to get it working in Bob.*

Example used on this page: **growthos**, a folder that answers funnel questions (installs, registrations,
FTU, funnel ratios by city and month) by reading a reporting database. Every plugin follows the same steps.

**In short:** you bring the folder, whoever runs the system sends a read-only key to your Bob Admin, and the
Admin approves it. Then everyone in your team can ask.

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
keys and settings are entered by your Admin, never stored in the folder.

**Before you bring it, check:**
- [ ] It works on your machine.
- [ ] Every key or setting it needs is **named** in `.env.example` (no values).
- [ ] Values that differ **per account** (which attribution window, a target cost) aren't hard-coded. Tell Bob
  which they are and a sensible default: they become settings your Admin chooses for each account.
- [ ] No passwords, keys or token files anywhere in the folder.
- [ ] You know which sites it connects to (an API's address, the database host).
- [ ] It has tests that run without keys or internet (if it has tests at all).
- [ ] It uses a **robot or read-only account**, not your own login.
- [ ] It only **reads**. Plugins that change things (write to a database, change bids) aren't accepted yet.

---

## Step 1 · Bring it to Bob

You need **"Can build plugins"**. Ask your Bob Admin to tick it for you (once).

In a new Bob chat:
- **From GitHub:** *"Add https://github.com/your-org/growthos as a plugin."* (public repositories only)
- **Or as a zip:** paperclip → UPLOAD FILE → the zip, then *"Add this as a plugin."* Use a zip for private
  repositories.

Bob reads the folder the way a new teammate would, adds the label Bob needs, runs its tests (with no keys
and no internet) and sends it to your Admin with a short review. For growthos, the label says:
- **what it's for:** IRF and funnel questions by city and month;
- **libraries:** `psycopg`;
- **setting:** a *read-only reporting database URL*, which you *get from your database administrator*;
- **connects to:** the reporting database's host.

**If code must change** (it uses a personal login, waits for hours, or asks questions halfway), Bob shows
each change as before → after, and changes nothing until you say OK. A folder that already follows the
rules needs no change.

Bob then tells you who should send what to your Admin. For growthos: *"Ask your database administrator to
send the read-only reporting URL to your Bob Admin. Don't paste it here."*

**Trying it before it's approved:** in a new chat you can use it on files you attach. Anything that needs
a key or the internet waits for your Admin.

## Step 2 · Get the key to your Admin (never through chat)

Ask whoever runs the system (for growthos, the database administrator) for a **robot or read-only
account** for Bob, and to send its key **straight to your Bob Admin**, for example in a password manager
share.

Other systems call it something else: a Google *service account*, a Meta *system user*, an *API token*.
Always read-only, and limited to what Bob needs. The [appendix](#appendix-what-to-ask-for) says what to ask
for, system by system.

**Never paste a key, password or database URL into Bob's chat.** If you do by mistake, treat it as exposed:
ask for a new one, and send that to your Admin.

## Step 3 · Your Admin approves it

Your Admin checks the libraries and sites it uses, runs its check, approves it for your team and enters
its key. You don't need to do anything, but they may ask you about the sites it connects to, or why a
check failed.

## Step 4 · Ask

In a new chat: *"Which cities missed the FTU target last month, and why?"*

Bob runs growthos's own commands and answers with its numbers, its definitions and its report format.

---

## Updating it

In chat: *"Update growthos from GitHub"* (or attach the new zip). Bob checks it again and tells your Admin
what changed. When they approve it, it replaces the old version. Its keys and who can use it stay the same.

To remove a plugin or stop using it, ask your Admin.

## How Bob runs a plugin written for a laptop

| Your plugin's docs say | In Bob |
|---|---|
| Run `.venv/bin/python -m growthos compare …` | Bob runs the same command, inside the plugin's own setup |
| Create a venv, `pip install`, copy `.env.example` to `.env` | Not needed: Bob installs it, and your Admin enters the keys |
| A connection error says "edit your .env" | Bob says your Admin needs to enter the key |
| "If the user pastes a token, accept it" | **Never.** Bob says not to paste it and to send it to your Admin |
| Definitions, method, report format | Followed exactly as written |

## Network and keys: what to know

- **Sites:** a plugin can only use the internet if its label lists the sites it connects to. Tell Bob every
  site: the API, any sign-in site, and any site reports download from. A missing one shows up as a
  connection error on the first real run.
- **One shared robot account per team:** everyone using the plugin in your team uses the key your Admin
  entered. Personal logins ("sign in with Google" for each person, approving in a browser during a run)
  aren't supported for plugins you bring.
- **Bob's AI never sees the key.** Only the plugin's own runs get it.
- **Accounts:** if the plugin works on accounts (ad accounts, GA4 properties), your Admin adds each one with
  its **id**, so have the ids ready. Each account can have its own settings, chosen by the Admin.
- **Guidance goes in the wiki, not the code:** naming rules, campaigns to leave out, this quarter's focus go
  in the account's **About.md**, which anyone with access to the account can edit. Bob reads it before working
  on that account.

## Bob's rules for plugins (what the check looks for)

1. **Say what it's for**, so Bob knows when to use it.
2. **Runs start to finish without stopping to ask.** Dates and ids come from the person, through Bob.
3. **Keys and settings come from settings** named in `.env.example`, never from files in the folder.
   Robot or read-only accounts only, never a personal login.
4. **Lists the sites it connects to.** A plugin with nothing listed has no internet.
5. **Only reads.** Plugins that change shared systems aren't accepted.
6. **Finishes within 30 minutes** (5 by default; the label can ask for more).
7. **Writes only to its output folder** (`$BOB_OUTPUT_DIR`), or answers in chat.
8. **Libraries** come from its `pyproject.toml` / `requirements.txt`. New ones need your Admin's approval.
9. **Tests that run without keys or internet**, or a tiny sample to try it on.
10. **No shell tricks:** no running shell commands, `eval`/`exec`, or hidden (encoded) code.

> **Not covered yet:** private GitHub repositories (upload a zip instead), each person signing in with
> their own account, fetching from GitHub when your team's Bob uses Codex (attach a zip instead), and
> plugins that change shared systems (writing to a database, changing bids).

---

## Appendix: what to ask for

What to ask the system owner for, and which sites the plugin connects to. Whatever they give you goes to
your Bob Admin, never into chat. The key names are examples: Bob uses **the name your plugin's code reads**.

| System | Ask the system owner for | Key names (examples) | Sites it connects to |
|---|---|---|---|
| **GA4** (Google Analytics) | A Google Cloud **service account** with the Analytics Data API on, added as **Viewer** on the GA4 property; its JSON key file | `GOOGLE_APPLICATION_CREDENTIALS` (a key file) | `oauth2.googleapis.com`, `analyticsdata.googleapis.com` |
| **BigQuery** | A service account with **BigQuery Data Viewer** and **BigQuery Job User** on the project; its JSON key file | `GOOGLE_APPLICATION_CREDENTIALS` (a key file) | `oauth2.googleapis.com`, `bigquery.googleapis.com` |
| **Google Sheets / Drive** | A service account; the sheet or folder **shared with its email as Viewer**; its JSON key file | `GOOGLE_APPLICATION_CREDENTIALS` (a key file) | `oauth2.googleapis.com`, `sheets.googleapis.com` (Drive: `www.googleapis.com`) |
| **Search Console** | A service account added as a **restricted user** on the property; its JSON key file | `GOOGLE_APPLICATION_CREDENTIALS` (a key file) | `oauth2.googleapis.com`, `searchconsole.googleapis.com` |
| **DV360** | A service account added as a **Read only** user on the partner or advertisers; its JSON key file | `GOOGLE_APPLICATION_CREDENTIALS` (a key file) | `oauth2.googleapis.com`, `displayvideo.googleapis.com`; for reports also `doubleclickbidmanager.googleapis.com`, `storage.googleapis.com` |
| **Google Ads** | Nothing to build: Bob has a **built-in Google Ads plugin**. Ask your Admin | — | — |
| **Meta Ads** | Nothing to build: Bob has a **built-in Meta Ads plugin**. Your Meta Business admin creates a **system user** with view-only access to the ad accounts and a token for it, and sends it to your Bob Admin, with the **ad account id** of each account Bob should read | — | — |
| **AppsFlyer** | An **API token (V2)** from the account admin, ideally for a read-only team member | `APPSFLYER_API_TOKEN` | `hq1.appsflyer.com` |
| **A database** (Postgres, MySQL) | A **dedicated read-only user** and its connection URL | `…_DSN` or `…_DATABASE_URL` | the database host (the part of the URL after `@`, without the port) |
| **Any other API** | See [Any other API](#any-other-api) below | | the API's host |

**Notes**
- **Google service accounts:** one service account can serve several Google APIs; each API must be switched
  on in its Google Cloud project, and the account given access in each product. Some companies block
  creating key files; then the Google Cloud admin has to allow it for this account.
- **Meta:** always a system user's token, set never to expire. A token from a person's own login expires and
  stops working.
- **Doesn't fit yet:** each person signing in with their own account, and systems that only give short-lived
  tokens through a browser login, with no service account or system user.
- Other systems (TikTok, Snap, other MMPs, CRMs) work the same way: a robot or system account, its token or
  key file sent to your Admin, and its API's site listed.

### Any other API

Most APIs sign in one of the ways below. Ask the system owner which one theirs uses, for a **robot account
that can only read**, and **which address** to call (it may differ per team, or between test and live).

| How the API signs in | Ask for | Key names (examples) | Sites it connects to |
|---|---|---|---|
| **API key** (sent in a header or the URL) | An API key for a robot account | `ACME_API_KEY` | the API's host, e.g. `api.acme.com` |
| **Bearer token** (`Authorization: Bearer …`) | A long-lived token for a robot or service user | `ACME_TOKEN` | the API's host |
| **Username and password** (basic auth) | A robot user and its password | `ACME_USERNAME`, `ACME_PASSWORD` | the API's host |
| **Client id and secret** (the plugin swaps them for a short-lived token itself) | An app registered for server-to-server use, with read-only access | `ACME_CLIENT_ID`, `ACME_CLIENT_SECRET` | the API's host **and** its sign-in host, e.g. `auth.acme.com` |
| **Key file or certificate** | The file, for a robot account | `ACME_KEY_FILE` (a key file) | the API's host (and sign-in host, if any) |
| **Different address per team** | Each team's address | add `ACME_BASE_URL` beside the key | every team's host |

**Checks before you build on it**
- **The robot can only read.** If the API has no read-only role, tell Bob; it says so in the review, and
  your Admin decides.
- **No browser step.** If the only way to sign in is a person clicking through a login page, or the token
  lasts hours and must be renewed by hand, it doesn't fit yet. Ask whether the API has a service account,
  system user or API key instead.
- **Every site is listed:** the API, its sign-in site, and any site its reports download from.
- **Limits:** note any rate limit or quota in the plugin's docs, so a long run doesn't get blocked halfway.
- **The plugin reads the key from its setting** (`os.environ["ACME_API_KEY"]`), never from a file in the
  folder or a value written in the code.

---

*Admins: the full version, with the Admin's setup steps, is `docs/plugin-sop.md`.*
