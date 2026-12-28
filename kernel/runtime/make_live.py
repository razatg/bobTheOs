"""Making an approved proposal live: one path for every plugin that changes things.

A proposal is a plan with a `changes` list, saved by the kernel when a plugin command proposes one
(kernel.memory.store.save_result). The user approves its
exact content, fixed by `plan_hash`; the receipts Bob writes back after applying are left out of that hash.

Bob's kernel, not the plugin, does everything that touches Bob's own state:
  before   the command is one of the plugin's `*-apply` commands; the plan is the approved one, not yet live,
           with no earlier change of unknown outcome and its decision linked when it needs one; the user may
           change the resource right now; the approval goes on the decision record.
  run      the plugin's apply command in its sandbox, with the plan and the files it lists (`files`) read-only
           (BOB_PROPOSAL_FILE), the user's sign-in and the plugin's network.
  after    the receipts the run left in result.json go into the plan (`apply_results`) and on the decision.

The plugin's side of the contract: write result.json before sending anything, and again after each change,
as {"receipts": [every change's receipt, earlier attempts' included], "complete": bool, "summary": "..."}.
A receipt's `status` is one of SETTLED; a change being sent is "pending". A run that stops with a change
pending, or reports a status Bob doesn't know, leaves that change "unknown", and nothing is sent again until
someone checks the platform. Without a result.json Bob takes it that nothing was sent.
"""

from __future__ import annotations

import datetime as dt
import fcntl
import hashlib
import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import yaml

from kernel.catalog.manifest import matching_commands

RECEIPT_KEYS = frozenset({"approved_hash", "applied", "applied_at", "applied_by", "apply_results"})
LIVE = frozenset({"ok", "replaced", "paused", "applied"})                       # the change is live
SETTLED = LIVE | {"error", "failed", "held", "not_sent", "skipped"}            # outcomes known for certain
SHOWN = 50                       # receipts told to the agent at most; all of them are in the plan
WRITE = "read_write"


class MakeLiveError(ValueError):
    """The proposal cannot be made live as asked; nothing was sent."""


@dataclass(frozen=True)
class Request:
    plugin: str
    command: str          # the plugin's apply command, e.g. bid-budget-apply
    plan: str             # the proposal's path in the conversation
    approval_hash: str    # plan_hash of the exact proposal the user approved
    resource: str = ""    # which of the plugin's resources; default: the only one, else the chat's focus


def plan_hash(plan: dict) -> str:
    """Only proposal content is approved; mutable execution receipts aren't."""
    payload = {key: value for key, value in plan.items() if key not in RECEIPT_KEYS}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, allow_nan=False,
                                     separators=(",", ":")).encode()).hexdigest()


def makes_changes(commands: dict[str, str], command: str, args: list[str]) -> bool:
    """Whether a run would make changes live: one of the plugin's `*-apply` commands, by name or as its code is
    written. Those run only through make_live, which checks the user's READ & WRITE access and the exact approved
    proposal; any other way of running them is refused."""
    return any(name.endswith("-apply") for name in matching_commands(commands, command, args))


def check_command(commands: dict[str, str], plugin: str, command: str) -> None:
    if command.endswith("-apply") and command in commands:
        return
    known = ", ".join(sorted(name for name in commands if name.endswith("-apply"))) or "none"
    raise MakeLiveError(f"'{command}' is not a command of {plugin} that makes changes live (those are: {known})")


def check_plan(plan: dict, approval_hash: str) -> None:
    """The exact approved proposal, not live yet, with nothing of unknown outcome and its decision linked."""
    changes = plan.get("changes")
    if not isinstance(changes, list) or not changes:
        raise MakeLiveError("the proposal has no changes")
    if not approval_hash or approval_hash != plan_hash(plan):
        raise MakeLiveError("this is not the proposal the user approved (it changed, or was never approved): "
                            "show the user the exact changes and ask again")
    if plan.get("applied"):
        raise MakeLiveError("the proposal is already live; nothing is sent again")
    if any(not isinstance(item, dict) or item.get("status") not in SETTLED for item in plan.get("apply_results") or []):
        raise MakeLiveError("an earlier attempt left a change with an unknown outcome: check the platform and "
                            "reconcile the proposal before trying again")


def check_permission(env: dict[str, str], plugin: str, external_id: str) -> None:
    """The user may change this resource now: the live grant in hosted Bob, so a revoked grant counts at once."""
    if env.get("BOB_DISABLE_WRITES", "").strip().lower() in {"1", "true", "yes"}:
        raise MakeLiveError("changes are switched off in this environment")
    db, user, client = (env.get(key, "").strip() for key in
                        ("BOB_METADATA_DB", "BOB_SCHEDULE_USER_ID", "BOB_CLIENT_INSTANCE_ID"))
    if db and user and client:
        from kernel.identity.resources import AccessError, current_permission
        try:
            permission = current_permission(db, user, client, plugin, external_id)
        except AccessError as exc:
            raise MakeLiveError(f"this change cannot be made: {exc}") from None
    else:
        permission = env.get("BOB_ACCOUNT_PERMISSION", "read").strip().lower()
    if permission != WRITE:
        raise MakeLiveError("you have READ access to this resource; READ & WRITE is needed to make changes live")


