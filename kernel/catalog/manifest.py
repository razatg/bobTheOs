"""The `package.yaml` contract, parsed into typed records at the YAML boundary."""

from __future__ import annotations

import re
import shlex
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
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
# The agreement between the kernel and every plugin: package.yaml's fields, how a command runs, what it returns.
# A minor step only adds (a kernel on ver_1.2 runs ver_1.1 and ver_1.0 plugins); a major step changes or removes something.
CONTRACT = "ver_1.2"   # ver_1.1 added: python: pyproject.toml, a command's about and args; ver_1.2: needs: network
PYPROJECT = "pyproject.toml"
ARG_TYPES = ("text", "number", "choice", "flag")
CONTRACT_PATTERN = re.compile(r"^ver_(\d+)\.(\d+)$")
WIKI_ACCESS = ("", "read", "write")   # what a run may do with its resource's wiki folder
ALLOWED_TOP_LEVEL = {
    "name", "version", "contract", "owner", "use_when", "writes", "python", "inputs", "commands",
    "connection", "sign_in", "proposals", "requires", "produces", "knowledge",
    "accepts", "network", "binaries", "secrets", "timeout", "resources", "access", "test", "resource_settings",
    "client_settings", "resource_id", "wiki", "analysis", "metrics", "ledger",
}
HOST_PATTERN = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
DEFAULT_TIMEOUT, LONGEST_TIMEOUT = 300, 1800
# What a plugin may add to Bob's memory. Bob's kernel decides where (kernel.memory.wiki).
WORK_KINDS = ("analysis", "proposal", "review", "creative", "report")
KNOWLEDGE_KINDS = ("about", "metric", "client", "brand")
OAUTH_REQUIRED_APP_FIELDS = ("client_id", "client_secret")   # every OAuth app has these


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
class SignInSpec:
    """How each user signs in to the plugin's service: OAuth 2 with PKCE (kernel.identity.sign_in). The Admin
    enters Bob's app with that service once (`app`); each user then signs in themselves, and each of their runs
    gets their own sign-in (kernel.runtime.handover)."""
    authorize_url: str
    token_url: str
    scopes: tuple[str, ...]
    params: dict[str, str] = field(default_factory=dict)      # extra authorize parameters the service needs
    app: dict[str, str] = field(default_factory=dict)          # field -> label, entered once by the Admin
    app_secrets: tuple[str, ...] = ()                          # which app fields are kept as secrets

    def to_dict(self) -> dict[str, object]:
        app = {name: {"label": label, "secret": True} if name in self.app_secrets else label
               for name, label in self.app.items()}
        oauth: dict[str, object] = {"authorize_url": self.authorize_url, "token_url": self.token_url,
                                    "scopes": list(self.scopes)}
        if self.params:
            oauth["params"] = dict(self.params)
        return {"oauth2": oauth, "app": app}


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
    sign_in: SignInSpec | None = None    # each user signs in themselves; their runs get their own sign-in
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
    client_settings: tuple[SettingSpec, ...] = ()     # values the Admin sets once per client, for every resource
    resource_id: dict[str, str] = field(default_factory=dict)   # {label, pattern}: the resource's own id, checked on add
    contract: str = CONTRACT             # the kernel contract it was written for
    wiki: str = ""                       # "read": runs get a copy of their resource's wiki folder (BOB_WIKI_DIR);
                                         # "write": and the kernel saves back what they add or change there
    analysis: str = ""                   # the command behind Bob's analysis tools (kernel.runtime.analysis)
    metrics: dict[str, object] = field(default_factory=dict)   # {command, names}: what a decision may predict,
                                                               # and the command that measures it (decision review)
    ledger: dict[str, str] = field(default_factory=dict)       # {command: proposal|review}: the type of a post whose
                                                               # turn ran it (kernel.memory.ledger)
    python_project: bool = False         # ver_1.1 `python: pyproject.toml`: its libraries, pinned, are the
                                         # [project] dependencies of its own pyproject.toml (python_requirements)
    command_info: dict[str, dict[str, object]] = field(default_factory=dict)   # {command: {about, args, needs}}

    def calls_out(self, command: str, args: list[str]) -> bool:
        """Whether a run may reach the network (its declared hosts), so runs where the keys are (hosted Bob):
        a command marked `needs: network` (ver_1.2), one that makes changes live, or code that is none of its
        commands. Any other command works offline, wherever it runs. Before ver_1.2 every command may."""
        if not self.network:
            return False
        matched = matching_commands(self.commands, command, args)
        if _minor(self.contract) < 2 or not matched:
            return True
        return any(name.endswith("-apply") or self.command_info.get(name, {}).get("needs") == "network"
                   for name in matched)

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
            "contract": self.contract,
            "owner": self.owner,
            "use_when": self.use_when,
            "writes": self.writes,
            "python": PYPROJECT if self.python_project else list(self.python),
            "inputs": [{"name": i.name, "description": i.description} for i in self.inputs],
            "commands": {name: ({"run": run, **self.command_info[name]} if name in self.command_info else run)
                         for name, run in self.commands.items()},
        }
        for key in ("connection", "test"):
            if getattr(self, key):
                data[key] = getattr(self, key)
        if self.sign_in:
            data["sign_in"] = self.sign_in.to_dict()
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
        if self.resource_id:
            data["resource_id"] = dict(self.resource_id)
        if self.wiki:
            data["wiki"] = self.wiki
        if self.analysis:
            data["analysis"] = self.analysis
        if self.metrics:
            data["metrics"] = {"command": self.metrics["command"], "names": list(self.metrics["names"])}
        if self.ledger:
            data["ledger"] = dict(self.ledger)
        for key in ("resource_settings", "client_settings"):
            if getattr(self, key):
                data[key] = {spec.name: spec.to_dict() for spec in getattr(self, key)}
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
    contract = _contract(raw.get("contract"), problems)
    use_when = _text(raw, "use_when", problems)
    writes = str(raw.get("writes") or "none").strip()
    inputs = _inputs(raw.get("inputs"), problems)
    commands, command_info = _commands(raw.get("commands"), problems, bool(inputs))
    _check_placeholders(commands, {i.name for i in inputs}, problems)
    python_project = raw.get("python") == PYPROJECT
    python = () if python_project else _names(raw.get("python"), "python", problems)
    proposals = _names(raw.get("proposals"), "proposals", problems)
    requires = _names(raw.get("requires"), "requires", problems)
    produces = _names(raw.get("produces"), "produces", problems)
    if set(produces) - {*WORK_KINDS, *HANDOFF_TYPES}:
        problems.append(f"produces may list only: {', '.join((*WORK_KINDS, *HANDOFF_TYPES))}")
    accepts = _names(raw.get("accepts"), "accepts", problems)
    if set(accepts) - set(HANDOFF_TYPES):
        problems.append(f"accepts may list only: {', '.join(HANDOFF_TYPES)}")
    knowledge = _knowledge(raw.get("knowledge"), problems)
    sign_in = _sign_in(raw.get("sign_in"), problems)
    sandbox = _sandbox(raw, problems)
    resource_settings = _resource_settings(raw, sandbox["resources"], problems)
    _contract_rules(contract, python_project, commands, command_info, bool(sandbox["network"]), problems)
    client_settings = parse_settings(raw.get("client_settings"), problems, "client_settings")
    resource_id = _resource_id(raw.get("resource_id"), problems)
    wiki = str(raw.get("wiki") or "").strip()
    if wiki not in WIKI_ACCESS:
        problems.append("wiki must be read or write")
    analysis = str(raw.get("analysis") or "").strip()
    if analysis and analysis not in commands:
        problems.append(f"analysis names {analysis}, which is not one of its commands")
    metrics = _metrics(raw.get("metrics"), commands, problems)
    ledger = _ledger(raw.get("ledger"), commands, problems)
    both = {s.name for s in resource_settings} & {s.name for s in client_settings}
    if both:
        problems.append(f"a setting is either per resource or per client, not both: {', '.join(sorted(both))}")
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
        client_settings=client_settings,
        resource_id=resource_id,
        contract=contract,
        wiki=wiki,
        analysis=analysis,
        metrics=metrics,
        ledger=ledger,
        python_project=python_project,
        command_info=command_info,
        **sandbox,
    )


