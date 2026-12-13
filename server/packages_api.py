"""Admin routes. Global: the package catalog (upload → tested → live) and Bob-wide settings.
Per client: which packages the client uses, their resources and data, and access grants."""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict

from kernel.catalog.builtin import BuiltinPackage, builtin_packages
from kernel.catalog.check import check_package, has_errors
from kernel.catalog.deps import allowed_libraries, unapproved_libraries
from kernel.catalog.manifest import ManifestError, python_requirements
from kernel.catalog.settings import SettingsError, check_values, effective, merged
from kernel.catalog.registry import LifecycleError, PackageRecord, PackageRegistry, copy_input
from kernel.catalog.upload import UploadError
from kernel.identity import resources as res
from kernel.identity.connections import connection, save_connection
from server.package_chat import plugin_manifests
from kernel.memory.wiki import slug as wiki_slug
from kernel.runtime.run import default_sandbox

router = APIRouter()
MAX_UPLOAD_BYTES = 300 * 1024 * 1024


class ManifestIn(BaseModel):
    manifest_yaml: str
    questions: list[str] = []


class ResourceIn(BaseModel):
    package_name: str
    name: str
    external_id: str = ""    # the resource's own id where it has one (an ad account id); else from its name


class ResourceSettingsIn(BaseModel):
    settings: dict[str, object]


class ResourceUpdateIn(BaseModel):
    name: str | None = None
    is_active: bool | None = None
    external_id: str | None = None   # correct the resource's own id; its wiki folder and decisions move with it


class GoalsIn(BaseModel):
    """What the client wants from one resource (an ad account): the same shape for every plugin. Bob's decision
    review and a plugin's checks read it (BOB_GOALS)."""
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


EXTERNAL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class SettingsIn(BaseModel):
    base_url: str


class GrantIn(BaseModel):
    user_id: str
    permission: str = "read"


def state_root() -> Path:
    from server import app as gateway

    return gateway.STATE_ROOT


def registry(request: Request) -> PackageRegistry:
    return PackageRegistry(request.app.state.store, state_root() / "packages", sandbox=default_sandbox())


async def admin_only(request: Request):
    from server.auth import csrf

    user = await csrf(request)
    if user["role"] != "admin":
        raise HTTPException(403, "admin required")
    return user


async def admin_for(request: Request, client_id: str):
    user = await admin_only(request)
    if not request.app.state.store.one("SELECT id FROM client_instances WHERE id=?", (client_id,)):
        raise HTTPException(404, "client not found")
    return user


def builtins() -> list[BuiltinPackage]:
    from server import app as gateway

    return builtin_packages(gateway.ROOT / "packages")


async def _receive(request: Request) -> Path:
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=".upload")
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "upload is larger than 300 MB")
            handle.write(chunk)
    except BaseException:
        handle.close()
        Path(handle.name).unlink(missing_ok=True)
        raise
    handle.close()
    if size == 0:
        Path(handle.name).unlink(missing_ok=True)
        raise HTTPException(400, "the upload is empty")
    return Path(handle.name)


def package_payload(reg: PackageRegistry, record: PackageRecord) -> dict[str, object]:
    findings = reg.findings(record)
    try:
        manifest = record.manifest()
        summary = {"use_when": manifest.use_when, "inputs": [asdict(i) for i in manifest.inputs],
                   "commands": manifest.commands, "python": list(reg.libraries(record)),
                    "sign_in": manifest.sign_in is not None}
    except ManifestError:
        summary = None
    sample = reg.sample_resource(record.id)
    sample_inputs = sorted(p.name for p in sample.inputs.iterdir() if p.is_dir()) if sample.inputs.exists() else []
    return {
        "id": record.id, "name": record.name, "version": record.version, "status": record.status,
        "manifest_yaml": record.manifest_yaml, "summary": summary, "files": record.files, "notes": record.notes,
        "questions": record.questions, "test": record.test, "environment": record.environment,
        "findings": [asdict(f) for f in findings],
        "can_test": not has_errors(findings) and record.status not in ("live", "personal"),
        "sample_inputs": sample_inputs, "personal": _personal(reg, record),
        "source": record.files.get("source", ""), "setup": setup_needed(reg, record),
        "review": record.files.get("review", ""),
        "changes": reg.changes(record.id) if record.status != "live" else None,
    }


