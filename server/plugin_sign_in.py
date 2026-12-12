"""The gateway's part of each user's own plugin sign-in (kernel.identity.sign_in), the same for every plugin
whose manifest declares `sign_in`: the Admin's app form, signing in and back, Agent Info, the Admin asking a
user to sign in again, the sign-ins handed to a job, and the reply when a turn needed a sign-in."""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from kernel.catalog.manifest import SignInSpec
from kernel.identity import sign_in
from server import package_chat

router = APIRouter()
SIGNED_IN_MESSAGE = "You're signed in to {plugin}. What would you like to look at first?"
LABELS = {sign_in.NOT_SIGNED_IN: "sign in", sign_in.SIGN_IN_AGAIN: "sign in again"}


class AppIn(BaseModel):
    values: dict[str, str] = {}


def specs(store) -> dict[str, SignInSpec]:
    """Every plugin that signs each user in, by name."""
    from server.app import STATE_ROOT

    return package_chat.sign_in_specs(store, STATE_ROOT)


def spec_for(store, plugin: str) -> SignInSpec:
    found = specs(store).get(plugin)
    if not found:
        raise HTTPException(404, f"{plugin} does not sign users in")
    return found


# ---------------------------------------------------------------- for the rest of the gateway

def agent_info(store, user, client_instance_id: str, plugin: str, items) -> dict[str, object]:
    """`{sign_in: {label, start}}` while this user still has to sign in to the plugin, else {}."""
    spec = specs(store).get(plugin)
    state = sign_in.status(store, user["id"], client_instance_id, plugin) if spec and items else sign_in.SIGNED_IN
    if state not in LABELS:
        return {}
    start = f"/api/plugins/{plugin}/sign-in/start?" + urlencode({"client_instance_id": client_instance_id})
    return {"sign_in": {"label": LABELS[state], "start": start}}


def statuses(store, user_id: str, client_instance_id: str, plugins) -> dict[str, str]:
    """This user's sign-in state for each of `plugins` that signs users in (the Admin's user list)."""
    known = specs(store)
    return {name: sign_in.status(store, user_id, client_instance_id, name) for name in plugins if name in known}


def sign_ins(store, vault, user_id: str, client_instance_id: str, names) -> dict[str, dict[str, str]]:
    """This user's own sign-ins for the plugins in `names` they are signed in to, by plugin."""
    found = {name: sign_in.values(store, vault, user_id, client_instance_id, name, spec)
             for name, spec in specs(store).items() if name in names}
    return {name: values for name, values in found.items() if values}


def handoff(store, user_id: str, client_instance_id: str, names) -> str:
    """The reply when a turn stopped because a sign-in was missing: which plugins, and where to sign in."""
    waiting = {name: state for name, state in statuses(store, user_id, client_instance_id, names).items()
               if state != sign_in.SIGNED_IN}
    if not waiting:
        return "I need a sign-in that Bob does not have yet. Ask your Admin to check the plugin's app in Bob."
    links = ", ".join(f"{name} ({LABELS[state]})" for name, state in sorted(waiting.items()))
    return f"You need to sign in before I can do this. Click {links} under PLUGINS in the Agent Info panel."


# ---------------------------------------------------------------- the Admin: the app, once per environment

async def _admin(request: Request):
    from server.packages_api import admin_only

    return await admin_only(request)


@router.get("/api/admin/plugins/{plugin}/sign-in-app")
async def get_app(plugin: str, request: Request):
    await _admin(request)
    store = request.app.state.store
    return sign_in.app_view(store, plugin, spec_for(store, plugin))


@router.put("/api/admin/plugins/{plugin}/sign-in-app")
async def put_app(plugin: str, body: AppIn, request: Request):
    await _admin(request)
    store = request.app.state.store
    try:
        return sign_in.save_app(store, request.app.state.secrets, plugin, spec_for(store, plugin), body.values)
    except sign_in.SignInError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/api/admin/clients/{client_id}/plugins/{plugin}/users/{user_id}/sign-in-again")
async def ask_again(client_id: str, plugin: str, user_id: str, request: Request):
    await _admin(request)
    store = request.app.state.store
    spec_for(store, plugin)
    if not sign_in.ask_again(store, user_id, client_id, plugin, "An Admin asked for a new sign-in"):
        raise HTTPException(409, f"this user has no {plugin} sign-in to renew")
    return {"ok": True, "status": sign_in.SIGN_IN_AGAIN}


# ---------------------------------------------------------------- each user: sign in and back

@router.post("/api/plugins/{plugin}/sign-in/start")
async def start(plugin: str, request: Request):
    from server.auth import csrf

    user = await csrf(request)
    store = request.app.state.store
    client = _member_client(store, user, request.query_params.get("client_instance_id"))
    return_to = request.query_params.get("return_path", "/")
    if return_to.startswith("/"):
        return_to = f"{request.url.scheme}://{request.headers.get('host') or request.url.netloc}{return_to}"
    try:
        url = sign_in.start(store, request.app.state.secrets, user["id"], client, plugin, spec_for(store, plugin),
                            return_to)
    except sign_in.SignInError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"authorization_url": url}


@router.get(sign_in.CALLBACK_PATH)
async def callback(request: Request, code: str | None = None, state: str | None = None):
    store = request.app.state.store
    tx = sign_in.pending(store, state)
    spec = specs(store).get(tx["plugin"]) if tx else None
    done = bool(spec) and sign_in.finish(store, request.app.state.secrets, tx, spec, code)
    if done:
        _confirm_in_conversation(store, tx)
    return RedirectResponse(url=sign_in.return_address(store, tx, "success" if done else "failed"), status_code=303)


def _member_client(store, user, client_id: str | None) -> str:
    query = "SELECT client_instance_id FROM client_memberships WHERE user_id=? AND status='approved'"
    args: tuple = (user["id"],)
    if client_id:
        query, args = query + " AND client_instance_id=?", (user["id"], client_id)
    row = store.one(query, args)
    if not row:
        raise HTTPException(403, "no access to client")
    return row["client_instance_id"]


def _confirm_in_conversation(store, tx) -> None:
    """Say so in the conversation sign-in started from, when it is this user's, in this client."""
    from server.models import new_id, now

    query = dict(parse_qsl(urlsplit(tx["return_to"]).query, keep_blank_values=True))
    conversation = store.one("SELECT id FROM conversations WHERE id=? AND user_id=? AND client_instance_id=?",
                             (query.get("conversation"), tx["user_id"], tx["client_instance_id"]))
    if conversation:
        store.run("INSERT INTO messages (id,conversation_id,role,content,status,created_at) VALUES (?,?,?,?,?,?)",
                  (new_id(), conversation["id"], "assistant", SIGNED_IN_MESSAGE.format(plugin=tx["plugin"]),
                   "completed", now()))
        store.run("UPDATE conversations SET last_activity_at=? WHERE id=?", (now(), conversation["id"]))
