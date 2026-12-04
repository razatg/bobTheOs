# BobOS changelog

What got built since Bob became BobOS: a small kernel (people, clients, chat, memory, safety) with
everything else as **plugins**. Earlier history is in [CHANGELOG.md](CHANGELOG.md) and
[release-notes-19Nov26.md](release-notes-19Nov26.md).

---

## BobOS 1 · 21 November – 2 December 2026

### The kernel: Bob is an OS, plugins do the work

- **Plugins, not hard-wired features.** Google Ads moved out of Bob's core into `packages/google_ads`. Dates,
  errors, decisions, search and memory moved into the kernel. A client is now just the organisation;
  each plugin's setup lives with the plugin. *(B1, B7)*
- **One catalog, switched on per client.** Plugins are shared by every client; the Admin switches each on
  per client and sets it up there. *(B1)*
- **One conversation, every plugin in scope.** A chat can use every plugin and resource the person may open
  in the client; picking an account only sets the focus. Each turn offers only the tools of the plugins in
  scope. *(B4)*
- **Client wiki.** One folder per resource plus shared pages, tagged with what they draw on, so each person
  only sees pages for what they can open. `About.md` (account info) replaces the old KT file. *(B4)*
- **Threads and the ledger.** NEW CHAT starts a thread; Bob picks up the latest one, or starts fresh after 24
  hours away. Findings, proposals, approvals, receipts and reviews are recorded as typed posts, so Bob can
  answer "what did we change, and did it work?". *(B5)*

### Brains: Claude beside Codex

- Each client chooses its brain, **Codex or Claude**, and its model; a thread moves over with a summary when
  the brain changes. *(B6)*
- Claude runs **only on a Claude plan** (a `claude setup-token` token, pasted on the Admin dashboard). API keys
  are refused, so nothing is billed per token. TEST CLAUDE checks it. *(B6)*
- Stuck tools no longer hang a turn; stopping a turn keeps its context. **Sessions** (Admin) shows each job's
  brain, model and the plugins it used.

### Built-in plugins

| Plugin | What it does |
|---|---|
| **Google Ads** | Performance, investigations, goals and decisions, reviewed bid and budget changes, with each person's own Google sign-in |
| **Creative Studio** | Image and video creative generation and review, separate from Google Ads *(B2)* |
| **Plugin Builder** | Anyone the Admin ticks can bring a plugin in chat: a GitHub link or a zip *(B8)* |
| **Scheduler** (shown as JTBD) | Runs any prompt on a schedule ("every Monday and Friday at 9 am"), in its own thread, for the people the Admin ticks; the JTBD page lists jobs with paused ones at the bottom |
| **Meta Ads** | Read-only, on Meta's Ads MCP server, with a Meta system-user token. Ad accounts are resources with their own id and attribution window; a report command prepares Meta's numbers the same way every time |

### Bring your own plugin

- **The folder that works on your machine, as is.** Plugin Builder reads it like a new teammate, adds the
  label Bob needs (`package.yaml`), runs its tests offline and submits it with **a review written from the
  code** (what it connects to, which keys it reads, anything unusual).
- **The Admin's SETUP NEEDED list**, in order: approve new libraries, check the sites it connects to, run its
  check, approve it, paste its keys per client on **CONNECTION**.
- **Keys stay out of reach.** Only the plugin's own runs get them; Bob's AI never does, and Bob won't run a
  keyed plugin from its shell (plugins run through `bob_plugin_run`). A password or credential URL pasted
  into a label is refused.
- **Sites.** A plugin with no sites listed has no internet; listed sites are what the Admin reviews.
- **Updates** show as *update waiting* with the files that changed, and replace the old version only when
  approved; keys, settings and access stay. Personal copies can be tried in chat before approval without
  shadowing the live plugin.
- **Admin tools:** one row per plugin, **RENAME** (the name people see; the id stays), **export as zip**,
  **DELETE** (lists what goes first), and per-resource ids and settings (e.g. an ad account's attribution
  window).
- **Access:** plugins with no data are open to the whole client, or to ticked people (`access: chosen`);
  plugins with data follow resource access on USERS & ACCESS.

### Safety

- Google Ads tokens no longer sit in conversation folders: a per-job folder, deleted when the job ends.
  Every Google Ads change re-checks the person's current access at the moment it's applied. *(B3)*
