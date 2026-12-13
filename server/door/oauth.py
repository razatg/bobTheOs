"""How an app (Claude, Codex) signs in to Bob: the standard MCP sign-in (OAuth 2.1 with PKCE and dynamic client
registration), served by the `mcp` library's routes, with Bob as the authorization server.

The library checks the protocol; this provider keeps the state in Bob's database and decides who gets in. The
consent itself (Bob's login, then "Allow this app to use Bob as you") is server.door.pages. Every token is tied
to one person in one client, and it stops working the moment that person leaves the client, the Admin closes
the door, or the person disconnects the app.
"""

from __future__ import annotations

import json

from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, RefreshToken,
                                      TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from server.door import store as door

SCOPE = "bob"


class Grant(AccessToken):
    """An access token, and whose it is."""
    user_id: str
    client_instance_id: str


class BobAuthProvider:
    def __init__(self, store_of, public_url: str):
        self._store_of = store_of          # the app's store, looked up when needed (it opens at startup)
        self.public_url = public_url.rstrip("/")

    @property
    def store(self):
        return self._store_of()

    # Apps register themselves (dynamic client registration); nothing is trusted until a person consents.
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        row = self.store.one("SELECT info_json FROM door_apps WHERE client_id=?", (client_id,))
        return OAuthClientInformationFull.model_validate_json(row["info_json"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.store.run("INSERT OR REPLACE INTO door_apps VALUES (?,?,?)",
                       (client_info.client_id, client_info.model_dump_json(), door.now()))

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Send the person to Bob's consent page; it finishes the sign-in (consent_granted)."""
        request = door.new_secret()
        self.store.run("INSERT INTO door_requests VALUES (?,?,?,?)",
                       (request, client.client_id, params.model_dump_json(), door.now() + 900))
        return f"{self.public_url}/connect/consent?request={request}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, code: str) -> AuthorizationCode | None:
        row = self.store.one("SELECT * FROM door_codes WHERE code_hash=? AND client_id=?", (door.digest(code), client.client_id))
        if not row or row["expires_at"] < door.now():
            return None
        params = AuthorizationParams.model_validate_json(row["params_json"])
        return AuthorizationCode(code=code, scopes=[SCOPE], expires_at=row["expires_at"], client_id=client.client_id,
                                 code_challenge=params.code_challenge, redirect_uri=params.redirect_uri,
                                 redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                                 resource=params.resource, subject=f"{row['user_id']}@{row['client_instance_id']}")

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, code: AuthorizationCode) -> OAuthToken:
        row = self.store.one("SELECT * FROM door_codes WHERE code_hash=?", (door.digest(code.code),))
        self.store.run("DELETE FROM door_codes WHERE code_hash=?", (door.digest(code.code),))   # used once
        if not row:
            raise TokenError("invalid_grant", "this sign-in was already used")
        return self._issue(client.client_id, row["user_id"], row["client_instance_id"], code.resource)

    async def load_refresh_token(self, client: OAuthClientInformationFull, token: str) -> RefreshToken | None:
        row = self._live(token, "refresh", client.client_id)
        return RefreshToken(token=token, client_id=client.client_id, scopes=[SCOPE], expires_at=int(row["expires_at"]),
                            resource=row["resource"], subject=row["user_id"]) if row else None

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        row = self._live(token.token, "refresh", client.client_id)
        if not row:
            raise TokenError("invalid_grant", "this connection was closed: connect again")
        self.store.run("UPDATE door_tokens SET revoked_at=? WHERE token_hash=?", (door.now(), door.digest(token.token)))
        return self._issue(client.client_id, row["user_id"], row["client_instance_id"], row["resource"])

    async def load_access_token(self, token: str) -> Grant | None:
        row = self._live(token, "access")
        if not row:
            return None
        return Grant(token=token, client_id=row["client_id"], scopes=json.loads(row["scopes"]),
                     expires_at=int(row["expires_at"]), resource=row["resource"], subject=row["user_id"],
                     user_id=row["user_id"], client_instance_id=row["client_instance_id"])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        row = self.store.one("SELECT user_id, client_id, client_instance_id FROM door_tokens WHERE token_hash=?",
                             (door.digest(token.token),))
        if row:   # revoking either token closes the app's whole connection
            self.store.run("UPDATE door_tokens SET revoked_at=? WHERE user_id=? AND client_id=? AND "
                           "client_instance_id=? AND revoked_at IS NULL",
                           (door.now(), row["user_id"], row["client_id"], row["client_instance_id"]))

    def consent_granted(self, request_id: str, user_id: str, client_instance_id: str) -> str:
        """The person allowed the app, for this client: a one-time code, and where to send them with it."""
        row = self._request(request_id)
        code = door.new_secret()
        self.store.run("INSERT INTO door_codes VALUES (?,?,?,?,?,?)",
                       (door.digest(code), row["client_id"], user_id, client_instance_id, row["params_json"],
                        door.now() + door.CODE_SECONDS))
        self.store.run("DELETE FROM door_requests WHERE id=?", (request_id,))
        params = AuthorizationParams.model_validate_json(row["params_json"])
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    def consent_refused(self, request_id: str) -> str:
        row = self._request(request_id)
        self.store.run("DELETE FROM door_requests WHERE id=?", (request_id,))
        params = AuthorizationParams.model_validate_json(row["params_json"])
        return construct_redirect_uri(str(params.redirect_uri), error="access_denied", state=params.state)

    def pending(self, request_id: str) -> dict | None:
        """The sign-in waiting for consent, with the app's name."""
        row = self.store.one("SELECT r.*, a.info_json FROM door_requests r JOIN door_apps a ON a.client_id=r.client_id "
                             "WHERE r.id=? AND r.expires_at>?", (request_id, door.now()))
        if not row:
            return None
        return {"id": row["id"], "app": json.loads(row["info_json"]).get("client_name") or "An app"}

    def _request(self, request_id: str):
        row = self.store.one("SELECT * FROM door_requests WHERE id=? AND expires_at>?", (request_id, door.now()))
        if not row:
            raise LookupError("this sign-in has expired: start it again from your app")
        return row

    def _issue(self, client_id: str, user_id: str, client_instance_id: str, resource: str | None) -> OAuthToken:
        access, refresh = door.new_secret(), door.new_secret()
        for token, kind, seconds in ((access, "access", door.ACCESS_SECONDS), (refresh, "refresh", door.REFRESH_SECONDS)):
            self.store.run("INSERT INTO door_tokens VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (door.digest(token), kind, client_id, user_id, client_instance_id, json.dumps([SCOPE]),
                            resource, door.now() + seconds, door.now(), None))
        return OAuthToken(access_token=access, expires_in=door.ACCESS_SECONDS, scope=SCOPE, refresh_token=refresh)

    def _live(self, token: str, kind: str, client_id: str | None = None):
        """A token that still works: not expired or revoked, its person still in the client, the door open."""
        row = self.store.one("SELECT * FROM door_tokens WHERE token_hash=? AND kind=?", (door.digest(token), kind))
        if not row or row["revoked_at"] or row["expires_at"] < door.now() or (client_id and row["client_id"] != client_id):
            return None
        member = self.store.one("SELECT 1 FROM client_memberships m JOIN users u ON u.id=m.user_id WHERE m.user_id=? "
                                "AND m.client_instance_id=? AND m.status='approved' AND u.status='approved'",
                                (row["user_id"], row["client_instance_id"]))
        return row if member and door.door_open(self.store, row["client_instance_id"]) else None
