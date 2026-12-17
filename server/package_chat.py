"""What a conversation can use: every resource the user may open in the client, grouped by package.

The resource picked in the chat is only the focus. Every plugin, built in or uploaded, runs the same way (its
commands through `./bob` or the bob_plugin_run tool) and they share one workspace and one client wiki view.
"""

from __future__ import annotations

import shutil
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from kernel.catalog.builtin import builtin_packages
from kernel.catalog.manifest import ManifestError, load_manifest_text
from kernel.catalog.settings import effective
from kernel.catalog.registry import PackageRegistry
from kernel.identity import resources as res
from kernel.memory.wiki import Page, Provenance, Source, wiki_folder
from kernel.runtime.cli import ENV_PACKAGES, write_packages_file
from kernel.runtime.run import default_sandbox
from kernel.runtime.workspace import ScopePackage, ScopeResource

APP_ROOT = Path(__file__).resolve().parents[1]
HOSTED_SKIPPED_SKILLS: dict[str, frozenset[str]] = {}  # a plugin's skills chats should not offer, by plugin


@dataclass(frozen=True)
class Scope:
    packages: list[ScopePackage]
    uploaded: dict[str, dict[str, object]]   # for BOB_PACKAGES_FILE
    folders: dict[str, str]                  # wiki folder -> resource name
    focus: res.Resource | None               # the resource picked in the chat, when the user may still open it
    permission: str                          # on the focus

    def sources(self) -> dict[str, str]:
        """{plugin: resource id} a turn's work draws on by default: each plugin's focus or only resource
        (kernel.memory.provenance)."""
        found = {}
        for name, entry in self.uploaded.items():
            info = entry.get("resource_info") or {}
            resources = list(entry.get("resources") or {})
            pick = entry.get("focus") or (resources[0] if len(resources) == 1 else "")
            if pick and (info.get(pick) or {}).get("id"):
                found[name] = str(info[pick]["id"])
        return found


def picker_entries(store, user, client_instance_id: str) -> list[dict[str, object]]:
    """Every resource the user may open, for the chat picker (Google Ads accounts, IRF, ...)."""
    return [{"id": r.id, "account_name": r.name, "customer_id": r.external_id or r.package_name.upper(),
             "kind": r.package_name, "is_active": 1}
            for r in res.permitted_resources(store, user["id"], user["role"], client_instance_id)]


def resource_label(store, client_instance_id: str, resource_id: str | None) -> str | None:
    if not resource_id:
        return None
    try:
        return res.get_resource(store, client_instance_id, resource_id).name
    except res.AccessError:
        return None


def conversation_scope(store, row, state_root: Path, app_root: Path) -> Scope:
    """Resources and packages for one turn, checked against the user's grants now."""
    user = store.one("SELECT id, role FROM users WHERE id=?", (row["user_id"],))
    by_package: dict[str, list[res.Resource]] = {}
    for resource in res.permitted_resources(store, user["id"], user["role"], row["client_instance_id"]) if user else []:
        by_package.setdefault(resource.package_name, []).append(resource)
    builtin = {b.manifest().name: b for b in builtin_packages(app_root / "packages")}
    focus = row.get("resource_id")
    packages, uploaded, permissions = _packages(store, user, by_package, builtin, focus, state_root)
    _add_resourceless(store, row["client_instance_id"], user, builtin, state_root, packages, uploaded)
    if user:
        _add_personal(store, user["id"], row["client_instance_id"], state_root, packages, uploaded)
    labels = res.plugin_labels(store)
    packages = [replace(package, label=labels.get(package.name, "")) for package in packages]
    in_scope = [r for package in packages if package.needs_resources for r in by_package.get(package.name, [])]
    folders = {wiki_folder(r.external_id, r.id): r.name for r in in_scope}
    focused = next((r for r in in_scope if r.id == focus), None)
    return Scope(packages, uploaded, folders, focused, permissions.get(focus) or "read")


