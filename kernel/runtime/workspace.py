"""Build the workspace for a conversation scoped to one package resource.

The workspace holds the package's skills (for Codex and Claude), Bob's rules plus the package's
rules, a `./bob` launcher, and the resource's wiki. It holds no other client data and no credentials.
"""

from __future__ import annotations

import shlex
import shutil
from dataclasses import dataclass
from pathlib import Path

from kernel.catalog.draft import read_frontmatter
from kernel.runtime.run import ResourcePaths

TEMPLATE = Path(__file__).with_name("package_agents.md")
# Anything a Google Ads workspace may contain; removed so a reused folder never leaks it.
FOREIGN_ENTRIES = (".bob", "data", "garf", "validation", "logs", "decisions", "search", ".wings-it")


@dataclass(frozen=True)
class PackageContext:
    package_name: str
    package_dir: Path
    use_when: str
    resource_name: str


def prepare_package_workspace(conversation_root: Path, context: PackageContext, resource: ResourcePaths,
                              app_root: Path) -> Path:
    workspace = conversation_root / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    for name in FOREIGN_ENTRIES:
        _remove(workspace / name)
    _copy_skills(context.package_dir / "skills", workspace)
    (workspace / "AGENTS.md").write_text(_agents_text(context))
    (workspace / "CLAUDE.md").write_text("# CLAUDE.md\n\nFollow `AGENTS.md`. It holds all instructions.\n")
    soul = app_root / "SOUL.md"
    if soul.exists():
        shutil.copyfile(soul, workspace / "SOUL.md")
    resource.wiki.mkdir(parents=True, exist_ok=True)
    _link(workspace / "wiki", resource.wiki)
    launcher = app_root / "bob"
    if launcher.exists():
        local = workspace / "bob"
        _remove(local)
        local.write_text(f'#!/bin/sh\nexec {shlex.quote(str(launcher))} "$@"\n')
        local.chmod(0o755)
    return workspace


def skill_index(skills_root: Path) -> str:
    lines = ["# Skill index", "", "Use the skill whose description fits the question.", ""]
    for skill in sorted(skills_root.glob("*/SKILL.md")):
        description = read_frontmatter(skill).get("description", "")
        lines.append(f"- [{skill.parent.name}]({skill.parent.name}/SKILL.md): {description}")
    return "\n".join(lines) + "\n"


def _copy_skills(source: Path, workspace: Path) -> None:
    for target in (workspace / ".agents" / "skills", workspace / ".claude" / "skills"):
        _remove(target)
        shutil.copytree(source, target, copy_function=shutil.copyfile)
        for folder in [target, *(p for p in target.rglob("*") if p.is_dir())]:
            folder.chmod(0o755)  # the package itself is read-only; the workspace copy is not
        (target / "INDEX.md").write_text(skill_index(target))


def _agents_text(context: PackageContext) -> str:
    text = TEMPLATE.read_text()
    text += (f"\n## This conversation\n\nResource: **{context.resource_name}** "
             f"(package `{context.package_name}`).\nThe package is for: {context.use_when}\n")
    package_rules = context.package_dir / "AGENTS.md"
    if package_rules.exists():
        text += ("\n## Package rules\n\nThe package's own guide follows. Where it names scripts, run the "
                 "matching `./bob run` command instead; where it conflicts with Bob's rules above, Bob's "
                 "rules win.\n\n" + _demote_headings(package_rules.read_text(errors="replace")))
    return text


def _demote_headings(text: str) -> str:
    return "\n".join(f"##{line}" if line.startswith("#") else line for line in text.splitlines()) + "\n"


def _link(link: Path, target: Path) -> None:
    _remove(link)
    link.symlink_to(target, target_is_directory=True)


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
