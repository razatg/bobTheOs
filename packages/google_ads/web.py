"""The Google Ads package's part of the gateway.

App settings (once per environment), each client's manager account (MCC), Google Ads accounts as
resources, each user's Google sign-in, and the runtime Google Ads config written for a conversation.
The gateway mounts `router` and calls the functions below; nothing else in the gateway knows Google.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets as token_bytes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request as URLRequest, urlopen

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict

from kernel.identity import connections as conn
from kernel.identity import resources as res

PACKAGE = "google-ads"
ADWORDS_SCOPE = "https://www.googleapis.com/auth/adwords"
# The address registered in Google Cloud for Bob's OAuth app (kept from before packages, so existing
# registrations keep working). The package-style path is served too.
CALLBACK_PATH = "/api/google-ads/oauth/callback"
PACKAGE_CALLBACK_PATH = "/api/packages/google-ads/oauth/callback"
SCHEMA = """
CREATE TABLE IF NOT EXISTS google_ads_connections (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, client_instance_id TEXT NOT NULL,
  google_subject TEXT, google_email TEXT, refresh_token_ref TEXT NOT NULL,
  scopes TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'connected',
  last_verified_at TEXT, last_error TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE(user_id, client_instance_id),
  FOREIGN KEY(user_id) REFERENCES users(id), FOREIGN KEY(client_instance_id) REFERENCES client_instances(id)
);
CREATE TABLE IF NOT EXISTS oauth_transactions (
  id TEXT PRIMARY KEY, user_id TEXT NOT NULL, client_instance_id TEXT NOT NULL,
  state_hash TEXT NOT NULL UNIQUE, pkce_verifier_ref TEXT NOT NULL,
  return_path TEXT, expires_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
  created_at TEXT NOT NULL,
  FOREIGN KEY(user_id) REFERENCES users(id), FOREIGN KEY(client_instance_id) REFERENCES client_instances(id)
);
"""
SETTING_DEFAULTS: dict[str, object] = {
    "primary_goal": "in_app_conversions", "currency": "", "campaign_goal_type": "app_in_app_conversions",
    "creative_lookback_days": 15, "creative_min_impressions": 50000, "cac_ceiling": 200.0,
    "bid_budget_change_pct": 10.0, "bid_budget_cooldown_days": 14,
}
SETUP_HANDOFF = "You need to sign in to Google Ads before I can pull live data. Click google-ads (auth required) under PLUGINS in the Agent Info panel."
REAUTH_HANDOFF = "You need to sign in to Google Ads again. Click google-ads (sign in again) under PLUGINS in the Agent Info panel."
OAUTH_SUCCESS_MESSAGE = "You’re all set, mate. Your Google Ads account is connected. What would you like to check first?"

router = APIRouter()


def ensure_schema(store) -> None:
    store.db.executescript(SCHEMA)
    store.db.commit()


# ---------------------------------------------------------------- app settings (per environment)

def redirect_uri(store) -> str:
    return os.getenv("GOOGLE_OAUTH_REDIRECT_URI") or conn.base_url(store) + CALLBACK_PATH


def app_settings(store) -> dict[str, object]:
    saved = conn.package_settings(store, PACKAGE)
    return {
        "configured": bool(saved.settings.get("oauth_client_id") and saved.secrets.get("developer_token")
                           and saved.secrets.get("oauth_client_secret")),
        "environment": conn.environment_name(),
        "oauth_client_id": saved.settings.get("oauth_client_id") or "",
        "has_oauth_client_secret": bool(saved.secrets.get("oauth_client_secret")),
        "has_developer_token": bool(saved.secrets.get("developer_token")),
        "base_url": conn.base_url(store),
        "redirect_uri": redirect_uri(store),
    }


def save_app_settings(store, vault, *, developer_token: str, client_id: str, client_secret: str) -> dict[str, object]:
    saved = conn.package_settings(store, PACKAGE)
    client_id = client_id.strip() or str(saved.settings.get("oauth_client_id") or "")
    secrets = dict(saved.secrets)
    if developer_token.strip():
        secrets["developer_token"] = vault.put(developer_token.strip())
    if client_secret.strip():
        secrets["oauth_client_secret"] = vault.put(client_secret.strip())
    if not client_id or "developer_token" not in secrets or "oauth_client_secret" not in secrets:
        raise HTTPException(400, "developer token and OAuth client ID and secret are required")
    conn.save_package_settings(store, PACKAGE, {"oauth_client_id": client_id}, secrets)
    return app_settings(store)


def oauth_client_values(payload: dict | None) -> tuple[str, str]:
    block = (payload or {}).get("web") or (payload or {}).get("installed") or (payload or {})
    return str(block.get("client_id", "")).strip(), str(block.get("client_secret", "")).strip()


# ---------------------------------------------------------------- client connection (MCC)

def manager_account(store, client_instance_id: str) -> dict[str, str]:
    saved = conn.connection(store, client_instance_id, PACKAGE).settings
    return {"mcc_id": str(saved.get("mcc_id") or ""), "mcc_name": str(saved.get("mcc_name") or "")}


def save_manager_account(store, client_instance_id: str, mcc_id: str, mcc_name: str) -> dict[str, str]:
    digits = "".join(ch for ch in mcc_id if ch.isdigit())
    if len(digits) not in {0, 9, 10}:
        raise HTTPException(400, "MCC ID must contain 9 or 10 digits")
    conn.save_connection(store, client_instance_id, PACKAGE, {"mcc_id": digits, "mcc_name": mcc_name.strip()})
    return manager_account(store, client_instance_id)


# ---------------------------------------------------------------- accounts (resources)

def validated_settings(values: dict[str, object]) -> dict[str, object]:
    merged = {**SETTING_DEFAULTS, **{k: v for k, v in values.items() if k in SETTING_DEFAULTS and v is not None}}
    goal = merged["primary_goal"]
    if goal not in {"installs", "in_app_conversions"}:
        raise HTTPException(400, "primary goal must be installs or in_app_conversions")
    currency = str(merged["currency"]).strip().upper()
    if currency and (len(currency) != 3 or not currency.isalpha()):
        raise HTTPException(400, "currency must be a 3-letter code such as INR or USD")
    if not 1 <= int(merged["creative_lookback_days"]) <= 30:
        raise HTTPException(400, "creative lookback must be 1–30 days")
    numbers = ("creative_min_impressions", "cac_ceiling", "bid_budget_change_pct", "bid_budget_cooldown_days")
    if any(float(merged[key]) < 0 for key in numbers):
        raise HTTPException(400, "account reference values must be non-negative")
    return {**merged, "currency": currency,
            "campaign_goal_type": "app_installs" if goal == "installs" else "app_in_app_conversions",
            "creative_lookback_days": int(merged["creative_lookback_days"]),
            "creative_min_impressions": int(merged["creative_min_impressions"]),
            "bid_budget_cooldown_days": int(merged["bid_budget_cooldown_days"]),
            "cac_ceiling": float(merged["cac_ceiling"]), "bid_budget_change_pct": float(merged["bid_budget_change_pct"])}


def customer_digits(value: str) -> str:
    digits = "".join(ch for ch in value if ch.isdigit())
    if len(digits) != 10:
        raise HTTPException(400, "customer ID must contain 10 digits")
    return digits


def account_view(resource: res.Resource) -> dict[str, object]:
    """A Google Ads account as the rest of the gateway and the CLI profile expect it."""
    return {"id": resource.id, "customer_id": resource.external_id, "account_name": resource.name,
            "client_instance_id": resource.client_instance_id, "is_active": int(resource.is_active), **{**SETTING_DEFAULTS, **resource.settings},
            "goals": account_goals(resource)}


def account_goals(resource: res.Resource) -> dict[str, object]:
    from packages.google_ads.apply.goals import account_goals as normalized_goals

    return normalized_goals({**SETTING_DEFAULTS, **resource.settings, "goals": resource.goals})


def permitted_accounts(store, user, client_instance_id: str, active_only: bool = True) -> list[dict[str, object]]:
    found = res.permitted_resources(store, user["id"], user["role"], client_instance_id, package_name=PACKAGE,
                                    active_only=active_only)
    return [account_view(r) for r in found]


def account(store, client_instance_id: str, resource_id: str | None) -> dict[str, object] | None:
    if not resource_id:
        return None
    try:
        resource = res.get_resource(store, client_instance_id, resource_id)
    except res.AccessError:
        return None
    return account_view(resource) if resource.package_name == PACKAGE else None


def create_account(store, client_instance_id: str, customer_id: str, name: str, settings: dict[str, object],
                   created_by: str) -> res.Resource:
    if PACKAGE not in res.enabled_packages(store, client_instance_id):
        raise HTTPException(409, "switch google-ads on for this client first")
    digits = customer_digits(customer_id)
    try:
        return res.create_resource(store, client_instance_id, PACKAGE, name.strip() or digits, created_by,
                                   external_id=digits, settings=validated_settings(settings))
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


# ---------------------------------------------------------------- user sign-in

def user_status(store, user_id: str, client_instance_id: str) -> str:
    row = store.one("SELECT status FROM google_ads_connections WHERE user_id=? AND client_instance_id=?",
                    (user_id, client_instance_id))
    return row["status"] if row else "not_connected"


def connected(store, user_id: str, client_instance_id: str) -> bool:
    return user_status(store, user_id, client_instance_id) == "connected"


def connection_state(store, user, client_instance_id: str) -> str:
    if not app_settings(store)["configured"]:
        return "admin_configuration_required"
    if not res.list_resources(store, client_instance_id, PACKAGE):
        return "admin_configuration_required"
    if not permitted_accounts(store, user, client_instance_id):
        return "account_access_required"
    status = user_status(store, user["id"], client_instance_id)
    return "authorization_required" if status == "not_connected" else status


def auth_handoff(store, user_id: str, client_instance_id: str) -> str:
    user = store.one("SELECT * FROM users WHERE id=?", (user_id,))
    state = connection_state(store, user, client_instance_id) if user else "authorization_required"
    return REAUTH_HANDOFF if state == "reauth_required" else SETUP_HANDOFF


def sign_in(store, user, client_instance_id: str) -> dict[str, str] | None:
    """What the Agent Info panel shows when this user still has to sign in to Google Ads, else None."""
    state = connection_state(store, user, client_instance_id)
    labels = {"authorization_required": "auth required", "reauth_required": "sign in again"}
    if state not in labels:
        return None
    return {"label": labels[state],
            "start": "/api/packages/google-ads/oauth/start?" + urlencode({"client_instance_id": client_instance_id})}


def start_authorization(store, vault, user, client_instance_id: str, return_path: str = "/") -> tuple[str, str]:
    settings = app_settings(store)
    if not settings["configured"]:
        raise HTTPException(409, "Google Ads has not been configured by an admin")
    from server.auth import hash_code
    from server.models import new_id, now

    state, verifier = token_bytes.token_urlsafe(32), token_bytes.token_urlsafe(48)
    expires = (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat()
    store.run("INSERT INTO oauth_transactions VALUES (?,?,?,?,?,?,?,?,?)",
              (new_id(), user["id"], client_instance_id, hash_code(state), vault.put(verifier), return_path or "/",
               expires, "pending", now()))
    query = {"client_id": settings["oauth_client_id"], "redirect_uri": settings["redirect_uri"],
             "response_type": "code", "scope": ADWORDS_SCOPE, "access_type": "offline", "prompt": "consent",
             "state": state, "code_challenge": _pkce_challenge(verifier), "code_challenge_method": "S256"}
    auth_url = os.getenv("GOOGLE_OAUTH_AUTH_URL", "https://accounts.google.com/o/oauth2/v2/auth")
    return auth_url + "?" + urlencode(query), expires


def exchange_code(code: str, client_id: str, client_secret: str, verifier: str, redirect: str) -> dict:
    body = urlencode({"code": code, "client_id": client_id, "client_secret": client_secret, "redirect_uri": redirect,
                      "grant_type": "authorization_code", "code_verifier": verifier}).encode()
    request = URLRequest(os.getenv("GOOGLE_OAUTH_TOKEN_URL", "https://oauth2.googleapis.com/token"), data=body,
                         headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
    try:
        with urlopen(request, timeout=15) as response:
            return json.loads(response.read().decode())
    except (HTTPError, URLError, TimeoutError, ValueError) as exc:
        raise HTTPException(502, f"Google authorization exchange failed: {exc}") from exc


def _pkce_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


# ---------------------------------------------------------------- runtime config for a conversation

def write_runtime_accounts(store, user_id: str, client_instance_id: str, state_root: Path, read_config_path: Path,
                           resource_id: str | None = None) -> str | None:
    """Write the CLI's account registry and profiles into the conversation's own state folder."""
    user = store.one("SELECT id, role FROM users WHERE id=?", (user_id,))
    accounts = permitted_accounts(store, user, client_instance_id) if user else []
    selected = resource_id if any(a["id"] == resource_id for a in accounts) else (accounts[0]["id"] if accounts else None)
    registry = state_root / ".bob" / "accounts.json"
    registry.parent.mkdir(parents=True, exist_ok=True)
    _private_write(registry, json.dumps([{
        "google_ads_customer_id": a["customer_id"], "account_name": a["account_name"],
        "active": bool(a["is_active"]) and a["id"] == selected, "google_ads_read_config_path": str(read_config_path),
    } for a in accounts], indent=2) + "\n")
    for item in accounts:
        profile = state_root / ".bob" / "accounts" / str(item["customer_id"]) / "profile.json"
        profile.parent.mkdir(parents=True, exist_ok=True)
        fields = {key: item[key] for key in SETTING_DEFAULTS}
        _private_write(profile, json.dumps({"google_ads_customer_id": item["customer_id"],
                                            "account_name": item["account_name"],
                                            "google_ads_read_config_path": str(read_config_path),
                                            **fields, "goals": item["goals"]}, indent=2) + "\n")
    return selected


def write_runtime_config(store, vault, user_id: str, client_instance_id: str, state_root: Path,
                         resource_id: str | None = None, *, secret_dir: Path | None = None) -> str | None:
    """The Google Ads API config for this user and client, or None when not connected or not configured.

    The config holds the refresh token, so it is written under the secret store (one folder per job,
    removed when the job ends), never under the conversation's state or workspace. Only its path reaches
    Bob's commands, through BOB_GOOGLE_ADS_RUNTIME_CONFIG."""
    folder = secret_dir or Path(vault.root) / "runtime"
    path = folder / f"google-ads-{user_id}.yaml"
    remove_conversation_credentials(state_root)
    write_runtime_accounts(store, user_id, client_instance_id, state_root, path, resource_id)
    values = sign_in_values(store, vault, user_id, client_instance_id)
    if not values:
        path.unlink(missing_ok=True)
        return None
    lines = [f"{key}: {json.dumps(value)}" for key, value in values.items()] + ["use_proto_plus: true"]
    folder.mkdir(parents=True, exist_ok=True)
    try:
        folder.chmod(0o700)
    except OSError:
        pass
    _private_write(path, "\n".join(lines) + "\n")
    return str(path)


