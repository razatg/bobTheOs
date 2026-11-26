# Bringing your plugin to Bob

*"It works on my machine." Here's how it gets to work in Bob, and who does what.*

This page follows one real folder from upload to first answer: a DV360 pacing plugin. Every plugin goes
through the same steps.

---

## The folder you start with

```
dv360/
  skills/dv-gen-report/SKILL.md   instructions: how to check pacing
  tools/dv360.py                  the script that fetches DV360 data and does the maths
  AGENTS.md                       notes: rules for this subject
  package.yaml                    (empty)
  tests/questions.yaml            (empty)
```

On your laptop it works. You run it with Claude, your own DV360 login file sits somewhere on your machine,
and the script fetches the report and recommends CPM changes.

In Bob, three things are different:
- **Many people use it,** so it can't use *your* login.
- **It runs in a locked room.** It sees only its own files and the files it's given, and has no internet
  unless its label lists the websites it talks to.
- **Bob needs a label,** so it knows what the plugin is for and what it needs.

Getting it ready means a short list of changes, and usually no change to how it works.

---

## Step 1 · You: upload it

In a Bob chat, attach the zip and say: *"This works on my machine. Please get it ready for Bob."*

Bob checks it against the rules (at the end of this page) and replies with a list like this:

> **Ready to fill in for you (no change to how it works):**
> - The label is empty. I'll fill in its name, what it's for, the add-ons it uses (pandas, Google's libraries)
>   and the sites it contacts.
> - There are no test questions. I suggest: "How is pacing for the campaign?", "Which cities should change CPM?"
> - There's no sample to test with. I'll make a tiny made-up plan and delivery report.
> - The instructions point to `../../tools/dv360.py`, which won't exist in Bob. I'll point them to the right place.
>
> **Small code changes, for you to approve:**
> - `build_clients` logs in with a *personal* login file. I'll switch it to Google's loader that also accepts
>   a robot account. (1 line)
> - `run_saved_query` can wait up to 5 hours for DV360. Bob stops runs at 30 minutes, so I'll make it stop at
>   25 with a clear message. (1 line)
>
> **For your Admin:**
> - It needs a DV360 key, which the label calls `DV360_TOKEN_FILE`. Ask whoever runs DV360 for a robot account
>   (see Step 3) and send its key to your Admin, **not here**.
> - It contacts 4 Google sites; they're listed on its label.

## Step 2 · You: approve and test

1. Read the code changes. They're shown as before and after, and nothing else in your code changes.
   Reply *"OK"*, or ask about any of them.
2. Bob tests the plugin on the sample, with no key and no internet, and tells you it passed.
3. Bob sends it to your Admin. You can use it on files right away, e.g. attach a delivery report export;
   the live DV360 fetch starts once the Admin connects the key.

*Prefer working on your laptop?* Give Claude the rules at the end of this page and say *"Make this folder
follow Bob's plugin rules."* Then upload the result. Bob's check should come back clean.

## Step 3 · Whoever runs the DV360 account: make a robot account

A robot account (Google calls it a **service account**) is a login that belongs to Bob, not a person.

1. In Google Cloud: turn on the DV360 and Bid Manager APIs, create a service account, and download its **key
   file** (JSON).
2. In DV360: add the service account's email as a **Read only** user on the advertisers Bob should see.
3. Send the key file **straight to the Bob Admin** in a password manager share. Never send it in Bob's chat, Slack
   or email.

Other services have the same thing under another name: Meta "system user", AppsFlyer "API token", and so on.
Always use read-only access, limited to what Bob needs.

## Step 4 · Admin: review and switch it on

Admin → Plugins → **dv360**:

1. **Read the summary.** It shows what the plugin is for, the check results, the approved code changes, the
   add-ons, the websites it contacts and the keys it needs. If anything surprises you, ask the builder.
2. **Switch it on for the client:** Admin → Clients → the client → Plugins → dv360 → **USE FOR THIS CLIENT**.
3. **Enter the key:** in **CONNECTION**, paste the whole key file into *DV360 credentials* and SAVE. The status
   shows **CONNECTED**. Only this plugin's runs, for this client, get the key; Bob's chat never sees it.
4. **Choose who can use it:** everyone in the client, or only people you tick.

## Step 5 · Everyone: use it

In a new chat: *"Check DV360 pacing for the Diwali campaign"*, with the plan attached.

Bob asks for anything missing (advertiser, dates), fetches the report from DV360, runs the maths and answers.
If something fails, Bob says what, in plain words:
- **"The key can't see this advertiser"**: the robot account needs Read only access on it (Step 3).
- **"DV360 took too long"**: try a shorter date range.

## Changing it later

- **To update it:** change the folder, then upload it again with the **same name**. Bob checks it again, and once
  the Admin approves, it replaces the old one. The key stays connected.
- **To stop it:** the Admin switches it off for the client, or deletes it.
- **To cut its access to DV360:** remove the robot account in DV360, or delete its key in Google Cloud.

---

## Who does what

| | Builder (you) | Account owner | Admin |
|---|---|---|---|
| Upload the folder | ✔ | | |
| Approve Bob's code changes | ✔ | | |
| Create the robot account and key | | ✔ | |
| Receive the key (never in chat) | | sends → | ✔ |
| Review, switch on, enter key, choose users | | | ✔ |
| Update: re-upload with the same name | ✔ | | approves |

---

## Bob's plugin rules (what the check looks for)

Give this list to Claude if you prepare the folder on your laptop.

1. **Say what it's for:** one or two sentences in the label, so Bob knows when to use it.
2. **It runs start to finish without stopping to ask.** Dates, ids and the like come from the person, through
   Bob, before it runs.
3. **Files in, results out:** it reads the files it's given and saves what it makes to Bob's output folder
   (`$BOB_OUTPUT_DIR`), never into its own folder.
4. **No keys in the folder, ever.** It reads keys from settings named on its label: `NAME` for a plain key, or
   `NAME_FILE` for a key file. Use robot accounts, never a personal login.
5. **List the websites it talks to.** A plugin that lists none has no internet. (Today a plugin that lists
   any gets the internet in general; the list is what the Admin reviews.)
6. **Finish within 30 minutes.**
7. **List the add-ons** (Python libraries) it uses. Unusual ones need the Admin's OK.
8. **Include a tiny sample and 2–3 test questions,** so Bob can test it without real data or keys.
9. **Instructions run scripts the Bob way:** `./bob run <plugin> <script> …`. The same command works on your
   laptop.

---

> **Status (for Bob's team, 26 Nov 2026).** This page describes the agreed process. Built today: uploading
> in chat, the label checks and sample test, the Admin's CONNECTION and USE FOR THIS CLIENT, and choosing
> users. Not built yet: the full rules check with proposed before/after fixes (today Plugin Builder
> rewrites code), keys under the plugin's own setting name (today scripts read `BOB_SECRETS_FILE`),
> `$BOB_OUTPUT_DIR`, `./bob run` on a laptop, and same-name re-upload replacing the old plugin (today
> each upload is a new version).
