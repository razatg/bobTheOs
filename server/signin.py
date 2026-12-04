"""How people sign in: each client is either a password client or a Google client, and each account is one or
the other (set when the person joins; nobody moves between the two). The superadmin always uses a password.

Google sign-in asks Google only who the person is (`openid email`) and keeps nothing from Google afterwards.
It is separate from the Google Ads plugin's per-person connection, which asks for Ads access and keeps a
token. Invites still bring people into a client: an invite to a Google client creates a Google account.

Dashboard: the Google sign-in app keys. Client: its method and, for Google, an optional email domain.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request as URLRequest, urlopen

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from kernel.identity.connections import base_url, platform_setting, save_platform_setting

PASSWORD, GOOGLE = "password", "google"
METHODS = (PASSWORD, GOOGLE)
NO_PASSWORD = "!google"   # a Google account's password hash: matches no password
CALLBACK_PATH = "/auth/google/callback"
CLIENT_ID_KEY, SECRET_KEY = "google_sign_in_client_id", "google_sign_in_secret_ref"
ISSUERS = {"https://accounts.google.com", "accounts.google.com"}
CLIENT_COLUMNS = (("sign_in", "TEXT NOT NULL DEFAULT 'password'"), ("sign_in_domain", "TEXT NOT NULL DEFAULT ''"))
USER_COLUMNS = (("sign_in", "TEXT NOT NULL DEFAULT 'password'"),)
SCHEMA = """
CREATE TABLE IF NOT EXISTS sign_in_states (
  state_hash TEXT PRIMARY KEY, verifier_ref TEXT NOT NULL, nonce TEXT NOT NULL, invite_id TEXT,
  expires_at TEXT NOT NULL
);
"""
# Why a Google sign-in did not go through, shown on the sign-in screen (the code travels in the address).
ERRORS = {
    "google": "Google sign-in did not complete. Try again.",
    "not_set_up": "Google sign-in is not set up yet. Ask your Admin.",
    "no_account": "There's no Bob account for this Google account. Join with an invite code first.",
    "password_account": "This email has a Bob password account: sign in with your email and password.",
    "password_client": "This invite is for a workspace that signs in with a password: join with email and password.",
    "domain": "This workspace only accepts Google accounts from its company domain.",
    "invite": "That invite code is not valid any more. Ask your Admin for a new one.",
    "suspended": "This account is suspended.",
    "no_client": "You're not in any workspace any more. Ask your Admin.",
}

router = APIRouter()


class GoogleKeysIn(BaseModel):
    client_id: str = ""
    client_secret: str = ""


class StartIn(BaseModel):
    invite: str = ""


# ------------------------------------------------------------------------------------------ settings

def redirect_uri(store) -> str:
    return os.getenv("GOOGLE_SIGN_IN_REDIRECT_URI") or base_url(store) + CALLBACK_PATH


def google_ready(store) -> bool:
    return bool(platform_setting(store, CLIENT_ID_KEY) and platform_setting(store, SECRET_KEY))


def client_method(store, client_instance_id: str) -> tuple[str, str]:
    """(method, allowed email domain) of a client."""
    row = store.one("SELECT sign_in, sign_in_domain FROM client_instances WHERE id=?", (client_instance_id,))
    method = (row["sign_in"] if row else "") or PASSWORD
    return (method if method in METHODS else PASSWORD), ((row["sign_in_domain"] if row else "") or "")


def account_method(user) -> str:
    method = user["sign_in"] if "sign_in" in user.keys() else PASSWORD
    return method if method in METHODS else PASSWORD


def clean_domain(value: str) -> str:
    domain = value.strip().lower().lstrip("@")
    if domain and ("." not in domain or not all(part and part.replace("-", "").isalnum() for part in domain.split("."))):
        raise HTTPException(400, "the email domain should look like yourco.com")
    return domain


def in_domain(email: str, domain: str) -> bool:
    return not domain or email.lower().rsplit("@", 1)[-1] == domain


def check_member(store, user, client_instance_id: str) -> None:
    """A person joins a client only with an account of that client's method (and domain, for Google)."""
    method, domain = client_method(store, client_instance_id)
    if user["role"] == "admin":
        return
    if account_method(user) != method:
        theirs = "a Google account" if account_method(user) == GOOGLE else "a password account"
        raise HTTPException(409, f"{user['email_or_identifier']} has {theirs}, and this client signs in with "
                                 f"{'Google' if method == GOOGLE else 'a password'}")
    if method == GOOGLE and not in_domain(user["email_or_identifier"], domain):
        raise HTTPException(409, f"this client only accepts Google accounts at {domain}")


def members_of_other_method(store, client_instance_id: str, method: str) -> list[str]:
    rows = store.all("""SELECT u.email_or_identifier, u.sign_in FROM users u JOIN client_memberships m ON m.user_id=u.id
                        WHERE m.client_instance_id=? AND u.role<>'admin' ORDER BY u.email_or_identifier""",
                     (client_instance_id,))
    return [row["email_or_identifier"] for row in rows if (row["sign_in"] or PASSWORD) != method]