def sign_in_values(store, vault, user_id: str, client_instance_id: str) -> dict[str, str] | None:
    """This user's Google Ads sign-in for this client (the API app, their refresh token, the manager account),
    or None when they have not connected. Bob's plugin handover gives it to Google Ads apply runs only."""
    saved = conn.package_settings(store, PACKAGE)
    row = store.one("SELECT refresh_token_ref FROM google_ads_connections WHERE user_id=? AND client_instance_id=? "
                    "AND status='connected'", (user_id, client_instance_id))
    if not app_settings(store)["configured"] or not row:
        return None
    values = {"developer_token": vault.get(saved.secrets["developer_token"]),
              "client_id": saved.settings["oauth_client_id"],
              "client_secret": vault.get(saved.secrets["oauth_client_secret"]),
              "refresh_token": vault.get(row["refresh_token_ref"])}
    mcc = manager_account(store, client_instance_id)["mcc_id"]
    if mcc:
        values["login_customer_id"] = mcc
    return values


def account_settings(store, user_id: str, client_instance_id: str) -> dict[str, dict]:
    """Each account the user may open, by customer id: the settings and goals its apply checks read."""
    user = store.one("SELECT id, role FROM users WHERE id=?", (user_id,))
    accounts = permitted_accounts(store, user, client_instance_id) if user else []
    return {str(item["customer_id"]).replace("-", ""): {**{key: item[key] for key in SETTING_DEFAULTS},
                                                         "goals": item["goals"]} for item in accounts}