def _contract_rules(contract: str, python_project: bool, commands: dict[str, str],
                    command_info: dict[str, dict[str, object]], network: bool, problems: list[str]) -> None:
    """What each contract version adds: ver_1.1 pinned libraries and described commands; ver_1.2 marks the
    commands that call out, and a plugin with network marks at least one."""
    if (python_project or command_info) and _minor(contract) < 1:
        problems.append("python: pyproject.toml and a command's about or args need contract: ver_1.1")
    marked = [name for name, info in command_info.items() if info.get("needs")]
    if marked and _minor(contract) < 2:
        problems.append("a command's needs: network needs contract: ver_1.2")
    if network and _minor(contract) >= 2 and not marked and not any(n.endswith("-apply") for n in commands):
        problems.append("network: mark each command that calls those hosts with needs: network (the others run "
                        "offline, wherever Bob runs them)")


def python_requirements(manifest: PackageManifest, folder: Path) -> tuple[str, ...]:
    """The libraries a plugin needs, as requirements (`requests==2.32.3`): its pyproject.toml's [project]
    dependencies with `python: pyproject.toml`, else the names package.yaml lists."""
    if not manifest.python_project:
        return manifest.python
    try:
        project = tomllib.loads((folder / PYPROJECT).read_text()).get("project") or {}
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ManifestError([f"python: pyproject.toml, but {PYPROJECT} cannot be read: {exc}"]) from exc
    dependencies = project.get("dependencies") or []
    if not isinstance(dependencies, list) or not all(isinstance(d, str) and d.strip() for d in dependencies):
        raise ManifestError([f"{PYPROJECT} [project] dependencies must be a list of requirements"])
    return tuple(d.strip() for d in dependencies)