def setup_needed(reg: PackageRegistry, record: PackageRecord) -> list[dict[str, object]]:
    """The Admin's to-do list for a plugin, in the order to do it, each saying where."""
    try:
        manifest = record.manifest()
    except ManifestError:
        return [{"label": "Fix package.yaml (see CHECKS)", "done": False, "hint": ""}]
    live = record.status == "live"
    steps = []
    try:
        libraries = reg.libraries(record)
    except ManifestError:
        return [{"label": "Fix pyproject.toml (see CHECKS)", "done": False, "hint": ""}]
    waiting = unapproved_libraries(libraries, allowed_libraries(reg.approved_libraries()))
    if waiting or record.status == "draft" and libraries:
        steps.append({"label": f"Approve {', '.join(waiting or libraries)} under APPROVED LIBRARIES at the "
                               "bottom of this page", "done": not waiting,
                      "hint": "Libraries Bob does not have yet. Approve only ones you expect."})
    steps.append(_reach_step(manifest, live))
    steps.append({"label": "Run its check: RUN TEST below", "done": bool(record.test.get("passed")) or live,
                  "hint": "After any change above. If it fails, the result below says why; ask the builder."})
    steps.append({"label": "Approve it: APPROVE FOR CLIENT below" if record.personal_client_id else "Approve it: GO LIVE below",
                  "done": live, "hint": "Then it is switched on for the client it was made for."
                  if record.personal_client_id else "Then switch it on for a client on that client's PLUGINS tab."})
    if manifest.secrets:
        steps.append(_keys_step(reg, manifest, record.name))
    return steps


def _reach_step(manifest, live: bool) -> dict[str, object]:
    if manifest.network:
        return {"label": f"Check the sites it connects to: {', '.join(manifest.network)}", "done": True,
                "hint": "Listed under network: in PACKAGE.YAML. Change them there if they are not what you expect."}
    if not manifest.secrets:
        return {"label": "It has no internet", "done": True, "hint": "Add network: in PACKAGE.YAML if it needs any."}
    return {"label": "Add the site it connects to under network: in PACKAGE.YAML, then SAVE", "done": live,
            "hint": "It needs a key or URL but lists no site, so its runs would have no internet. Add the host "
                    "name from the URL, e.g. network: [db.example.com]; the database administrator can tell you."}


def _keys_step(reg: PackageRegistry, manifest, name: str) -> dict[str, object]:
    wanted = "; ".join(label + (f" (get it from: {manifest.secret_help[key]})" if key in manifest.secret_help else "")
                       for key, label in manifest.secrets.items())
    return {"label": f"Paste its keys for each client: Clients → the client → PLUGINS → {name} → CONNECTION",
            "done": _connected_everywhere(reg, manifest),
            "hint": f"{wanted}. PACKAGE.YAML only names them; the values go there, after approving."}


def _connected_everywhere(reg: PackageRegistry, manifest) -> bool:
    clients = [row[0] for row in reg.store.all("SELECT client_instance_id FROM client_packages WHERE package_name=?",
                                               (manifest.name,))]
    return bool(clients) and all(set(manifest.secrets) <= set(connection(reg.store, client, manifest.name).secrets)
                                 for client in clients)


def _personal(reg: PackageRegistry, record: PackageRecord) -> dict[str, str] | None:
    """Who built a personal plugin, for which client, and what it uses, in one plain line for the Admin."""
    if record.status == "live" or not record.personal_client_id:
        return None
    author = reg.store.one("SELECT email_or_identifier FROM users WHERE id=?", (record.personal_user_id,))
    client = reg.store.one("SELECT display_name FROM client_instances WHERE id=?", (record.personal_client_id,))
    try:
        manifest = record.manifest()
        libraries = reg.libraries(record)
        uses = [f"uses {', '.join(libraries)}" if libraries else "",
                f"calls {', '.join(manifest.network)}" if manifest.network else "",
                f"needs {', '.join(manifest.secrets.values())}" if manifest.secrets else ""]
        line = " · ".join([manifest.use_when, *[item for item in uses if item]])
    except ManifestError:
        line = ""
    return {"author": author[0] if author else "", "client_id": record.personal_client_id,
            "client": client[0] if client else "", "summary": line}


