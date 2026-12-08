"""What a conversation can use: every resource the user may open in the client, grouped by package.

The resource picked in the chat is only the focus. Google Ads (engineered, `./bob <command>`) and
uploaded packages (`./bob run <package> <command>`) share one workspace and one client wiki view.
"""

from __future__ import annotations

import shutil
import sys
from dataclasses import dataclass, replace
from pathlib import Path

from kernel.catalog.builtin import builtin_packages
from kernel.catalog.settings import effective
from kernel.catalog.registry import PackageRegistry
from kernel.identity import resources as res
from kernel.memory.wiki import Page, Provenance, Source, wiki_folder
from kernel.runtime.cli import ENV_PACKAGES, write_packages_file
from kernel.runtime.run import default_sandbox
from kernel.runtime.workspace import ScopePackage, ScopeResource

GOOGLE = "google-ads"
BUILT_IN_CHAT = {GOOGLE}  # engineered: run through Bob's own commands (`./bob <command>`)
# Every other plugin, built in (packages/<name>/, e.g. Creative Studio) or uploaded, runs through `./bob run`.
APP_ROOT = Path(__file__).resolve().parents[1]
HOSTED_SKIPPED_SKILLS: dict[str, frozenset[str]] = {}  # a plugin's skills chats should not offer, by plugin


@dataclass(frozen=True)
class Scope:
    packages: list[ScopePackage]
    uploaded: dict[str, dict[str, object]]   # for BOB_PACKAGES_FILE (Google Ads too, marked engineered)
    folders: dict[str, str]                  # wiki folder -> resource name
    google_account_id: str | None            # the Google Ads account Bob's commands use
    permission: str                          # on that account, else on the focus

    @property
    def has_google(self) -> bool:
        return any(package.name == GOOGLE for package in self.packages)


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
    if not packages and GOOGLE in builtin:
        packages.append(_engineered(builtin[GOOGLE], ()))  # nothing to open yet: setup and help still work
    labels = res.plugin_labels(store)
    packages = [replace(package, label=labels.get(package.name, "")) for package in packages]
    in_scope = [r for package in packages if package.needs_resources for r in by_package.get(package.name, [])]
    google_id = _google_account(by_package.get(GOOGLE, []), focus)
    folders = {wiki_folder(r.external_id, r.id): r.name for r in in_scope}
    return Scope(packages, uploaded, folders, google_id, permissions.get(google_id) or permissions.get(focus) or "read")


def _packages(store, user, by_package: dict[str, list[res.Resource]], builtin: dict, focus: str | None,
              state_root: Path) -> tuple[list[ScopePackage], dict[str, dict[str, object]], dict[str, str]]:
    registry = PackageRegistry(store, state_root / "packages", sandbox=default_sandbox())
    packages, uploaded, permissions = [], {}, {}
    for name in sorted(by_package, key=lambda item: (item != GOOGLE, item)):
        items = by_package[name]
        scoped = tuple(_scoped(store, user, r, focus, permissions) for r in items)
        entry = _entry(registry, builtin, name, items, scoped, state_root, packages)
        if entry is not None:
            # The chat's focus is the resource a command is for when it names none (kernel.runtime.cli).
            uploaded[name] = dict(entry, **{"focus": r.name for r in items if r.id == focus})
    return packages, uploaded, permissions


def _entry(registry: PackageRegistry, builtin: dict, name: str, items: list[res.Resource],
           scoped: tuple[ScopeResource, ...], state_root: Path, packages: list[ScopePackage]) -> dict | None:
    """The package's line in the conversation's packages file; None when it has no live version."""
    if name in builtin and name in BUILT_IN_CHAT:
        packages.append(_engineered(builtin[name], scoped))
        # Its own commands run as ./bob; only its apply commands run as a plugin (kernel.runtime.make_live).
        return dict(_builtin_entry(builtin[name].folder, items, state_root, builtin[name].manifest()), engineered=True)
    if name in builtin:
        packages.append(_plugin(builtin[name].manifest(), builtin[name].folder, scoped))
        return _builtin_entry(builtin[name].folder, items, state_root, builtin[name].manifest())
    live = registry.live(name)
    if not live:
        return None
    packages.append(_plugin(live.manifest(), registry.package_dir(live.id), scoped))
    return _uploaded_entry(registry, live, items, state_root)


def _google_account(accounts: list[res.Resource], focus: str | None) -> str | None:
    """The focused Google Ads account, else the first one the user may open."""
    if any(r.id == focus for r in accounts):
        return focus
    return accounts[0].id if accounts else None