def matching_commands(commands: dict[str, str], command: str, args: list[str]) -> list[str]:
    """The plugin's commands a run is: the command by name, or those whose code a `python ...` line runs
    (`python -m apply ...`, `python apply/main.py ...`). Empty when it is none of them."""
    if command in commands:
        return [command]
    if Path(command).name not in {"python", "python3"} or not args:
        return []
    ran = _code(["python", *args])
    matched = []
    for name, template in commands.items():
        target = _code(shlex.split(template))
        if ran and target and (ran == target or ran.startswith(target + ".") or target.startswith(ran + ".")):
            matched.append(name)
    return matched


def _code(words: list[str]) -> str:
    """The module a `python ...` line runs, dotted: `python -m apply x` and `python apply/__main__.py` -> apply."""
    if len(words) >= 3 and words[1] == "-m":
        return words[2]
    if len(words) >= 2 and words[1].endswith(".py"):
        module = words[1][:-3].lstrip("./").replace("/", ".")
        return module.removesuffix(".__main__")
    return ""


def _minor(contract: str) -> int:
    found = CONTRACT_PATTERN.match(contract)
    return int(found[2]) if found else 0


def _sign_in(value: object, problems: list[str]) -> SignInSpec | None:
    """`sign_in: {oauth2: {authorize_url, token_url, scopes, params}, app: {field: label | {label, secret}}}`."""
    if value in (None, ""):
        return None
    oauth = value.get("oauth2") if isinstance(value, Mapping) else None
    app = value.get("app") if isinstance(value, Mapping) else None
    if not isinstance(oauth, Mapping) or not isinstance(app, Mapping):
        problems.append("sign_in needs oauth2 (authorize_url, token_url, scopes) and app (what the Admin enters once)")
        return None
    urls = [str(oauth.get(key) or "") for key in ("authorize_url", "token_url")]
    if not all(url.startswith("https://") for url in urls):
        problems.append("sign_in oauth2 needs authorize_url and token_url, both https://")
    scopes = _names(oauth.get("scopes"), "sign_in scopes", problems)
    if not scopes:
        problems.append("sign_in oauth2 needs scopes: what each user lets Bob do")
    params = oauth.get("params") or {}
    if not isinstance(params, Mapping):
        problems.append("sign_in params must be names and values, e.g. {prompt: consent}")
        params = {}
    labels, secret = _app_fields(app, problems)
    return SignInSpec(urls[0], urls[1], scopes, {str(k): str(v) for k, v in params.items()}, labels, secret)