def join_client(store, user_id: str, invite) -> None:
    """Add a person to the invite's client with read access to its resources (as an invite always has)."""
    from server.models import now

    t = now()
    store.run("INSERT INTO client_memberships VALUES (?,?,?,?,?,?)",
              (user_id, invite["client_instance_id"], "member", "approved", invite["created_by"], t))
    for resource in store.all("SELECT id FROM resources WHERE client_instance_id=? AND is_active=1",
                              (invite["client_instance_id"],)):
        store.run("INSERT OR IGNORE INTO resource_grants (user_id,resource_id,permission,granted_by,created_at) "
                  "VALUES (?,?,?,?,?)", (user_id, resource["id"], "read", invite["created_by"], t))


def claim_invite(store, invite, user_id: str) -> bool:
    """Use one of the invite's places; only one concurrent request can take the last one."""
    from server.models import now

    t = now()
    claimed = store.run("UPDATE invites SET used_by=COALESCE(used_by,?),used_at=COALESCE(used_at,?),"
                        "use_count=use_count+1 WHERE id=? AND use_count<max_uses", (user_id, t, invite["id"]))
    return claimed.rowcount == 1


def in_no_client(store, user) -> bool:
    """A person removed from every client keeps their account (and chats) but can't sign in. Admins always can.
    A waitlisted or suspended membership still signs in: the app then tells them to ask their Admin."""
    return user["role"] != "admin" and not store.one(
        "SELECT 1 FROM client_memberships WHERE user_id=?", (user["id"],))


def find_invite(store, code: str):
    from server.auth import same_code
    from server.models import now

    return next((row for row in store.all("SELECT * FROM invites WHERE use_count<max_uses AND expires_at>?", (now(),))
                 if same_code(code.strip(), row["code_hash"])), None)


# ------------------------------------------------------------------------------------------ Google

def authorization_url(store, vault, invite_id: str | None) -> str:
    from server.auth import hash_code

    state, verifier, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(48), secrets.token_urlsafe(16)
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    store.run("DELETE FROM sign_in_states WHERE expires_at<?", (datetime.now(timezone.utc).isoformat(),))
    store.run("INSERT INTO sign_in_states VALUES (?,?,?,?,?)",
              (hash_code(state), vault.put(verifier), nonce, invite_id, expires))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    query = {"client_id": platform_setting(store, CLIENT_ID_KEY), "redirect_uri": redirect_uri(store),
             "response_type": "code", "scope": "openid email", "state": state, "nonce": nonce,
             "code_challenge": challenge, "code_challenge_method": "S256", "prompt": "select_account"}
    return os.getenv("GOOGLE_OAUTH_AUTH_URL", "https://accounts.google.com/o/oauth2/v2/auth") + "?" + urlencode(query)


def exchange(code: str, client_id: str, client_secret: str, verifier: str, redirect: str) -> dict:
    body = urlencode({"code": code, "client_id": client_id, "client_secret": client_secret, "redirect_uri": redirect,
                      "grant_type": "authorization_code", "code_verifier": verifier}).encode()
    request = URLRequest(os.getenv("GOOGLE_OAUTH_TOKEN_URL", "https://oauth2.googleapis.com/token"), data=body,
                         headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    with urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode())


def verified_email(tokens: dict, client_id: str, nonce: str) -> str:
    """The confirmed email in Google's ID token. The token came straight from Google's token endpoint over TLS,
    so its claims are checked rather than its signature (OpenID Connect Core 3.1.3.7)."""
    try:
        payload = tokens["id_token"].split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (KeyError, IndexError, ValueError, AttributeError):
        raise ValueError("no ID token")
    if (claims.get("iss") not in ISSUERS or claims.get("aud") != client_id or claims.get("nonce") != nonce
            or float(claims.get("exp", 0)) < datetime.now(timezone.utc).timestamp()
            or claims.get("email_verified") not in (True, "true") or not claims.get("email")):
        raise ValueError("ID token rejected")
    return str(claims["email"]).strip().lower()


# ------------------------------------------------------------------------------------------ routes

async def _admin(request: Request):
    from server.packages_api import admin_only

    return await admin_only(request)


@router.get("/api/admin/sign-in")
async def get_keys(request: Request):
    await _admin(request)
    store = request.app.state.store
    return {"google_ready": google_ready(store), "client_id": platform_setting(store, CLIENT_ID_KEY) or "",
            "redirect_uri": redirect_uri(store)}


@router.put("/api/admin/sign-in/google")
async def put_keys(body: GoogleKeysIn, request: Request):
    await _admin(request)
    store, vault = request.app.state.store, request.app.state.secrets
    if body.client_id.strip():
        if not body.client_id.strip().endswith(".apps.googleusercontent.com"):
            raise HTTPException(400, "the client ID ends with .apps.googleusercontent.com")
        save_platform_setting(store, CLIENT_ID_KEY, body.client_id.strip())
    if body.client_secret.strip():
        save_platform_setting(store, SECRET_KEY, vault.put(body.client_secret.strip()))
    return await get_keys(request)


