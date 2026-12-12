# Bob end to end

Journeys of what people do in Bob, through Bob's real paths, with no real platform and no AI.

| Piece | What it is |
|---|---|
| `harness.py` | A fresh Bob per journey (the real app over HTTP, its own state and database), an Admin, a client with Asha (READ & WRITE on Main) and Ravi (READ on Main) |
| `plugin/` | `e2e-ads`, a ver_1.1 plugin installed the way an Admin installs one (upload → test → publish). It uses an account id, settings, an Admin key, each person's sign-in, the wiki, a proposal and its apply command |
| `platform.py` | The made-up ad platform it talks to: sign-in (https, with a certificate made for the run), reports, budgets. It records what reached it |
| `ScriptedAgent` | Stands in for Claude or Codex only. Each turn runs the journey's script through what a real agent has: Bob's MCP tool server, started as Bob starts it, and `./bob` in the conversation's workspace |
| `test_journeys.py` | The journeys |

Run them:

```bash
.venv/bin/python -m unittest tests.e2e.test_journeys -v
```

Inside Bob's image (Linux, plugins in the bubblewrap sandbox), against its own temporary state:

```bash
docker exec -w /app bobtheos-uat-web-1 .venv/bin/python -m unittest tests.e2e.test_journeys
```

A journey checks what a person sees (replies, pages, the ledger) and what reached the platform, not Bob's
internals. Add one when Bob gains something people do; a plugin's own behaviour is tested in the plugin.
