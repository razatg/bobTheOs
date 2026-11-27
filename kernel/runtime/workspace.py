"""Build a conversation's workspace from every package in scope.

The workspace holds the skills of those packages and Bob's own (for Codex and Claude), one generated
`AGENTS.md` (Bob's rules, what is in this conversation, each package's rules), `CLAUDE.md`, `SOUL.md`
and a `./bob` launcher. The wiki view and any engineered package's runtime files are added by the
caller. It never holds credentials.
"""

from __future__ import annotations

import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from kernel.catalog.draft import read_frontmatter
from kernel.catalog.upload import skills_root
from kernel.handoff import HANDOFF_TYPES

KERNEL_RULES = Path(__file__).with_name("kernel_agents.md")
HARNESS_SKILL_DIRS = (Path(".agents") / "skills", Path(".claude") / "skills")
# Left in a reused folder by an engineered package; removed when none is in scope.
ENGINEERED_ENTRIES = (".bob", "data", "garf", "validation", "logs", "decisions", "search", ".wings-it", "pyproject.toml")


@dataclass(frozen=True)
class ScopeResource:
    name: str
    folder: str          # its folder in the client wiki
    permission: str      # read | read_write
    focus: bool = False  # the resource picked in the chat


@dataclass(frozen=True)
class ScopePackage:
    name: str
    use_when: str
    package_dir: Path    # holds skills/ and an optional AGENTS.md
    engineered: bool     # True: `./bob <command>`; False: `./bob run <name> <command>`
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


def prepare_workspace(workspace: Path, packages: list[ScopePackage], app_root: Path, kernel_skills: Path) -> Path:
    workspace.mkdir(parents=True, exist_ok=True)
    if not any(package.engineered for package in packages):
        for name in ENGINEERED_ENTRIES:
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
        how = "`./bob <command>`" if package.engineered else f"the `bob_plugin_run` tool, plugin `{package.name}`"
        text += _heading(package, how)
        if not package.engineered:
            text += (f"Its files are in `{package.package_dir}` (links in its skills are relative to that folder). "
                     f"Where its docs run `python`, `python3` or `.venv/bin/python`, call `bob_plugin_run` with plugin "
                     f"`{package.name}` and command `python ...`: Bob runs it inside the plugin's folder.\n\n")
        text += _exchange(package)
        if package.personal:
            text += ("Personal: this user built it and only they can use it. It works on the files they give it, "
                     "with no internet and no keys, until their Admin makes it available to the client.\n\n")
            continue
        if not package.needs_resources:
            text += ("It needs no resources: everyone in this client can use it. Its work is saved with what it "
                     "was made for (pass `--for <resource>` when that is not clear from the files it was given).\n\n")
            continue
        text += "Resources:\n"
        for resource in package.resources:
            focus = " — **focus of this chat**" if resource.focus else ""
            text += f"- {resource.name}: wiki folder `wiki/{resource.folder}/`, permission {resource.permission}{focus}\n"
        if not package.engineered and len(package.resources) > 1:
            text += f"\nName the resource with `--resource \"<name>\"` when running `{package.name}` commands.\n"
        text += "\n"
    for package in packages:
        rules = package.package_dir / "AGENTS.md"
        if rules.exists():
            text += (f"## Rules of plugin `{package.name}`\n\nThey apply to its subject matter; where they conflict "
                     "with Bob's rules above, Bob's rules win (its setup and credential steps do not apply here). "
                     "Run its code with the `bob_plugin_run` tool as described above.\n\n" + _demote_headings(rules.read_text(errors="replace")) + "\n")
    return text


def _heading(package: ScopePackage, how: str) -> str:
    """The plugin's section title; a plugin the Admin renamed shows the name people use, and its id."""
    if not package.label or package.label == package.name:
        return f"### Plugin `{package.name}` (commands: {how})\n\nUse when: {package.use_when}\n\n"
    return (f"### Plugin {package.label} (id `{package.name}`) (commands: {how})\n\nUse when: {package.use_when}\n\n"
            f"People call it {package.label}; use that name with them.\n\n")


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
