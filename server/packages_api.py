"""Admin routes for packages (upload → tested → live) and their resources and grants."""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import asdict
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from kernel.catalog.builtin import BuiltinPackage, builtin_packages
from kernel.catalog.check import check_package, has_errors
from kernel.catalog.manifest import ManifestError
from kernel.catalog.registry import LifecycleError, PackageRecord, PackageRegistry, copy_input
from kernel.catalog.upload import UploadError
from kernel.identity import resources as res
from kernel.runtime.run import default_sandbox

router = APIRouter()
MAX_UPLOAD_BYTES = 300 * 1024 * 1024


class ManifestIn(BaseModel):
    manifest_yaml: str
    questions: list[str] = []


class ResourceIn(BaseModel):
    package_name: str
    name: str


class SettingsIn(BaseModel):
    base_url: str


class GrantIn(BaseModel):
    user_id: str
    permission: str = "read"
    can_schedule: bool | None = None


def state_root() -> Path:
    from server import app as gateway

    return gateway.STATE_ROOT


def registry(request: Request) -> PackageRegistry:
    return PackageRegistry(request.app.state.store, state_root() / "packages", sandbox=default_sandbox())


async def admin_for(request: Request, client_id: str):
    from server.auth import csrf

    user = await csrf(request)
    if user["role"] != "admin":
        raise HTTPException(403, "admin required")
    if not request.app.state.store.one("SELECT id FROM client_instances WHERE id=?", (client_id,)):
        raise HTTPException(404, "client not found")
    return user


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
                   "commands": manifest.commands, "python": list(manifest.python)}
    except ManifestError:
        summary = None
    sample = reg.sample_resource(record.id)
    sample_inputs = sorted(p.name for p in sample.inputs.iterdir() if p.is_dir()) if sample.inputs.exists() else []
    return {
        "id": record.id, "name": record.name, "version": record.version, "status": record.status,
        "manifest_yaml": record.manifest_yaml, "summary": summary, "files": record.files, "notes": record.notes,
        "questions": record.questions, "test": record.test, "environment": record.environment,
        "findings": [asdict(f) for f in findings], "can_test": not has_errors(findings) and record.status != "live",
        "sample_inputs": sample_inputs,
    }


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
    """A package that ships with Bob: engineered and reviewed, live for every client, not editable here."""
    manifest = package.manifest()
    findings = check_package(package.folder, manifest, uploaded=False, cli_commands=cli_commands())
    notes = ["Ships with Bob's code; engineered and reviewed, so it is not edited here."]
    if manifest.connection:
        notes.append(f"Connection: {manifest.connection} (app settings, manager account and accounts below).")
    if manifest.proposals:
        notes.append("Can change things after explicit approval: " + ", ".join(manifest.proposals) + ".")
    return {
        "id": f"builtin:{manifest.name}", "name": manifest.name, "version": manifest.version, "status": "live",
        "origin": "built-in", "manifest_yaml": package.manifest_yaml,
        "summary": {"use_when": manifest.use_when, "inputs": [asdict(i) for i in manifest.inputs],
                    "commands": manifest.commands, "python": list(manifest.python)},
        "files": {"kept": [], "ignored": [], "inputs": []}, "notes": notes, "questions": package.questions,
        "test": {}, "environment": {}, "findings": [asdict(f) for f in findings], "can_test": False,
        "sample_inputs": [],
        "admin_script": f"/packages/{manifest.name}/admin.js" if (package.folder / "static" / "admin.js").exists() else "",
    }


@router.get("/api/admin/clients/{client_id}/packages")
async def list_packages(client_id: str, request: Request):
    await admin_for(request, client_id)
    reg = registry(request)
    from server import app as gateway

    built_in = [builtin_payload(p) for p in builtin_packages(gateway.ROOT / "packages")]
    return built_in + [package_payload(reg, record) for record in reg.list(client_id)]


@router.post("/api/admin/clients/{client_id}/packages")
async def upload_package(client_id: str, request: Request):
    user = await admin_for(request, client_id)
    filename = request.query_params.get("filename", "package.zip")
    archive = await _receive(request)
    reg = registry(request)
    try:
        record = await run_in_threadpool(lambda: _lifecycle(lambda: reg.upload(
            client_id, archive, Path(filename).stem, user["id"], user["email_or_identifier"])))
    finally:
        archive.unlink(missing_ok=True)
    return package_payload(reg, record)


@router.get("/api/admin/clients/{client_id}/packages/{package_id}")
async def get_package(client_id: str, package_id: str, request: Request):
    await admin_for(request, client_id)
    reg = registry(request)
    return package_payload(reg, _lifecycle(lambda: reg.get(client_id, package_id)))


@router.put("/api/admin/clients/{client_id}/packages/{package_id}")
async def save_package(client_id: str, package_id: str, body: ManifestIn, request: Request):
    await admin_for(request, client_id)
    reg = registry(request)
    record = _lifecycle(lambda: reg.save_manifest(client_id, package_id, body.manifest_yaml, body.questions))
    return package_payload(reg, record)