def _packages(store, user, by_package: dict[str, list[res.Resource]], builtin: dict, focus: str | None,
              state_root: Path) -> tuple[list[ScopePackage], dict[str, dict[str, object]], dict[str, str]]:
    registry = PackageRegistry(store, state_root / "packages", sandbox=default_sandbox())
    packages, uploaded, permissions = [], {}, {}
    for name in sorted(by_package):
        items = by_package[name]
        scoped = tuple(_scoped(store, user, r, focus, permissions) for r in items)
        entry = _entry(store, registry, builtin, name, items, scoped, state_root, packages)
        if entry is not None:
            # The chat's focus is the resource a command is for when it names none (kernel.runtime.cli).
            uploaded[name] = dict(entry, **{"focus": r.name for r in items if r.id == focus})
    return packages, uploaded, permissions


def _entry(store, registry: PackageRegistry, builtin: dict, name: str, items: list[res.Resource],
           scoped: tuple[ScopeResource, ...], state_root: Path, packages: list[ScopePackage]) -> dict | None:
    """The package's line in the conversation's packages file; None when it has no live version."""
    if name in builtin:
        packages.append(_plugin(builtin[name].manifest(), builtin[name].folder, scoped))
        return _builtin_entry(store, builtin[name].folder, items, state_root, builtin[name].manifest())
    live = registry.live(name)
    if not live:
        return None
    packages.append(_plugin(live.manifest(), registry.package_dir(live.id), scoped))
    return _uploaded_entry(store, registry, live, items, state_root)


def _plugin(manifest, package_dir: Path, scoped: tuple[ScopeResource, ...]) -> ScopePackage:
    """A plugin in the chat, built in or uploaded."""
    return ScopePackage(manifest.name, manifest.use_when, package_dir, scoped,
                        HOSTED_SKIPPED_SKILLS.get(manifest.name, frozenset()), version=str(manifest.version),
                        produces=manifest.produces, knowledge=manifest.knowledge, accepts=manifest.accepts,
                        secrets=tuple(manifest.secrets), needs_resources=manifest.resources,
                        commands=dict(manifest.command_info))


def _add_personal(store, user_id: str, client: str, state_root: Path, packages: list[ScopePackage],
                  uploaded: dict[str, dict[str, object]]) -> None:
    """The user's own plugins (built with Plugin Builder, not yet shared): only in their chats, with no
    resources, no network and no secrets. An update to a plugin already in this chat waits for the Admin: until
    it is approved its author keeps the live one, with its keys and sites."""
    registry = PackageRegistry(store, state_root / "packages")
    for record in registry.personal(user_id, client):
        if any(package.name == record.name for package in packages):
            continue
        manifest = record.manifest()
        packages.append(replace(_plugin(manifest, registry.package_dir(record.id), ()), needs_resources=False,
                                personal=True))
        folder = state_root / "plugins" / client / "personal" / user_id / record.name
        sample = registry.sample_resource(record.id).inputs
        if sample.is_dir():   # it starts on its own sample data; a newer file is passed as an option in chat
            shutil.copytree(sample, folder / "inputs", dirs_exist_ok=True)
        uploaded[record.name] = {"home": str(registry.home(record.id)), "python": str(record.environment.get("python") or ""),
                                 "resources": {record.name: str(folder)}, "personal": True}


def _add_resourceless(store, client: str, user, builtin: dict, state_root: Path, packages: list[ScopePackage],
                      uploaded: dict[str, dict[str, object]]) -> None:
    """Plugins that need no data (package.yaml `resources: false`) are in every chat of a client that
    switched them on, or only of the people the Admin chose (`access: chosen`; Admins always). Their runs
    keep their files in one folder per client."""
    registry = PackageRegistry(store, state_root / "packages")
    for name in sorted(res.enabled_packages(store, client)):
        if any(package.name == name for package in packages):
            continue
        found = _source(name, builtin, registry)
        if not found or found[0].resources or not _may_use(store, client, user, found[0]):
            continue
        manifest, folder, live = found
        packages.append(_plugin(manifest, folder, ()))
        python = sys.executable if live is None else str(live.environment.get("python") or "")
        uploaded[name] = {"home": str(folder if live is None else registry.home(live.id)), "python": python,
                          "resources": {name: str(state_root / "plugins" / client / name)},
                          "resource_info": {name: {"external_id": "", "settings": client_settings(store, client, manifest)}},
                          **({"package_dir": str(folder), "manifest": str(folder / "package.yaml")} if live is None else {})}


