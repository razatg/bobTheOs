"""What `./bob run` adds around a plugin command in a conversation.

Before the command: every option value that names a file in this conversation (its workspace, its state
folder or the client wiki) is copied into the run, read-only, and the option is pointed at the copy. A
handoff file (kernel.handoff) brings every file it lists. The plugin's secrets for this client are
written to a file only this run can read. The resource's own id (BOB_RESOURCE_ID, e.g. an ad account) and its
settings, defaults filled in (BOB_SETTINGS, JSON; kernel.catalog.settings), come with it.

A plugin that signs each user in (`sign_in: per-user`) gets this user's sign-in in a file only this run can
read (BOB_SIGN_IN_FILE); Bob's shell never holds it. A run that makes a proposal live
(kernel.runtime.make_live) gets the approved proposal and the files it lists, read-only (BOB_PROPOSAL_FILE).

After the command: a `result.json` the command left in BOB_RESULT_DIR is saved to Bob's memory by the
kernel, with where it came from (kernel.memory.provenance.run_provenance); the plugin never writes the wiki.
"""

from __future__ import annotations

import json
import os
import shutil
import uuid
from dataclasses import dataclass, field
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
            resource_info: dict | None = None, proposal: tuple[dict, list[tuple[str, Path]]] | None = None
            ) -> Handover:
    """`personal`: a plugin only its author uses, not yet shared: it runs without its keys and network even
    when it declares them (it falls back to the files it is given) until the Admin makes it available.
    `proposal`: an approved plan and the files it lists (as written in it, and where they are)."""
    env = environment if environment is not None else dict(os.environ)
    run_id = uuid.uuid4().hex[:12]
    staged = resource.root / "handed" / run_id
    result_dir = resource.root / "results" / run_id
    result_dir.mkdir(parents=True)
    roots = _conversation_roots(env)
    handed: list[dict] = []
    new_args = [_stage_option(item, staged, roots, handed, manifest) for item in args]
    values = {} if personal else _secret_values(manifest, env)
    secrets, secret_dir, variables = _hand_secrets(manifest, values, env, run_id)
    variables += _resource_variables(resource_info or {})
    sign_in = None if personal else _hand_sign_in(manifest, env, run_id)
    handed_plan = _hand_proposal(*proposal, staged) if proposal else None
    extras = RunExtras(staged=staged if staged.exists() else None, secrets_file=secrets, result_dir=result_dir,
                       network=bool(manifest.network) and not personal, variables=variables, secret_dir=secret_dir,
                       sign_in_file=sign_in, proposal_file=handed_plan)
    cleanup = [path for path in (staged, secrets, secret_dir, sign_in) if path]
    return Handover(new_args, extras, handed, cleanup)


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


def _hand_sign_in(manifest: PackageManifest, env: dict[str, str], run_id: str) -> Path | None:
    """This user's own sign-in for a plugin that signs each user in, in a file only this run can read."""
    if manifest.sign_in != "per-user":
        return None
    source = env.get(ENV_SIGN_INS, "")
    try:
        values = json.loads(Path(source).read_text()).get(manifest.name) if source else None
    except (OSError, ValueError, AttributeError):
        values = None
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
    """The file `value` names, when it is in this conversation (its workspace, state or the client wiki)."""
    return _conversation_file(value, _conversation_roots(environment))


def _resource_variables(info: dict) -> tuple[tuple[str, str], ...]:
    """The resource's own id and settings, for plugins that read them (a plugin without either gets neither)."""
    found = []
    if info.get("external_id"):
        found.append(("BOB_RESOURCE_ID", str(info["external_id"])))
    if info.get("settings"):
        found.append(("BOB_SETTINGS", json.dumps(info["settings"], sort_keys=True)))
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
    return [root.resolve() for root in roots if root.exists()]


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
