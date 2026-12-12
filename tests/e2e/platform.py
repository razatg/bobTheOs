"""The made-up ad platform the e2e plugin talks to: sign-in, reports and budgets, on this machine.

It records what reached it, so a journey can check what a plugin run really sent (which account, whose sign-in,
which partner key), and what changed.
"""

from __future__ import annotations

import io
import json
import zipfile
import secrets
import ssl
import subprocess
import threading
from dataclasses import dataclass, field
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PARTNER_KEY = "partner-key-for-tests"
APP_ID, APP_SECRET = "e2e-app", "e2e-app-secret"


@dataclass
class Account:
    budget: float
    days: list[dict]


@dataclass
class Platform:
    accounts: dict[str, Account] = field(default_factory=dict)
    refresh_tokens: dict[str, str] = field(default_factory=dict)     # refresh token -> person (from the code)
    access_tokens: dict[str, str] = field(default_factory=dict)      # access token -> person
    changes: list[dict] = field(default_factory=list)
    requests: list[dict] = field(default_factory=list)
    github: dict[str, dict] = field(default_factory=dict)   # "owner/repo" -> {"refs": {ref: sha}, "zips": {sha: bytes}}

    def publish(self, repository: str, tag: str, folder: str, files: dict[str, bytes]) -> str:
        """Stand-in GitHub: a public repository with `files` in `folder` at a commit tagged `tag`. Its sha."""
        import hashlib
        sha = hashlib.sha1(f"{repository}{tag}".encode()).hexdigest()
        top = f"{repository.split('/')[1]}-{sha}"
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, body in files.items():
                archive.writestr(f"{top}/{folder}/{name}", body)
        entry = self.github.setdefault(repository, {"refs": {}, "zips": {}})
        entry["refs"][tag], entry["zips"][sha] = sha, buffer.getvalue()
        return sha

    def code_for(self, person: str) -> str:
        """What the platform's sign-in page would hand back for this person."""
        return f"code-{person}"

    def revoke(self, person: str) -> None:
        for table in (self.refresh_tokens, self.access_tokens):
            for token in [t for t, who in table.items() if who == person]:
                del table[token]

    def start(self, certificates: Path | None = None) -> str:
        """Serve the platform; returns its address. With a folder, it also serves over TLS on a second port
        (`self.secure_url`), with a certificate made there for 127.0.0.1 (`self.certificate`): Bob signs people in
        only through https addresses."""
        platform = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def _send(self, code: int, body: dict) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _person(self) -> str | None:
                token = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
                return platform.access_tokens.get(token)

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length).decode()
                url = urlparse(self.path)
                if url.path == "/token":
                    form = {k: v[0] for k, v in parse_qs(raw).items()}
                    if (form.get("client_id"), form.get("client_secret")) != (APP_ID, APP_SECRET):
                        return self._send(400, {"error": "invalid_client"})
                    if form.get("grant_type") == "authorization_code" and form.get("code", "").startswith("code-"):
                        person = form["code"].removeprefix("code-")
                        token = "rt-" + secrets.token_hex(8)
                        platform.refresh_tokens[token] = person
                        return self._send(200, {"refresh_token": token, "access_token": "unused", "scope": "ads"})
                    person = platform.refresh_tokens.get(form.get("refresh_token", ""))
                    if form.get("grant_type") == "refresh_token" and person:
                        token = "at-" + secrets.token_hex(8)
                        platform.access_tokens[token] = person
                        return self._send(200, {"access_token": token})
                    return self._send(400, {"error": "invalid_grant"})
                parts = url.path.strip("/").split("/")
                if len(parts) == 3 and parts[0] == "accounts" and parts[2] == "budget":
                    person, account = self._person(), platform.accounts.get(parts[1])
                    platform.requests.append({"path": url.path, "person": person,
                                              "partner_key": self.headers.get("X-Partner-Key")})
                    if not person:
                        return self._send(401, {"error": "sign in"})
                    if not account or self.headers.get("X-Partner-Key") != PARTNER_KEY:
                        return self._send(403, {"error": "no access"})
                    budget = json.loads(raw)["budget"]
                    change = {"change_id": f"ch-{len(platform.changes) + 1}", "account": parts[1], "by": person,
                              "from": account.budget, "to": budget}
                    account.budget = budget
                    platform.changes.append(change)
                    return self._send(200, change)
                return self._send(404, {"error": "not found"})

            def _github(self, parts: list[str]):
                from urllib.parse import unquote
                if parts[0] == "codeload" and len(parts) == 5:          # /codeload/OWNER/REPO/zip/SHA
                    body = platform.github.get(f"{parts[1]}/{parts[2]}", {}).get("zips", {}).get(parts[4])
                    if body is None:
                        return self._send(404, {"message": "Not Found"})
                    self.send_response(200); self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
                    return None
                repo = platform.github.get(f"{parts[2]}/{parts[3]}") if len(parts) >= 4 else None
                if repo is None:
                    return self._send(404, {"message": "Not Found"})
                if len(parts) == 4:                                      # /api/repos/OWNER/REPO
                    return self._send(200, {"default_branch": "main"})
                sha = repo["refs"].get(unquote("/".join(parts[5:])))     # /api/repos/OWNER/REPO/commits/REF
                return self._send(200, {"sha": sha}) if sha else self._send(404, {"message": "No commit found"})

            def do_GET(self):
                url = urlparse(self.path)
                parts = url.path.strip("/").split("/")
                person = self._person()
                platform.requests.append({"path": url.path, "person": person,
                                          "partner_key": self.headers.get("X-Partner-Key")})
                if parts and parts[0] in ("api", "codeload"):
                    return self._github(parts)
                if not parts or parts[0] != "accounts" or len(parts) < 2:
                    return self._send(404, {"error": "not found"})
                if not person:
                    return self._send(401, {"error": "sign in"})
                account = platform.accounts.get(parts[1])
                if not account or self.headers.get("X-Partner-Key") != PARTNER_KEY:
                    return self._send(403, {"error": "no access"})
                if len(parts) == 2:
                    return self._send(200, {"budget": account.budget})
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                days = [d for d in account.days if query.get("from", "") <= d["date"] <= query.get("to", "9999")]
                return self._send(200, {"days": days})

        self.servers = [ThreadingHTTPServer(("127.0.0.1", 0), Handler)]
        if certificates:
            # One certificate for the whole test run: Python keeps the HTTPS trust it loaded first.
            self.certificate, key = certificates / "platform.pem", certificates / "platform.key"
            if not self.certificate.exists():
                subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj",
                                "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1", "-keyout", str(key),
                                "-out", str(self.certificate)], check=True, capture_output=True)
            secure = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(self.certificate, key)
            secure.socket = context.wrap_socket(secure.socket, server_side=True)
            self.servers.append(secure)
            self.secure_url = f"https://127.0.0.1:{secure.server_address[1]}"
        for server in self.servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.servers[0].server_address[1]}"

    def stop(self) -> None:
        for server in self.servers:
            server.shutdown()
            server.server_close()