def _source(name: str, builtin: dict, registry: PackageRegistry):
    """(manifest, package folder, live record or None for a built-in plugin), or None when it is not live."""
    if name in builtin:
        return builtin[name].manifest(), builtin[name].folder, None
    live = registry.live(name)
    return (live.manifest(), registry.package_dir(live.id), live) if live else None


def _builtin_entry(store, folder: Path, items: list[res.Resource], state_root: Path, manifest) -> dict[str, object]:
    """A built-in plugin runs from Bob's code with Bob's own Python (its libraries ship with Bob)."""
    return {"home": str(folder), "package_dir": str(folder), "manifest": str(folder / "package.yaml"),
            "python": sys.executable, "resources": {r.name: str(res.resource_paths(state_root, r).root) for r in items},
            "resource_info": _resource_info(store, manifest, items)}


def _resource_info(store, manifest, items: list[res.Resource]) -> dict[str, dict[str, object]]:
    """Each resource's own id, its settings with the client's (defaults filled in) and its goals, handed to its
    runs (kernel.runtime.handover)."""
    shared = client_settings(store, items[0].client_instance_id, manifest) if items else {}
    return {r.name: {"id": r.id, "external_id": r.external_id, "wiki_folder": wiki_folder(r.external_id, r.id),
                     "settings": {**shared, **effective(manifest.resource_settings, r.settings)},
                     **({"goals": r.goals} if r.goals else {})} for r in items}


def client_settings(store, client_instance_id: str, manifest) -> dict[str, object]:
    """The plugin's settings for the whole client (package.yaml `client_settings`), defaults filled in."""
    from kernel.identity.connections import connection

    if not manifest.client_settings:
        return {}
    return effective(manifest.client_settings, connection(store, client_instance_id, manifest.name).settings)


def plugin_manifests(store, state_root: Path) -> dict[str, object]:
    """Every plugin: built-in ones (Google Ads too) and the live version of each upload."""
    found = {b.manifest().name: b.manifest() for b in builtin_packages(APP_ROOT / "packages")}
    for record in PackageRegistry(store, state_root / "packages").list():
        if record.status == "live" and record.name not in found:
            try:
                found[record.name] = record.manifest()
            except ValueError:
                continue
    return found


def sign_in_specs(store, state_root: Path) -> dict[str, object]:
    """Every plugin that signs each user in (its manifest's `sign_in`), Google Ads too, by name."""
    return {name: manifest.sign_in for name, manifest in plugin_manifests(store, state_root).items() if manifest.sign_in}


def _uploaded_entry(store, registry: PackageRegistry, live, items: list[res.Resource], state_root: Path) -> dict[str, object]:
    return {"home": str(registry.home(live.id)), "python": str(live.environment.get("python") or ""),
            "resources": {r.name: str(res.resource_paths(state_root, r).root) for r in items},
            "resource_info": _resource_info(store, live.manifest(), items)}


def _may_use(store, client: str, user, manifest) -> bool:
    if manifest.access != "chosen" or (user and user["role"] == "admin"):
        return True
    return bool(user) and user["id"] in res.plugin_users(store, client, manifest.name)