@router.post("/api/admin/clients/{client_id}/packages/{package_id}/sample-inputs/{name}")
async def upload_sample_input(client_id: str, package_id: str, name: str, request: Request):
    await admin_for(request, client_id)
    reg = registry(request)
    source = await _receive(request)
    try:
        record = _lifecycle(lambda: reg.set_sample_input(client_id, package_id, name, source,
                                                         request.query_params.get("filename", name)))
    finally:
        source.unlink(missing_ok=True)
    return package_payload(reg, record)


@router.post("/api/admin/clients/{client_id}/packages/{package_id}/test")
async def test_package(client_id: str, package_id: str, request: Request):
    await admin_for(request, client_id)
    reg = registry(request)
    record = await run_in_threadpool(lambda: _lifecycle(lambda: reg.test(client_id, package_id)))
    return package_payload(reg, record)


@router.post("/api/admin/clients/{client_id}/packages/{package_id}/publish")
async def publish_package(client_id: str, package_id: str, request: Request):
    await admin_for(request, client_id)
    reg = registry(request)
    from server import app as gateway

    name = _lifecycle(lambda: reg.get(client_id, package_id)).name
    if name in {p.manifest().name for p in builtin_packages(gateway.ROOT / "packages")}:
        raise HTTPException(400, f"'{name}' is the name of a package that ships with Bob; rename it in package.yaml")
    return package_payload(reg, _lifecycle(lambda: reg.publish(client_id, package_id)))


def resource_payload(store, resource: res.Resource) -> dict[str, object]:
    paths = res.resource_paths(state_root(), resource)
    inputs = {p.name: sorted(f.name for f in p.iterdir() if f.is_file())
              for p in sorted(paths.inputs.iterdir()) if p.is_dir()} if paths.inputs.exists() else {}
    return {"id": resource.id, "picker_id": resource.id, "name": resource.name, "external_id": resource.external_id,
            "package_name": resource.package_name, "is_active": resource.is_active,
            "grants": res.grants_for(store, resource), "inputs": inputs}


@router.get("/api/admin/clients/{client_id}/resources")
async def list_client_resources(client_id: str, request: Request):
    await admin_for(request, client_id)
    store = request.app.state.store
    members = [dict(row) for row in store.all(
        """SELECT u.id, u.email_or_identifier FROM client_memberships m JOIN users u ON u.id=m.user_id
           WHERE m.client_instance_id=? AND m.status='approved' AND u.role!='admin' ORDER BY u.email_or_identifier""",
        (client_id,))]
    live = [{"name": r.name, "version": r.version, "inputs": [i.name for i in r.manifest().inputs]}
            for r in registry(request).list(client_id) if r.status == "live"]
    return {"resources": [resource_payload(store, r) for r in res.list_resources(store, client_id)],
            "members": members, "live_packages": live}


@router.post("/api/admin/clients/{client_id}/resources")
async def create_client_resource(client_id: str, body: ResourceIn, request: Request):
    user = await admin_for(request, client_id)
    store = request.app.state.store
    reg = registry(request)
    package = reg.live(client_id, body.package_name)
    if not package:
        raise HTTPException(400, f"package '{body.package_name}' is not live")
    resource = _lifecycle(lambda: res.create_resource(store, client_id, package.name, body.name, user["id"]))
    paths = res.resource_paths(state_root(), resource)
    sample = reg.sample_resource(package.id)
    if sample.inputs.exists():
        shutil.copytree(sample.inputs, paths.inputs, dirs_exist_ok=True)
    return resource_payload(store, resource)


@router.post("/api/admin/clients/{client_id}/resources/{resource_id}/inputs/{name}")
async def upload_resource_input(client_id: str, resource_id: str, name: str, request: Request):
    await admin_for(request, client_id)
    store = request.app.state.store
    resource = _resource(store, client_id, resource_id)
    package = registry(request).live(client_id, resource.package_name)
    if not package or name not in package.manifest().input_names:
        raise HTTPException(400, f"'{name}' is not an input of package {resource.package_name}")
    source = await _receive(request)
    try:
        copy_input(res.resource_paths(state_root(), resource), name, source, request.query_params.get("filename", name))
    finally:
        source.unlink(missing_ok=True)
    return resource_payload(store, resource)


@router.post("/api/admin/clients/{client_id}/resources/{resource_id}/grants")
async def grant_resource(client_id: str, resource_id: str, body: GrantIn, request: Request):
    admin = await admin_for(request, client_id)
    store = request.app.state.store
    resource = _resource(store, client_id, resource_id)
    try:
        res.grant(store, resource, body.user_id, body.permission, admin["id"], can_schedule=body.can_schedule)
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


@router.get("/api/admin/settings")
async def get_settings(request: Request):
    from kernel.identity.connections import base_url
    from server.auth import csrf

    user = await csrf(request)
    if user["role"] != "admin":
        raise HTTPException(403, "admin required")
    return {"base_url": base_url(request.app.state.store)}


@router.put("/api/admin/settings")
async def put_settings(body: SettingsIn, request: Request):
    from kernel.identity.connections import base_url, save_platform_setting
    from server.auth import csrf

    user = await csrf(request)
    if user["role"] != "admin":
        raise HTTPException(403, "admin required")
    value = body.base_url.strip().rstrip("/")
    if not value.startswith(("http://", "https://")):
        raise HTTPException(400, "base URL must start with http:// or https://")
    save_platform_setting(request.app.state.store, "base_url", value)
    return {"base_url": base_url(request.app.state.store)}
