"""Build a conversation's workspace from every package in scope.

The workspace holds the skills of those packages and Bob's own (for Codex and Claude), one generated
`AGENTS.md` (Bob's rules, what is in this conversation, each package's rules), `CLAUDE.md`, `SOUL.md`
and a `./bob` launcher. The wiki view is added by the caller. It never holds credentials.
"""

from __future__ import annotations

import json
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from kernel.catalog.draft import read_frontmatter
from kernel.catalog.upload import skills_root
from kernel.handoff import HANDOFF_TYPES

KERNEL_RULES = Path(__file__).with_name("kernel_agents.md")
HARNESS_SKILL_DIRS = (Path(".agents") / "skills", Path(".claude") / "skills")
# Left in a reused folder by Bob's older Google Ads runtime (before it ran as a plugin); removed.
STALE_ENTRIES = (".bob", "data", "garf", "validation", "logs", "decisions", "search", "pyproject.toml")


@dataclass(frozen=True)
class ScopeResource:
    name: str
    folder: str          # its folder in the client wiki
    permission: str      # read | read_write
    focus: bool = False  # the resource picked in the chat
    goals: dict = field(default_factory=dict)   # what the client wants from it, as the Admin entered it


@dataclass(frozen=True)
class ScopePackage:
    name: str
    use_when: str
    package_dir: Path    # holds skills/ and an optional AGENTS.md
    resources: tuple[ScopeResource, ...]
    skip_skills: frozenset[str] = field(default_factory=frozenset)
    version: str = ""
    produces: tuple[str, ...] = ()       # kinds of work it makes (analysis, creative, ...) and files it hands over
    knowledge: tuple = ()                # KnowledgeSpec: pages it brings for Bob's memory
    accepts: tuple[str, ...] = ()        # files from other plugins it takes (kernel.handoff)
    secrets: tuple[str, ...] = ()        # set per client by the Admin; never shown to Bob
    needs_resources: bool = True         # False: needs no data; everyone in the client may use it
    personal: bool = False               # only its author's chats; no network or secrets until shared
    label: str = ""                      # the name people see, when the Admin renamed it
    commands: dict = field(default_factory=dict)   # {command: {about, args}} for those its package.yaml describes


def prepare_workspace(workspace: Path, packages: list[ScopePackage], app_root: Path, kernel_skills: Path) -> Path:
    workspace.mkdir(parents=True, exist_ok=True)
    for name in STALE_ENTRIES:
        _remove(workspace / name)
    _copy_skills(workspace, packages, kernel_skills)
    (workspace / "AGENTS.md").write_text(agents_text(packages))
    # Claude Code reads CLAUDE.md, not AGENTS.md, when both exist; the import loads the same instructions.
    (workspace / "CLAUDE.md").write_text("# CLAUDE.md\n\n@AGENTS.md\n")
    soul = app_root / "SOUL.md"
    if soul.exists():
        shutil.copyfile(soul, workspace / "SOUL.md")
    launcher = app_root / "bob"
    if launcher.exists():
        local = workspace / "bob"
        _remove(local)
        local.write_text(f'#!/bin/sh\nexec {shlex.quote(str(launcher))} "$@"\n')
        local.chmod(0o755)
    return workspace


def agents_text(packages: list[ScopePackage]) -> str:
    text = KERNEL_RULES.read_text() + "\n## In this conversation\n\n"
    if not packages:
        text += "No plugin resources are available to this user yet. Say so and suggest asking the Admin.\n"
    for package in packages:
        text += _heading(package) + _commands(package) + _exchange(package)
        if package.personal:
            text += ("Personal: this user built it and only they can use it. It works on the files they give it, "
                     "with no internet and no keys, until their Admin makes it available to the client.\n\n")
        elif not package.needs_resources:
            text += ("It needs no resources. Its work is saved with what it was made for (pass `--for <resource>` "
                     "when that is not clear from the files it was given).\n\n")
        else:
            text += _resources(package)
    for package in packages:
        rules = package.package_dir / "AGENTS.md"
        if rules.exists():
            text += (f"## Rules of plugin `{package.name}`\n\nFor its subject matter; Bob's rules above win.\n\n"
                     + _demote_headings(rules.read_text(errors="replace")) + "\n")
    return text