def chosen_plugins(store, state_root: Path, client: str) -> list[dict[str, object]]:
    """Plugins switched on for the client that the Admin gives to chosen people, and who has each."""
    enabled, labels = res.enabled_packages(store, client), res.plugin_labels(store)
    return [{"name": name, "label": labels.get(name, name), "use_when": manifest.use_when,
             "users": sorted(res.plugin_users(store, client, name))}
            for name, manifest in sorted(plugin_manifests(store, state_root).items())
            if name in enabled and not manifest.resources and manifest.access == "chosen"]


def resourceless_plugins(store, state_root: Path) -> set[str]:
    """Plugins that need no data (package.yaml `resources: false`); they have no resources or wiki folders."""
    return {name for name, manifest in plugin_manifests(store, state_root).items() if not manifest.resources}


def connections(store, secrets, client_instance_id: str, scope: Scope) -> dict[str, dict[str, str]]:
    """Each uploaded plugin's secrets for this client, for the job's secret folder (kernel.runtime.handover)."""
    from kernel.identity.connections import connection

    found = {}
    for package in scope.packages:
        if not package.secrets:
            continue
        refs = connection(store, client_instance_id, package.name).secrets
        values = {}
        for name in package.secrets:
            try:
                values[name] = secrets.get(refs[name]) if refs.get(name) else ""
            except (OSError, ValueError):
                values[name] = ""
        found[package.name] = values
    return found


def declared_knowledge(scope: Scope) -> list[tuple[Page, Provenance]]:
    """Pages the plugins in scope bring for Bob's memory (their package.yaml `knowledge`). Bob's kernel
    files them like any other page; an About page goes to each of the plugin's resources."""
    found = []
    for package in scope.packages:
        for spec in package.knowledge:
            source = package.package_dir / spec.file
            if not source.is_file() or source.is_symlink():
                continue
            body, origin = source.read_text(errors="replace"), f"plugin knowledge: {package.name} v{package.version}"
            if spec.kind == "about":
                found += [(Page("about", spec.title, body), Provenance(sources=(Source(r.folder, r.name, package.name, package.version),),
                                                                        origin=origin)) for r in package.resources]
            else:
                found.append((Page(spec.kind, spec.title, body), Provenance(origin=origin)))
    return found


def _abilities(packages) -> list[str]:
    """Kernel abilities a plugin in scope declares that come with tools of their own (BOB_TOOLS "ability:...")."""
    found = set()
    for package in packages:
        try:
            manifest = load_manifest_text((package.package_dir / "package.yaml").read_text())
        except (OSError, ManifestError):
            continue
        if manifest.analysis:
            found.add("analysis")
    return sorted(found)


def scope_environment(scope: Scope, state_dir: Path) -> dict[str, str]:
    """Environment for Bob's commands; uploaded scripts themselves never see it."""
    environment = {"BOB_PACKAGE_SANDBOX": default_sandbox(),
                   # Which packages' tools this turn offers (see server.agent_runner.BOB_TOOLS).
                   "BOB_SCOPE_PACKAGES": ",".join(package.name for package in scope.packages),
                   "BOB_SCOPE_ABILITIES": ",".join(_abilities(scope.packages))}
    if scope.uploaded:
        environment[ENV_PACKAGES] = str(write_packages_file(state_dir / "packages.json", scope.uploaded))
    return environment


def _scoped(store, user, resource: res.Resource, focus: str | None, permissions: dict[str, str]) -> ScopeResource:
    permission = res.resource_permission(store, user["id"], user["role"], resource)
    permissions[resource.id] = permission
    return ScopeResource(resource.name, wiki_folder(resource.external_id, resource.id), permission, resource.id == focus,
                         dict(resource.goals))


def post_kinds(scope: Scope) -> dict[str, str]:
    """{command: post type} of the plugins in scope (package.yaml `ledger`), for the ledger (kernel.memory.ledger)."""
    found: dict[str, str] = {}
    for package in scope.packages:
        try:
            found.update(load_manifest_text((package.package_dir / "package.yaml").read_text()).ledger)
        except (OSError, ManifestError):
            continue
    return found
