"""What a person sees in the browser for the door: Bob's consent page when their app signs in, the approval page
for a change their AI wants to make live, and one-time download links. Plus the Admin's door switch per client,
the problems reported about a plugin, and what the Connect page shows.
"""

from __future__ import annotations

import html
import secrets as stdlib_secrets
from pathlib import Path

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from pydantic import BaseModel

from server.door import approvals
from server.door import store as door

router = APIRouter()

STYLE = ("body{font:15px/1.5 ui-monospace,Menlo,monospace;background:#0b130d;color:#cfe9d2;max-width:560px;"
         "margin:48px auto;padding:0 20px}h1{font-size:18px;letter-spacing:.08em}button,input,select{font:inherit;"
         "padding:8px 12px;margin:4px 0;background:#132016;color:#cfe9d2;border:1px solid #3d6b45}"
         "button.primary{background:#2c5a34}pre{white-space:pre-wrap;background:#132016;padding:12px}"
         ".note{color:#8fb596;font-size:13px}")


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
                        f"<title>Bob · {html.escape(title)}</title><style>{STYLE}</style><h1>BOB // {html.escape(title)}"
                        f"</h1>{body}", headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})


def _person(request: Request):
    row = request.app.state.store.session_user(request.cookies.get("bob_session"))
    return row if row and row["status"] == "approved" else None


def _form_ok(request: Request, person, token: str) -> None:
    if not person or not stdlib_secrets.compare_digest(token or "", person["csrf_token"] or ""):
        raise HTTPException(403, "this page expired: reload it")


def _login(back: str, error: str = "") -> HTMLResponse:
    note = f"<p class=note>{html.escape(error)}</p>" if error else ""
    return _page("SIGN IN", f"{note}<form method=post action='/connect/login'><input type=hidden name=back "
                 f"value='{html.escape(back)}'><p><input name=identifier placeholder='Email or user name' required "
                 "autocomplete=username><br><input name=password type=password placeholder=Password required "
                 "autocomplete=current-password></p><button class=primary>Sign in</button></form><p class=note>Sign "
                 "in with Google instead? Sign in to Bob in this browser first, then reload this page.</p>")


@router.post("/connect/login")
async def login(request: Request, identifier: str = Form(...), password: str = Form(...), back: str = Form(...)):
    from server import app as bob
    from server.auth import check_password

    if not back.startswith("/connect/"):
        raise HTTPException(400, "bad return address")
    store = request.app.state.store
    row = store.one("SELECT * FROM users WHERE email_or_identifier=?", (identifier,))
    if not row or row["status"] != "approved" or not check_password(password, row["password_hash"]):
        return _login(back, "Those details don't match an account.")
    sid, _ = store.create_session(row["id"])
    out = RedirectResponse(back, status_code=303)
    bob.cookie(out, sid)
    return out


def _door_clients(store, user_id: str) -> list[dict]:
    rows = store.all("SELECT c.id, c.display_name FROM client_memberships m JOIN client_instances c ON "
                     "c.id=m.client_instance_id WHERE m.user_id=? AND m.status='approved' ORDER BY c.display_name",
                     (user_id,))
    return [dict(row) for row in rows if door.door_open(store, row["id"])]


@router.get("/connect/consent")
async def consent(request: Request):
    request_id = request.query_params.get("request", "")
    auth = request.app.state.door_auth
    pending = auth.pending(request_id) if auth else None
    if not pending:
        return _page("SIGN-IN EXPIRED", "<p>This sign-in has expired. Start it again from your app.</p>")
    person = _person(request)
    if not person:
        return _login(f"/connect/consent?request={request_id}")
    clients = _door_clients(request.app.state.store, person["id"])
    if not clients:
        return _page("NOT SWITCHED ON", "<p>Your Admin hasn't switched on <b>Use Bob from your own AI</b> for your "
                     "client yet. Ask them, then try again.</p>")
    choose = "".join(f"<option value='{html.escape(c['id'])}'>{html.escape(c['display_name'])}</option>" for c in clients)
    app = html.escape(pending["app"])
    return _page("CONNECT YOUR AI", f"<p><b>{app}</b> wants to use Bob as <b>{html.escape(person['email_or_identifier'])}"
                 f"</b>.</p><form method=post action='/connect/consent'><input type=hidden name=request_id "
                 f"value='{html.escape(request_id)}'><input type=hidden name=csrf value='{html.escape(person['csrf_token'])}'>"
                 f"<p>Client: <select name=client>{choose}</select></p><p class=note>It can use the accounts and "
                 "plugins you can, with your permission. Keys and sign-ins stay in Bob. Changes go live only after "
                 "you approve them. You can disconnect it any time in Bob.</p><button class=primary name=allow "
                 "value=1>Allow</button> <button name=allow value=0>Cancel</button></form>")


