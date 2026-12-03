"""Bob's memory calls for a turn (the `bob_memory_save` tool): the one way a brain writes the wiki."""

from __future__ import annotations

import os
from pathlib import Path

from kernel.errors import die
from kernel.memory.provenance import job_provenance
from kernel.memory.wiki import (KINDS, VIEWABLE, MemoryError, Page, Provenance, attachment_path, client_wiki,
                                save_page, show_in_view)
FILE_NOTE = ("Each attached file has its own link in `files`: put the link for any file the person asked for in "
             "your reply (a page link is not a file link). It opens the file with a DOWNLOAD button; say a CSV "
             "opens in Excel or any spreadsheet app.")


def save_from_turn(kind: str, title: str, body: str, *, period: str = "", resource: str = "",
                   files: list[str] | None = None, environment: dict[str, str] | None = None,
                   tool_plugins: dict[str, str | None] | None = None) -> dict[str, object]:
    env = environment if environment is not None else dict(os.environ)
    if kind not in KINDS:
        die(f"kind must be one of: {', '.join(KINDS)}")
    root, client = env.get("BOB_SHARED_STATE_ROOT", ""), env.get("BOB_CLIENT_INSTANCE_ID", "")
    if not root or not client:
        die("the client wiki is not available in this conversation")
    provenance, names = job_provenance(env, tool_plugins or {})
    if kind == "about" and resource:
        provenance = _about(provenance, resource, names)
    page = Page(kind, title, body, period, [_workspace_file(name, env) for name in files or []])
    try:
        path = save_page(client_wiki(Path(root), client), page, provenance, names)
    except MemoryError as exc:
        die(str(exc))
    _show(env, client_wiki(Path(root), client), path)
    saved = {"saved": path, "title": title.strip(), "drew_on": [names.get(f, f) for f in provenance.folders],
             "link": f"[[artifact:wiki/{path}|{title.strip()}]]",
             "note": "Saved. Put the link in your reply; do not mention folders or paths."}
    if page.files:
        saved["files"] = file_links(path, [source.name for source in page.files])
        saved["note"] += " " + FILE_NOTE
    return saved


def file_links(page: str, names: list[str]) -> dict[str, str]:
    """A link to each file attached to a saved page, by name; files the viewer can't open say so."""
    return {name: f"[[artifact:wiki/{attachment_path(page, name)}|{Path(name).name}]]"
            if Path(name).suffix.lower() in VIEWABLE else "no link: the wiki can't open this type of file"
            for name in names}


def _about(provenance: Provenance, resource: str, names: dict[str, str]) -> Provenance:
    from kernel.memory.wiki import Source

    folder = next((folder for folder, name in names.items() if name.casefold() == resource.strip().casefold()
                   or folder == resource.strip()), None)
    if not folder:
        die(f"no resource called '{resource}' in this client")
    return Provenance(sources=(Source(folder, names[folder], ""),), method=provenance.method,
                      thread=provenance.thread, saved_by=provenance.saved_by)


def _workspace_file(name: str, env: dict[str, str]) -> Path:
    """A file the turn made: inside the conversation workspace or its state folder, never the wiki copy."""
    exploration, state = env.get("BOB_EXPLORATION_DIR", ""), env.get("BOB_STATE_ROOT", "")
    roots = [Path(value).resolve() for value in (str(Path(exploration).parent) if exploration else "", state) if value]
    for root in roots:
        path = (root / name).resolve()
        inside = next((r for r in roots if path.is_relative_to(r)), None)
        if inside and path.relative_to(inside).parts[:1] != ("wiki",) and path.is_file():
            return path
    die(f"{name} is not a file in this conversation's workspace")


def save_result(result: dict, result_dir: Path, provenance: Provenance, names: dict[str, str],
                environment: dict[str, str]) -> dict[str, object]:
    """A plugin command's result.json, saved the same way as a page Bob saves (kernel.runtime.handover)."""
    root, client = environment.get("BOB_SHARED_STATE_ROOT", ""), environment.get("BOB_CLIENT_INSTANCE_ID", "")
    if not root or not client:
        raise MemoryError("the client wiki is not available here")
    kind, title = str(result.get("kind", "")), str(result.get("title", "")).strip()
    if kind not in KINDS:
        raise MemoryError(f"result kind must be one of: {', '.join(KINDS)}")
    body = str(result.get("body") or "")
    if result.get("body_file"):
        body = _inside(result_dir, str(result["body_file"])).read_text(errors="replace")
    attachments = {name: _inside(result_dir, name) for name in result.get("files") or []}
    page = Page(kind, title, body, str(result.get("period") or ""), attachments=attachments,
                editable=bool(result.get("editable")), key=str(result.get("key") or ""))
    wiki = client_wiki(Path(root), client)
    path = save_page(wiki, page, provenance, names)
    _show(environment, wiki, path)
    saved = {"saved": path, "title": title, "link": f"[[artifact:wiki/{path}|{title}]]"}
    if attachments:
        saved["folder"] = f"wiki/{Path(path).with_suffix('.files').as_posix()}/"
        saved["files"] = file_links(path, list(attachments))
    return saved


def _inside(folder: Path, name: str) -> Path:
    path = (folder / name).resolve()
    if not path.is_relative_to(folder.resolve()) or not path.is_file():
        raise MemoryError(f"{name} is not a file the command left in its result folder")
    return path


def _show(env: dict[str, str], wiki: Path, relative: str) -> None:
    state = env.get("BOB_STATE_ROOT", "")
    if state:
        show_in_view(Path(state) / "wiki", wiki, relative)
