"""The `package.yaml` contract, parsed into typed records at the YAML boundary."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

import yaml

from kernel.catalog.settings import SettingSpec, parse_settings
from kernel.handoff import HANDOFF_TYPES

NAME_PATTERN = re.compile(r"^[a-z][a-z0-9-]{1,39}$")
COMMAND_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,39}$")
# A key or setting is passed to the plugin's runs under this name, as the code reads it (os.environ[NAME]).
SECRET_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
RESERVED_NAMES = {"PATH", "HOME", "LANG", "PWD", "SHELL", "USER", "TMPDIR"}
RESERVED_PREFIXES = ("BOB_", "LD_", "PYTHON", "DYLD_")
PLACEHOLDER_PATTERN = re.compile(r"\{([^{}]+)\}")
ALLOWED_TOP_LEVEL = {
    "name", "version", "owner", "use_when", "writes", "python", "inputs", "commands",
    "connection", "sign_in", "proposals", "requires", "produces", "knowledge",
    "accepts", "network", "binaries", "secrets", "timeout", "resources", "access", "test", "resource_settings",
}
HOST_PATTERN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
DEFAULT_TIMEOUT, LONGEST_TIMEOUT = 300, 1800
# What a plugin may add to Bob's memory. Bob's kernel decides where (kernel.memory.wiki).
WORK_KINDS = ("analysis", "proposal", "review", "creative", "report")
KNOWLEDGE_KINDS = ("about", "metric", "client", "brand")
SIGN_IN_KINDS = ("", "per-user")   # per-user: the user's own sign-in (e.g. OAuth), handed to each run of theirs


class ManifestError(ValueError):
    """A manifest that cannot be used; `problems` are plain-language reasons."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class InputSpec:
    name: str
    description: str


@dataclass(frozen=True)
class KnowledgeSpec:
    file: str     # a Markdown file in the plugin, e.g. knowledge/i2r.md
    kind: str     # about | metric | client | brand
    title: str


@dataclass(frozen=True)
class PackageManifest:
    name: str
    version: int
    owner: str
    use_when: str
    writes: str
    python: tuple[str, ...]
    inputs: tuple[InputSpec, ...]
    commands: dict[str, str] = field(default_factory=dict)
    connection: str = ""
    sign_in: str = ""                    # "per-user": each user signs in themselves; runs get that user's sign-in
    proposals: tuple[str, ...] = ()
    requires: tuple[str, ...] = ()
    produces: tuple[str, ...] = ()
    knowledge: tuple[KnowledgeSpec, ...] = ()
    accepts: tuple[str, ...] = ()        # handoff files it takes (kernel.handoff)
    network: tuple[str, ...] = ()        # hosts it calls; without any, its runs have no network
    binaries: tuple[str, ...] = ()       # programs it needs on the machine (ffmpeg, ...)
    secrets: dict[str, str] = field(default_factory=dict)   # name -> what the Admin enters, per client
    secret_help: dict[str, str] = field(default_factory=dict)  # name -> where the Admin gets it
    secret_files: tuple[str, ...] = ()   # names passed as a file path (key files such as service-account JSON)
    test: str = ""                       # the plugin's own check, e.g. python -m unittest discover -s tests
    timeout: int = DEFAULT_TIMEOUT       # seconds a command may run
    resources: bool = True               # False: needs no client data; everyone in the client may use it once
                                         # it is switched on, and its work lands with what it was made for
    access: str = "everyone"             # with resources: false, "chosen": only people the Admin ticks
    resource_settings: tuple[SettingSpec, ...] = ()   # values the Admin sets per resource (kernel.catalog.settings)

    def _secret(self, name: str) -> str | dict[str, object]:
        if name not in self.secret_help and name not in self.secret_files:
            return self.secrets[name]
        spec: dict[str, object] = {"label": self.secrets[name]}
        if name in self.secret_help:
            spec["get_from"] = self.secret_help[name]
        if name in self.secret_files:
            spec["file"] = True
        return spec

    @property
    def input_names(self) -> set[str]:
        return {item.name for item in self.inputs}

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "name": self.name,
            "version": self.version,
            "owner": self.owner,
            "use_when": self.use_when,
            "writes": self.writes,
            "python": list(self.python),
            "inputs": [{"name": i.name, "description": i.description} for i in self.inputs],
            "commands": dict(self.commands),
        }
        for key in ("connection", "sign_in", "test"):
            if getattr(self, key):
                data[key] = getattr(self, key)
        for key in ("proposals", "requires", "produces", "accepts", "network", "binaries"):
            if getattr(self, key):
                data[key] = list(getattr(self, key))
        if self.knowledge:
            data["knowledge"] = [{"file": k.file, "kind": k.kind, "title": k.title} for k in self.knowledge]
        if self.secrets:
            data["secrets"] = {name: self._secret(name) for name in self.secrets}
        if self.timeout != DEFAULT_TIMEOUT:
            data["timeout"] = self.timeout
        if not self.resources:
            data["resources"] = False
        if self.access != "everyone":
            data["access"] = self.access
        if self.resource_settings:
            data["resource_settings"] = {spec.name: spec.to_dict() for spec in self.resource_settings}
        return data


