# Bringing your plugin to Bob

*"It works on my machine with Claude or Codex." Here's how it gets working in Bob, and who does what.*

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
an *API token*. Always read-only, and limited to what Bob needs. See [Keys and sign-in](#keys-and-sign-in).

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
