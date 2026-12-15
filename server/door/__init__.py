"""The door: use Bob from your own Claude or Codex (docs/connect-your-ai.md).

It is mounted only when Bob knows its public address (BOB_PUBLIC_URL, e.g. https://bob.example.com), and a
client's people can use it only once their Admin switches it on for that client.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from urllib.parse import urlparse

from server.door import pages
from server.door import store as door


def public_url() -> str:
    return os.getenv("BOB_PUBLIC_URL", "").strip().rstrip("/")


class Entrance:
    """Mounted at the root, beneath every other route: the door's sign-in and /mcp once Bob has started with a
    public address, and nothing (404) otherwise."""

    def __init__(self):
        self.asgi = None

    async def __call__(self, scope, receive, send):
        if self.asgi is None or scope["type"] != "http":
            from starlette.responses import PlainTextResponse
            if scope["type"] == "http":
                await PlainTextResponse("Not Found", status_code=404)(scope, receive, send)
            return
        await self.asgi(scope, receive, send)


def attach(app) -> None:
    """Add the door's pages and its entrance. Call after every other route."""
    app.state.door_url, app.state.door_auth, app.state.door_entrance = "", None, Entrance()
    app.include_router(pages.router)
    app.mount("/", app.state.door_entrance)


def _build(app, url: str):
    """The sign-in provider, the connections and the MCP app, for this run of Bob."""
    from mcp.server.auth.provider import ProviderTokenVerifier
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions

    from server.door.connections import Connections
    from server.door.oauth import SCOPE, BobAuthProvider
    from server.door.server import build

    provider = BobAuthProvider(lambda: app.state.store, url)
    app.state.door_url, app.state.door_auth = url, provider
    app.state.door_connections = Connections(app.state)
    server = build(app.state.door_connections, url)
    settings = AuthSettings(issuer_url=url, resource_server_url=f"{url}/mcp", required_scopes=[SCOPE],
                            client_registration_options=ClientRegistrationOptions(enabled=True, valid_scopes=[SCOPE],
                                                                                   default_scopes=[SCOPE]),
                            revocation_options=RevocationOptions(enabled=True), validate_token_resource=False)
    app.state.door_entrance.asgi = server.streamable_http_app(
        streamable_http_path="/mcp", host=urlparse(url).hostname or "", auth=settings, auth_server_provider=provider,
        token_verifier=ProviderTokenVerifier(provider))
    return server


@contextlib.asynccontextmanager
async def running(app):
    """For Bob's lifespan: the door's tables; with a public address, the door itself while Bob runs."""
    app.state.store.db.executescript(door.SCHEMA)
    # Connections made before they had a kind of their own were listed as chats.
    app.state.store.run("UPDATE conversations SET kind='door' WHERE kind='chat' AND id IN "
                        "(SELECT conversation_id FROM door_connections)")
    url = public_url()
    if not url:
        yield
        return
    server = _build(app, url)
    reaper = asyncio.create_task(_close_idle(app))
    try:
        async with server.session_manager.run():
            yield
    finally:
        reaper.cancel()
        app.state.door_entrance.asgi = None
        app.state.door_url, app.state.door_auth = "", None
        await app.state.door_connections.close_all()


async def _close_idle(app) -> None:
    while True:
        await asyncio.sleep(60)
        with contextlib.suppress(Exception):
            await app.state.door_connections.close_idle()
