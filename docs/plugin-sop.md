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
- [ ] It has tests that run without keys or internet (if it has tests at all).
- [ ] It uses a **robot or read-only account**, not your own login.

---

## Step 1 · You: bring it to Bob

You need **"Can build plugins"**, which your Admin ticks for you once.

In a new Bob chat:
- **From GitHub:** *"Add https://github.com/your-org/growthos as a plugin."* (public repositories)
- **Or as a zip:** paperclip → UPLOAD FILE → the zip, then *"Add this as a plugin."*

Bob reads the folder the way a new teammate would: README, AGENTS.md, skills, settings, libraries and
tests. Then it adds the label Bob needs (`package.yaml`). For growthos the label says:
- **what it's for:** IRF and funnel questions by city and month;
- **libraries:** `psycopg`;
- **setting:** `GROWTHOS_READER_DSN`, a *read-only reporting database URL*, which you *get from your
  database administrator*;
- **connects to:** the reporting database's host;
- **its check:** `python -m unittest discover -s tests`.

Bob runs the check (no keys, no internet) and submits the plugin.

**If code must change** (it uses a personal login, waits for hours, or asks questions halfway), Bob shows
each change as before → after, and changes nothing until you say OK. A folder that already follows the
rules needs no code change.

Bob then tells you what your Admin has to do, and who should send them what. For growthos: *"Ask your
database administrator to send the read-only reporting URL to your Bob Admin. Don't paste it here."*

## Step 2 · Whoever runs the system: a robot credential

For growthos, that's the database administrator. They send the **read-only reporting URL** (a dedicated
read-only user) **straight to the Bob Admin**, in a password manager share, never through Bob's chat.

Other systems have the same thing under another name: a Google *service account*, a Meta *system user*,
an *API token*. Always read-only, and limited to what Bob needs.

## Step 3 · Admin: work through SETUP NEEDED

**Admin → Plugins → growthos.** The page shows where it came from (the GitHub repository and commit),
what it's for, its files, the check result, and a **SETUP NEEDED** list:

- ☐ **Approve psycopg** under APPROVED LIBRARIES, at the bottom of the same page. Only libraries Bob
  doesn't have yet are listed.
- ☑ **Its check passed.**
- ☐ **Approve it for the client.** The hint shows what it connects to, e.g. the database host. Click
  **APPROVE FOR CLIENT**: it's switched on for the builder's client.
- ☐ **Enter its keys for each client.** Go to Clients → the client → Plugins → growthos → **CONNECTION**.
  The field says *Read-only reporting database URL. Get it from: your database administrator*. Paste it
  and SAVE. It shows **CONNECTED**. Only this plugin's runs, for this client, get it; Bob's chat never sees it.

The list shows "*n* of 4 done" until everything is ticked. Then decide who can use it: everyone in the
client, or only people you tick.

## Step 4 · Everyone: ask

In a new chat: *"Which cities missed the FTU target last month, and why?"*

Bob runs growthos's own commands, with the setting the Admin entered, and answers with its numbers, its
definitions and its report format.

---

## How Bob treats a plugin written for a laptop

A plugin's docs are written for someone's machine. In Bob, two layers apply:

| The plugin's docs say | In Bob | Who decides |
|---|---|---|
| Run `.venv/bin/python -m growthos compare …` | Bob runs it the same way, inside the plugin's own setup (`./bob run growthos python -m growthos compare …`) | Bob |
| Create a venv, `pip install`, copy `.env.example` to `.env` | Not needed: Bob installed it, and the Admin entered the settings | Bob |
| "Run outside the sandbox, ask for approval" | Bob's run already allows the hosts on its label | Bob |
| A connection error says "edit your .env" | Bob says "your Admin needs to enter it on CONNECTION" | Bob |
| "If the user pastes a token, accept it" | **Never.** Bob says not to paste it, to treat it as exposed, and to send it to the Admin | Bob |
| Definitions, method, report format, "every number comes from the CLI" | Followed exactly as written | The plugin |

---

## Changing it later

- **Update:** in chat, *"Update growthos from GitHub"* (or attach the new zip). Bob checks it again. On
  the Admin's page it shows as **update waiting**. When the Admin approves it, it **replaces** the old one.
  Settings, keys and who can use it stay.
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
| Approve libraries, approve the plugin, enter keys, choose users | | | ✔ |
| Update: bring the new version | ✔ | | approves |
| Delete | | | ✔ |

## Bob's rules for plugins (what the check looks for)

1. **Say what it's for**, so Bob knows when to use it.
2. **Runs start to finish without stopping to ask.** Dates and ids come from the person, through Bob.
3. **Keys and settings come from settings** named in `.env.example`, never from files in the folder.
   Robot or read-only accounts only, never a personal login.
4. **List what it connects to.** A plugin with nothing listed has no internet. Today, listing anything
   opens the internet in general; the list is what the Admin reviews.
5. **Finishes within 30 minutes.**
6. **Writes only to its output folder** (`$BOB_OUTPUT_DIR`), or answers in chat.
7. **Libraries** come from its `pyproject.toml` / `requirements.txt`. New ones need the Admin's approval.
8. **Tests that run without keys or internet**, or a tiny sample to try it on.
9. **No shell tricks:** no running shell commands, `eval`/`exec`, or hidden (encoded) code.

> **Not covered yet:** private GitHub repositories (upload a zip instead), limiting a plugin to exactly the
> hosts it lists, each person signing in with their own account, and plugins that change shared systems
> (writing to a database, changing bids), which stay operator tools outside Bob's chat.
