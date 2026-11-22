"""Chat for conversations scoped to a package resource (e.g. IRF) instead of a Google Ads account."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from kernel.catalog.registry import PackageRegistry
from kernel.identity import resources as res
from kernel.runtime.cli import ENV_HOME, ENV_PYTHON, ENV_RESOURCE
from kernel.runtime.prompt import package_prompt
from kernel.runtime.run import default_sandbox
from kernel.runtime.workspace import PackageContext, prepare_package_workspace


@dataclass(frozen=True)
class PackageJob:
    workspace: Path
    environment: dict[str, str]
    resource_name: str
    package_name: str
    use_when: str
    permission: str


BUILT_IN_CHAT = {"google-ads"}  # packages whose conversations use their own engineered runtime


def picker_entries(store, user, client_instance_id: str) -> list[dict[str, object]]:
    """Every resource the user may open, for the chat picker (Google Ads accounts, IRF, ...)."""
    return [{"id": r.id, "account_name": r.name, "customer_id": r.external_id or r.package_name.upper(),
             "kind": r.package_name, "is_active": 1}
            for r in res.permitted_resources(store, user["id"], user["role"], client_instance_id)]


def is_package_conversation(store, row) -> bool:
    """True when the conversation's resource belongs to an uploaded package (run through ./bob run)."""
    if not row.get("resource_id"):
        return False
    try:
        resource = res.get_resource(store, row["client_instance_id"], row["resource_id"])
    except res.AccessError:
        return False
    return resource.package_name not in BUILT_IN_CHAT


def resource_label(store, client_instance_id: str, resource_id: str | None) -> str | None:
    if not resource_id:
        return None
    try:
        return res.get_resource(store, client_instance_id, resource_id).name
    except res.AccessError:
        return None


def prepare_package_job(store, row, state_root: Path, app_root: Path) -> PackageJob:
    """Workspace and environment for one turn. Raises AccessError if the user lost access."""
    user = store.one("SELECT id, role FROM users WHERE id=?", (row["user_id"],))
    resource = res.get_resource(store, row["client_instance_id"], row["resource_id"])
    permission = res.resource_permission(store, user["id"], user["role"], resource)
    registry = PackageRegistry(store, state_root / "packages", sandbox=default_sandbox())
    package = registry.live(resource.package_name)
    if not package or resource.package_name not in res.enabled_packages(store, row["client_instance_id"]):
        raise res.AccessError(f"package {resource.package_name} is not live")
    manifest = package.manifest()
    paths = res.resource_paths(state_root, resource)
    context = PackageContext(package_name=manifest.name, package_dir=registry.package_dir(package.id),
                             use_when=manifest.use_when, resource_name=resource.name)
    conversation_root = state_root / "runtime" / "conversations" / row["workspace_id"]
    workspace = prepare_package_workspace(conversation_root, context, paths, app_root)
    environment = {
        ENV_HOME: str(registry.home(package.id)),
        ENV_RESOURCE: str(paths.root),
        ENV_PYTHON: str(package.environment.get("python") or ""),
        "BOB_PACKAGE_SANDBOX": default_sandbox(),
    }
    return PackageJob(workspace=workspace, environment=environment, resource_name=resource.name,
                      package_name=manifest.name, use_when=manifest.use_when, permission=permission)


def job_prompt(job: PackageJob, prompt: str, continuity: str, media_instruction: str, sentinel: str) -> str:
    return package_prompt(prompt, resource_name=job.resource_name, package_name=job.package_name,
                          use_when=job.use_when, permission=job.permission, continuity=continuity,
                          media_instruction=media_instruction, off_scope_sentinel=sentinel)