def remove_conversation_credentials(state_root: Path) -> list[Path]:
    """Delete Google Ads API configs left in a conversation's state by earlier versions of Bob."""
    bob = state_root / ".bob"
    found = [*bob.glob("runtime/google-ads*.yaml"), *bob.glob("accounts/*/google-ads*.yaml"),
             *bob.glob("runtime/creative-provider.json")]
    for path in found:
        if path.is_file() and not path.is_symlink():
            path.unlink()
    return found


def _private_write(path: Path, text: str) -> None:
    path.write_text(text)
    try:
        path.chmod(0o600)
    except OSError:
        pass


# ---------------------------------------------------------------- routes

class AppSettingsIn(BaseModel):
    developer_token: str = ""
    client_id: str = ""
    client_secret: str = ""
    oauth_client_json: dict | None = None


class ManagerAccountIn(BaseModel):
    mcc_id: str = ""
    mcc_name: str = ""


class AccountIn(BaseModel):
    customer_id: str
    account_name: str = ""
    primary_goal: str | None = None
    currency: str | None = None
    creative_lookback_days: int | None = None
    creative_min_impressions: int | None = None
    cac_ceiling: float | None = None
    bid_budget_change_pct: float | None = None
    bid_budget_cooldown_days: int | None = None


class AccountUpdateIn(AccountIn):
    customer_id: str | None = None  # type: ignore[assignment]
    account_name: str | None = None  # type: ignore[assignment]
    is_active: bool | None = None