def _lifecycle(call):
    try:
        return call()
    except (LifecycleError, ManifestError, UploadError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


def cli_commands() -> set[str]:
    import argparse

    from lib.bob.cli import build_parser

    actions = [a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction)]
    return set(actions[0].choices) if actions else set()


def builtin_payload(package: BuiltinPackage) -> dict[str, object]:
    """A package that ships with Bob: engineered and reviewed, always live, not edited here."""
    manifest = package.manifest()
    findings = check_package(package.folder, manifest, uploaded=False, cli_commands=cli_commands())
    notes = ["Ships with Bob's code; engineered and reviewed, so it is not edited here."]
    if manifest.connection:
        notes.append(f"Connection: {manifest.connection}. Each client's setup is on its client page.")
    if manifest.proposals:
        notes.append("Can change things after explicit approval: " + ", ".join(manifest.proposals) + ".")
    return {
        "id": f"builtin:{manifest.name}", "name": manifest.name, "version": manifest.version, "status": "live",
        "origin": "built-in", "manifest_yaml": package.manifest_yaml,
        "summary": {"use_when": manifest.use_when, "inputs": [asdict(i) for i in manifest.inputs],
                    "commands": manifest.commands, "python": list(python_requirements(manifest, package.folder)),
                    "sign_in": manifest.sign_in is not None},
        "files": {"kept": [], "ignored": [], "inputs": []}, "notes": notes, "questions": package.questions,
        "test": {}, "environment": {}, "findings": [asdict(f) for f in findings], "can_test": False,
        "sample_inputs": [],
    }


# ------------------------------------------------------------------ global catalog

def labelled(store, items: list[dict]) -> list[dict]:
    """Each plugin's shown name (`label`): the Admin's RENAME, else its id."""
    labels = res.plugin_labels(store)
    return [{**item, "label": labels.get(item["name"], item["name"])} for item in items]


@router.get("/api/admin/packages")
async def list_packages(request: Request):
    await admin_only(request)
    reg = registry(request)
    return labelled(reg.store, [builtin_payload(p) for p in builtins()] + [package_payload(reg, record) for record in reg.list()])


class LabelIn(BaseModel):
    label: str = ""


@router.put("/api/admin/plugins/{name}/label")
async def rename_plugin(name: str, body: LabelIn, request: Request):
    """Rename a plugin for people (its id stays). An empty name goes back to the id."""
    user = await admin_only(request)
    reg = registry(request)
    names = {p.manifest().name for p in builtins()} | {record.name for record in reg.list()}
    if name not in names:
        raise HTTPException(404, "plugin not found")
    label = " ".join(body.label.split())
    if len(label) > 40:
        raise HTTPException(400, "Keep the name to 40 characters")
    taken = {other: shown for other, shown in res.plugin_labels(reg.store).items() if other != name}
    if label and label.casefold() in {n.casefold() for n in names - {name}} | {s.casefold() for s in taken.values()}:
        raise HTTPException(400, f"Another plugin is already called {label}")
    res.set_plugin_label(reg.store, name, "" if label == name else label, user["id"])
    return {"name": name, "label": label or name}


@router.post("/api/admin/packages")
async def upload_package(request: Request):
    user = await admin_only(request)
    filename = request.query_params.get("filename", "package.zip")
    archive = await _receive(request)
    reg = registry(request)
    try:
        record = await run_in_threadpool(lambda: _lifecycle(lambda: reg.upload(
            archive, Path(filename).stem, user["id"], user["email_or_identifier"])))
    finally:
        archive.unlink(missing_ok=True)
    return package_payload(reg, record)


@router.get("/api/admin/packages/{package_id}")
async def get_package(package_id: str, request: Request):
    await admin_only(request)
    reg = registry(request)
    return labelled(reg.store, [package_payload(reg, _lifecycle(lambda: reg.get(package_id)))])[0]


@router.put("/api/admin/packages/{package_id}")
async def save_package(package_id: str, body: ManifestIn, request: Request):
    await admin_only(request)
    reg = registry(request)
    return package_payload(reg, _lifecycle(lambda: reg.save_manifest(package_id, body.manifest_yaml, body.questions)))


