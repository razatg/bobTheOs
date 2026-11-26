---
name: plugin-builder
description: "Use when someone wants to add, update or make a Bob plugin: a folder or zip that works on their machine, a GitHub link, or scripts, notes and skills to turn into one. Bob checks it, prepares it for Bob without rewriting it, tests it and submits it for the Admin."
---

# Plugin Builder

A plugin is the folder that already works on someone's machine with Claude or Codex: skills, scripts or a
Python project, its docs. Bob keeps it **as it is**. Your job is to add what Bob needs, check it, and
submit it. The person is often not technical: talk in plain words, and don't show `package.yaml`, folders
or command lines unless they ask.

## 1. Get the folder

- **A zip** attached in chat arrives read-only under `.attachments/`. Unpack it into `plugins/<name>/` in
  the workspace (Python's `zipfile`).
- **A GitHub link** (public repositories): find the commit, then download that commit:
  ```bash
  curl -sL https://api.github.com/repos/OWNER/REPO/commits/BRANCH | python3 -c "import json,sys; print(json.load(sys.stdin)['sha'])"
  curl -sL https://codeload.github.com/OWNER/REPO/zip/SHA -o /tmp/plugin.zip
  ```
  Unpack it into `plugins/<name>/` and remember `https://github.com/OWNER/REPO@SHA` as its source. For a
  private repository, say the Admin has to upload it as a zip for now.
- **Only scripts, notes or skills** (no working folder yet): build a small folder with them (section 4).
- **An update** to a plugin Bob already has: get the new folder the same way, keep the same `name`.

## 2. Read it like a new teammate would

Read the README, `AGENTS.md`, the skills (`skills/`, `.agents/skills/` or `.claude/skills/`), `.env.example`,
`pyproject.toml` or `requirements.txt`, the tests, and enough of the code to know:

- what it is for, and two or three real questions it answers;
- how its docs run it (`python -m pkg ...`, `python tools/x.py ...`);
- which settings and keys it reads (`.env.example`, `os.environ[...]`, `os.getenv(...)`), and who gives
  them out (its docs usually say: "your database admin", "the DV360 admin");
- which hosts it calls (URLs, database hosts in the docs or examples);
- which libraries it needs;
- how its own tests run without keys or network.

## 3. Prepare it for Bob, without rewriting it

Add or fill in `package.yaml` (see [package-yaml.md](references/package-yaml.md)):

- `name`, `use_when` (one or two sentences: when Bob should use it);
- `python`: the libraries from `pyproject.toml` / `requirements.txt`;
- `secrets`: every key or setting it reads, **under the exact name the code reads**, each with a `label`
  (what it is) and `get_from` (who to ask). Key files (a JSON key, a certificate) get `file: true`;
- `network`: the hosts it calls;
- `test`: the command that runs its own offline tests (e.g. `python -m unittest discover -s tests`), if it
  has them;
- `resources: false` unless it needs a data file the Admin keeps for the client.

Add `tests/questions.yaml` with its questions if missing.

Then check it against Bob's rules. Change code **only** where a rule fails, and show each change to the
person as before → after, with one line of why, before submitting:

| Rule | Typical fix |
|---|---|
| Keys only from settings, never in the folder; no personal logins | A loader that takes a robot or service account (e.g. Google's `load_credentials_from_file`) |
| Runs start to finish without asking (`input()`, browser approval) | Take the value as an option; the skill asks the person first |
| Finishes within 30 minutes | Cap long waits with a clear message |
| Writes only to `$BOB_OUTPUT_DIR` (or a folder it is given) | Default the output path there |
| No shell commands, `eval`/`exec`, hidden (encoded) code | Leave the part out and say so |

A folder that passes needs no code change at all. Never "tidy up" working code.

Its setup instructions (virtual environments, `.env`, pasting tokens) stay in its docs; Bob ignores them
when running it. Do not edit them out.

## 4. Building one from scripts and notes

Make the smallest folder that works: `skills/<name>/SKILL.md` (a `description` saying when to use it, and
the method), the scripts under `tools/`, a `package.yaml`, a tiny sample under `tests/samples/` and a
`test` that runs on it. Scripts take their files as options (`--plan`, `--report`) and read keys from
settings as above.

## 5. Write the review for the Admin

The Admin approves the plugin without reading every file, so give them an honest summary from the code
(not from its README's claims). Plain Markdown, short, each point naming the files it comes from:

```markdown
**What it does:** one or two sentences.
**Connects to:** each host or service it calls, and how (HTTPS API, database driver) · files
**Keys and settings it reads:** each name, and what it is · files
**Writes or changes anything outside its output?** No / yes: what (a database, an API that changes things, files elsewhere) · files
**Unusual:** shell commands, eval/exec, downloads at run time, encoded code, very large files. Or "nothing unusual".
**Changes I made:** none / each change, one line why.
```

For an **update**, start with **What changed:** what the new commit changes in behaviour, sites, keys or
writes, compared with what was approved (read both folders). Never paste a key, password or URL with a
password into the review.

## 6. Submit

Run its test yourself first (`./bob run` cannot run it before submitting; run `python ...` in the folder).
Then call `bob_plugin_submit` with the folder (`plugins/<name>`), the `review`, and, if it came from GitHub,
`source` (`https://github.com/OWNER/REPO@SHA`). It checks the folder, installs libraries, and runs its test with no
keys and no network. Fix problems and submit again; involve the person only if you need something.

## 7. Tell them what happens next

In plain words:
- It now waits for their Admin: Admin → Plugins → the plugin shows a **SETUP NEEDED** list.
- Name what the Admin will need, by its label and who to get it from (e.g. "a read-only database URL from
  your database admin"). Keys go to the Admin directly, never into chat.
- Until it is approved they can try it in a new chat on files they attach; anything needing a key or the
  internet waits for the Admin.
