"""What `./bob run` adds around a plugin command in a conversation.

Before the command: every option value that names a file in this conversation (its workspace, its state
folder or the client wiki) is copied into the run, read-only, and the option is pointed at the copy. A
handoff file (kernel.handoff) brings every file it lists. The plugin's secrets for this client are
written to a file only this run can read. The resource's name (BOB_RESOURCE_NAME), own id (BOB_RESOURCE_ID, e.g. an ad account), its
settings and the client's, defaults filled in (BOB_SETTINGS, JSON; kernel.catalog.settings), and its goals
(BOB_GOALS, JSON) come with it.

A plugin that signs each user in (its manifest's `sign_in`; kernel.identity.sign_in) gets this user's sign-in in a file only this run can
read (BOB_SIGN_IN_FILE); Bob's shell never holds it. A run that makes a proposal live
(kernel.runtime.make_live) gets the approved proposal and the files it lists, read-only (BOB_PROPOSAL_FILE).

After the command: a `result.json` the command left in BOB_RESULT_DIR (a page, or a proposal with its changes) is
saved to Bob's memory by the kernel, with where it came from (kernel.memory.provenance.run_provenance). That is
the only way a plugin's work reaches the wiki: no plugin reads or writes wiki files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from kernel import handoff
from kernel.catalog.manifest import PackageManifest
from kernel.runtime.run import ResourcePaths, RunExtras

RESULT_FILE = "result.json"
ENV_CONNECTIONS = "BOB_CONNECTIONS_FILE"   # {plugin: {secret name: value}}, in the job's secret folder
ENV_SIGN_INS = "BOB_SIGN_INS_FILE"         # {plugin: {name: value}}: this user's own sign-ins, same folder


class HandoverError(ValueError):
    """A file or secret the run cannot be given."""


@dataclass
class Handover:
    args: list[str]
    extras: RunExtras
    handed: list[dict] = field(default_factory=list)   # source of each handoff file given to the run
    cleanup: list[Path] = field(default_factory=list)

    def close(self) -> None:
        for path in self.cleanup:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                path.unlink(missing_ok=True)


def prepare(manifest: PackageManifest, resource: ResourcePaths, args: list[str],
            environment: dict[str, str] | None = None, *, personal: bool = False,
            resource_info: dict | None = None, proposal: tuple[dict, list[tuple[str, Path]]] | None = None,
            calls_out: bool = True) -> Handover:
    """`personal`: a plugin only its author uses, not yet shared: it runs without its keys and network even
    when it declares them (it falls back to the files it is given) until the Admin makes it available.
    `calls_out`: False for a command that works offline (PackageManifest.calls_out): it runs without network.
    `proposal`: an approved plan and the files it lists (as written in it, and where they are)."""
    env = environment if environment is not None else dict(os.environ)
    run_id = uuid.uuid4().hex[:12]
    staged = resource.root / "handed" / run_id
    result_dir = resource.root / "results" / run_id
    result_dir.mkdir(parents=True)
    roots = [root for root in _conversation_roots(env) if root != resource.data.resolve()]   # its own files: as named
    handed: list[dict] = []
    new_args = [_stage_option(item, staged, roots, handed, manifest) for item in args]
    values = {} if personal else _secret_values(manifest, env)
    secrets, secret_dir, variables = _hand_secrets(manifest, values, env, run_id)
    variables += _resource_variables(resource_info or {})
    sign_in = None if personal else _hand_sign_in(manifest, env, run_id, required=proposal is not None)
    handed_plan = _hand_proposal(*proposal, staged) if proposal else None
    extras = RunExtras(staged=staged if staged.exists() else None, secrets_file=secrets, result_dir=result_dir,
                       network=bool(manifest.network) and calls_out and not personal, variables=variables, secret_dir=secret_dir,
                       sign_in_file=sign_in, proposal_file=handed_plan)
    cleanup = [path for path in (staged, secrets, secret_dir, sign_in) if path]
    return Handover(new_args, extras, handed, cleanup)


SIGN_IN_REQUIRED = re.compile(r"(?m)^BOB_ERROR_CODE=SIGN_IN_REQUIRED\s*$")


def note_sign_in_needed(manifest: PackageManifest, handover: Handover, stderr: str, env: dict[str, str]) -> bool:
    """A run of a plugin that signs people in said it needs this person's sign-in (BOB_ERROR_CODE=
    SIGN_IN_REQUIRED). Bob ends the turn with where to sign in (a `sign_in_required` event on the job); and when
    the run had their sign-in, the service refused it, so they are asked to sign in again. True when noted."""
    if manifest.sign_in is None or not SIGN_IN_REQUIRED.search(stderr or ""):
        return False
    db, user, client, job = (env.get(key, "") for key in ("BOB_METADATA_DB", "BOB_SCHEDULE_USER_ID",
                                                          "BOB_CLIENT_INSTANCE_ID", "BOB_HOST_JOB_ID"))
    if not (db and client):
        return False
    from datetime import datetime, timezone

    from kernel.catalog.submit import SqliteStore
    from kernel.identity import sign_in

    store = SqliteStore(db)
    try:
        if handover.extras.sign_in_file and user:
            sign_in.ask_again(store, user, client, manifest.name, "the service refused the sign-in")
        if job:
            number = store.one("SELECT COALESCE(MAX(event_id),0)+1 n FROM job_events WHERE job_id=?", (job,))["n"]
            store.run("INSERT INTO job_events VALUES (?,?,?,?,?)", (job, number, "sign_in_required",
                      json.dumps({"plugin": manifest.name}), datetime.now(timezone.utc).isoformat()))
    finally:
        store.db.close()
    return True


def result(handover: Handover) -> dict | None:
    """The command's result.json, if it left one."""
    if not handover.extras.result_dir:
        return None
    path = handover.extras.result_dir / RESULT_FILE
    if not path.is_file():
        return None
    try:
        value = json.loads(path.read_text())
    except ValueError as exc:
        raise HandoverError(f"{RESULT_FILE} is not valid JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise HandoverError(f"{RESULT_FILE} must be an object")
    return value


def _hand_sign_in(manifest: PackageManifest, env: dict[str, str], run_id: str, required: bool) -> Path | None:
    """This user's own sign-in for a plugin that signs each user in, in a file only this run can read. Without
    one (not signed in, or run from the shell, which never holds sign-ins) a run goes ahead without it and the
    plugin says so when it needs it; making a proposal live (`required`) stops instead."""
    if manifest.sign_in is None:
        return None
    source = env.get(ENV_SIGN_INS, "")
    try:
        values = json.loads(Path(source).read_text()).get(manifest.name) if source else None
    except (OSError, ValueError, AttributeError):
        values = None
    if (not isinstance(values, dict) or not values) and not required:
        return None
    if not isinstance(values, dict) or not values:
        raise HandoverError(f"{manifest.name} needs your own sign-in, and you are not signed in for this client: "
                            f"sign in to {manifest.name} in Bob first")
    path = Path(source).parent / f"{manifest.name}-sign-in-{run_id}.json"
    path.write_text(json.dumps(values))
    path.chmod(0o600)
    return path


def _hand_proposal(plan: dict, files: list[tuple[str, Path]], staged: Path) -> Path:
    """The approved plan, with `files` mapping each file it lists (as written) to its read-only copy."""
    folder = staged / "proposal"
    folder.mkdir(parents=True)
    copies = {}
    for index, (written, path) in enumerate(files):
        target = folder / f"{index}-{path.name}"
        shutil.copyfile(path, target)
        copies[written] = str(target)
    handed = folder / "plan.json"
    handed.write_text(json.dumps(dict(plan, files=copies), default=str))
    return handed


def conversation_file(value: str, environment: dict[str, str]) -> Path | None:
    """The file `value` names, when it is in this conversation (its workspace, state, the client wiki, or the data
    of a resource in it)."""
    return _conversation_file(value, _conversation_roots(environment))


def _resource_variables(info: dict) -> tuple[tuple[str, str], ...]:
    """The resource's name, own id, Bob's id for it (BOB_RESOURCE_KEY: what a handed-over file's `source.resource`
    names), settings and goals, for plugins that read them (a plugin without one gets none)."""
    found = [("BOB_RESOURCE_NAME", str(info["name"]))] if info.get("name") else []
    if info.get("id"):
        found.append(("BOB_RESOURCE_KEY", str(info["id"])))
    if info.get("external_id"):
        found.append(("BOB_RESOURCE_ID", str(info["external_id"])))
    if info.get("settings"):
        found.append(("BOB_SETTINGS", json.dumps(info["settings"], sort_keys=True)))
    if info.get("goals"):
        found.append(("BOB_GOALS", json.dumps(info["goals"], sort_keys=True)))
    return tuple(found)


def _conversation_roots(env: dict[str, str]) -> list[Path]:
    exploration, state = env.get("BOB_EXPLORATION_DIR", ""), env.get("BOB_STATE_ROOT", "")
    shared, client = env.get("BOB_SHARED_STATE_ROOT", ""), env.get("BOB_CLIENT_INSTANCE_ID", "")
    roots = [Path.cwd()]
    if exploration:
        roots.append(Path(exploration).parent)
    if state:
        roots.append(Path(state))
    if shared and client:
        roots.append(Path(shared) / "clients" / client / "wiki")
    roots += _data_folders(env)
    return [root.resolve() for root in roots if root.exists()]


def _data_folders(env: dict[str, str]) -> list[Path]:
    """The data folders of the resources in this conversation, so one plugin's files can be handed to another."""
    try:
        packages = json.loads(Path(env.get("BOB_PACKAGES_FILE") or "/nonexistent").read_text())
    except (OSError, ValueError):
        return []
    return [Path(folder) / "data" for package in packages.values() for folder in (package.get("resources") or {}).values()]


def _stage_option(item: str, staged: Path, roots: list[Path], handed: list[dict], manifest: PackageManifest) -> str:
    prefix, value = (item.split("=", 1)[0] + "=", item.split("=", 1)[1]) if item.startswith("--") and "=" in item \
        else ("", item)
    path = _conversation_file(value, roots)
    if not path:
        return item
    target = staged / uuid.uuid4().hex[:8]
    kind = handoff.kind_of(path)
    if kind:
        if kind not in manifest.accepts:
            raise HandoverError(f"{manifest.name} does not take {kind} files")
        handed.append(handoff.source(_stage_handoff(path, target)))
    else:
        target.mkdir(parents=True)
        shutil.copyfile(path, target / path.name)
    return prefix + str(target / path.name)


def _conversation_file(value: str, roots: list[Path]) -> Path | None:
    if not value or value.startswith("-") or len(value) > 4096:
        return None
    try:
        path = Path(value).expanduser()
        path = (Path.cwd() / path) if not path.is_absolute() else path
        real = path.resolve()
        if not real.is_file():   # raises for text no file could be named, e.g. JSON over 255 characters
            return None
    except (OSError, ValueError):
        return None
    inside = any(real.is_relative_to(root) or path.absolute().is_relative_to(root) for root in roots)
    return real if inside else None


def _stage_handoff(path: Path, target: Path) -> dict:
    try:
        doc = handoff.read(path)
    except handoff.HandoffError as exc:
        raise HandoverError(str(exc)) from exc
    target.mkdir(parents=True)
    shutil.copyfile(path, target / path.name)
    for name in handoff.files(doc):
        source = (path.parent / name)
        if not source.is_file() or not source.resolve().is_relative_to(path.parent.resolve()):
            raise HandoverError(f"{path.name} lists {name}, which is not beside it")
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target / name)
    return doc