def _app_fields(app: Mapping[str, Any], problems: list[str]) -> tuple[dict[str, str], tuple[str, ...]]:
    labels: dict[str, str] = {}
    secret: list[str] = []
    for name, spec in app.items():
        label = spec.get("label") if isinstance(spec, Mapping) else spec
        if not SECRET_NAME_PATTERN.match(str(name)) or not str(label or "").strip():
            problems.append(f"sign_in app field {name} needs a name such as client_id and a label")
            continue
        labels[str(name)] = " ".join(str(label).split())
        if isinstance(spec, Mapping) and spec.get("secret"):
            secret.append(str(name))
    missing = [name for name in OAUTH_REQUIRED_APP_FIELDS if name not in labels]
    if missing:
        problems.append(f"sign_in app must include {', '.join(missing)}")
    if "client_secret" in labels and "client_secret" not in secret:
        secret.append("client_secret")
    return labels, tuple(secret)


def _resource_id(value: object, problems: list[str]) -> dict[str, str]:
    """`resource_id: {label: Customer ID (10 digits), pattern: "[0-9]{10}"}`: what each resource's own id looks like."""
    if value in (None, ""):
        return {}
    label = str(value.get("label") or "").strip() if isinstance(value, Mapping) else ""
    pattern = str(value.get("pattern") or "") if isinstance(value, Mapping) else ""
    try:
        re.compile(pattern)
    except re.error:
        pattern = ""
    if not label or not pattern:
        problems.append("resource_id needs a label and a pattern (a regular expression the whole id must match)")
        return {}
    return {"label": " ".join(label.split()), "pattern": pattern}


def _contract(value: object, problems: list[str]) -> str:
    """Without the field, a plugin was written for ver_1.0. The kernel runs only contracts it speaks."""
    contract = str(value or "ver_1.0").strip()
    wanted, speaks = CONTRACT_PATTERN.match(contract), CONTRACT_PATTERN.match(CONTRACT)
    if not wanted:
        problems.append("contract must look like ver_1.0")
    elif int(wanted[1]) != int(speaks[1]) or int(wanted[2]) > int(speaks[2]):
        problems.append(f"this plugin needs contract {contract}; this Bob speaks {CONTRACT}")
    return contract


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


def _metrics(value: object, commands: dict[str, str], problems: list[str]) -> dict[str, object]:
    """Optional {command, names}: the metrics a decision may predict, and the command that measures them."""
    if value in (None, "", {}):
        return {}
    names = value.get("names") if isinstance(value, dict) else None
    command = str(value.get("command") or "").strip() if isinstance(value, dict) else ""
    if not command or command not in commands or not isinstance(names, list) or not names \
            or not all(isinstance(name, str) and name.strip() for name in names):
        problems.append("metrics must name one of its commands and list the metric names it measures")
        return {}
    return {"command": command, "names": tuple(name.strip() for name in names)}


LEDGER_KINDS = ("proposal", "review")


def _ledger(value: object, commands: dict[str, str], problems: list[str]) -> dict[str, str]:
    """Optional {command: proposal|review}: a turn that ran the command posts that type in the ledger."""
    if value in (None, "", {}):
        return {}
    if not isinstance(value, dict) or any(str(k) not in commands or v not in LEDGER_KINDS for k, v in value.items()):
        problems.append("ledger must map its own commands to proposal or review")
        return {}
    return {str(k): str(v) for k, v in value.items()}


def _commands(value: object, problems: list[str],
              needs_commands: bool = False) -> tuple[dict[str, str], dict[str, dict[str, object]]]:
    """Optional: a plugin made only of skills has none (and then no inputs or libraries, which only commands use).
    Each is the line it runs, or (ver_1.1) {run, about, args}: what it does and the arguments it takes, so a tool
    made from it says so. Returns (name -> line, name -> {about, args})."""
    if value in (None, "", {}):
        if needs_commands:
            problems.append("a plugin with no commands cannot have inputs (nothing would use them)")
        return {}, {}
    if not isinstance(value, Mapping):
        problems.append("commands must map each name to the script it runs")
        return {}, {}
    commands: dict[str, str] = {}
    info: dict[str, dict[str, object]] = {}
    for name, spec in value.items():
        if not isinstance(name, str) or not COMMAND_NAME_PATTERN.match(name):
            problems.append(f"command name '{name}' must be lowercase letters, digits or dashes")
            continue
        template = spec.get("run") if isinstance(spec, Mapping) else spec
        if not isinstance(template, str) or not template.strip():
            problems.append(f"command '{name}' has nothing to run")
            continue
        commands[name] = " ".join(template.split())
        if isinstance(spec, Mapping):
            described = _command_info(name, spec, problems)
            if described:
                info[name] = described
    return commands, info


