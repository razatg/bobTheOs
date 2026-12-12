"""Submit a plugin folder from a conversation (Plugin Builder's `bob_plugin_submit` tool).

The folder Bob wrote in the workspace goes through exactly the path of an Admin upload (clean, check,
install, test), then becomes a **personal** plugin: usable in its author's chats in this client only, with
no network and no secrets, until the Admin makes it available to the client. A version that fails is
discarded, and the problems come back in plain words so Bob can fix them first.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import zipfile
from pathlib import Path

from kernel.catalog.builtin import builtin_packages
from kernel.catalog.check import looks_secret
from kernel.catalog.deps import allowed_libraries, unapproved_libraries
from kernel.catalog.registry import LifecycleError, PackageRegistry
from kernel.catalog.upload import UploadError
from kernel.runtime.run import default_sandbox

SKIPPED = {"__pycache__", ".venv", ".git", ".DS_Store", "node_modules"}
APP_PACKAGES = Path(__file__).resolve().parents[2] / "packages"


class SqliteStore:
    """The registry's store over Bob's metadata database, for a tool process."""

    def __init__(self, path: str):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row

    def one(self, sql: str, args: tuple = ()):
        return self.db.execute(sql, args).fetchone()

    def all(self, sql: str, args: tuple = ()):
        return self.db.execute(sql, args).fetchall()

    def run(self, sql: str, args: tuple = ()):
        cursor = self.db.execute(sql, args)
        self.db.commit()
        return cursor


def submit_folder(folder: str, environment: dict[str, str] | None = None, source: str = "",
                  review: str = "") -> dict[str, object]:
    """`source`: where the folder came from when it was fetched (a GitHub repository and commit). `review`: Bob's
    summary for the Admin of what the plugin does and reaches."""
    env = environment if environment is not None else dict(os.environ)
    db, shared = env.get("BOB_METADATA_DB", ""), env.get("BOB_SHARED_STATE_ROOT", "")
    user, client = env.get("BOB_SCHEDULE_USER_ID", ""), env.get("BOB_CLIENT_INSTANCE_ID", "")
    if not (db and shared and user and client):
        return _problems(["plugins can be submitted only from a hosted conversation"])
    path = _workspace_folder(folder, env)
    if not path:
        return _problems([f"{folder} is not a folder in this conversation's workspace"])
    if not (path / "package.yaml").is_file():
        return _problems(["not a Bob plugin: the folder has no package.yaml at its top. Bob takes plugins as they "
                          "are and does not make them: its author adds package.yaml in the repository "
                          "(docs/plugin-sop-user.md, contract/template)"])
    store = SqliteStore(db)
    registry = PackageRegistry(store, Path(shared) / "packages", sandbox=default_sandbox())
    owner = store.one("SELECT email_or_identifier FROM users WHERE id=?", (user,))
    try:
        return _submit(registry, path, user, client, owner[0] if owner else user, origin=source, review=review)
    finally:
        store.db.close()


def _submit(registry: PackageRegistry, source: Path, user: str, client: str, owner: str,
            origin: str = "", review: str = "") -> dict[str, object]:
    with tempfile.TemporaryDirectory() as tmp:
        archive = _zip(source, Path(tmp) / "plugin.zip")
        try:
            record = registry.upload(archive, source.name, uploaded_by=user, owner=owner)
        except (UploadError, LifecycleError, ValueError) as exc:
            return _problems([str(exc)])
    if origin:
        registry.set_source(record.id, origin)
    if review and not looks_secret(review):
        registry.set_review(record.id, review)
    refused = _refusal(registry, record)
    if refused:
        registry.discard(record.id)
        return _problems(refused)
    waiting = unapproved_libraries(registry.libraries(record), allowed_libraries(registry.approved_libraries()))
    if waiting:
        return _awaiting_libraries(registry, record, user, client, waiting)
    try:
        record = registry.test(record.id)
    except LifecycleError as exc:
        registry.discard(record.id)
        return _problems([str(exc)])
    if record.status != "tested":
        failed = [f"{r['command']} failed: {str(r.get('error') or r.get('output') or '')[-400:]}"
                  for r in record.test.get("results", []) if r.get("exit_code") != 0]
        registry.discard(record.id)
        return _problems(failed or ["the test did not pass"])
    record = registry.make_personal(record.id, user, client)
    return {"submitted": True, "name": record.name, "version": record.version, "questions": record.questions,
            "note": ("It is ready in this user's own chats (start a new chat to use it). Only they can use it, with no "
                     "internet or keys, until their Admin makes it available to the client. Tell them that plainly, "
                     "suggest one of its questions to try, and do not mention folders or versions.")}


def _refusal(registry: PackageRegistry, record) -> list[str]:
    """Problems that stop a submission before its test: a built-in's name, or errors in the checks."""
    if record.name in {package.manifest().name for package in builtin_packages(APP_PACKAGES)}:
        return [f"'{record.name}' is the name of a plugin that ships with Bob; choose another name"]
    return [finding.message for finding in registry.findings(record) if finding.level == "error"]


def _awaiting_libraries(registry: PackageRegistry, record, user: str, client: str, waiting: list[str]
                        ) -> dict[str, object]:
    """It needs libraries Bob does not have yet: it waits for the Admin, who approves them, runs its check and
    approves the plugin, rather than being turned away before the Admin has seen it."""
    registry.assign(record.id, user, client)
    return {"submitted": True, "name": record.name, "waiting_for_admin": waiting,
            "note": (f"It is with their Admin: it needs {', '.join(waiting)}, which Bob does not have yet. The Admin "
                     "approves the library, runs its check and approves the plugin (Admin → Plugins → "
                     f"{record.name} lists what is left). Tell the user that plainly; it is not usable yet.")}


def _problems(problems: list[str]) -> dict[str, object]:
    return {"submitted": False, "problems": problems,
            "note": "Nothing was submitted. Fix these in the folder, then submit again; explain them plainly only "
                    "if you need the user's help."}


def _workspace_folder(folder: str, env: dict[str, str]) -> Path | None:
    exploration, state = env.get("BOB_EXPLORATION_DIR", ""), env.get("BOB_STATE_ROOT", "")
    roots = [Path(value).resolve() for value in (str(Path(exploration).parent) if exploration else "", state) if value]
    for root in roots:
        path = (root / folder).resolve()
        if path.is_dir() and any(path.is_relative_to(r) for r in roots) and "wiki" not in path.relative_to(
                next(r for r in roots if path.is_relative_to(r))).parts[:1]:
            return path
    return None


def _zip(source: Path, archive: Path) -> Path:
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(source.rglob("*")):
            relative = path.relative_to(source)
            if path.is_file() and not path.is_symlink() and not SKIPPED & set(relative.parts):
                bundle.write(path, f"{source.name}/{relative.as_posix()}")
    return archive
