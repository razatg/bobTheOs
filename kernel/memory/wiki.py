"""The client wiki: one wiki per client, shown to each conversation through a filtered view.

Layout under `<state>/clients/<client>/wiki/`:
  <resource folder>/   pages about one resource (named by the resource's own identifier)
  shared/              pages that draw on several resources; each is tagged in its front matter:
                           ---
                           resources: [1234567890, irf-india]
                           ---
  anything else        kept, but shown in no conversation (e.g. self-improvement notes)

A conversation's view links the folders of resources the user may open, copies the shared pages
whose tags are all among them, and is saved back when the job ends. A shared page saved without
tags, or with tags the user cannot see, is tagged with the resources the conversation could see,
so it never becomes visible to someone who lacks access to what it was drawn from.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

SHARED = "shared"
INDEX = "Index.md"
MANIFEST = ".view.json"
_FRONT = re.compile(r"\A---\n(.*?)\n---\n?", re.S)


def client_wiki(state_root: Path, client_instance_id: str) -> Path:
    return state_root / "clients" / client_instance_id / "wiki"


def wiki_folder(external_id: str, resource_id: str) -> str:
    """The resource's folder name: its own identifier (an account number, a dataset slug), else its Bob id."""
    clean = external_id.strip()
    digits = clean.replace("-", "")
    return (digits if digits.isdigit() else clean) or resource_id


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-") or "resource"


def page_tags(text: str) -> list[str]:
    import yaml

    match = _FRONT.match(text)
    if not match:
        return []
    try:
        data = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        return []
    tags = data.get("resources") if isinstance(data, dict) else None
    if isinstance(tags, (str, int)):
        tags = [tags]
    return [str(tag).replace("-", "") if str(tag).replace("-", "").isdigit() else str(tag)
            for tag in tags or [] if str(tag).strip()]


def with_tags(text: str, tags: list[str]) -> str:
    import yaml

    match = _FRONT.match(text)
    data = {}
    if match:
        try:
            loaded = yaml.safe_load(match.group(1))
            data = loaded if isinstance(loaded, dict) else {}
        except yaml.YAMLError:
            data = {}
        text = text[match.end():]
    data["resources"] = sorted(tags)
    return "---\n" + yaml.safe_dump(data, sort_keys=False, allow_unicode=True).strip() + "\n---\n" + text


def build_view(view: Path, wiki: Path, folders: dict[str, str]) -> None:
    """Make `view` show the folders (folder -> resource name) and the shared pages they cover."""
    _remove(view)
    view.mkdir(parents=True)
    wiki.mkdir(parents=True, exist_ok=True)
    for folder in folders:
        (wiki / folder).mkdir(exist_ok=True)
        (view / folder).symlink_to(wiki / folder, target_is_directory=True)
    copied = {}
    shared_source = wiki / SHARED
    for page in sorted(shared_source.rglob("*.md")) if shared_source.exists() else []:
        tags = page_tags(page.read_text(errors="replace"))
        if not tags or not set(tags) <= set(folders) or page.is_symlink():
            continue
        relative = page.relative_to(shared_source)
        target = view / SHARED / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(page, target)
        copied[relative.as_posix()] = _digest(target)
    (view / SHARED).mkdir(exist_ok=True)
    (view / SHARED / INDEX).write_text(_shared_index(view / SHARED))
    (view / INDEX).write_text(_root_index(folders))
    (view / MANIFEST).write_text(json.dumps({"folders": sorted(folders), "shared": copied}))


def save_view(view: Path, wiki: Path) -> list[str]:
    """Copy new or changed shared pages back to the client wiki; returns their relative paths."""
    try:
        manifest = json.loads((view / MANIFEST).read_text())
    except (OSError, ValueError):
        return []
    folders, before = set(manifest["folders"]), manifest["shared"]
    pages = sorted((view / SHARED).rglob("*")) if (view / SHARED).exists() else []
    saved = [relative for relative in (_save_shared(page, view, wiki, folders, before) for page in pages) if relative]
    for entry in view.iterdir():
        if entry.name not in folders and entry.name not in {SHARED, INDEX, MANIFEST} and not entry.is_symlink():
            _merge(entry, wiki / entry.name)  # kept for the record, shown in no conversation
    return saved


def _save_shared(page: Path, view: Path, wiki: Path, folders: set[str], before: dict[str, str]) -> str | None:
    relative = page.relative_to(view / SHARED).as_posix()
    if page.is_symlink() or not page.is_file() or relative == INDEX or before.get(relative) == _digest(page):
        return None
    target = wiki / SHARED / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if page.suffix.lower() == ".md":
        text = page.read_text(errors="replace")
        tags = [tag for tag in page_tags(text) if tag in folders] or sorted(folders)
        target.write_text(with_tags(text, tags))
    else:
        shutil.copyfile(page, target)
    return relative


def _merge(source: Path, target: Path) -> None:
    if source.is_dir():
        shutil.copytree(source, target, dirs_exist_ok=True, symlinks=False,
                        ignore=lambda folder, names: [n for n in names if (Path(folder) / n).is_symlink()])
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _root_index(folders: dict[str, str]) -> str:
    lines = ["# Wiki", "", "Pages about one resource live in its folder; pages that draw on several live in",
             "`shared/` and list those resources in their front matter (`resources: [...]`).", ""]
    lines += [f"- [{name}]({folder}/Index.md) — `{folder}/`" for folder, name in sorted(folders.items(), key=lambda x: x[1])]
    lines.append(f"- [Shared pages]({SHARED}/Index.md) — `{SHARED}/`")
    return "\n".join(lines) + "\n"


def _shared_index(shared: Path) -> str:
    lines = ["# Shared pages", ""]
    for page in sorted(shared.rglob("*.md")):
        if page.name == INDEX:
            continue
        title = next((line.lstrip("# ").strip() for line in page.read_text(errors="replace").splitlines()
                      if line.startswith("#")), page.stem)
        lines.append(f"- [{title}]({page.relative_to(shared).as_posix()})")
    if len(lines) == 2:
        lines.append("No shared pages yet.")
    return "\n".join(lines) + "\n"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
