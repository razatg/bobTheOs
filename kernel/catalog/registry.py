"""Package lifecycle: upload (draft) → tested → live. The catalog is shared by all clients; each client
switches the packages it uses on (see kernel.identity.resources.enable_package).

Packages are stored as folders on the state volume; their records live in the metadata database.
"""

from __future__ import annotations

import json
import shlex
import sqlite3
import shutil
import stat
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from kernel.catalog.check import Finding, check_package, has_errors, looks_secret
from kernel.catalog.deps import DependencyError, Installer, allowed_libraries, ensure_environment
from kernel.catalog.draft import draft_inputs, draft_package
from kernel.catalog.manifest import (ManifestError, PackageManifest, dump_manifest, load_manifest_text,
                                     python_requirements)
from kernel.catalog.upload import UploadError, clean_archive
from kernel.runtime.run import ResourcePaths, RunResult, run_command

SCHEMA = """
CREATE TABLE IF NOT EXISTS packages (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, version INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'draft', origin TEXT NOT NULL DEFAULT 'uploaded',
  manifest_yaml TEXT NOT NULL, files_json TEXT NOT NULL DEFAULT '{}', notes_json TEXT NOT NULL DEFAULT '[]',
  questions_json TEXT NOT NULL DEFAULT '[]', test_json TEXT NOT NULL DEFAULT '{}',
  environment_json TEXT NOT NULL DEFAULT '{}', uploaded_by TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE(name, version)
);
"""
# personal: tested and usable in its author's chats in one client only, before the Admin makes it live.
STATUSES = ("draft", "tested", "personal", "live")
COLUMNS = [("personal_user_id", "TEXT"), ("personal_client_id", "TEXT")]


class Store(Protocol):
    def one(self, sql: str, args: tuple = ()) -> object: ...
    def all(self, sql: str, args: tuple = ()) -> list: ...
    def run(self, sql: str, args: tuple = ()) -> object: ...


class LifecycleError(ValueError):
    """The requested step is not allowed in the package's current state."""


