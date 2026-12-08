"""The ledger: threads of typed posts.

Every post in a thread is a message; some carry a type, worked out from what Bob actually ran in
the turn (never from wording), and references to their evidence:

  finding   an analysis that saved or published evidence (an artifact, a recorded decision)
  proposal  a change drafted for approval
  approval  the user's message that led to a change being applied
  receipt   the result of applying a change
  review    a later check of whether a recorded change did what it predicted

Typed posts are shown, beyond the thread's owner, to every user of the client who may open the
post's resource; plain messages stay private to the thread.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

KINDS = ("message", "finding", "proposal", "approval", "receipt", "review")
PRECEDENCE = ("receipt", "review", "proposal", "finding")
# Bob's own commands and tools; packages add theirs (see each package's `ledger.py`).
KERNEL_KINDS = {"decision record": "finding", "decision review": "review",
                "bob_record_decision": "finding", "bob_publish_result": "finding",
                "bob_apply": "receipt", "bob_make_live": "receipt"}
COLUMNS = {
    "messages": (("kind", "TEXT NOT NULL DEFAULT 'message'"), ("refs_json", "TEXT NOT NULL DEFAULT '[]'"),
                 ("resource_id", "TEXT")),
    "conversations": (("kind", "TEXT NOT NULL DEFAULT 'chat'"), ("task_id", "TEXT")),
}
ARTIFACT = re.compile(r"\[\[artifact:([^|\]]+)(?:\|[^\]]*)?\]\]")
THREAD_IDLE_HOURS = 24


@dataclass(frozen=True)
class Post:
    kind: str
    refs: list[str]


def classify(commands: Iterable[str], text: str, command_kinds: Mapping[str, str]) -> Post:
    """The type of an assistant post, from the commands and tools Bob ran in that turn."""
    kinds = {command_kinds.get(command) or KERNEL_KINDS.get(command) for command in commands}
    refs = sorted(set(ARTIFACT.findall(text or "")))
    if refs:
        kinds.add("finding")
    kind = next((k for k in PRECEDENCE if k in kinds), "message")
    return Post(kind, refs)


def thread_title(text: str, limit: int = 60) -> str:
    """A thread's title from its first message: the first line, without a leading /command."""
    line = next((part.strip() for part in str(text).splitlines() if part.strip()), "")
    line = re.sub(r"^/\S+\s*", "", line) or line
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def entries(db_path: str | Path, user_id: str, client_instance_id: str, *, kinds: Iterable[str] = PRECEDENCE + ("approval",),
            since: str = "", limit: int = 50) -> list[dict[str, object]]:
    """Typed posts the user may see in this client, newest first, read-only."""
    wanted = [kind for kind in kinds if kind in KINDS and kind != "message"]
    if not wanted:
        return []
    with closing(sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        user = db.execute("SELECT role FROM users WHERE id=?", (user_id,)).fetchone()
        if not user:
            return []
        visible = "1" if user["role"] == "admin" else (
            "(c.user_id=:user OR EXISTS (SELECT 1 FROM resource_grants g WHERE g.user_id=:user "
            "AND g.resource_id=m.resource_id))")
        rows = _query(db, visible, wanted, user_id, client_instance_id, since, limit)
    return [{"kind": row["kind"], "at": row["created_at"], "thread": row["title"], "thread_id": row["conversation_id"],
             "resource": row["resource_name"], "refs": json.loads(row["refs_json"] or "[]"),
             "summary": _summary(row["content"])} for row in rows]


def _query(db: sqlite3.Connection, visible: str, kinds: list[str], user_id: str, client: str, since: str,
           limit: int) -> list[sqlite3.Row]:
    params = {"user": user_id, "client": client, "since": since, "limit": limit}
    params.update({f"k{i}": kind for i, kind in enumerate(kinds)})
    placeholders = ",".join(f":k{i}" for i in range(len(kinds)))
    return db.execute(
        f"""SELECT m.id, m.kind, m.content, m.refs_json, m.created_at, m.conversation_id, c.title,
                   r.name AS resource_name
            FROM messages m JOIN conversations c ON c.id=m.conversation_id
            LEFT JOIN resources r ON r.id=m.resource_id
            WHERE c.client_instance_id=:client AND m.kind IN ({placeholders}) AND m.created_at>=:since AND {visible}
            ORDER BY m.created_at DESC LIMIT :limit""", params).fetchall()


def _summary(content: str, limit: int = 280) -> str:
    text = " ".join(ARTIFACT.sub("", str(content or "")).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"
