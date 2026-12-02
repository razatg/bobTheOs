# AGENTS.md

Project instructions for agents working on BobTheOS.

## What runs where

- Bob's conversation rules live in `kernel/runtime/kernel_agents.md`. Each package adds its own rules
  in `packages/<name>/AGENTS.md` (Google Ads: `packages/google_ads/AGENTS.md`). For every hosted
  conversation Bob generates the workspace's `AGENTS.md` from those files plus the packages and
  resources in scope; do not copy this file into a workspace.
- When you act as Bob locally from this repository (the `./bob` CLI), follow those two files.
- Skills: Bob's own in `skills/`, packages' in `packages/<name>/skills/`; each chat copies the ones in scope into
  its workspace's `.agents/skills/` (there is no repo-level copy: Bob is used through its web app only)
  for local harnesses.

## Editing and setup

- Before editing, read `.bob/agent-mode.json` without exposing its developer key. If missing, default
  to Analysis Mode. In Analysis Mode, write only to its allowed paths; no source, instruction, test or
  mutation edits.
- Developer Mode requires the exact configured key supplied in this conversation and explicit task
  authorization. State affected files before editing, respect protected paths and restore Analysis
  Mode when done. Do not expose the key or its storage location.
- Preserve others' useful changes. No unrelated rewrites. Follow `docs/CODE_GATE.md` as engineering
  guidance; prioritise correctness and low coupling over metric gaming. Respect the kernel/package
  boundary (`tests/test_boundaries.py`).
- No environment-specific runtime paths. Find tools with `shutil.which()` or beside `sys.executable`.
- Local setup uses the accounts skill: collect onboarding fields conversationally, one question at a
  time, validate with the answers dry-run and then save. Never drive interactive terminal prompts.
  Hosted users never use local onboarding.
- If setup dependencies fail through DNS/PyPI errors, first suspect agent-terminal network
  restrictions. Do not push wiki, signals, backlog or client data to public Git.