@dataclass(frozen=True)
class PackageRecord:
    id: str
    name: str
    version: int
    status: str
    manifest_yaml: str
    files: dict[str, list[str]]
    notes: list[str]
    questions: list[str]
    test: dict[str, object]
    environment: dict[str, object]
    uploaded_by: str = ""
    personal_user_id: str = ""
    personal_client_id: str = ""

    def manifest(self) -> PackageManifest:
        return load_manifest_text(self.manifest_yaml)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PackageRegistry:
    def __init__(self, store: Store, root: Path, installer: Installer | None = None, sandbox: str = "process"):
        self.store = store
        self.root = root
        self.installer = installer
        self.sandbox = sandbox

    def home(self, package_id: str) -> Path:
        return self.root / package_id

    def package_dir(self, package_id: str) -> Path:
        return self.home(package_id) / "package"

    def libraries(self, record: PackageRecord) -> tuple[str, ...]:
        """The libraries it needs, pinned when it says so (package.yaml's list, or its pyproject.toml)."""
        return python_requirements(record.manifest(), self.package_dir(record.id))

    def sample_resource(self, package_id: str) -> ResourcePaths:
        return ResourcePaths(self.home(package_id) / "sample")

    def upload(self, archive: Path, default_name: str, uploaded_by: str, owner: str) -> PackageRecord:
        package_id = uuid.uuid4().hex
        sample = self.sample_resource(package_id)
        try:
            cleaned = clean_archive(archive, self.package_dir(package_id), sample.root / "offered")
            existing = self.package_dir(package_id) / "package.yaml"
            if not existing.exists():
                raise UploadError("not a Bob plugin: it has no package.yaml at its top. Bob takes plugins as they "
                                  "are and does not make them; start from Bob's plugin template (contract/template) "
                                  "and check it with python -m contract.check (docs/plugin-sop-user.md)")
            draft = draft_package(self.package_dir(package_id), list(cleaned.offered_inputs), default_name, owner)
            manifest_yaml = existing.read_text() if existing.exists() else dump_manifest(draft.manifest)
            questions = _read_questions(self.package_dir(package_id)) or draft.questions
            version = self._version(manifest_yaml, _manifest_name(manifest_yaml, default_name))
            self._place_sample_inputs(package_id, cleaned.offered_inputs, draft.manifest)
        except Exception:
            shutil.rmtree(self.home(package_id), ignore_errors=True)
            raise
        notes = ["package.yaml came with the upload", *draft.notes]
        files = {"kept": list(cleaned.kept), "ignored": list(cleaned.ignored), "inputs": list(cleaned.offered_inputs)}
        if _own_version(manifest_yaml) is None:
            manifest_yaml = _with_version(manifest_yaml, version)
        live = self.live(_manifest_name(manifest_yaml, default_name))
        manifest_yaml, kept = _keep_admin_fields(manifest_yaml, live.manifest_yaml if live else "")
        if kept:
            notes.insert(1, f"Kept from live v{live.version}, set by the Admin: {', '.join(kept)}")
        now = _now()
        self.store.run(
            """INSERT INTO packages (id,name,version,status,origin,manifest_yaml,files_json,
               notes_json,questions_json,test_json,environment_json,uploaded_by,created_at,updated_at)
               VALUES (?,?,?,'draft','uploaded',?,?,?,?,'{}','{}',?,?,?)""",
            (package_id, _manifest_name(manifest_yaml, default_name), version, manifest_yaml,
             json.dumps(files), json.dumps(notes), json.dumps(questions), uploaded_by, now, now))
        return self.get(package_id)

    def set_review(self, package_id: str, review: str) -> None:
        """Bob's summary of what the plugin does and reaches, written from its code at submit, for the Admin."""
        files = {**self.get(package_id).files, "review": review.strip()[:6000]}
        self.store.run("UPDATE packages SET files_json=?,updated_at=? WHERE id=?", (json.dumps(files), _now(), package_id))

    def changes(self, package_id: str) -> dict[str, list[str]] | None:
        """Files added, removed or changed compared with the live copy of the same plugin (None: nothing live)."""
        record = self.get(package_id)
        live = self.live(record.name)
        if not live or live.id == package_id:
            return None
        new, old = _digests(self.package_dir(package_id)), _digests(self.package_dir(live.id))
        return {"added": sorted(set(new) - set(old)), "removed": sorted(set(old) - set(new)),
                "changed": sorted(name for name in set(new) & set(old) if new[name] != old[name])}

    def export(self, package_id: str) -> bytes:
        """The plugin as a zip, as Bob runs it: its folder with the current package.yaml, and its sample data
        under data/<input>/. Never keys: those are entered per client and kept apart."""
        import io
        import zipfile

        record = self.get(package_id)
        folder, sample = self.package_dir(package_id), self.sample_resource(package_id).inputs
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(folder.rglob("*")):
                if path.is_file() and not path.is_symlink() and path.name != "package.yaml":
                    bundle.write(path, f"{record.name}/{path.relative_to(folder).as_posix()}")
            bundle.writestr(f"{record.name}/package.yaml", record.manifest_yaml)
            for path in sorted(sample.rglob("*")) if sample.is_dir() else []:
                if path.is_file() and not path.is_symlink():
                    bundle.write(path, f"{record.name}/data/{path.relative_to(sample).as_posix()}")
        return buffer.getvalue()

    def set_source(self, package_id: str, source: str) -> None:
        """Where the plugin's folder came from (a repository and commit), shown to the Admin."""
        files = {**self.get(package_id).files, "source": " ".join(source.split())[:300]}
        self.store.run("UPDATE packages SET files_json=?,updated_at=? WHERE id=?", (json.dumps(files), _now(), package_id))

    def get(self, package_id: str) -> PackageRecord:
        row = self.store.one("SELECT * FROM packages WHERE id=?", (package_id,))
        if not row:
            raise LifecycleError("plugin not found")
        return _record(row)

    def list(self) -> list[PackageRecord]:
        rows = self.store.all("SELECT * FROM packages ORDER BY name, version DESC")
        return [_record(row) for row in rows]

    def live(self, name: str) -> PackageRecord | None:
        row = self.store.one("SELECT * FROM packages WHERE name=? AND status='live' ORDER BY version DESC LIMIT 1", (name,))
        return _record(row) if row else None

    def findings(self, record: PackageRecord) -> list[Finding]:
        try:
            manifest = record.manifest()
        except ManifestError as exc:
            return [Finding("error", problem) for problem in exc.problems]
        return check_package(self.package_dir(record.id), manifest, uploaded=True)

    def save_manifest(self, package_id: str, manifest_yaml: str, questions: list[str]) -> PackageRecord:
        record = self.get(package_id)
        if record.status == "live":
            raise LifecycleError("a live plugin cannot be edited; upload a new version")
        if looks_secret(manifest_yaml):
            raise LifecycleError("Not saved: this looks like a password, key or a URL with a password in it. "
                                 "package.yaml only names a setting; paste its value on the client's CONNECTION form.")
        if record.status == "personal":
            return self._save_personal(record, manifest_yaml, questions)
        name = _manifest_name(manifest_yaml, record.name)
        self.store.run("""UPDATE packages SET manifest_yaml=?,name=?,questions_json=?,status='draft',test_json='{}',
                          updated_at=? WHERE id=?""",
                       (manifest_yaml, name, json.dumps([q.strip() for q in questions if q.strip()]), _now(), package_id))
        return self.get(package_id)

    def _save_personal(self, record: PackageRecord, manifest_yaml: str, questions: list[str]) -> PackageRecord:
        """The Admin edits a personal plugin before sharing it (adding the keys and sites it may use, say): it
        stays personal, so it can still be made available to its author's client, and its author keeps using it."""
        try:
            manifest = load_manifest_text(manifest_yaml)
        except ManifestError as exc:
            raise LifecycleError(f"package.yaml has errors: {exc}") from exc
        if manifest.name != record.name:
            raise LifecycleError("a personal plugin keeps its name")
        self.store.run("UPDATE packages SET manifest_yaml=?,questions_json=?,updated_at=? WHERE id=?",
                       (manifest_yaml, json.dumps([q.strip() for q in questions if q.strip()]), _now(), record.id))
        (self.home(record.id) / "manifest.yaml").write_text(manifest_yaml)
        return self.get(record.id)

    def test(self, package_id: str) -> PackageRecord:
        """Install declared libraries, then run the plugin's own test (`test:`), or else every command once on
        the sample inputs. Either way with no keys and no network."""
        record = self.get(package_id)
        if record.status == "live":
            raise LifecycleError("this plugin is already live")
        findings = self.findings(record)
        if has_errors(findings):
            raise LifecycleError("fix the errors before testing: " + "; ".join(f.message for f in findings if f.level == "error"))
        manifest = record.manifest()
        try:
            environment = ensure_environment(self.home(package_id), self.libraries(record), self.installer,
                                             allowed=allowed_libraries(self.approved_libraries()),
                                             locked=self.package_dir(package_id) if manifest.python_project else None)
        except (DependencyError, ManifestError) as exc:
            raise LifecycleError(str(exc)) from exc
        _make_read_only(self.package_dir(package_id))
        sample = self.sample_resource(package_id)
        if manifest.test:
            words = shlex.split(manifest.test)
            results = [self._run_sample(manifest, package_id, sample, words[0], environment.python, words[1:])]
        else:
            results = [self._run_sample(manifest, package_id, sample, name, environment.python)
                       for name in manifest.commands]
        passed = all(result["exit_code"] == 0 for result in results)
        test = {"passed": passed, "results": results, "at": _now()}
        env = {"python": environment.python, "installed": environment.installed}
        self.store.run("UPDATE packages SET status=?,test_json=?,environment_json=?,updated_at=? WHERE id=?",
                       ("tested" if passed else "draft", json.dumps(test), json.dumps(env), _now(), package_id))
        return self.get(package_id)

    def approved_libraries(self) -> set[str]:
        """Libraries the Admin approved beyond Bob's list (platform setting `approved_libraries`)."""
        from kernel.identity.connections import platform_setting

        try:
            value = platform_setting(self.store, "approved_libraries")
        except sqlite3.Error:   # a store without platform settings (tests, tools): Bob's list only
            value = ""
        return {name.strip() for name in value.split(",") if name.strip()}

    def assign(self, package_id: str, user_id: str, client_id: str) -> None:
        """Note who submitted it and for which client, so the Admin can approve it for that client later."""
        self.store.run("UPDATE packages SET personal_user_id=?,personal_client_id=?,updated_at=? WHERE id=?",
                       (user_id, client_id, _now(), package_id))

    def make_personal(self, package_id: str, user_id: str, client_id: str) -> PackageRecord:
        """A tested version becomes usable in its author's chats in one client (no network, no secrets)."""
        record = self.get(package_id)
        if record.status != "tested":
            raise LifecycleError("only a tested plugin can be used")
        for row in self.store.all("SELECT id FROM packages WHERE name=? AND status='personal' AND personal_user_id=? "
                                  "AND personal_client_id=? AND id<>?", (record.name, user_id, client_id, package_id)):
            self._remove(row["id"])   # one plugin per name: the author's newer copy replaces the older one
        self.store.run("UPDATE packages SET status='personal',personal_user_id=?,personal_client_id=?,updated_at=? "
                       "WHERE id=?", (user_id, client_id, _now(), package_id))
        (self.home(package_id) / "manifest.yaml").write_text(record.manifest_yaml)
        return self.get(package_id)

    def personal(self, user_id: str, client_id: str) -> list[PackageRecord]:
        rows = self.store.all("SELECT * FROM packages WHERE status='personal' AND personal_user_id=? AND "
                              "personal_client_id=? ORDER BY name", (user_id, client_id))
        return [_record(row) for row in rows]

    def delete_name(self, name: str) -> int:
        """Delete a plugin: every copy of it (live, waiting, personal). Returns how many were removed."""
        rows = self.store.all("SELECT id FROM packages WHERE name=?", (name,))
        for row in rows:
            self._remove(row["id"])
        return len(rows)

    def _remove(self, package_id: str) -> None:
        self.store.run("DELETE FROM packages WHERE id=?", (package_id,))
        home = self.home(package_id)
        if home.exists():
            for path in [home, *home.rglob("*")]:   # tested copies are read-only
                if not path.is_symlink():
                    path.chmod(path.stat().st_mode | stat.S_IWUSR)
            shutil.rmtree(home, ignore_errors=True)

    def discard(self, package_id: str) -> None:
        """Remove a draft that never passed (a failed submission)."""
        record = self.get(package_id)
        if record.status in ("live", "personal"):
            raise LifecycleError("only a draft can be discarded")
        self._remove(package_id)

    def publish(self, package_id: str) -> PackageRecord:
        record = self.get(package_id)
        if record.status not in ("tested", "personal"):
            raise LifecycleError("only a tested plugin can go live")
        self.store.run("UPDATE packages SET status='live',updated_at=? WHERE id=?", (_now(), package_id))
        for row in self.store.all("SELECT id FROM packages WHERE name=? AND id<>?", (record.name, package_id)):
            self._remove(row["id"])   # one plugin per name: the approved update replaces what was there
        # The exact manifest conversations run with; `./bob run` reads it from here.
        (self.home(package_id) / "manifest.yaml").write_text(record.manifest_yaml)
        return self.get(package_id)

    def _run_sample(self, manifest: PackageManifest, package_id: str, sample: ResourcePaths, command: str,
                    python: str, extra: list[str] | None = None) -> dict[str, object]:
        label = " ".join([command, *(extra or [])])
        try:
            result: RunResult = run_command(manifest, self.package_dir(package_id), sample, command, extra,
                                            python=python, sandbox=self.sandbox)
        except Exception as exc:  # report every failure to the admin rather than stopping the test
            return {"command": label, "exit_code": 1, "output": "", "error": str(exc)}
        return {"command": label, "exit_code": result.exit_code, "output": result.stdout[-4000:],
                "error": result.stderr[-4000:], "seconds": result.seconds}

    def _place_sample_inputs(self, package_id: str, offered: tuple[str, ...], manifest: dict[str, object]) -> None:
        """Put files that came with the upload where the drafted inputs expect them, for the test run."""
        sample = self.sample_resource(package_id)
        for relative, (name, _description) in draft_inputs(list(offered)).items():
            copy_input(sample, name, sample.root / "offered" / relative, relative)

    def set_sample_input(self, package_id: str, name: str, source: Path, filename: str) -> PackageRecord:
        record = self.get(package_id)
        if name not in record.manifest().input_names:
            raise LifecycleError(f"'{name}' is not an input of this plugin")
        copy_input(self.sample_resource(package_id), name, source, filename)
        return record

    def _version(self, manifest_yaml: str, name: str) -> int:
        """The plugin's own version when package.yaml gives one, refused unless it is newer than every version Bob
        has of it; the next number when it gives none."""
        row = self.store.one("SELECT MAX(version) AS v FROM packages WHERE name=?", (name,))
        latest = int((row["v"] if row else None) or 0)
        own = _own_version(manifest_yaml)
        if own is None:
            return latest + 1
        if own <= latest:
            raise UploadError(f"{name} is already at version {latest} in Bob: raise version in package.yaml to "
                              f"{latest + 1} or more (with a CHANGELOG entry) and upload again")
        return own