def dump_manifest(data: Mapping[str, object]) -> str:
    return yaml.safe_dump(dict(data), sort_keys=False, allow_unicode=True, width=100)


def load_manifest_text(text: str) -> PackageManifest:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ManifestError([f"package.yaml is not valid YAML: {exc}"]) from exc
    if not isinstance(raw, Mapping):
        raise ManifestError(["package.yaml must be a set of fields such as name, use_when and commands"])
    return parse_manifest(raw)


def parse_manifest(raw: Mapping[str, Any]) -> PackageManifest:
    problems: list[str] = []
    unknown = sorted(set(raw) - ALLOWED_TOP_LEVEL)
    if unknown:
        problems.append(f"unknown fields: {', '.join(unknown)}")
    name = _text(raw, "name", problems)
    if name and not NAME_PATTERN.match(name):
        problems.append("name must be 2-40 lowercase letters, digits or dashes, starting with a letter")
    version = raw.get("version", 1)
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        problems.append("version must be a whole number of 1 or more")
        version = 1
    use_when = _text(raw, "use_when", problems)
    writes = str(raw.get("writes") or "none").strip()
    inputs = _inputs(raw.get("inputs"), problems)
    commands = _commands(raw.get("commands"), problems, bool(inputs))
    _check_placeholders(commands, {i.name for i in inputs}, problems)
    python = _names(raw.get("python"), "python", problems)
    proposals = _names(raw.get("proposals"), "proposals", problems)
    requires = _names(raw.get("requires"), "requires", problems)
    produces = _names(raw.get("produces"), "produces", problems)
    if set(produces) - {*WORK_KINDS, *HANDOFF_TYPES}:
        problems.append(f"produces may list only: {', '.join((*WORK_KINDS, *HANDOFF_TYPES))}")
    accepts = _names(raw.get("accepts"), "accepts", problems)
    if set(accepts) - set(HANDOFF_TYPES):
        problems.append(f"accepts may list only: {', '.join(HANDOFF_TYPES)}")
    knowledge = _knowledge(raw.get("knowledge"), problems)
    sign_in = str(raw.get("sign_in") or "").strip()
    if sign_in not in SIGN_IN_KINDS:
        problems.append(f"sign_in may only be: {', '.join(kind for kind in SIGN_IN_KINDS if kind)}")
    sandbox = _sandbox(raw, problems)
    resource_settings = _resource_settings(raw, sandbox["resources"], problems)
    if problems:
        raise ManifestError(problems)
    return PackageManifest(
        name=name,
        version=version,
        owner=str(raw.get("owner") or "").strip(),
        use_when=" ".join(use_when.split()),
        writes=writes,
        python=python,
        inputs=inputs,
        commands=commands,
        connection=str(raw.get("connection") or "").strip(),
        sign_in=sign_in,
        proposals=proposals,
        requires=requires,
        produces=produces,
        knowledge=knowledge,
        accepts=accepts,
        resource_settings=resource_settings,
        **sandbox,
    )


