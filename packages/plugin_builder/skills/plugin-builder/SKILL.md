---
name: plugin-builder
description: "Use when someone wants to add or update a Bob plugin from a GitHub link (a repository, or a folder of one) or a zip. Bob takes a plugin as it is: it checks it, runs its test and submits it for the Admin. It does not make plugins or change their code."
---

# Plugin Builder

Bob takes plugins **as they are**. A plugin is a GitHub repository, or a folder of one, or a zip, with a
`package.yaml` at its top that meets Bob's contract. Your job is to fetch it, check it, explain it to the
Admin and submit it. You never write a `package.yaml`, never add files to it and never change its code: what
the Admin approves must be exactly what is in the repository. The person is often not technical: talk in plain
words, and don't show `package.yaml`, folders or command lines unless they ask.

## 1. Fetch it

- **A GitHub link** (public repositories): a repository (`https://github.com/OWNER/REPO`), a branch or tag of
  it (`.../tree/v1.4.0`) or a folder in it (`.../tree/main/google-ads`, `.../tree/google-ads/v1.4.0/google-ads`).
  Fetch it with the `bob_plugin_fetch` tool (Bob downloads it; never curl or git it yourself): it gets one
  exact commit into `plugins/<name>/` and refuses a folder without `package.yaml`.
  It returns the folder, the commit and the `source` to submit (`https://github.com/OWNER/REPO@SHA`, with `:FOLDER` for a
  folder of the repository). Prefer a tag (a release) to a branch: say so if they gave a branch.
  A **private** repository: Bob cannot fetch it yet; the Admin uploads it as a zip on Admin → Plugins.
- **A zip** attached in chat arrives read-only under `.attachments/`. Unpack it into `plugins/<name>/` in the
  workspace (Python's `zipfile`). It must have `package.yaml` at its top (or in its one top folder).
- **An update** to a plugin Bob already has: fetch the new tag or commit the same way; its `name` stays.

## 2. Not a plugin? Stop and say what is missing

If there is no `package.yaml`, or Bob's check below finds errors, **do not fix it**. Tell the person, in plain
words, what is missing and that its author must add it in the repository and push a new commit or tag. Point
them to Bob's plugin user guide (`docs/plugin-sop-user.md` in Bob's repository), which has the checklist, and to
the plugin template in Bob's repository (`contract/template`), which is the easiest start. A repository can run
the same check on every push with Bob's GitHub Action (`razatg/bobTheOs/contract@ver_1.3`). Never offer to
write the missing parts yourself.

## 3. Read it like a new teammate would

Read its README, `CHANGELOG.md`, `AGENTS.md`, `package.yaml`, the skills (`skills/`), `pyproject.toml`, the
tests, and enough of the code to know, from the code and not from its README's claims:

- what it is for, and two or three real questions it answers;
- which settings and keys it reads (`os.environ[...]`, `os.getenv(...)`) and whether `package.yaml` declares
  each of them (see [package-yaml.md](references/package-yaml.md));
- which hosts it calls, and whether `package.yaml` lists each under `network`;
- whether it writes or changes anything outside its own data folder;
- anything unusual: shell commands, `eval`/`exec`, downloads at run time, encoded code, very large files.

Something the code does that `package.yaml` does not declare (a key it reads, a host it calls) is a problem for
its author, like a missing `package.yaml`: say what, and stop.

## 4. Write the review for the Admin

The Admin approves the plugin without reading every file, so give them an honest summary from the code. Plain
Markdown, short, each point naming the files it comes from:

```markdown
**What it does:** one or two sentences.
**Source:** the repository, folder, tag and commit.
**Connects to:** each host or service it calls, and how (HTTPS API, database driver) · files
**Keys and settings it reads:** each name, and what it is · files
**Writes or changes anything outside its output?** No / yes: what (a database, an API that changes things, files elsewhere) · files
**Unusual:** shell commands, eval/exec, downloads at run time, encoded code, very large files. Or "nothing unusual".
```

For an **update**, start with **What changed:** what the new commit changes in behaviour, sites, keys or writes,
compared with what was approved (read both folders, and its `CHANGELOG.md` entry). Never paste a key, password
or URL with a password into the review.

## 5. Submit

Call `bob_plugin_submit` with the folder (`plugins/<name>`), the `review`, and, if it came from GitHub, the
`source` bob_plugin_fetch returned. Bob checks it, installs its libraries (exactly its `uv.lock` when it has one)
and runs its test there, with no keys and no network. Do not run its test or install anything in your own shell
first: your shell has none of its libraries, so failures there say nothing about the plugin. Only the result of
`bob_plugin_submit` counts. If Bob refuses it, tell the person what its author must fix (section 2); never
change the plugin to get it through.

## 6. Tell them what happens next

In plain words:
- It now waits for their Admin: Admin → Plugins → the plugin shows a **SETUP NEEDED** list.
- Name what the Admin will need, by its label and who to get it from (e.g. "a read-only database URL from your
  database admin"). Keys go to the Admin directly, never into chat.
- Until it is approved they can try it in a new chat on files they attach; anything needing a key or the
  internet waits for the Admin.
- Updates: its author releases a new tag; they bring the link here again.