def copy_input(resource: ResourcePaths, name: str, source: Path, filename: str) -> Path:
    folder = resource.inputs / name
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)
    target = folder / Path(filename).name
    shutil.copy2(source, target)
    return target


def _make_read_only(package_dir: Path) -> None:
    for path in package_dir.rglob("*"):
        if path.is_file():
            path.chmod(stat.S_IRUSR | stat.S_IRGRP)
    for path in sorted((p for p in package_dir.rglob("*") if p.is_dir()), reverse=True):
        path.chmod(stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)


def _read_questions(package_dir: Path) -> list[str]:
    import yaml

    path = package_dir / "tests" / "questions.yaml"
    if not path.exists():
        return []
    data = yaml.safe_load(path.read_text()) or []
    items = data.get("questions", []) if isinstance(data, dict) else data
    return [str(item.get("question") if isinstance(item, dict) else item).strip() for item in items if item]


def _manifest_name(manifest_yaml: str, fallback: str) -> str:
    import yaml

    try:
        data = yaml.safe_load(manifest_yaml)
    except yaml.YAMLError:
        return fallback
    name = data.get("name") if isinstance(data, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else fallback


def _own_version(manifest_yaml: str) -> int | None:
    import yaml

    try:
        version = (yaml.safe_load(manifest_yaml) or {}).get("version")
    except (yaml.YAMLError, AttributeError):
        return None
    return version if isinstance(version, int) and not isinstance(version, bool) and version >= 1 else None


def _with_version(manifest_yaml: str, version: int) -> str:
    import yaml

    data = yaml.safe_load(manifest_yaml)
    if not isinstance(data, dict):
        return manifest_yaml
    data["version"] = version
    return dump_manifest(data)


# Fields the Admin sets on a plugin (what it may reach, and who may use it), not its author.
ADMIN_FIELDS = ("secrets", "network", "access")


def _keep_admin_fields(manifest_yaml: str, live_yaml: str) -> tuple[str, list[str]]:
    """A new version keeps the live version's keys, sites and access unless it sets its own, so the Admin
    does not add them again (access only when the new version still needs no resources)."""
    import yaml

    data, live = yaml.safe_load(manifest_yaml), yaml.safe_load(live_yaml or "{}")
    if not isinstance(data, dict) or not isinstance(live, dict):
        return manifest_yaml, []
    kept = [field for field in ADMIN_FIELDS if live.get(field) and field not in data
            and (field != "access" or data.get("resources") is False)]
    if not kept:
        return manifest_yaml, []
    return dump_manifest({**data, **{field: live[field] for field in kept}}), kept


def _digests(folder: Path) -> dict[str, str]:
    import hashlib

    return {path.relative_to(folder).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(folder.rglob("*")) if path.is_file() and not path.is_symlink()}


def _record(row) -> PackageRecord:
    return PackageRecord(
        id=row["id"], name=row["name"], version=row["version"],
        status=row["status"], manifest_yaml=row["manifest_yaml"], files=json.loads(row["files_json"]),
        notes=json.loads(row["notes_json"]), questions=json.loads(row["questions_json"]),
        test=json.loads(row["test_json"]), environment=json.loads(row["environment_json"]),
        uploaded_by=row["uploaded_by"], personal_user_id=_column(row, "personal_user_id"),
        personal_client_id=_column(row, "personal_client_id"),
    )


def _column(row, name: str) -> str:
    try:
        return str(row[name] or "")
    except (IndexError, KeyError):
        return ""
