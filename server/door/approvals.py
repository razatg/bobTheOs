"""Approving a change from outside Bob. In a chat in Bob the person's own message is the approval; through the
door Bob cannot see their messages, so the approval comes from Bob itself: asked in their app (MCP elicitation,
where the app supports it) or on an approval page in Bob. Either way it is for the exact proposal (its plan and
approval hash), by the person whose connection asks, and it is used once.
"""

from __future__ import annotations

import json
from pathlib import Path

from kernel.runtime.make_live import MakeLiveError, read_plan
from server.door import store as door

APPROVAL_SECONDS = 24 * 3600
SHOWN_CHANGES = 20


def key(arguments: dict) -> tuple[str, str, str, str]:
    return tuple(str(arguments.get(name) or "") for name in ("plugin", "command", "plan", "approval_hash"))


def take_approved(store, found, arguments: dict) -> bool:
    """An approval given on Bob's page for exactly this, not used yet: used now."""
    plugin, command, plan, approval_hash = key(arguments)
    row = store.one("SELECT id FROM door_approvals WHERE user_id=? AND client_instance_id=? AND plugin=? AND command=? "
                    "AND plan=? AND approval_hash=? AND status='approved' AND decided_at>?",
                    (found.user_id, found.client_instance_id, plugin, command, plan, approval_hash,
                     door.now() - APPROVAL_SECONDS))
    if not row:
        return False
    return bool(store.run("UPDATE door_approvals SET status='used' WHERE id=? AND status='approved'", (row["id"],)).rowcount)


def ask(store, found, arguments: dict, summary: str) -> str:
    """An approval to give on Bob's page: its id (the same one again while it waits)."""
    plugin, command, plan, approval_hash = key(arguments)
    row = store.one("SELECT id FROM door_approvals WHERE user_id=? AND client_instance_id=? AND plugin=? AND command=? "
                    "AND plan=? AND approval_hash=? AND status='waiting'",
                    (found.user_id, found.client_instance_id, plugin, command, plan, approval_hash))
    if row:
        return row["id"]
    approval = door.new_secret()
    store.run("INSERT INTO door_approvals VALUES (?,?,?,?,?,?,?,?,?,?,?)",
              (approval, found.user_id, found.client_instance_id, plugin, command, plan, approval_hash, summary,
               "waiting", door.now(), None))
    return approval


def decide(store, approval: str, user_id: str, approve: bool) -> dict | None:
    row = store.one("SELECT * FROM door_approvals WHERE id=? AND user_id=? AND status='waiting'", (approval, user_id))
    if not row:
        return None
    store.run("UPDATE door_approvals SET status=?, decided_at=? WHERE id=?",
              ("approved" if approve else "declined", door.now(), approval))
    return dict(row)


def waiting(store, approval: str, user_id: str) -> dict | None:
    row = store.one("SELECT * FROM door_approvals WHERE id=? AND user_id=?", (approval, user_id))
    return dict(row) if row else None


def summary(found, arguments: dict) -> str:
    """The changes the proposal makes, as its plan lists them, for the person to approve."""
    plugin, command, plan, _ = key(arguments)
    changes = _changes(found.workspace, plan)
    lines = [f"{plugin} · {command} · {len(changes)} change{'s' if len(changes) != 1 else ''}"]
    lines += [f"- {json.dumps(change, sort_keys=True, default=str)}" for change in changes[:SHOWN_CHANGES]]
    if len(changes) > SHOWN_CHANGES:
        lines.append(f"- and {len(changes) - SHOWN_CHANGES} more (all in {plan})")
    return "\n".join(lines)


def _changes(workspace: Path, plan: str) -> list:
    # Not resolved: a plan in the wiki is reached through the workspace's wiki link, as make_live reads it.
    target = workspace / plan
    if not plan or Path(plan).is_absolute() or ".." in Path(plan).parts or not target.is_file():
        return []
    try:
        changes = read_plan(target).get("changes")
    except MakeLiveError:
        return []
    return changes if isinstance(changes, list) else []