def _resource_settings(raw: Mapping[str, Any], resources: bool, problems: list[str]) -> tuple[SettingSpec, ...]:
    specs = parse_settings(raw.get("resource_settings"), problems)
    if specs and not resources:
        problems.append("resource_settings are set per resource, so they need resources (not resources: false)")
    return specs


def _sandbox(raw: Mapping[str, Any], problems: list[str]) -> dict[str, Any]:
    """What a plugin's runs may reach: hosts, programs, per-client secrets, time, and whether it has resources."""
    network = _names(raw.get("network"), "network", problems)
    bad_hosts = [host for host in network if not HOST_PATTERN.match(host)]
    if bad_hosts:
        problems.append(f"network must list host names such as api.example.com: {', '.join(bad_hosts)}")
    binaries = _names(raw.get("binaries"), "binaries", problems)
    secrets, help_text, files = _secrets(raw.get("secrets"), problems)
    test = raw.get("test") or ""
    if not isinstance(test, str):
        problems.append("test must be the command that checks the plugin, e.g. python -m unittest discover -s tests")
        test = ""
    timeout = raw.get("timeout", DEFAULT_TIMEOUT)
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= LONGEST_TIMEOUT:
        problems.append(f"timeout must be a number of seconds from 1 to {LONGEST_TIMEOUT}")
        timeout = DEFAULT_TIMEOUT
    wiki = _resources(raw, problems)
    access = _access(raw, wiki, problems)
    return {"network": network, "binaries": binaries, "secrets": secrets, "secret_help": help_text,
            "secret_files": files, "test": " ".join(test.split()), "timeout": timeout, "resources": wiki, "access": access}


def _secrets(value: object, problems: list[str]) -> tuple[dict[str, str], dict[str, str], tuple[str, ...]]:
    """Keys and settings the Admin enters per client, each under the name the code reads: `NAME: label`, or
    `NAME: {label, get_from, file}` (`get_from`: who to ask; `file`: the code wants a path to a key file)."""
    value = value or {}
    if not isinstance(value, Mapping):
        problems.append("secrets must map each setting name to what the Admin enters")
        return {}, {}, ()
    labels: dict[str, str] = {}
    help_text: dict[str, str] = {}
    files: list[str] = []
    for name, spec in value.items():
        spec = _secret_spec(name, spec, problems)
        if spec is None:
            continue
        labels[name] = " ".join(str(spec["label"]).split())
        if str(spec.get("get_from") or "").strip():
            help_text[name] = " ".join(str(spec["get_from"]).split())
        if spec.get("file") is True or name.upper().endswith("_FILE"):
            files.append(name)
    return labels, help_text, tuple(files)


def _secret_spec(name: object, spec: object, problems: list[str]) -> Mapping[str, Any] | None:
    if not isinstance(name, str) or not SECRET_NAME_PATTERN.match(name) or name.upper() in RESERVED_NAMES \
            or name.upper().startswith(RESERVED_PREFIXES):
        problems.append(f"secret name '{name}' must be letters, digits and _ (as the code reads it), "
                        "and not one of Bob's own settings")
        return None
    spec = {"label": spec} if isinstance(spec, str) else spec
    if not isinstance(spec, Mapping) or not str(spec.get("label") or "").strip():
        problems.append(f"secret '{name}' needs a label: what the Admin enters")
        return None
    return spec


def _access(raw: Mapping[str, Any], resources: bool, problems: list[str]) -> str:
    """Who may use a plugin without resources: everyone in the client, or people the Admin chooses."""
    access = str(raw.get("access") or "everyone")
    if access not in ("everyone", "chosen") or (access == "chosen" and resources):
        problems.append("access must be everyone or chosen, and chosen is for a plugin with resources: false")
        return "everyone"
    return access