def _secret_values(manifest: PackageManifest, env: dict[str, str]) -> dict[str, str]:
    """This client's values for the plugin's keys and settings, as the Admin entered them; all are needed."""
    if not manifest.secrets:
        return {}
    connections = env.get(ENV_CONNECTIONS, "")
    try:
        values = json.loads(Path(connections).read_text()).get(manifest.name) if connections else None
    except (OSError, ValueError):
        values = None
    if not isinstance(values, dict) or not all(values.get(name) for name in manifest.secrets):
        missing = ", ".join(label for name, label in manifest.secrets.items() if not (values or {}).get(name))
        raise HandoverError(f"{manifest.name} is not connected for this client (missing: {missing}); ask the Admin "
                            "to enter it on the plugin's CONNECTION form")
    return {name: str(values[name]) for name in manifest.secrets}


def _hand_secrets(manifest: PackageManifest, values: dict[str, str], env: dict[str, str], run_id: str
                  ) -> tuple[Path | None, Path | None, tuple[tuple[str, str], ...]]:
    """Give the run its keys: as variables under the names its code reads (a key file's variable holds the path
    of a file only this run can read), and all of them in BOB_SECRETS_FILE as JSON."""
    if not values:
        return None, None, ()
    folder = Path(env[ENV_CONNECTIONS]).parent
    secrets = folder / f"{manifest.name}-{run_id}.json"
    secrets.write_text(json.dumps(values))
    secrets.chmod(0o600)
    files = [name for name in values if name in manifest.secret_files]
    secret_dir = folder / f"{manifest.name}-{run_id}" if files else None
    variables = {name: value for name, value in values.items() if name not in files}
    if secret_dir:
        secret_dir.mkdir(mode=0o700)
        for name in files:
            path = secret_dir / name
            path.write_text(values[name])
            path.chmod(0o600)
            variables[name] = str(path)
    return secrets, secret_dir, tuple(sorted(variables.items()))