@router.post("/api/admin/packages/{package_id}/sample-inputs/{name}")
async def upload_sample_input(package_id: str, name: str, request: Request):
    await admin_only(request)
    reg = registry(request)
    source = await _receive(request)
    try:
        record = _lifecycle(lambda: reg.set_sample_input(package_id, name, source, request.query_params.get("filename", name)))
    finally:
        source.unlink(missing_ok=True)
    return package_payload(reg, record)


@router.post("/api/admin/packages/{package_id}/test")
async def test_package(package_id: str, request: Request):
    await admin_only(request)
    reg = registry(request)
    record = await run_in_threadpool(lambda: _lifecycle(lambda: reg.test(package_id)))
    return package_payload(reg, record)


@router.post("/api/admin/packages/{package_id}/publish")
async def publish_package(package_id: str, request: Request):
    await admin_only(request)
    reg = registry(request)
    name = _lifecycle(lambda: reg.get(package_id)).name
    if name in {p.manifest().name for p in builtins()}:
        raise HTTPException(400, f"'{name}' is the name of a plugin that ships with Bob; rename it in package.yaml")
    return package_payload(reg, _lifecycle(lambda: reg.publish(package_id)))


@router.post("/api/admin/packages/{package_id}/share")
async def share_package(package_id: str, request: Request):
    """Make a personal plugin available to its author's client: it goes live and is switched on there."""
    user = await admin_only(request)
    reg = registry(request)
    record = _lifecycle(lambda: reg.get(package_id))
    if record.status not in ("personal", "tested") or not record.personal_client_id:
        raise HTTPException(400, "approve it once its check has passed (RUN TEST)")
    if record.name in {p.manifest().name for p in builtins()}:
        raise HTTPException(400, f"'{record.name}' is the name of a plugin that ships with Bob; rename it")
    live = _lifecycle(lambda: reg.publish(package_id))
    res.enable_package(request.app.state.store, record.personal_client_id, record.name, user["id"])
    return package_payload(reg, live)


@router.get("/api/admin/packages/{package_id}/delete")
async def delete_preview(package_id: str, request: Request):
    """What deleting this plugin removes, for the Admin to confirm."""
    await admin_only(request)
    return _footprint(request, _deletable(request, package_id))


@router.delete("/api/admin/packages/{package_id}")
async def delete_package(package_id: str, request: Request):
    """Delete a plugin everywhere: its copies, client switches, keys, resources and their files, ticked users.
    Wiki pages it made stay: they are the client's memory."""
    await admin_only(request)
    name = _deletable(request, package_id)
    store, root = request.app.state.store, state_root()
    gone = _footprint(request, name)
    for row in store.all("SELECT secrets_json FROM connections WHERE package_name=?", (name,)):
        for ref in json.loads(row[0] or "{}").values():
            request.app.state.secrets.delete(str(ref))
    store.run("DELETE FROM connections WHERE package_name=?", (name,))
    folders = [res.resource_paths(root, resource).root for resource in res.forget_plugin(store, name)]
    folders += [*root.glob(f"plugins/*/{name}"), *root.glob(f"plugins/*/personal/*/{name}")]
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
    registry(request).delete_name(name)
    return {"deleted": name, **gone}