- **Always sandboxed, everywhere.** Codex's shell, Claude's shell and every plugin run are inside `bwrap`
  (plugins: read-only system, only their own folders, internet only if they list sites). The old desktop
  mode, which ran Codex with its sandbox turned off, is gone. The real blocker was Docker's syscall
  filter, so the container now uses Docker's default profile plus only the calls `bwrap` needs, and Bob
  won't start if the sandbox can't. Codex conversations from before start a fresh session once (the
  conversation carries over).
- Scheduled runs act only on changes their prompt explicitly asks for, and say what they did on the first line.

### Signing in

- **Password or Google, per client.** A Google client's people sign in with their Google account (only their
  email is asked for) and have no Bob password; it can be limited to the company's email domain. Invite codes
  still bring people in: **CONTINUE WITH GOOGLE** for a Google client. Each account is one or the other, and a
  client changes method only when no member would be locked out. Separate from connecting Google Ads.
- Removing a user who had signed in no longer fails; their account and chats are kept, and come back if
  they're added again.
- **Simpler sign-in screen.** One view at a time: SIGN IN WITH GOOGLE first (a password behind a link, for the
  superadmin and password clients). Joining starts with the invite code alone; Bob then shows that workspace's
  name and only its method. Someone removed from every client can't sign in ("not in any workspace any more").
- **Phones.** The landing page no longer slides off the left edge; the workspace header puts the tabs on their
  own row; chat keeps most of the screen, with long links wrapping; admin settings stack one field per line,
  table headings are hidden, and checkboxes sit beside their labels. Google accounts are no longer offered a
  password reset in USERS & ACCESS.
- **More people at once.** The container now uses both of the VM's CPUs and up to 4 GB, and 3 chat turns
  run at once (`BOB_MAX_CONCURRENT_JOBS=3`; it was 1, so everyone queued behind one turn). Set from a load
  test of 5 turns at once: CPU was the limit, memory peaked at 1.15 GB.
- **Plugins run again on hosted Bob.** Since the sandbox became always-on, every plugin run through
  `bob_plugin_run` failed in Docker (Meta Ads, Creative Studio, uploaded and personal plugins; Google Ads was
  not affected): the sandbox mounted an inputs folder that a plugin without uploads never had, and Docker
  refuses a fresh `/proc`. Both are fixed (inside Docker the sandbox gets an empty `/proc`, never the
  container's own), with a test that runs the real sandbox in the container. `./bob` also no longer fails on
  its first try in the brain's sandbox (uv's cache falls back to a temporary folder).

### Chat and screens

- New layout: threads on the left, Bob's panel on the right (**BOB // GROWTH OS**, plugins on one line with
  descriptions on hover and what's missing for each), phone drawers.
- Tables in answers survive; generated media show inline; empty Artifacts and JTBD screens explain what to do.
- **Files Bob makes can be shared:** each file attached to a saved page has its own link (and the page lists
  them), and Bob can hand over a CSV under its answer as a download (open it in Excel).
- Existing Bob users can be added to another client without a new password.

### Docs

- [plugin-sop-user.md](plugin-sop-user.md) for people bringing plugins; [plugin-sop.md](plugin-sop.md), the full
  version with the Admin's steps, network, keys and an appendix of common systems (Google, Meta, AppsFlyer,
  databases, any API).
- [HOSTED-PLUGIN-TEST.md](HOSTED-PLUGIN-TEST.md): end-to-end test of a plugin on a locked-down server.
- [DEPLOY-BOBOS.md](DEPLOY-BOBOS.md): deploying on a Google Cloud VM, with push-to-deploy.

### Not yet

- Limiting a plugin to exactly the sites it lists (today, listing any opens the internet).
- Each person signing in with their own account for a plugin they bring; private GitHub repos (zip instead).
- Plugin Builder fetching from GitHub when the brain is Codex.
- Plugins that change shared systems (writes) from outside engineering.
- The server run is not yet tested end to end: run HOSTED-PLUGIN-TEST.md on the VM (AppArmor there may
  need the step in DEPLOY-BOBOS.md).
- Codex's sandbox limits what it writes, not what it reads: its shell can still read the secrets folder
  (Claude's can't).
- Three older tests still fail (launcher and image-file workspace tests); nothing new fails.