def _engineered(package, scoped: tuple[ScopeResource, ...]) -> ScopePackage:
    manifest = package.manifest()
    return ScopePackage(manifest.name, manifest.use_when, package.folder, True, scoped,
                        HOSTED_SKIPPED_SKILLS.get(manifest.name, frozenset()), str(manifest.version),
                        manifest.produces, manifest.knowledge)


def _plugin(manifest, package_dir: Path, scoped: tuple[ScopeResource, ...]) -> ScopePackage:
    """A plugin run through `./bob run`, built in or uploaded."""
    return ScopePackage(manifest.name, manifest.use_when, package_dir, False, scoped, version=str(manifest.version),
                        produces=manifest.produces, knowledge=manifest.knowledge, accepts=manifest.accepts,
                        secrets=tuple(manifest.secrets), needs_resources=manifest.resources)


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
        if name in BUILT_IN_CHAT or any(package.name == name for package in packages):
            continue
        found = _source(name, builtin, registry)
        if not found or found[0].resources or not _may_use(store, client, user, found[0]):
            continue
        manifest, folder, live = found
        packages.append(_plugin(manifest, folder, ()))
        python = sys.executable if live is None else str(live.environment.get("python") or "")
        uploaded[name] = {"home": str(folder if live is None else registry.home(live.id)), "python": python,
                          "resources": {name: str(state_root / "plugins" / client / name)},
                          **({"package_dir": str(folder), "manifest": str(folder / "package.yaml")} if live is None else {})}


def _source(name: str, builtin: dict, registry: PackageRegistry):
    """(manifest, package folder, live record or None for a built-in plugin), or None when it is not live."""
    if name in builtin:
        return builtin[name].manifest(), builtin[name].folder, None
    live = registry.live(name)
    return (live.manifest(), registry.package_dir(live.id), live) if live else None


def _builtin_entry(folder: Path, items: list[res.Resource], state_root: Path, manifest) -> dict[str, object]:
    """A built-in plugin runs from Bob's code with Bob's own Python (its libraries ship with Bob)."""
    return {"home": str(folder), "package_dir": str(folder), "manifest": str(folder / "package.yaml"),
            "python": sys.executable, "resources": {r.name: str(res.resource_paths(state_root, r).root) for r in items},
            "resource_info": _resource_info(manifest, items)}


def _resource_info(manifest, items: list[res.Resource]) -> dict[str, dict[str, object]]:
    """Each resource's own id and settings (defaults filled in), handed to its runs (kernel.runtime.handover)."""
    return {r.name: {"external_id": r.external_id, "settings": effective(manifest.resource_settings, r.settings)}
            for r in items}


def plugin_manifests(store, state_root: Path) -> dict[str, object]:
    """Every plugin run through `./bob run`: built-in ones and the live version of each upload."""
    found = {b.manifest().name: b.manifest() for b in builtin_packages(APP_ROOT / "packages")
             if b.manifest().name not in BUILT_IN_CHAT}
    for record in PackageRegistry(store, state_root / "packages").list():
        if record.status == "live" and record.name not in found:
            try:
                found[record.name] = record.manifest()
            except ValueError:
                continue
    return found


def _uploaded_entry(registry: PackageRegistry, live, items: list[res.Resource], state_root: Path) -> dict[str, object]:
    return {"home": str(registry.home(live.id)), "python": str(live.environment.get("python") or ""),
            "resources": {r.name: str(res.resource_paths(state_root, r).root) for r in items},
            "resource_info": _resource_info(live.manifest(), items)}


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
        if package.engineered or not package.secrets:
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


def writable_wiki_folders(scope: Scope) -> list[str]:
    """Folders Bob's built-in Google Ads commands write into this turn: its accounts in scope."""
    return [r.folder for package in scope.packages if package.name == GOOGLE for r in package.resources]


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


def scope_environment(scope: Scope, state_dir: Path) -> dict[str, str]:
    """Environment for Bob's commands; uploaded scripts themselves never see it."""
    environment = {"BOB_PACKAGE_SANDBOX": default_sandbox(),
                   # Which packages' tools this turn offers (see server.agent_runner.BOB_TOOLS).
                   "BOB_SCOPE_PACKAGES": ",".join(package.name for package in scope.packages)}
    if scope.uploaded:
        environment[ENV_PACKAGES] = str(write_packages_file(state_dir / "packages.json", scope.uploaded))
    return environment


def _scoped(store, user, resource: res.Resource, focus: str | None, permissions: dict[str, str]) -> ScopeResource:
    permission = res.resource_permission(store, user["id"], user["role"], resource)
    permissions[resource.id] = permission
    return ScopeResource(resource.name, wiki_folder(resource.external_id, resource.id), permission, resource.id == focus)