@router.post("/connect/consent")
async def consent_answer(request: Request, request_id: str = Form(...), csrf: str = Form(...),
                         client: str = Form(""), allow: str = Form("0")):
    person = _person(request)
    _form_ok(request, person, csrf)
    auth = request.app.state.door_auth
    try:
        if allow != "1":
            return RedirectResponse(auth.consent_refused(request_id), status_code=303)
        if client not in {c["id"] for c in _door_clients(request.app.state.store, person["id"])}:
            raise HTTPException(403, "that client is not open to your AI")
        return RedirectResponse(auth.consent_granted(request_id, person["id"], client), status_code=303)
    except LookupError as exc:
        return _page("SIGN-IN EXPIRED", f"<p>{html.escape(str(exc))}</p>")


@router.get("/connect/approve/{approval}")
async def approve_page(request: Request, approval: str):
    person = _person(request)
    if not person:
        return _login(f"/connect/approve/{approval}")
    row = approvals.waiting(request.app.state.store, approval, person["id"])
    if not row:
        return _page("NOT FOUND", "<p>There is no such approval for you.</p>")
    if row["status"] != "waiting":
        return _page("ALREADY DECIDED", f"<p>This was {html.escape(row['status'])}.</p>")
    return _page("APPROVE A CHANGE", f"<p>Your AI wants to make this live:</p><pre>{html.escape(row['summary'])}</pre>"
                 f"<form method=post><input type=hidden name=csrf value='{html.escape(person['csrf_token'])}'>"
                 "<button class=primary name=approve value=1>Approve these exact changes</button> <button "
                 "name=approve value=0>Decline</button></form><p class=note>Approving lets your AI send them once. "
                 "Bob checks your permission again when it sends them.</p>")


@router.post("/connect/approve/{approval}")
async def approve_answer(request: Request, approval: str, csrf: str = Form(...), approve: str = Form("0")):
    person = _person(request)
    _form_ok(request, person, csrf)
    if not approvals.decide(request.app.state.store, approval, person["id"], approve == "1"):
        return _page("ALREADY DECIDED", "<p>This approval was already decided.</p>")
    if approve == "1":
        return _page("APPROVED", "<p>Approved. Go back to your AI and tell it to go ahead.</p>")
    return _page("DECLINED", "<p>Declined. Nothing will be sent.</p>")


@router.get("/connect/download/{token}")
async def download(request: Request, token: str):
    store = request.app.state.store
    row = store.one("SELECT * FROM door_downloads WHERE token_hash=?", (door.digest(token),))
    if not row or row["used_at"] or row["expires_at"] < door.now():
        raise HTTPException(404, "this link has expired: ask for it again")
    store.run("UPDATE door_downloads SET used_at=? WHERE token_hash=?", (door.now(), door.digest(token)))
    path = Path(row["path"])
    if not path.is_file():
        raise HTTPException(404, "the file is gone: ask for it again")
    return FileResponse(path, filename=row["filename"])


class Switch(BaseModel):
    enabled: bool


@router.put("/api/admin/clients/{client_id}/door")
async def set_client_door(client_id: str, body: Switch, request: Request):
    """Use Bob from your own AI, for this client: off until the Admin switches it on; off disconnects everyone."""
    from server.packages_api import admin_for

    admin = await admin_for(request, client_id)
    door.set_door_open(request.app.state.store, client_id, body.enabled, admin["id"])
    return {"enabled": body.enabled}


@router.get("/api/admin/plugins/{name}/door")
async def plugin_offered(name: str, request: Request):
    """Whether bob-growth-os offers this plugin (shown once Bob has a public address)."""
    from server.auth import current_user

    person = await current_user(request)
    if person["role"] != "admin":
        raise HTTPException(403, "admin required")
    return {"available": bool(request.app.state.door_url), "offered": name not in door.not_offered(request.app.state.store)}


@router.put("/api/admin/plugins/{name}/door")
async def set_plugin_offered(name: str, body: Switch, request: Request):
    """Offer this plugin in bob-growth-os, or keep it in Bob (its output makes sense only there, e.g. images)."""
    from server.packages_api import admin_only

    admin = await admin_only(request)
    door.set_offered(request.app.state.store, name, body.enabled, admin["id"])
    return {"offered": body.enabled}


@router.get("/api/admin/plugins/{name}/reports")
async def plugin_reports(name: str, request: Request):
    """Problems people's AIs reported about this plugin through the door (bob_report_problem)."""
    from server.packages_api import admin_only

    await admin_only(request)
    return door.reports(request.app.state.store, name)


@router.get("/api/connect")
async def connect_info(request: Request):
    """What the Connect page shows: whether the door is open for this client, its address, connected apps."""
    from server import app as bob
    from server.auth import current_user

    person = await current_user(request)
    store = request.app.state.store
    member = bob.membership(store, person)
    client = member["client_instance_id"] if member else ""
    url = request.app.state.door_url
    return {"available": bool(url), "enabled": bool(url and client and door.door_open(store, client)),
            "url": f"{url}/mcp" if url else "", "apps": door.connected_apps(store, person["id"], client) if client else []}


@router.delete("/api/connect/apps")
async def disconnect(request: Request):
    from server import app as bob
    from server.auth import csrf

    person = await csrf(request)
    member = bob.membership(request.app.state.store, person)
    if not member:
        raise HTTPException(403, "no client access")
    return {"disconnected": door.revoke_person(request.app.state.store, person["id"], member["client_instance_id"])}