class InviteCheckIn(BaseModel):
    code: str = ""


@router.post("/auth/invite/check")
async def check_invite(body: InviteCheckIn, request: Request):
    """Which workspace an invite code is for and how it signs in, without using the code. Codes are long random
    strings, so this tells nothing to someone without one; an expired or used-up code reads as invalid."""
    store = request.app.state.store
    invite = find_invite(store, body.code) if body.code.strip() else None
    client = invite and store.one("SELECT display_name FROM client_instances WHERE id=? AND status='active'",
                                  (invite["client_instance_id"],))
    if not client:
        raise HTTPException(400, ERRORS["invite"])
    method, domain = client_method(store, invite["client_instance_id"])
    if method == GOOGLE and not google_ready(store):
        raise HTTPException(409, ERRORS["not_set_up"])
    return {"client_name": client["display_name"], "sign_in": method, "domain": domain}


@router.post("/auth/google/start")
async def start(body: StartIn, request: Request):
    """Where to send the browser to sign in with Google; with an invite code, to join that invite's client."""
    store, vault = request.app.state.store, request.app.state.secrets
    if not google_ready(store):
        raise HTTPException(409, ERRORS["not_set_up"])
    invite_id = None
    if body.invite.strip():
        invite = find_invite(store, body.invite)
        if not invite:
            raise HTTPException(400, ERRORS["invite"])
        if client_method(store, invite["client_instance_id"])[0] != GOOGLE:
            raise HTTPException(400, ERRORS["password_client"])
        invite_id = invite["id"]
    return {"url": authorization_url(store, vault, invite_id)}


@router.get(CALLBACK_PATH)
async def callback(request: Request):
    from server.auth import hash_code
    from server.models import new_id, now

    store, vault = request.app.state.store, request.app.state.secrets
    params = request.query_params

    def fail(code: str):
        return RedirectResponse(f"/?sign_in_error={code}", status_code=303)

    state = store.one("SELECT * FROM sign_in_states WHERE state_hash=?", (hash_code(params.get("state", "")),))
    if not state or state["expires_at"] < datetime.now(timezone.utc).isoformat():
        return fail("google")
    store.run("DELETE FROM sign_in_states WHERE state_hash=?", (state["state_hash"],))
    if params.get("error") or not params.get("code") or not google_ready(store):
        return fail("google")
    client_id = platform_setting(store, CLIENT_ID_KEY)
    try:
        tokens = exchange(params["code"], client_id, vault.get(platform_setting(store, SECRET_KEY)),
                          vault.get(state["verifier_ref"]), redirect_uri(store))
        email = verified_email(tokens, client_id, state["nonce"])
    except (HTTPError, URLError, TimeoutError, ValueError, KeyError):
        return fail("google")
    finally:
        vault.delete(state["verifier_ref"])

    user = store.one("SELECT * FROM users WHERE lower(email_or_identifier)=?", (email,))
    if user and account_method(user) != GOOGLE:
        return fail("password_account")
    if user and user["status"] == "suspended":
        return fail("suspended")
    if state["invite_id"]:
        invite = store.one("SELECT * FROM invites WHERE id=? AND use_count<max_uses AND expires_at>?",
                           (state["invite_id"], now()))
        if not invite:
            return fail("invite")
        method, domain = client_method(store, invite["client_instance_id"])
        if method != GOOGLE:
            return fail("password_client")
        if not in_domain(email, domain):
            return fail("domain")
        member = user and store.one("SELECT 1 FROM client_memberships WHERE user_id=? AND client_instance_id=?",
                                    (user["id"], invite["client_instance_id"]))
        if not member:
            uid = user["id"] if user else new_id()
            if not claim_invite(store, invite, uid):
                return fail("invite")
            if not user:
                store.run("INSERT INTO users (id,email_or_identifier,password_hash,role,status,password_must_change,"
                          "created_at,last_login_at,sign_in) VALUES (?,?,?,?,?,?,?,?,?)",
                          (uid, email, NO_PASSWORD, "member", "approved", 0, now(), None, GOOGLE))
            join_client(store, uid, invite)
            user = store.one("SELECT * FROM users WHERE id=?", (uid,))
        current = invite["client_instance_id"]
    else:
        if not user:
            return fail("no_account")
        if in_no_client(store, user):
            return fail("no_client")
        current = None
    store.run("UPDATE users SET last_login_at=? WHERE id=?", (now(), user["id"]))
    sid, _ = store.create_session(user["id"])
    if current:
        store.run("UPDATE sessions SET current_client_id=? WHERE id=?", (current, sid))
    from server.app import cookie

    response = RedirectResponse("/?signed_in=google", status_code=303)
    cookie(response, sid)
    return response