def _resources(raw: Mapping[str, Any], problems: list[str]) -> bool:
    """False: the plugin needs no client data, so it has no resources (and no inputs, which are their data)."""
    value = raw.get("resources", True)
    if not isinstance(value, bool):
        problems.append("resources must be true or false")
        return True
    if not value and raw.get("inputs"):
        problems.append("a plugin with resources: false cannot have inputs (inputs are a resource's data)")
    return value


def _knowledge(value: object, problems: list[str]) -> tuple[KnowledgeSpec, ...]:
    """Pages the plugin brings for Bob's memory: Markdown files under knowledge/."""
    if value in (None, ""):
        return ()
    if not isinstance(value, list):
        problems.append("knowledge must be a list of files, each with a kind and a title")
        return ()
    specs = []
    for item in value:
        if not isinstance(item, Mapping):
            problems.append("every knowledge entry needs file, kind and title")
            continue
        file, kind, title = (str(item.get(key) or "").strip() for key in ("file", "kind", "title"))
        if not file.startswith("knowledge/") or not file.endswith(".md") or ".." in file:
            problems.append(f"knowledge file '{file}' must be a Markdown file under knowledge/")
        elif kind not in KNOWLEDGE_KINDS:
            problems.append(f"knowledge kind for {file} must be one of: {', '.join(KNOWLEDGE_KINDS)}")
        elif not title and kind != "about":
            problems.append(f"knowledge file {file} needs a title")
        else:
            specs.append(KnowledgeSpec(file, kind, title or "About"))
    return tuple(specs)


def command_placeholders(template: str) -> list[str]:
    return PLACEHOLDER_PATTERN.findall(template)


def _text(raw: Mapping[str, Any], key: str, problems: list[str]) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip():
        problems.append(f"{key} is required")
        return ""
    return value.strip()


def _names(value: object, key: str, problems: list[str]) -> tuple[str, ...]:
    if value in (None, ""):
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) and item.strip() for item in value):
        problems.append(f"{key} must be a list of names")
        return ()
    return tuple(item.strip() for item in value)


def _inputs(value: object, problems: list[str]) -> tuple[InputSpec, ...]:
    if value in (None, ""):
        return ()
    if not isinstance(value, list):
        problems.append("inputs must be a list")
        return ()
    specs: list[InputSpec] = []
    for item in value:
        if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
            problems.append("every input needs a name")
            continue
        name = item["name"].strip()
        if not COMMAND_NAME_PATTERN.match(name):
            problems.append(f"input name '{name}' must be lowercase letters, digits or dashes")
            continue
        specs.append(InputSpec(name=name, description=str(item.get("description") or "").strip()))
    names = [spec.name for spec in specs]
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        problems.append(f"inputs are listed twice: {', '.join(duplicates)}")
    return tuple(specs)


def _commands(value: object, problems: list[str], needs_commands: bool = False) -> dict[str, str]:
    """Optional: a plugin made only of skills has none (and then no inputs or libraries, which only commands use)."""
    if value in (None, "", {}):
        if needs_commands:
            problems.append("a plugin with no commands cannot have inputs (nothing would use them)")
        return {}
    if not isinstance(value, Mapping):
        problems.append("commands must map each name to the script it runs")
        return {}
    commands: dict[str, str] = {}
    for name, template in value.items():
        if not isinstance(name, str) or not COMMAND_NAME_PATTERN.match(name):
            problems.append(f"command name '{name}' must be lowercase letters, digits or dashes")
            continue
        if not isinstance(template, str) or not template.strip():
            problems.append(f"command '{name}' has nothing to run")
            continue
        commands[name] = " ".join(template.split())
    return commands


def _check_placeholders(commands: Mapping[str, str], inputs: set[str], problems: list[str]) -> None:
    for name, template in commands.items():
        for placeholder in command_placeholders(template):
            if placeholder == "data":
                continue
            if placeholder.startswith("inputs.") and placeholder.split(".", 1)[1] in inputs:
                continue
            problems.append(f"command '{name}' uses {{{placeholder}}}, which is not {{data}} or a declared input")