class GoalsIn(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    objective: str = ""
    targets: dict[str, float] = {}
    usual_approach: dict[str, float | None] = {}
    priority_order: list[str] = []
    budget_envelope: dict[str, float] = {}
    risk_constraints: list[str] = []
    excluded_entities: list[str] = []
    protected_names: list[str] = []
    review_date: str | None = None


async def _admin(request: Request, client_id: str | None = None):
    from server.auth import csrf

    user = await csrf(request)
    if user["role"] != "admin":
        raise HTTPException(403, "admin required")
    if client_id and not request.app.state.store.one("SELECT id FROM client_instances WHERE id=?", (client_id,)):
        raise HTTPException(404, "client not found")
    return user


def _account_resource(store, client_id: str, resource_id: str) -> res.Resource:
    try:
        resource = res.get_resource(store, client_id, resource_id)
    except res.AccessError as exc:
        raise HTTPException(404, "account not found") from exc
    if resource.package_name != PACKAGE:
        raise HTTPException(404, "account not found")
    return resource


@router.get("/packages/google-ads/admin.js")
async def admin_script():
    """The package's own admin screen, loaded by the PACKAGES page when google-ads is opened."""
    return FileResponse(Path(__file__).with_name("static") / "admin.js", media_type="text/javascript",
                        headers={"Cache-Control": "no-cache"})


@router.get("/api/admin/packages/google-ads/app")
async def get_app(request: Request):
    await _admin(request)
    return app_settings(request.app.state.store)


@router.put("/api/admin/packages/google-ads/app")
async def put_app(body: AppSettingsIn, request: Request):
    await _admin(request)
    json_id, json_secret = oauth_client_values(body.oauth_client_json)
    return save_app_settings(request.app.state.store, request.app.state.secrets, developer_token=body.developer_token,
                             client_id=body.client_id or json_id, client_secret=body.client_secret or json_secret)


@router.post("/api/admin/packages/google-ads/app/test")
async def test_app(request: Request):
    await _admin(request)
    settings = app_settings(request.app.state.store)
    checks = [{"name": "OAuth client configured", "ok": bool(settings["oauth_client_id"] and settings["has_oauth_client_secret"])},
              {"name": "Developer token present", "ok": bool(settings["has_developer_token"])},
              {"name": "Redirect URI", "ok": bool(settings["redirect_uri"]), "value": settings["redirect_uri"]}]
    ready = all(check["ok"] for check in checks)
    return {"status": "ready_for_user_authorization" if ready else "not_configured", "checks": checks,
            "message": "Ready for a client user to authorize Google Ads." if ready else "Complete the app settings first."}


@router.get("/api/admin/clients/{client_id}/packages/google-ads")
async def get_client_setup(client_id: str, request: Request):
    await _admin(request, client_id)
    store = request.app.state.store
    users = [{"id": row["id"], "email_or_identifier": row["email_or_identifier"],
              "google_status": user_status(store, row["id"], client_id)} for row in store.all(
        """SELECT u.id, u.email_or_identifier FROM users u JOIN client_memberships m ON m.user_id=u.id
           WHERE m.client_instance_id=? AND m.role='member' ORDER BY u.email_or_identifier""", (client_id,))]
    accounts = [account_view(r) for r in res.list_resources(store, client_id, PACKAGE)]
    return {"manager_account": manager_account(store, client_id), "users": users, "accounts": accounts,
            "app": app_settings(store)}


@router.put("/api/admin/clients/{client_id}/packages/google-ads/manager-account")
async def put_manager_account(client_id: str, body: ManagerAccountIn, request: Request):
    await _admin(request, client_id)
    return save_manager_account(request.app.state.store, client_id, body.mcc_id, body.mcc_name)


@router.post("/api/admin/clients/{client_id}/packages/google-ads/users/{user_id}/reauth")
async def require_reauth(client_id: str, user_id: str, request: Request):
    await _admin(request, client_id)
    store = request.app.state.store
    row = store.one("SELECT id FROM google_ads_connections WHERE user_id=? AND client_instance_id=?", (user_id, client_id))
    if not row:
        raise HTTPException(409, "user has no Google Ads connection to renew")
    from server.models import now

    store.run("UPDATE google_ads_connections SET status='reauth_required',"
              "last_error='Reauthorization requested by an administrator',updated_at=? WHERE id=?", (now(), row["id"]))
    return {"ok": True, "user_id": user_id, "google_status": "reauth_required"}


@router.post("/api/admin/clients/{client_id}/packages/google-ads/accounts")
async def add_account(client_id: str, body: AccountIn, request: Request):
    user = await _admin(request, client_id)
    values = body.model_dump(exclude={"customer_id", "account_name"})
    resource = create_account(request.app.state.store, client_id, body.customer_id, body.account_name, values, user["id"])
    return account_view(resource)


@router.patch("/api/admin/clients/{client_id}/packages/google-ads/accounts/{resource_id}")
async def update_account(client_id: str, resource_id: str, body: AccountUpdateIn, request: Request):
    await _admin(request, client_id)
    store = request.app.state.store
    resource = _account_resource(store, client_id, resource_id)
    supplied = body.model_dump(exclude_unset=True)
    settings = validated_settings({**resource.settings, **{k: v for k, v in supplied.items() if k in SETTING_DEFAULTS}})
    goals = dict(account_goals(resource))
    from packages.google_ads.apply.goals import APPROACH_FIELDS

    for key, (legacy, _) in APPROACH_FIELDS.items():
        if legacy in supplied:
            goals.setdefault("usual_approach", {})[key] = supplied[legacy]
    external = customer_digits(body.customer_id) if body.customer_id is not None else None
    try:
        updated = res.update_resource(store, resource, name=body.account_name or None, external_id=external,
                                      is_active=body.is_active, settings=settings, goals=goals)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return account_view(updated)


@router.put("/api/admin/clients/{client_id}/packages/google-ads/accounts/{resource_id}/goals")
async def save_goals(client_id: str, resource_id: str, body: GoalsIn, request: Request):
    await _admin(request, client_id)
    store = request.app.state.store
    resource = _account_resource(store, client_id, resource_id)
    if set(body.usual_approach) - {"cac_reference", "typical_change_pct", "preferred_wait_days"}:
        raise HTTPException(400, "unknown usual approach field")
    values = (*body.targets.values(), *body.budget_envelope.values(), *(v for v in body.usual_approach.values() if v is not None))
    if any(value < 0 for value in values):
        raise HTTPException(400, "targets and budget values must be nonnegative")
    if body.review_date:
        try:
            datetime.strptime(body.review_date, "%Y-%m-%d")
        except ValueError as exc:
            raise HTTPException(400, "review date must be YYYY-MM-DD") from exc
    goals = body.model_dump()
    if "usual_approach" not in body.model_fields_set:
        goals["usual_approach"] = account_goals(resource)["usual_approach"]
    res.update_resource(store, resource, goals=goals)
    return {"ok": True, "goals": goals}


@router.post("/api/packages/google-ads/oauth/start")
async def oauth_start(request: Request):
    from server.auth import csrf

    user = await csrf(request)
    store = request.app.state.store
    client_id = _member_client(store, user, request.query_params.get("client_instance_id"))
    return_path = request.query_params.get("return_path", "/")
    if return_path.startswith("/"):
        return_path = request_origin(request) + return_path
    url, expires = start_authorization(store, request.app.state.secrets, user, client_id, return_path)
    return {"authorization_url": url, "expires_at": expires}


def _member_client(store, user, client_id: str | None) -> str:
    query = "SELECT client_instance_id FROM client_memberships WHERE user_id=? AND status='approved'"
    args: tuple = (user["id"],)
    if client_id:
        query, args = query + " AND client_instance_id=?", (user["id"], client_id)
    row = store.one(query, args)
    if not row:
        raise HTTPException(403, "no access to client")
    return row["client_instance_id"]


@router.get(CALLBACK_PATH)
@router.get(PACKAGE_CALLBACK_PATH)
async def oauth_callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None):
    from server.auth import hash_code

    store = request.app.state.store
    tx = store.one("SELECT * FROM oauth_transactions WHERE state_hash=? AND status='pending'",
                   (hash_code(state),)) if state else None
    from server.models import now

    if not tx or tx["expires_at"] < now():
        return RedirectResponse(url="/?google_auth=failed", status_code=303)
    refresh = None if error or not code else _refresh_token(store, request.app.state.secrets, tx, code)
    if not refresh:
        store.run("UPDATE oauth_transactions SET status='failed' WHERE id=?", (tx["id"],))
        return _return(tx, "failed", store)
    _store_connection(store, request.app.state.secrets, tx, refresh)
    store.run("UPDATE oauth_transactions SET status='consumed' WHERE id=?", (tx["id"],))
    _confirm_in_conversation(store, tx)
    return _return(tx, "success", store)