def _resources(package: ScopePackage) -> str:
    text = "Resources" + (" (name one with `--resource \"<name>\"`)" if len(package.resources) > 1 else "") + ":\n"
    for resource in package.resources:
        focus = " — **focus of this chat**" if resource.focus else ""
        goals = f", goals {json.dumps(resource.goals, ensure_ascii=False, sort_keys=True)}" if resource.goals else ""
        text += f"- {resource.name}: permission {resource.permission}{focus}{goals}\n"
    return text + "\n"


def _heading(package: ScopePackage) -> str:
    """The plugin's section title; a plugin the Admin renamed shows the name people use, and its id."""
    where = f"Its files are in `{package.package_dir}` (links in its skills start there).\n\n"
    if not package.label or package.label == package.name:
        return f"### Plugin `{package.name}`\n\nUse when: {package.use_when}\n\n{where}"
    return (f"### Plugin {package.label} (id `{package.name}`)\n\nUse when: {package.use_when}\n\n"
            f"People call it {package.label}; use that name with them.\n\n{where}")


def _commands(package: ScopePackage) -> str:
    """One line per command its package.yaml describes; its options come with `help <command>` (command_help)."""
    if not package.commands:
        return ("Its docs run `python ...`: pass that to `bob_plugin_run` as the command, and Bob runs it in the "
                "plugin's folder.\n\n")
    return "Its commands:\n" + "".join(command_help(name, info) for name, info in package.commands.items()) + "\n"


def command_help(name: str, info: dict, options: bool = False) -> str:
    """What a command does (its first sentence) or, with `options`, all its package.yaml says about it."""
    about = str(info.get("about") or "")
    text = f"- `{name}`" + (f": {about if options else about.split('. ')[0].rstrip('.')}" if about else "") + "\n"
    for arg, spec in (info.get("args") or {}).items() if options else ():
        kind = "/".join(str(c) for c in spec["choices"]) if spec.get("choices") else spec.get("type", "text")
        extra = " (required)" if spec.get("required") else (f" (default {spec['default']})" if "default" in spec else "")
        text += f"  - `--{arg}` {kind}{extra}: {spec.get('about', '')}\n"
    return text


def _exchange(package: ScopePackage) -> str:
    """What the plugin makes and takes, in Bob's handoff formats (kernel.handoff), so Bob can chain plugins."""
    made = [kind for kind in package.produces if kind not in HANDOFF_TYPES]
    lines = []
    if made:
        lines.append(f"Its work is saved as: {', '.join(made)}.")
    handed = [kind for kind in package.produces if kind in HANDOFF_TYPES]
    if handed:
        lines.append(f"It writes {', '.join(f'`{kind}` files' for kind in handed)} that other plugins can take.")
    if package.accepts:
        lines.append(f"It takes {', '.join(f'`{kind}` files' for kind in package.accepts)}: pass the file's path as "
                     "an option and Bob copies it, and every file it lists, into the run.")
    return "".join(f"{line}\n" for line in lines) + ("\n" if lines else "")


def skill_index(skills_root: Path) -> str:
    lines = ["# Skill index", "", "Use the skill whose description fits the question.", ""]
    for skill in sorted(skills_root.glob("*/SKILL.md")):
        description = read_frontmatter(skill).get("description", "")
        lines.append(f"- [{skill.parent.name}]({skill.parent.name}/SKILL.md): {description}")
    return "\n".join(lines) + "\n"


def _copy_skills(workspace: Path, packages: list[ScopePackage], kernel_skills: Path) -> None:
    sources = [(kernel_skills, frozenset())] + [(skills_root(p.package_dir), p.skip_skills) for p in packages]
    for relative in HARNESS_SKILL_DIRS:
        target = workspace / relative
        _remove(target)
        target.mkdir(parents=True)
        for root, skip in sources:
            for skill in sorted(root.glob("*/SKILL.md")) if root.is_dir() else []:
                folder = skill.parent
                if folder.name in skip or (target / folder.name).exists():
                    continue
                shutil.copytree(folder.resolve(), target / folder.name, copy_function=shutil.copyfile)
        for folder in [target, *(p for p in target.rglob("*") if p.is_dir())]:
            folder.chmod(0o755)  # uploaded packages are read-only; the workspace copy is not
        (target / "INDEX.md").write_text(skill_index(target))


def _demote_headings(text: str) -> str:
    return "\n".join(f"##{line}" if line.startswith("#") else line for line in text.splitlines()) + "\n"


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
