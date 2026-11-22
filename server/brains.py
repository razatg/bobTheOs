"""Replaceable brains: which agent harness (Codex or Claude Code) runs a client's conversations.

Global (admin dashboard): the Claude plan sign-in token (from `claude setup-token`, kept in the secret
store) and the default Claude model. Claude runs only on a Claude plan (Pro/Max/Team/Enterprise): API
keys are refused here and never passed to the Claude process, so nothing is billed per token. Per client (client overview): the brain and its model. A thread
keeps the brain it started with until the client's brain changes; then it moves over with the usual
summary hand-off, because a harness's session cannot be resumed by another.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from kernel.identity.connections import platform_setting, save_platform_setting

BRAINS = ("codex", "claude")
LABELS = {"codex": "Codex", "claude": "Claude"}
CLAUDE_DEFAULT_MODEL = "claude-opus-5-5"
TOKEN_KEY = "claude_oauth_token_ref"
MODEL_KEY = "claude_default_model"
COLUMNS = (("agent_backend", "TEXT NOT NULL DEFAULT 'codex'"), ("claude_model", "TEXT NOT NULL DEFAULT ''"))

router = APIRouter()


class ClaudeIn(BaseModel):
    token: str = ""
    model: str = ""


class ClientBrainIn(BaseModel):
    brain: str
    model: str = ""


def claude_configured(store) -> bool:
    return bool(platform_setting(store, TOKEN_KEY))


def claude_default_model(store) -> str:
    return platform_setting(store, MODEL_KEY) or os.getenv("BOB_CLAUDE_MODEL", "").strip() or CLAUDE_DEFAULT_MODEL


def client_brain(store, client_instance_id: str) -> str:
    row = store.one("SELECT agent_backend FROM client_instances WHERE id=?", (client_instance_id,))
    brain = (row["agent_backend"] if row else "") or "codex"
    return brain if brain in BRAINS else "codex"


def brain_model(store, client_instance_id: str, brain: str, codex_default: str) -> str:
    row = store.one("SELECT codex_model, claude_model FROM client_instances WHERE id=?", (client_instance_id,))
    if brain == "claude":
        return ((row["claude_model"] if row else "") or "").strip() or claude_default_model(store)
    return ((row["codex_model"] if row else "") or "").strip() or codex_default


def brain_credentials(store, vault, brain: str) -> dict[str, str]:
    """Secrets the harness process itself needs; never written to a workspace or shown to a user."""
    if brain != "claude":
        return {}
    ref = platform_setting(store, TOKEN_KEY)
    if not ref:
        raise RuntimeError("Claude is not signed in yet. Ask your Admin to add the Claude token under BRAINS.")
    return {"CLAUDE_CODE_OAUTH_TOKEN": vault.get(ref)}


def codex_signed_in() -> bool:
    home = os.getenv("CODEX_HOME", "").strip()
    return bool(home) and (Path(home) / "auth.json").exists()


async def _admin(request: Request):
    from server.packages_api import admin_only

    return await admin_only(request)


@router.get("/api/admin/brains")
async def get_brains(request: Request):
    await _admin(request)
    store = request.app.state.store
    return {"brains": [
        {"name": "codex", "label": "Codex", "ready": codex_signed_in(),
         "how": "Sign in once in the container: codex login --device-auth"},
        {"name": "claude", "label": "Claude", "ready": claude_configured(store), "default_model": claude_default_model(store),
         "how": "Run `claude setup-token` on a computer with a browser, signed in to your Claude Team plan, and paste the token here."},
    ]}


@router.put("/api/admin/brains/claude")
async def put_claude(body: ClaudeIn, request: Request):
    await _admin(request)
    store, vault = request.app.state.store, request.app.state.secrets
    # The terminal wraps the long token across lines; a copy keeps the breaks, so drop all whitespace.
    token = "".join(body.token.split())
    if token:
        if token.startswith(("sk-ant-api", "sk-ant-admin")):
            raise HTTPException(400, "that is an API key; Bob uses only a Claude plan sign-in token from `claude setup-token`")
        if len(token) < 20 or not token.isascii() or not token.isprintable():
            raise HTTPException(400, "that does not look like a token from `claude setup-token`")
        save_platform_setting(store, TOKEN_KEY, vault.put(token))
    if body.model.strip():
        save_platform_setting(store, MODEL_KEY, body.model.strip())
    return {"ready": claude_configured(store), "default_model": claude_default_model(store)}


@router.get("/api/admin/clients/{client_id}/brain")
async def get_client_brain(client_id: str, request: Request):
    await _admin(request)
    store = request.app.state.store
    if not store.one("SELECT 1 FROM client_instances WHERE id=?", (client_id,)):
        raise HTTPException(404, "client not found")
    brain = client_brain(store, client_id)
    row = store.one("SELECT claude_model FROM client_instances WHERE id=?", (client_id,))
    return {"brain": brain, "claude_model": row["claude_model"] or "", "claude_default_model": claude_default_model(store),
            "claude_ready": claude_configured(store), "brains": [{"name": b, "label": LABELS[b]} for b in BRAINS]}


@router.put("/api/admin/clients/{client_id}/brain")
async def put_client_brain(client_id: str, body: ClientBrainIn, request: Request):
    await _admin(request)
    store = request.app.state.store
    if body.brain not in BRAINS:
        raise HTTPException(400, f"brain must be one of {', '.join(BRAINS)}")
    if body.brain == "claude" and not claude_configured(store):
        raise HTTPException(409, "add the Claude token under BRAINS on the dashboard first")
    if not store.one("SELECT 1 FROM client_instances WHERE id=?", (client_id,)):
        raise HTTPException(404, "client not found")
    store.run("UPDATE client_instances SET agent_backend=?, claude_model=? WHERE id=?",
              (body.brain, body.model.strip(), client_id))
    return await get_client_brain(client_id, request)


@router.post("/api/admin/brains/claude/test")
async def test_claude(request: Request):
    """Ask Claude for one word with the saved token: proves the sign-in works (uses a sliver of the plan)."""
    await _admin(request)
    store, vault = request.app.state.store, request.app.state.secrets
    try:
        credentials = brain_credentials(store, vault, "claude")
    except RuntimeError as exc:
        return {"ok": False, "message": str(exc)}
    return await run_claude_check(credentials, claude_default_model(store))


async def run_claude_check(credentials: dict[str, str], model: str, timeout: float = 90) -> dict[str, object]:
    import asyncio
    import json
    import tempfile

    from server.claude_runner import PASSTHROUGH, QUIET, claude_executable

    environment = {key: os.environ[key] for key in PASSTHROUGH if os.environ.get(key)} | QUIET | credentials
    args = [claude_executable(), "-p", "Reply with the single word OK.", "--output-format", "json", "--max-turns", "1",
            "--model", model, "--strict-mcp-config"]
    with tempfile.TemporaryDirectory() as folder:
        try:
            proc = await asyncio.create_subprocess_exec(*args, cwd=folder, env=environment, stdin=asyncio.subprocess.DEVNULL,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except (OSError, asyncio.TimeoutError) as exc:
            return {"ok": False, "message": f"Claude did not answer: {exc or 'timed out'}"}
    try:
        result = json.loads(out.decode(errors="replace").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "message": (err.decode(errors="replace") or "no answer")[-500:]}
    if result.get("is_error"):
        return {"ok": False, "message": str(result.get("result") or result.get("subtype"))[:500]}
    return {"ok": True, "message": f"Claude answered on {model}: {str(result.get('result') or '').strip()[:80]}"}