def _refresh_token(store, vault, tx, code: str) -> dict | None:
    saved = conn.package_settings(store, PACKAGE)
    try:
        if not app_settings(store)["configured"]:
            raise HTTPException(503, "Google Ads application is not configured")
        token = exchange_code(code, str(saved.settings["oauth_client_id"]), vault.get(saved.secrets["oauth_client_secret"]),
                              vault.get(tx["pkce_verifier_ref"]), redirect_uri(store))
    except Exception:
        return None
    return token if token.get("refresh_token") else None


def _store_connection(store, vault, tx, token: dict) -> None:
    from server.models import new_id, now

    ref, t, scope = vault.put(token["refresh_token"]), now(), token.get("scope", ADWORDS_SCOPE)
    existing = store.one("SELECT id FROM google_ads_connections WHERE user_id=? AND client_instance_id=?",
                         (tx["user_id"], tx["client_instance_id"]))
    if existing:
        store.run("UPDATE google_ads_connections SET refresh_token_ref=?,scopes=?,status='connected',last_error=NULL,"
                  "last_verified_at=?,updated_at=? WHERE id=?", (ref, scope, t, t, existing["id"]))
    else:
        store.run("INSERT INTO google_ads_connections VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                  (new_id(), tx["user_id"], tx["client_instance_id"], None, None, ref, scope, "connected", t, None, t, t))


def _confirm_in_conversation(store, tx) -> None:
    from server.models import new_id, now

    query = dict(parse_qsl(urlsplit(tx["return_path"] or "/").query, keep_blank_values=True))
    conversation = store.one("SELECT id FROM conversations WHERE id=? AND user_id=? AND client_instance_id=?",
                             (query.get("conversation"), tx["user_id"], tx["client_instance_id"]))
    if conversation:
        store.run("INSERT INTO messages (id,conversation_id,role,content,status,created_at) VALUES (?,?,?,?,?,?)",
                  (new_id(), conversation["id"], "assistant", OAUTH_SUCCESS_MESSAGE, "completed", now()))
        store.run("UPDATE conversations SET last_activity_at=? WHERE id=?", (now(), conversation["id"]))


def _return(tx, status: str, store=None) -> RedirectResponse:
    """Back to where sign-in started. Google returns to the registered address (say 127.0.0.1); if the
    user started on another address of this Bob (say localhost), go back there, where their session is."""
    parts = urlsplit(tx["return_path"] or "/")
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query["google_auth"] = status
    origin = (parts.scheme, parts.netloc) if store is not None and _own_address(store, parts) else ("", "")
    return RedirectResponse(url=urlunsplit((*origin, parts.path or "/", urlencode(query), "")), status_code=303)


LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _own_address(store, parts) -> bool:
    """Only this Bob's own addresses: a local host, or the configured base URL. Never an open redirect."""
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return False
    return (parts.hostname or "") in LOCAL_HOSTS or parts.netloc == urlsplit(conn.base_url(store)).netloc


def request_origin(request: Request) -> str:
    return f"{request.url.scheme}://{request.headers.get('host') or request.url.netloc}"