def settle(plan: dict, found: dict, exit_code: int, command: str, now: str) -> dict:
    """The plan with the run's receipts. It is live only when the run finished, says it is complete and every
    receipt is live; a change left pending or with an unknown status is `unknown`."""
    reported = found.get("receipts")
    receipts = [_receipt(item) for item in reported] if isinstance(reported, list) else []
    if not receipts:
        receipts = [{"status": "unknown", "error": "the run reported no receipts"}]
    live = exit_code == 0 and found.get("complete") is True and all(r["status"] in LIVE for r in receipts)
    return dict(plan, apply_results=receipts, applied=live, applied_at=now, applied_by=command)


def _receipt(item: object) -> dict:
    if not isinstance(item, dict):
        return {"status": "unknown", "error": "an unreadable receipt"}
    if item.get("status") in SETTLED:
        return dict(item)
    return dict(item, status="unknown", error=item.get("error") or "the run stopped before this change's outcome "
                "was known")


def read_plan(path: Path) -> dict:
    try:
        plan = yaml.safe_load(path.read_text())
    except (OSError, yaml.YAMLError) as exc:
        raise MakeLiveError(f"the proposal could not be read: {exc}") from None
    if not isinstance(plan, dict):
        raise MakeLiveError("the proposal must be a set of fields with a changes list")
    return plan