@router.get("/api/admin/packages/{package_id}/export")
async def export_package(package_id: str, request: Request):
    """Download a plugin as a zip: its folder, current package.yaml and sample data, never its keys."""
    await admin_only(request)
    if package_id.startswith("builtin:"):
        raise HTTPException(400, "plugins that ship with Bob are in Bob's code; they are not exported here")
    reg = registry(request)
    record = _lifecycle(lambda: reg.get(package_id))
    data = await run_in_threadpool(reg.export, package_id)
    return Response(data, media_type="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{record.name}.zip"'})


def _deletable(request: Request, package_id: str) -> str:
    name = _lifecycle(lambda: registry(request).get(package_id)).name
    if name in {p.manifest().name for p in builtins()}:
        raise HTTPException(400, f"'{name}' ships with Bob and cannot be deleted; switch it off per client instead")
    return name


def _footprint(request: Request, name: str) -> dict[str, object]:
    store = request.app.state.store
    found = res.plugin_footprint(store, name)
    clients = {row[0]: row[1] for row in store.all("SELECT id, display_name FROM client_instances")}
    keys = store.all("SELECT client_instance_id FROM connections WHERE package_name=? AND secrets_json<>'{}'", (name,))
    return {"name": name,
            "copies": len(store.all("SELECT id FROM packages WHERE name=?", (name,))),
            "clients": sorted(clients.get(c, c) for c in found["clients"]),
            "resources": sorted(f"{r.name} ({clients.get(r.client_instance_id, r.client_instance_id)})"
                                for r in found["resources"]),
            "connected_clients": len(keys), "ticked_users": len(found["users"])}


class LibrariesIn(BaseModel):
    approved: list[str]


@router.get("/api/admin/libraries")
async def get_libraries(request: Request):
    """Libraries plugins may install: Bob's list and the Admin's approvals (Bob's own are always allowed)."""
    from kernel.catalog.deps import allowed_libraries

    await admin_only(request)
    approved = sorted(registry(request).approved_libraries())
    return {"listed": sorted(allowed_libraries() - set(approved)), "approved": approved}


@router.put("/api/admin/libraries")
async def put_libraries(body: LibrariesIn, request: Request):
    from kernel.identity.connections import save_platform_setting

    await admin_only(request)
    names = sorted({name.strip().lower() for name in body.approved if name.strip()})
    if any(not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", name) for name in names):
        raise HTTPException(400, "library names are letters, digits, dots, dashes and underscores")
    save_platform_setting(request.app.state.store, "approved_libraries", ",".join(names))
    return await get_libraries(request)


@router.get("/api/admin/settings")
async def get_settings(request: Request):
    from kernel.identity.connections import base_url

    await admin_only(request)
    return {"base_url": base_url(request.app.state.store)}


@router.put("/api/admin/settings")
async def put_settings(body: SettingsIn, request: Request):
    from kernel.identity.connections import base_url, save_platform_setting

    await admin_only(request)
    value = body.base_url.strip().rstrip("/")
    if not value.startswith(("http://", "https://")):
        raise HTTPException(400, "base URL must start with http:// or https://")
    save_platform_setting(request.app.state.store, "base_url", value)
    return {"base_url": base_url(request.app.state.store)}


# ------------------------------------------------------------------ per client

class EnabledIn(BaseModel):
    enabled: bool


def resource_payload(store, resource: res.Resource) -> dict[str, object]:
    paths = res.resource_paths(state_root(), resource)
    inputs = {p.name: sorted(f.name for f in p.iterdir() if f.is_file())
              for p in sorted(paths.inputs.iterdir()) if p.is_dir()} if paths.inputs.exists() else {}
    manifest = plugin_manifests(store, state_root()).get(resource.package_name)
    specs = manifest.resource_settings if manifest else ()
    return {"id": resource.id, "name": resource.name, "external_id": resource.external_id,
            "package_name": resource.package_name, "is_active": resource.is_active, "goals": resource.goals,
            "grants": res.grants_for(store, resource), "inputs": inputs,
            "settings": effective(specs, resource.settings), "set_settings": sorted(k for k in resource.settings
                                                                                   if any(s.name == k for s in specs))}


def live_catalog(request: Request) -> list[dict[str, object]]:
    """Every package a client can see: built-in ones and the newest version of each upload (live first)."""
    items = []
    for package in builtins():
        manifest = package.manifest()
        items.append({"name": manifest.name, "version": manifest.version, "origin": "built-in", "status": "live",
                      "use_when": manifest.use_when, "inputs": [], "secrets": manifest.secrets,
                      "secret_help": manifest.secret_help, "needs_resources": manifest.resources,
                      "resource_settings": _setting_specs(manifest),
                      "client_settings": _setting_specs(manifest, "client_settings"), "resource_id": manifest.resource_id})
    seen: set[str] = set()
    records = registry(request).list()
    for record in sorted(records, key=lambda r: (r.name, r.status != "live", -r.version)):
        if record.name in seen:
            continue
        seen.add(record.name)
        try:
            manifest = record.manifest()
            use_when, inputs, secrets = manifest.use_when, [asdict(i) for i in manifest.inputs], manifest.secrets
            needs, help_text, settings = manifest.resources, manifest.secret_help, _setting_specs(manifest)
            shared, resource_id = _setting_specs(manifest, "client_settings"), manifest.resource_id
        except ManifestError:
            use_when, inputs, secrets, needs, help_text, settings, shared, resource_id = "", [], {}, True, {}, [], [], {}
        items.append({"name": record.name, "version": record.version, "origin": "uploaded", "status": record.status,
                      "use_when": use_when, "inputs": inputs, "secrets": secrets, "secret_help": help_text,
                      "needs_resources": needs, "resource_settings": settings, "client_settings": shared,
                      "resource_id": resource_id})
    return items


def _setting_specs(manifest, key: str = "resource_settings") -> list[dict[str, object]]:
    """What the Admin may set per resource (or per client), for the client's PLUGINS tab to draw its form from."""
    return [{"name": spec.name, **spec.to_dict()} for spec in getattr(manifest, key)]


@router.get("/api/admin/clients/{client_id}/packages")
async def client_packages(client_id: str, request: Request):
    """Packages this client can use, whether each is switched on, and the client's resources for it."""
    await admin_for(request, client_id)
    store = request.app.state.store
    enabled = res.enabled_packages(store, client_id)
    resources = res.list_resources(store, client_id)
    return [{**item, "enabled": item["name"] in enabled,
             "connected": sorted(connection(store, client_id, item["name"]).secrets) if item.get("secrets") else [],
             **_client_values(store, client_id, item),
             "resources": [resource_payload(store, r) for r in resources if r.package_name == item["name"]]}
            for item in labelled(store, live_catalog(request))]


def _client_values(store, client_id: str, item: dict) -> dict[str, object]:
    """The client's values for the plugin's client settings, defaults filled in, and which ones the Admin set."""
    manifest = plugin_manifests(store, state_root()).get(item["name"])
    specs = manifest.client_settings if manifest else ()
    if not specs:
        return {}
    stored = connection(store, client_id, item["name"]).settings
    return {"client_values": effective(specs, stored), "client_set": sorted(s.name for s in specs if s.name in stored)}


class PluginUserIn(BaseModel):
    allowed: bool


@router.put("/api/admin/clients/{client_id}/packages/{name}/users/{user_id}")
async def set_plugin_user(client_id: str, name: str, user_id: str, body: PluginUserIn, request: Request):
    """Give one person a plugin that the Admin hands out person by person (package.yaml `access: chosen`)."""
    admin = await admin_for(request, client_id)
    store = request.app.state.store
    manifest = plugin_manifests(store, state_root()).get(name)
    if not manifest or manifest.access != "chosen":
        raise HTTPException(404, f"plugin '{name}' is not given to people one by one")
    if not store.one("SELECT 1 FROM client_memberships WHERE client_instance_id=? AND user_id=?", (client_id, user_id)):
        raise HTTPException(404, "user is not in this client")
    res.set_plugin_user(store, client_id, name, user_id, body.allowed, admin["id"])
    return {"name": name, "users": sorted(res.plugin_users(store, client_id, name))}


class ConnectionIn(BaseModel):
    secrets: dict[str, str]


@router.put("/api/admin/clients/{client_id}/packages/{name}/connection")
async def set_client_connection(client_id: str, name: str, body: ConnectionIn, request: Request):
    """The client's secrets for an uploaded plugin (package.yaml `secrets`); blank keeps the saved one."""
    await admin_for(request, client_id)
    store = request.app.state.store
    manifest = plugin_manifests(store, state_root()).get(name)
    declared = manifest.secrets if manifest else {}
    if not declared:
        raise HTTPException(404, f"plugin '{name}' has no connection to set")
    refs = dict(connection(store, client_id, name).secrets)
    for key, value in body.secrets.items():
        if key not in declared:
            raise HTTPException(400, f"{name} has no secret called {key}")
        if value.strip():
            refs[key] = request.app.state.secrets.put(value.strip())
    missing = [declared[key] for key in declared if key not in refs]
    if missing:
        raise HTTPException(400, f"enter: {', '.join(missing)}")
    save_connection(store, client_id, name, connection(store, client_id, name).settings, refs)
    return {"name": name, "connected": sorted(refs)}


@router.put("/api/admin/clients/{client_id}/packages/{name}/settings")
async def set_client_settings(client_id: str, name: str, body: ResourceSettingsIn, request: Request):
    """The plugin's settings for this whole client (package.yaml `client_settings`); a blank value goes back to the
    default. Every run of the plugin in this client gets them from the next one on."""
    await admin_for(request, client_id)
    store = request.app.state.store
    manifest = plugin_manifests(store, state_root()).get(name)
    if not manifest or not manifest.client_settings:
        raise HTTPException(404, f"{name} has no client settings")
    try:
        cleaned = check_values(manifest.client_settings, body.settings)
    except SettingsError as exc:
        raise HTTPException(400, str(exc)) from exc
    saved = connection(store, client_id, name)
    save_connection(store, client_id, name, merged(saved.settings, cleaned), saved.secrets)
    return {"name": name, **_client_values(store, client_id, {"name": name})}


@router.put("/api/admin/clients/{client_id}/packages/{name}/enabled")
async def set_client_package(client_id: str, name: str, body: EnabledIn, request: Request):
    user = await admin_for(request, client_id)
    store = request.app.state.store
    if name not in {item["name"] for item in live_catalog(request) if item["status"] == "live"}:
        raise HTTPException(404, f"plugin '{name}' is not live")
    if body.enabled:
        res.enable_package(store, client_id, name, user["id"])
    else:
        res.disable_package(store, client_id, name)
    return {"name": name, "enabled": body.enabled}


@router.post("/api/admin/clients/{client_id}/resources")
async def create_client_resource(client_id: str, body: ResourceIn, request: Request):
    user = await admin_for(request, client_id)
    store = request.app.state.store
    reg = registry(request)
    package = reg.live(body.package_name)
    manifest = plugin_manifests(store, state_root()).get(body.package_name)
    if not package and not manifest:
        raise HTTPException(400, f"plugin '{body.package_name}' is not live")
    if manifest and not manifest.resources:
        raise HTTPException(400, f"{body.package_name} needs no resources: everyone in the client can use it once it is on")
    if body.package_name not in res.enabled_packages(store, client_id):
        raise HTTPException(409, f"switch {body.package_name} on for this client first")
    # The slug is the resource's folder in the client wiki; it stays put if the resource is renamed.
    external = _checked_external_id(body.external_id, manifest)
    resource = _lifecycle(lambda: res.create_resource(store, client_id, body.package_name, body.name, user["id"],
                                                      external_id=external or wiki_slug(body.name)))
    paths = res.resource_paths(state_root(), resource)
    sample = reg.sample_resource(package.id) if package else None
    if sample and sample.inputs.exists():
        shutil.copytree(sample.inputs, paths.inputs, dirs_exist_ok=True)
    return resource_payload(store, resource)


def _checked_external_id(value: str, manifest) -> str:
    """A resource's own id as the Admin typed it, checked like the plugin declares it (package.yaml `resource_id`)."""
    external = value.strip()
    if external and not EXTERNAL_ID.match(external):
        raise HTTPException(400, "the id may use letters, digits, dot, dash and underscore (up to 64), e.g. 123456789")
    declared = manifest.resource_id if manifest else {}
    if declared and not re.fullmatch(declared["pattern"], external):
        raise HTTPException(400, f"enter the {declared['label']}")
    return external


@router.post("/api/admin/clients/{client_id}/resources/{resource_id}/inputs/{name}")
async def upload_resource_input(client_id: str, resource_id: str, name: str, request: Request):
    await admin_for(request, client_id)
    store = request.app.state.store
    resource = _resource(store, client_id, resource_id)
    package = registry(request).live(resource.package_name)
    if not package or name not in package.manifest().input_names:
        raise HTTPException(400, f"'{name}' is not an input of plugin {resource.package_name}")
    source = await _receive(request)
    try:
        copy_input(res.resource_paths(state_root(), resource), name, source, request.query_params.get("filename", name))
    finally:
        source.unlink(missing_ok=True)
    return resource_payload(store, resource)


@router.put("/api/admin/clients/{client_id}/resources/{resource_id}/settings")
async def set_resource_settings(client_id: str, resource_id: str, body: ResourceSettingsIn, request: Request):
    """The resource's settings, as its plugin declares them (package.yaml `resource_settings`); a blank value
    goes back to the default. Its runs get them from the next run on."""
    await admin_for(request, client_id)
    store = request.app.state.store
    resource = _resource(store, client_id, resource_id)
    manifest = plugin_manifests(store, state_root()).get(resource.package_name)
    if not manifest or not manifest.resource_settings:
        raise HTTPException(404, f"{resource.package_name} has no settings")
    try:
        cleaned = check_values(manifest.resource_settings, body.settings)
    except SettingsError as exc:
        raise HTTPException(400, str(exc)) from exc
    updated = res.update_resource(store, resource, settings=merged(resource.settings, cleaned))
    return resource_payload(store, updated)


@router.patch("/api/admin/clients/{client_id}/resources/{resource_id}")
async def update_client_resource(client_id: str, resource_id: str, body: ResourceUpdateIn, request: Request):
    """Rename a resource (its wiki folder stays put), switch it off (its chats can no longer open it), or correct
    its own id (its wiki folder and decisions move to the new id)."""
    await admin_for(request, client_id)
    store = request.app.state.store
    resource = _resource(store, client_id, resource_id)
    name = body.name.strip() if body.name is not None else None
    if name == "":
        raise HTTPException(400, "a resource needs a name")
    updated = _lifecycle(lambda: res.update_resource(store, resource, name=name, is_active=body.is_active))
    if body.external_id is not None and body.external_id.strip() != updated.external_id:
        manifest = plugin_manifests(store, state_root()).get(resource.package_name)
        external = _checked_external_id(body.external_id, manifest) or wiki_slug(updated.name)
        updated = _lifecycle(lambda: res.change_external_id(store, state_root(), updated, external))
    return resource_payload(store, updated)


@router.delete("/api/admin/clients/{client_id}/resources/{resource_id}")
async def delete_client_resource(client_id: str, resource_id: str, request: Request):
    """Remove a resource: its settings, goals and access go; its chats lose it; its wiki and data are kept."""
    await admin_for(request, client_id)
    store = request.app.state.store
    resource = _resource(store, client_id, resource_id)
    res.delete_resource(store, resource)
    return {"deleted": resource.id, "name": resource.name}


@router.put("/api/admin/clients/{client_id}/resources/{resource_id}/goals")
async def set_resource_goals(client_id: str, resource_id: str, body: GoalsIn, request: Request):
    """What the client wants from this resource. Fields left out keep what was saved."""
    from datetime import datetime

    await admin_for(request, client_id)
    store = request.app.state.store
    resource = _resource(store, client_id, resource_id)
    numbers = (*body.targets.values(), *body.budget_envelope.values(),
               *(v for v in body.usual_approach.values() if v is not None))
    if any(value < 0 for value in numbers):
        raise HTTPException(400, "targets, budget and usual approach values must be zero or more")
    if body.review_date:
        try:
            datetime.strptime(body.review_date, "%Y-%m-%d")
        except ValueError as exc:
            raise HTTPException(400, "review date must be YYYY-MM-DD") from exc
    goals = {**resource.goals, **body.model_dump(include=body.model_fields_set)}
    updated = res.update_resource(store, resource, goals=goals)
    return resource_payload(store, updated)


@router.post("/api/admin/clients/{client_id}/resources/{resource_id}/grants")
async def grant_resource(client_id: str, resource_id: str, body: GrantIn, request: Request):
    admin = await admin_for(request, client_id)
    store = request.app.state.store
    resource = _resource(store, client_id, resource_id)
    try:
        res.grant(store, resource, body.user_id, body.permission, admin["id"])
    except res.AccessError as exc:
        raise HTTPException(403, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return resource_payload(store, resource)


@router.delete("/api/admin/clients/{client_id}/resources/{resource_id}/grants/{user_id}")
async def revoke_resource(client_id: str, resource_id: str, user_id: str, request: Request):
    await admin_for(request, client_id)
    store = request.app.state.store
    resource = _resource(store, client_id, resource_id)
    res.revoke(store, resource, user_id)
    return resource_payload(store, resource)


def _resource(store, client_id: str, resource_id: str) -> res.Resource:
    try:
        return res.get_resource(store, client_id, resource_id)
    except res.AccessError as exc:
        raise HTTPException(404, str(exc)) from exc