def _command_info(name: str, spec: Mapping[str, Any], problems: list[str]) -> dict[str, object]:
    unknown = sorted(set(spec) - {"run", "about", "args", "needs"})
    if unknown:
        problems.append(f"command '{name}' has unknown fields: {', '.join(unknown)} (run, about, args, needs)")
    info: dict[str, object] = {}
    if "needs" in spec:
        if spec["needs"] != "network":
            problems.append(f"command '{name}': needs is network (it calls one of the plugin's network hosts)")
        else:
            info["needs"] = "network"
    about = spec.get("about")
    if about is not None:
        if not isinstance(about, str) or not about.strip():
            problems.append(f"command '{name}': about must be a sentence saying what it does")
        else:
            info["about"] = " ".join(about.split())
    args = _command_args(name, spec.get("args"), problems)
    if args:
        info["args"] = args
    return info


def _command_args(name: str, args: object, problems: list[str]) -> dict[str, dict[str, object]]:
    """A command's `args`: each option it takes, `{type, about, default, choices, required}`."""
    if args is None:
        return {}
    if not isinstance(args, Mapping):
        problems.append(f"command '{name}': args must map each argument to {{type, about}}")
        return {}
    parsed: dict[str, dict[str, object]] = {}
    for arg, arg_spec in args.items():
        where = f"command '{name}' argument '{arg}'"
        if not isinstance(arg, str) or not re.match(r"^[a-z][a-z0-9_-]{0,39}$", arg):
            problems.append(f"{where}: names are lowercase letters, digits, - or _")
        elif not isinstance(arg_spec, Mapping):
            problems.append(f"{where} must be {{type, about}}")
        else:
            parsed[arg] = _command_arg(where, arg_spec, problems)
    return parsed


def _command_arg(where: str, arg_spec: Mapping[str, Any], problems: list[str]) -> dict[str, object]:
    extra = sorted(set(arg_spec) - {"type", "about", "default", "choices", "required"})
    kind = str(arg_spec.get("type") or "text")
    if extra:
        problems.append(f"{where} has unknown fields: {', '.join(extra)}")
    if kind not in ARG_TYPES:
        problems.append(f"{where}: type must be one of {', '.join(ARG_TYPES)}")
    entry: dict[str, object] = {"type": kind}
    if isinstance(arg_spec.get("about"), str) and arg_spec["about"].strip():
        entry["about"] = " ".join(arg_spec["about"].split())
    else:
        problems.append(f"{where} needs about: what to pass")
    choices = _arg_choices(where, kind, arg_spec.get("choices"), problems)
    if choices:
        entry["choices"] = choices
    if "default" in arg_spec:
        entry["default"] = _arg_default(where, kind, arg_spec["default"], arg_spec.get("choices"), problems)
    if arg_spec.get("required") is True:
        entry["required"] = True
    return entry


def _arg_choices(where: str, kind: str, choices: object, problems: list[str]) -> list | None:
    if kind != "choice":
        if choices is not None:
            problems.append(f"{where}: only a choice has choices")
        return None
    if not isinstance(choices, list) or not choices or not all(isinstance(c, (str, int, float)) for c in choices):
        problems.append(f"{where}: a choice lists its choices")
        return None
    return list(choices)


def _arg_default(where: str, kind: str, default: object, choices: object, problems: list[str]) -> object:
    if kind == "choice" and isinstance(choices, list) and default not in choices:
        problems.append(f"{where}: the default must be one of its choices")
    if kind == "number" and (isinstance(default, bool) or not isinstance(default, (int, float))):
        problems.append(f"{where}: the default must be a number")
    if kind == "flag" and not isinstance(default, bool):
        problems.append(f"{where}: the default must be true or false")
    return default


def _check_placeholders(commands: Mapping[str, str], inputs: set[str], problems: list[str]) -> None:
    for name, template in commands.items():
        for placeholder in command_placeholders(template):
            if placeholder == "data":
                continue
            if placeholder.startswith("inputs.") and placeholder.split(".", 1)[1] in inputs:
                continue
            problems.append(f"command '{name}' uses {{{placeholder}}}, which is not {{data}} or a declared input")