def write_plan(path: Path, plan: dict) -> None:
    text = json.dumps(plan, indent=2, default=str) + "\n" if path.suffix == ".json" else \
        yaml.safe_dump(plan, sort_keys=False, allow_unicode=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(text)
    os.replace(temp, path)


def make_live(request: Request, env: dict[str, str]) -> dict[str, object]:
    """Check, run the plugin's apply command and record its receipts. MakeLiveError when nothing was sent."""
    from kernel.runtime import handover

    target = _target(request, env)
    seen = handover.conversation_file(request.plan, env)
    if not seen:
        raise MakeLiveError(f"{request.plan} is not a file in this conversation")
    plan_path, view = _real_file(seen, env)
    if not os.access(plan_path, os.W_OK):     # the receipts must be recordable before anything is sent
        raise MakeLiveError(f"{request.plan} cannot be updated, so a change made from it could not be recorded")
    with _one_at_a_time(target.resource.root / "locks", plan_path):
        plan = read_plan(plan_path)
        check_plan(plan, request.approval_hash)
        check_permission(env, target.manifest.name, target.external_id)
        files = _listed_files(plan, plan_path, env)
        _on_decisions(env, target.external_id, plan_path, "human",
                     {"response": "approved", "plan_hash": request.approval_hash, "at": _now()})
        found, code, output, error = _run(target, request.command, plan, files, env)
        now = _now()
        settled = settle(plan, found, code, request.command, now)
        write_plan(plan_path, settled)
        from kernel.memory.store import note_outcome
        from kernel.memory.wiki import show_in_view

        page = note_outcome(plan_path, settled)
        if view:   # the conversation's copy shows the page and its receipts, or the plan when it has no page
            show_in_view(view[0], view[1], str(page.relative_to(view[1])) if page else view[2])
        _on_decisions(env, target.external_id, plan_path, "execution",
                      {"executed_at": now, "plan": str(plan_path), "results": settled["apply_results"],
                       "complete": settled["applied"]})
    return {"live": settled["applied"], "plan": str(plan_path), **for_agent(settled["apply_results"]),
            "summary": str(found.get("summary") or ""),
            "output": output[-8000:], "error": error[-4000:]}


def for_agent(receipts: list[dict]) -> dict[str, object]:
    """What the agent is told of the receipts: how many of each status, and the receipts themselves when there
    are few, else only those not live, up to SHOWN. Every receipt is in the plan; a run of thousands of changes
    would otherwise fill the agent's turn with receipts it does not need to report."""
    counts: dict[str, int] = {}
    for receipt in receipts:
        counts[receipt["status"]] = counts.get(receipt["status"], 0) + 1
    shown = receipts if len(receipts) <= SHOWN else [r for r in receipts if r["status"] not in LIVE][:SHOWN]
    told = {"counts": counts, "receipts": shown}
    if len(shown) < len(receipts):
        told["not_shown"] = (f"{len(receipts) - len(shown)} of {len(receipts)} receipts, live ones first; every "
                             "receipt is in the plan's apply_results")
    return told


def _real_file(path: Path, env: dict[str, str]) -> tuple[Path, tuple[Path, Path, str] | None]:
    """The file a proposal really is. One the agent sees in the conversation's wiki is a read-only copy of the
    client wiki's (kernel.memory.wiki.build_view): its receipts go to the client wiki, and the copy is refreshed."""
    state, shared, client = (env.get(key, "") for key in ("BOB_STATE_ROOT", "BOB_SHARED_STATE_ROOT",
                                                          "BOB_CLIENT_INSTANCE_ID"))
    if not (state and shared and client):
        return path, None
    view = (Path(state) / "wiki").resolve()
    try:
        relative = path.resolve().relative_to(view)
    except ValueError:
        return path, None
    from kernel.memory.wiki import client_wiki
    wiki = client_wiki(Path(shared), client).resolve()
    real = wiki / relative
    return (real, (view, wiki, str(relative))) if real.is_file() else (path, None)


@dataclass(frozen=True)
class _Target:
    manifest: object
    package: dict
    resource: object
    resource_info: dict
    external_id: str


def _target(request: Request, env: dict[str, str]) -> _Target:
    """The plugin and resource in this conversation, and its apply command."""
    from kernel.catalog.manifest import ManifestError, load_manifest_text
    from kernel.runtime import cli
    from kernel.runtime.run import ResourcePaths, RunError

    package = (cli.packages_in_conversation(env) or {}).get(request.plugin)
    if not package:
        raise MakeLiveError(f"{request.plugin} is not in this conversation")
    if package.get("personal"):
        raise MakeLiveError(f"{request.plugin} is not yet approved for this client, so it cannot make changes")
    try:
        manifest = load_manifest_text(cli.manifest_path(package).read_text())
    except (OSError, ManifestError) as exc:
        raise MakeLiveError(f"{request.plugin} cannot be loaded: {exc}") from None
    check_command(manifest.commands, manifest.name, request.command)
    resources = package.get("resources") or {}
    try:
        name = cli.pick_resource(request.plugin, package, request.resource or None)
    except RunError as exc:
        raise MakeLiveError(str(exc)) from None
    info = (package.get("resource_info") or {}).get(name) or {}
    external_id = str(info.get("external_id") or "").replace("-", "")
    if not external_id:
        raise MakeLiveError(f"{name} has no id on its platform, so Bob cannot check your permission on it")
    return _Target(manifest, package, ResourcePaths(Path(resources[name])), info, external_id)


def _listed_files(plan: dict, plan_path: Path, env: dict[str, str]) -> list[tuple[str, Path]]:
    """The files the proposal hands to the run (images to upload, a source manifest): saved beside it, or elsewhere
    in this conversation."""
    from kernel.runtime import handover

    listed = plan.get("files") or []
    if not isinstance(listed, list):
        raise MakeLiveError("the proposal's files must be a list of paths")
    found = []
    for written in map(str, listed):
        beside = (plan_path.parent / written).resolve()
        path = beside if beside.is_relative_to(plan_path.parent.resolve()) and beside.is_file() \
            else handover.conversation_file(written, env)
        if not path:
            raise MakeLiveError(f"the proposal lists {written}, which is not a file in this conversation")
        found.append((written, path))
    return found


def _run(target: _Target, command: str, plan: dict, files: list[tuple[str, Path]],
         env: dict[str, str]) -> tuple[dict, int, str, str]:
    from kernel.runtime import cli, handover
    from kernel.runtime.run import RunError, default_sandbox, run_command

    try:
        handed = handover.prepare(target.manifest, target.resource, [], env, resource_info=target.resource_info,
                                  proposal=(plan, files))
    except handover.HandoverError as exc:
        raise MakeLiveError(str(exc)) from None
    try:
        result = run_command(target.manifest, cli.package_dir(target.package), target.resource, command, [],
                             python=target.package.get("python") or sys.executable, sandbox=default_sandbox(),
                             extras=handed.extras)
        handover.note_sign_in_needed(target.manifest, handed, result.stderr, env)
        found = _reported(handed)
    except RunError as exc:
        raise MakeLiveError(str(exc)) from None
    finally:
        handed.close()
    if found is None:
        raise MakeLiveError(f"the run stopped before sending anything (exit {result.exit_code}): "
                            f"{(result.stderr or result.stdout)[-3000:]}")
    return found, result.exit_code, result.stdout, result.stderr


def _reported(handed) -> dict | None:
    from kernel.runtime import handover

    try:
        return handover.result(handed)
    except handover.HandoverError as exc:
        return {"receipts": [{"status": "unknown", "error": f"the run's report was unreadable: {exc}"}]}


def _on_decisions(env: dict[str, str], account: str, plan_path: Path, field: str, value: dict) -> None:
    """The decisions recorded about this proposal (their `proposal`) learn it was approved and what happened."""
    from kernel.memory.decisions.records import about, update

    root = Path(env.get("BOB_STATE_ROOT") or ".")
    for decision in about(root, account, plan_path):
        update(root, account, decision, field, value)


@contextmanager
def _one_at_a_time(folder: Path, plan_path: Path) -> Iterator[None]:
    """Two calls never make the same proposal live at once."""
    folder.mkdir(parents=True, exist_ok=True)
    lock = folder / (hashlib.sha256(str(plan_path).encode()).hexdigest()[:16] + ".lock")
    with lock.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise MakeLiveError("this proposal is already being made live") from None
        yield


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
