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
Google Ads, Meta Ads, Creative Studio, the Scheduler (JTBD), and plugins your team brings from the
folders that already work on their machines.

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

## Docs

| For | Read |
|---|---|
| People bringing a plugin | [docs/plugin-sop-user.md](docs/plugin-sop-user.md) |
| Admins: plugins end to end | [docs/plugin-sop.md](docs/plugin-sop.md) |
| Deploying on a Google Cloud VM | [docs/DEPLOY-BOBOS.md](docs/DEPLOY-BOBOS.md) |
| What got built | [docs/CHANGELOG-BOBOS.md](docs/CHANGELOG-BOBOS.md) |
| Testing plugins on a locked-down server | [docs/HOSTED-PLUGIN-TEST.md](docs/HOSTED-PLUGIN-TEST.md) |

---

## Run it on your machine (UAT)

Needs Docker Desktop. Copy `.env.example` to `.env` (local values are already there), then:

```bash
docker compose -p bobtheos-uat -f docker-compose.yml -f docker-compose.desktop.yml up -d --build
```

Open http://127.0.0.1:8000 and sign in with `ADMIN_IDENTIFIER` / `ADMIN_PASSWORD` from `.env`. Desktop
mode skips the plugin sandbox (Docker Desktop can't run it), so use it for trying things only; servers
run in hosted mode ([deploy guide](docs/DEPLOY-BOBOS.md)).

---

## Development

*For contributors working on Bob's code.*

- Project instructions for coding agents: [AGENTS.md](AGENTS.md). Bob's voice: [SOUL.md](SOUL.md).
- Layout: `kernel/` (identity, catalog, runtime, memory), `server/` (web app and job runner),
  `packages/<plugin>/` (built-in plugins with their skills), `skills/` (Bob's own skills),
  `lib/bob/` (the `./bob` commands Bob runs in chat for Google Ads).
- **Run all tests:**

  ```bash
  uv run python -m unittest $(ls tests/test_*.py | sed 's#/#.#; s#\.py$##')
  ```

- **Pre-commit hook** (once per clone; runs the core test before each commit):

  ```bash
  git config core.hooksPath scripts/hooks
  ```

  `tests/test_core.py` locks the metric formulas, the zero-denominator → `NA` rule, period windows and
  aggregation. If you change one **on purpose**, update its expected value there.
