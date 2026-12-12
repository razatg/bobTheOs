# google-ads — a Bob plugin

Google Ads app-campaign analysis and changes for Bob: period comparisons, delta diagnosis, campaign segments,
creative underperformance, change history, bid and budget recommendations, and replacing low-performing text and
static assets. What every `package.yaml` field means: `contract/ver_1.1.md` in Bob's repository.

## What it needs

- **Each person signs in to Google** (`sign_in:` in `package.yaml`). The Admin enters Bob's Google app once on the
  plugin's page: client id, client secret and the Google Ads developer token. Nothing secret is in this folder.
- **The account's Google Ads customer id**, from the account's profile in Bob.
- Network access to Google's sign-in and Google Ads API hosts only (`hosts:`).

## Changes to Google Ads

Only the `*-apply` commands change anything in Google Ads, and Bob runs them only through its approval step
(`bob_make_live`): the person approved that exact proposal and has READ & WRITE access to the account. Every
other command reads, or saves a proposal for approval.

## Layout

| Path | What it is |
|---|---|
| `package.yaml` | the contract with Bob: commands, settings, sign-in, hosts, what it writes |
| `pyproject.toml`, `uv.lock` | its libraries, pinned |
| `run.py` | entry point for every command but apply: `python run.py <command> ...` |
| `apply/` | the code that makes approved changes live (`python -m apply <kind>`) |
| `tools/` | analysis, pulls, proposals; imports nothing of Bob's |
| `queries/` | the Google Ads queries it pulls |
| `skills/`, `AGENTS.md` | how Bob's agent uses it |
| `tests/` | its tests, with made-up data |

## Check it

```bash
uv sync
uv run python -m unittest discover -s tests -t .
```

Bob's own check, as Bob runs it on a submit (from a checkout of Bob's repository):

```bash
python -m contract.check path/to/google-ads
```
