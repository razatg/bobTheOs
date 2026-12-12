"""Checks a package must pass before an admin can confirm it. Messages are written for non-engineers."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from kernel.catalog.draft import read_frontmatter
from kernel.catalog.upload import skills_root
from kernel.catalog.manifest import PackageManifest, command_placeholders

SHELL_CHARACTERS = set(";|&`$<>")
TEXT_SUFFIXES = {".md", ".py", ".yaml", ".yml", ".json", ".txt", ".toml", ".cfg", ".ini", ".sh", ""}
# scheme://user:password@host, with a real-looking password (not a <placeholder>)
CREDENTIAL_URL = re.compile(r"\b[a-z][a-z0-9+.\-]*://[^\s/:@'\"<>]+:[^\s/@'\"<>]{6,}@([A-Za-z0-9.\-]+)",
                            re.IGNORECASE)
# Hosts reserved for examples and tests (RFC 2606/6761): a URL to one of them is never a real credential.
EXAMPLE_HOSTS = re.compile(r"(^|\.)(example\.(com|net|org)|example|invalid|test|localhost)$|^localhost$|^127\.",
                           re.IGNORECASE)
SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\b1//0[0-9A-Za-z_\-]{20,}"),
    re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}"),
    # A quoted value, or an unquoted one mixing lowercase letters and digits (not a PLACEHOLDER or a name).
    re.compile(r"\b(developer_token|client_secret|refresh_token|api_key|password)\b[ \t]*[:=][ \t]*"
               r"(['\"][A-Za-z0-9_\-/+.]{12,}['\"]|(?=[A-Za-z0-9_\-/+.]*[0-9])(?=[A-Za-z0-9_\-/+.]*[a-z])[A-Za-z0-9_\-/+.]{16,})",
               re.IGNORECASE),
)


def looks_secret(text: str) -> bool:
    """A key, token or password in text: a known secret shape, or a URL with a password to a real host."""
    if any(pattern.search(text) for pattern in SECRET_PATTERNS):
        return True
    return any(not EXAMPLE_HOSTS.search(match.group(1)) for match in CREDENTIAL_URL.finditer(text))


@dataclass(frozen=True)
class Finding:
    level: str  # "error" blocks confirmation; "warning" is shown to the admin
    message: str


def check_package(package_dir: Path, manifest: PackageManifest, *, uploaded: bool,
                  cli_commands: set[str] | None = None) -> list[Finding]:
    """`cli_commands`: the `./bob` subcommands a built-in plugin may declare as `bob <name>`."""
    findings: list[Finding] = []
    findings += _check_capabilities(manifest, uploaded)
    findings += _check_commands(package_dir, manifest, None if uploaded else cli_commands)
    findings += _check_skills(package_dir)
    findings += _check_unused_inputs(manifest)
    findings += _check_secrets(package_dir)
    findings += _check_reach(manifest)
    return findings


def _check_reach(manifest: PackageManifest) -> list[Finding]:
    """Programs it needs must be on this server; hosts it calls are shown for the Admin to review."""
    import shutil

    findings = [Finding("error", f"needs the program '{name}', which is not installed on this server")
                for name in manifest.binaries if not shutil.which(name)]
    if manifest.network:
        findings.append(Finding("warning", "its commands can reach the network (declared hosts: "
                                           + ", ".join(manifest.network) + "); review that before going live"))
    return findings


def has_errors(findings: list[Finding]) -> bool:
    return any(finding.level == "error" for finding in findings)


def command_script(template: str, package_dir: Path | None = None) -> str | None:
    """The package-relative script a command runs, or None if it is not `python <script.py> ...` or
    `python -m <module> ...` (a module of the package: <module>.py, or a folder with __main__.py)."""
    try:
        parts = shlex.split(template)
    except ValueError:
        return None
    if len(parts) >= 3 and parts[:2] == ["python", "-m"] and all(p.isidentifier() for p in parts[2].split(".")):
        module = parts[2].replace(".", "/")
        folder = f"{module}/__main__.py"
        return folder if package_dir is not None and (package_dir / folder).is_file() else f"{module}.py"
    if len(parts) < 2 or parts[0] != "python" or not parts[1].endswith(".py"):
        return None
    return parts[1]


def _check_capabilities(manifest: PackageManifest, uploaded: bool) -> list[Finding]:
    """A plugin that changes things does so only in its `*-apply` commands, which run only through make_live: after
    a user approved the exact proposal, and only for people with READ & WRITE on the resource. The Admin approves
    the plugin knowing that."""
    findings = []
    changes = manifest.writes != "none" or bool(manifest.proposals)
    applies = sorted(name for name in manifest.commands if name.endswith("-apply"))
    if changes and not applies:
        findings.append(Finding("error", "It says it changes things (writes or proposals) but has no *-apply "
                                         "command. Changes are made only by commands named <kind>-apply, which Bob "
                                         "runs only after a user approved the exact proposal."))
    if applies and not changes:
        findings.append(Finding("error", f"{', '.join(applies)} would make changes, but package.yaml does not say "
                                         "what it changes: list it under writes (and its proposal kinds under "
                                         "proposals)."))
    if not uploaded:
        return findings
    if changes and applies:
        findings.append(Finding("warning", f"It can change things after approval ({manifest.writes}; through "
                                           f"{', '.join(applies)}). A change goes live only when a user approves "
                                           "the exact proposal, and only people with READ & WRITE access to the "
                                           "resource can do that. Review it before approving."))
    if manifest.connection:
        findings.append(Finding("error", "Uploaded packages cannot declare a connection. Connections are "
                                         "provided by Bob for the plugins that ship with it."))
    return findings


def _check_commands(package_dir: Path, manifest: PackageManifest, cli_commands: set[str] | None) -> list[Finding]:
    findings = []
    root = package_dir.resolve()
    for name, template in manifest.commands.items():
        if SHELL_CHARACTERS & set(template.replace("{", "").replace("}", "")):
            findings.append(Finding("error", f"Command '{name}' contains shell symbols (; | & ` $ < >). "
                                             "A command runs one Python script with its arguments only."))
            continue
        if cli_commands is not None and template.startswith("bob "):
            if template.split()[1] not in cli_commands:
                findings.append(Finding("error", f"Command '{name}' runs ./bob {template.split()[1]}, which does not exist"))
            continue
        script = command_script(template, root)
        if not script:
            findings.append(Finding("error", f"Command '{name}' must look like: python tools/<script>.py --option value"))
            continue
        path = (package_dir / script).resolve()
        if PurePosixPath(script).is_absolute() or root not in path.parents or not path.is_file():
            findings.append(Finding("error", f"Command '{name}' runs {script}, which is not in the package"))
        for placeholder in command_placeholders(template):
            if placeholder.startswith("inputs.") and placeholder.split(".", 1)[1] not in manifest.input_names:
                findings.append(Finding("error", f"Command '{name}' needs input '{placeholder[7:]}', which is not declared"))
    return findings


def _check_skills(package_dir: Path) -> list[Finding]:
    skills = sorted(skills_root(package_dir).glob("*/SKILL.md"))
    if not skills:
        return [Finding("error", "A plugin needs at least one skill: skills/<name>/SKILL.md (or .agents/skills/)")]
    findings = []
    for skill in skills:
        if not read_frontmatter(skill).get("description"):
            findings.append(Finding("error", f"{skill.relative_to(package_dir).as_posix()} needs a description "
                                             "at the top (Bob uses it to decide when to use the skill)"))
    return findings


def _check_unused_inputs(manifest: PackageManifest) -> list[Finding]:
    used = {p.split(".", 1)[1] for t in manifest.commands.values() for p in command_placeholders(t)
            if p.startswith("inputs.")}
    return [Finding("warning", f"Input '{name}' is not used by any command") for name in
            sorted(manifest.input_names - used)]


def _check_secrets(package_dir: Path) -> list[Finding]:
    findings = []
    for path in sorted(package_dir.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        text = path.read_text(errors="replace")
        if looks_secret(text):
            findings.append(Finding("error", f"{path.relative_to(package_dir).as_posix()} looks like it contains a "
                                             "password, key or token. Remove it before uploading."))
    return findings
