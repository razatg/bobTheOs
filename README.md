# Bob · BobOS

```
                    .-""""""""-.
                   /  ___  ___  \
                  | | [_] [_] | |      "Righto mate, let's see
                  | |  _______  | |     what the data says."
                  | | |_______| | |
                   \  `-_____-'  /
                    '----------'
                     /  |   |  \
                    /   |   |   \
                        |   |
                       _|   |_
                      (_|   |_)

                     Bob — the growth guy
```

Bob is a growth analyst your team talks to in a web app. Ask in plain English ("which cities missed the
FTU target last month, and why?") and Bob runs the right tools, does the maths and tells you what's
happening and what to do about it.

BobOS is a small kernel (people, clients, chat, memory, safety) with everything else as **plugins**:
the Scheduler (JTBD) and the Plugin Builder ship with Bob; Google Ads, Meta Ads and Creative Studio live in
their own repository (`bobTheOs-plugins`) and an Admin installs them like any plugin your
team brings from the folders that already work on their machines.

---

## How it works

```
  you ──► Bob's web app ──► Bob (Claude or Codex, per client)
                                │
                                ├── plugins in scope for you: Google Ads, Meta Ads, your own…
                                │     each run sandboxed, with only its own keys
                                ├── the client's wiki: earlier reports and decisions
                                └── answers, proposals for review, saved reports
```

- **Admins** set up clients, users and access, approve plugins and enter their keys. Keys never go
  through chat, and Bob's AI never sees them.
- **Everyone** asks in chat. Reports land in the client's wiki (ARTIFACTS); scheduled prompts run on
  their own (JTBD).
- Bob is used **only through its web app**. There is no desktop or command-line mode.

---

## Run it on your machine (UAT)

Needs Docker Desktop. Copy `.env.example` to `.env` (local values are already there), then:

```bash
docker compose -p bobtheos-uat up -d --build
```

Open http://127.0.0.1:8000 and sign in with `ADMIN_IDENTIFIER` / `ADMIN_PASSWORD` from `.env`. It runs
exactly as on a server: Codex's and Claude's shells and plugin runs are sandboxed with `bwrap`, and Bob
won't start if the sandbox can't.

---

## Development

*For contributors working on Bob's code.*

- Project instructions for coding agents: [AGENTS.md](AGENTS.md). Bob's voice: [SOUL.md](SOUL.md).
- Layout: `kernel/` (identity, catalog, runtime, memory), `server/` (web app and job runner),
  `packages/<plugin>/` (the plugins that ship with Bob: Scheduler, Plugin Builder), `skills/` (Bob's own skills),
  `lib/bob/` (Bob's own `./bob` commands), `contract/` (what a plugin's `package.yaml` may say, and its check).
- **Run all tests:**

  ```bash
  uv run python -m unittest $(ls tests/test_*.py | sed 's#/#.#; s#\.py$##')
  ```

- **End-to-end journeys** (real Bob, an example plugin, a made-up ad platform): `tests/e2e/README.md`.

- **Pre-commit hook** (once per clone; runs the journeys before each commit):

  ```bash
  git config core.hooksPath scripts/hooks
  ```

  A plugin's own behaviour (Google Ads' metric formulas, its checks before a change goes live) is tested in the
  plugin's repository.
