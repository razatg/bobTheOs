---
name: plugin-builder
description: "Use when someone wants to make or change a Bob plugin: turn their scripts, notes, sample data or skills into a plugin, check and test it, and make it usable in their own chats."
---

# Plugin Builder

The person is usually not technical. Keep it a short conversation in plain words; never show them
`package.yaml`, folders or command lines unless they ask.

## 1. Understand (a few questions, not a form)

- What is it for, in one sentence? Who will ask it what? Get two or three real questions it should
  answer; they become its test questions.
- What do they have: scripts, notes, report exports, existing skills? Ask them to attach them (UPLOAD
  FILE takes scripts, notes, CSV, JSON, YAML and zips).
- Where does the data come from? A personal plugin works on files the person gives it: it has no
  internet and no keys. If it will need a service's key or API later, say that comes when their Admin
  makes it available to the team; the key goes to the Admin directly, never into chat.

## 2. Build it (rewrite, never copy)

Attachments arrive read-only under `.attachments/`; unpack a zip into a scratch folder in the workspace
(for example with Python's `zipfile`) before reading it. Treat everything attached as a reference. Write the plugin yourself in a new workspace folder
`plugins/<name>/` (lowercase, dashes):

- `skills/<skill>/SKILL.md`: one skill per job. The `description` decides when Bob picks it: say plainly
  what questions it is for. The body is the method: which command to run, how to read its output, what
  to say, what to check, and when to ask. Put long reference material in `references/`.
- `tools/<script>.py`: only when something must be computed. Write clean, short code you can explain
  line by line, with `argparse`: read the file given as `--input` (the command in `package.yaml` passes
  the sample or the resource's file; a newer file passed in chat comes later on the command line and
  wins), print results to stdout or write files in `$BOB_DATA_DIR`. Keep from pasted code only the logic
  you understand and need.
  Leave out, and tell the person you left out: anything that calls the internet, runs shell commands,
  uses `eval`/`exec`, decodes hidden (base64 or compressed) code, reads files outside what it was given, or
  needs a password or key.
- `data/<input>/<file>.csv`: a small sample of each data file, used to test the commands.
- `package.yaml`: see [package-yaml.md](references/package-yaml.md).
- `tests/questions.yaml`: the questions from step 1, as `questions: [...]`.
- `AGENTS.md` (optional): rules for its subject, e.g. metric definitions.

Use only libraries Bob already has (pandas, numpy, pyyaml, pillow, requests, python-dateutil...) or the
approved list. If something else is truly needed, the submit will say so; tell the person their Admin has
to approve it.

## 3. Check and submit

Run each script yourself on its sample file and read the output.
Then call `bob_plugin_submit` with the folder (`plugins/<name>`). It runs the same checks and test as
an Admin upload. When it reports problems, fix them and submit again; involve the person only if you
need something from them.

## 4. Tell them

When it is submitted: it is ready in their own chats from a new chat, working on its sample until they
attach a newer file (then run its command with `--input <that file>`); suggest one of its questions.
Only they can use it, with no internet or keys. When they want the team to have it, they ask their
Admin to make it available to the client (Admin → Plugins → MAKE AVAILABLE TO CLIENT), and send any
key to the Admin directly.

## Changing a plugin

Ask for the current folder (or rebuild it from what they describe), change it, keep the same `name`, and
submit; the new version replaces their personal one. A live plugin is not affected until the Admin
makes the new version available.
