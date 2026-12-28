"""The client wiki: Bob's memory, owned by the kernel.

Layout under `<state>/clients/<client>/wiki/`:
  Index.md        written by the kernel after every save
  client/         the business: goals, glossary, key events; `brand/` and brand-level `creatives/`
  metrics/        one page per metric
  <resource>/     one folder per resource (an ad account, a dataset): `About.md`, its info page that
                  people edit and Bob reads as guidance, and one folder per kind of work aimed at it:
                  analyses/, proposals/, reviews/, creatives/, reports/ (created by the first page of that kind)
  cross/          work that drew on several resources, with the same kind folders

Everyone in the client may read all of it. Only the kernel writes it: Bob saves through `save_page`
(the `bob_memory_save` tool), which places the page from what the turn actually used and writes its
provenance header; users edit through Bob's server; and Bob's built-in plugins' commands write into the
folders of the resources they work on in that turn. A conversation sees a read-only copy (`build_view`); nothing a
brain or a plugin writes there is kept.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path

CLIENT, METRICS, CROSS = "client", "metrics", "cross"
LEGACY_SHARED = "shared"
INDEX, ABOUT, HISTORY = "Index.md", "About.md", ".history"
PROPOSAL_FILE = "proposal.json"   # beside a proposal's page: its exact changes, then their receipts
KERNEL_FOLDERS = {CLIENT: "Client", METRICS: "Metrics", CROSS: "Across resources"}
# Work: placed in the folder of the resource(s) the turn used.
WORK_KINDS = {"analysis": "analyses", "proposal": "proposals", "review": "reviews",
              "creative": "creatives", "report": "reports"}
# Knowledge: fixed places.
KNOWLEDGE_KINDS = ("about", "metric", "client", "brand")
KINDS = (*WORK_KINDS, *KNOWLEDGE_KINDS)
KERNEL_WRITABLE = ("_self-improve",)   # Bob's own writable corner of the wiki: its self-improvement notes
LARGEST_COPIED_FILE = 5 * 1024 * 1024
_FRONT = re.compile(r"\A---\n(.*?)\n---\n?", re.S)


class MemoryError(ValueError):
    """A save the kernel refuses; the message is safe to show."""


@dataclass(frozen=True)
class Source:
    folder: str
    name: str
    plugin: str
    version: str = ""

    def label(self) -> str:
        if not self.plugin:
            return self.name
        return f"{self.name} ({self.plugin}{' v' + self.version if self.version else ''})"


@dataclass(frozen=True)
class Provenance:
    sources: tuple[Source, ...] = ()
    method: tuple[str, ...] = ()
    thread: str = ""
    saved_by: str = ""
    origin: str = "chat"          # chat | plugin knowledge

    @property
    def folders(self) -> list[str]:
        return sorted({source.folder for source in self.sources})


@dataclass
class Page:
    kind: str
    title: str
    body: str
    period: str = ""
    files: list[Path] = field(default_factory=list)
    attachments: dict[str, Path] = field(default_factory=dict)  # relative name -> file (keeps sub-folders)
    editable: bool = False   # people may edit it on the Artifacts screen
    key: str = ""            # names the page instead of the title (a plugin's run keeps one page per run)


def client_wiki(state_root: Path, client_instance_id: str) -> Path:
    return state_root / "clients" / client_instance_id / "wiki"


def wiki_folder(external_id: str, resource_id: str) -> str:
    """The resource's folder name: its own identifier (an account number, a dataset slug), else its Bob id."""
    clean = external_id.strip()
    digits = clean.replace("-", "")
    return (digits if digits.isdigit() else clean) or resource_id


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")[:80].strip("-") or "page"


# ------------------------------------------------------------------------------------------ placement

def place(kind: str, title: str, folders: list[str], today: date | None = None, key: str = "") -> str:
    """Where a page goes, from its kind and the resource folders the turn drew on."""
    if kind in WORK_KINDS:
        base = folders[0] if len(folders) == 1 else CROSS if folders else CLIENT
        return f"{base}/{WORK_KINDS[kind]}/{(today or date.today()).isoformat()}-{slug(key or title)}.md"
    if kind == "about":
        if len(folders) != 1:
            raise MemoryError("an About page describes exactly one resource; use it after working with that one only")
        return f"{folders[0]}/{ABOUT}"
    if kind == "metric":
        return f"{METRICS}/{slug(title)}.md"
    if kind == "client":
        return f"{CLIENT}/{slug(title)}.md"
    if kind == "brand":
        return f"{CLIENT}/brand/{slug(title)}.md"
    raise MemoryError(f"kind must be one of: {', '.join(KINDS)}")


def save_page(wiki: Path, page: Page, provenance: Provenance, names: dict[str, str] | None = None,
              today: date | None = None) -> str:
    """Write one page where the kernel places it, with its provenance header; returns its path."""
    if not page.title.strip() or not page.body.strip():
        raise MemoryError("a page needs a title and a body")
    relative = place(page.kind, page.title.strip(), provenance.folders, today, page.key)
    target = wiki / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    superseded = _retire(target, page.kind)
    attachments = {**{source.name: source for source in page.files}, **page.attachments}
    body = _list_attachments(_link_attachments(_body(page), target, attachments), target, attachments)
    target.write_text(_header(page, provenance, superseded) + body, encoding="utf-8")
    if attachments:
        _attach(attachments, target.with_suffix(".files"))
    write_index(wiki, names or {})
    return relative


def ensure_page(wiki: Path, page: Page, provenance: Provenance, names: dict[str, str] | None = None) -> str | None:
    """Save a knowledge page only when there is none yet (a plugin's declared knowledge never overwrites)."""
    relative = place(page.kind, page.title.strip(), provenance.folders)
    if (wiki / relative).exists():
        return None
    return save_page(wiki, page, provenance, names)


def _retire(target: Path, kind: str) -> str:
    """Move the page this one replaces into .history; returns its name for `supersedes`."""
    if kind in WORK_KINDS:
        old = sorted(target.parent.glob(f"????-??-??-{target.stem[11:]}.md"))
    else:
        old = [target] if target.exists() else []
    if not old:
        return ""
    history = target.parent / HISTORY
    history.mkdir(exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    for page in old:
        shutil.move(str(page), history / f"{page.stem}.{stamp}{page.suffix}")
        files = page.with_suffix(".files")
        if files.is_dir() and not files.is_symlink():
            shutil.move(str(files), history / f"{page.stem}.{stamp}.files")
    return old[-1].name


def _header(page: Page, provenance: Provenance, superseded: str) -> str:
    import yaml

    data: dict[str, object] = {"title": page.title.strip(), "kind": page.kind}
    if provenance.sources:
        data["sources"] = [source.label() for source in provenance.sources]
        data["drew_on"] = provenance.folders
    if provenance.method:
        data["method"] = list(provenance.method)
    if page.period.strip():
        data["period"] = page.period.strip()
    data["origin"] = provenance.origin
    if provenance.thread:
        data["thread"] = provenance.thread
    if provenance.saved_by:
        data["saved_by"] = provenance.saved_by
    data["saved_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    if superseded:
        data["supersedes"] = superseded
    if page.editable:
        data["editable"] = True
    return "---\n" + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100).strip() + "\n---\n\n"


def _body(page: Page) -> str:
    body = _FRONT.sub("", page.body.strip()).strip()
    if not body.startswith("# "):
        body = f"# {page.title.strip()}\n\n{body}"
    return body + "\n"


def _attach(files: dict[str, Path], folder: Path) -> None:
    if folder.exists():
        shutil.rmtree(folder)
    for name, source in files.items():
        if source.is_symlink() or not source.is_file() or not _inside_name(name):
            raise MemoryError(f"{name} is not a file Bob can attach")
        target = folder / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)


def _inside_name(name: str) -> bool:
    parts = Path(name).parts
    return bool(parts) and not Path(name).is_absolute() and ".." not in parts and not any(p.startswith(".") for p in parts)


_LINK = re.compile(r"(\]\()([^)\s]+)(\))")


# The file types the wiki viewer opens (and offers to DOWNLOAD); the same list as server/app.py's artifact links.
VIEWABLE = {".md", ".csv", ".png", ".jpg", ".jpeg", ".webp", ".mp4"}


def attachment_path(page: str, name: str) -> str:
    """Where a file attached to a saved page lives in the wiki, next to the page (`<page>.files/<name>`)."""
    return f"{Path(page).with_suffix('.files').as_posix()}/{name}"


def _list_attachments(body: str, target: Path, attachments: dict[str, Path]) -> str:
    """End the page with a link to each attached file the body doesn't already link, so readers can open it."""
    folder = target.with_suffix(".files").name
    missing = [name for name in sorted(attachments) if f"]({folder}/{name})" not in body]
    if not missing:
        return body
    links = "\n".join(f"- [{Path(name).name}]({folder}/{name})" if Path(name).suffix.lower() in VIEWABLE
                      else f"- {Path(name).name}" for name in missing)
    return f"{body.rstrip()}\n\n## Attached files\n\n{links}\n"


def _link_attachments(body: str, target: Path, attachments: dict[str, Path]) -> str:
    """A link written relative to the page's own files (`outputs/a.png`) points into `<page>.files/`."""
    if not attachments:
        return body
    folder = target.with_suffix(".files").name

    def fix(match: re.Match) -> str:
        link = match.group(2)
        name = link[2:] if link.startswith("./") else link
        return f"{match.group(1)}{folder}/{name}{match.group(3)}" if name in attachments else match.group(0)

    return _LINK.sub(fix, body)


def front_matter(path: Path) -> dict[str, object]:
    import yaml

    try:
        match = _FRONT.match(path.read_text(errors="replace"))
        data = yaml.safe_load(match.group(1)) if match else {}
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------------------------- index

def write_index(wiki: Path, names: dict[str, str]) -> None:
    """Index.md: every folder and its pages, newest first; each page once. Work across resources says what it used."""
    migrate(wiki)
    lines = ["# Wiki", "", "Bob's memory for this client, kept by Bob. Everyone in the client can read it.", ""]
    for folder, label in _folders(wiki, names):
        pages = _pages(wiki / folder)
        if not pages:
            continue
        lines += [f"## {label}", ""]
        proposals = [page for page in pages if WORK_KINDS["proposal"] in page.relative_to(wiki / folder).parts[:-1]]
        lines += [f"- [{_title(page)}]({page.relative_to(wiki).as_posix()}){_used(page, names) if folder == CROSS else ''}"
                  for page in pages if page not in proposals]
        lines += _proposal_lines(wiki, proposals)
        lines.append("")
    if len(lines) == 4:
        lines.append("Nothing saved yet.")
    (wiki / INDEX).write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")


def _proposal_lines(wiki: Path, proposals: list[Path]) -> list[str]:
    """Proposals as one line, listing only those not live: a rollout of many proposals is a record, found by
    search and linked from its report, not a page each in the index."""
    if not proposals:
        return []
    waiting = [(page, status) for page in proposals if (status := _proposal_status(page)) != "live"]
    lines = [f"- Proposals: {len(proposals)}, {len(proposals) - len(waiting)} live"
             + ("; not live:" if waiting else "")]
    return lines + [f"  - [{_title(page)}]({page.relative_to(wiki).as_posix()}) · {status} · "
                    f"{datetime.fromtimestamp(page.stat().st_mtime, timezone.utc):%Y-%m-%d}" for page, status in waiting]


def _proposal_status(page: Path) -> str:
    """live, partly live (some changes went live or their outcome is unclear), or waiting for approval."""
    try:
        plan = json.loads((page.with_suffix(".files") / PROPOSAL_FILE).read_text())
    except (OSError, ValueError):
        return "waiting for approval"
    if not isinstance(plan, dict) or not plan.get("apply_results"):
        return "waiting for approval"
    return "live" if plan.get("applied") else "partly live"


def _used(page: Path, names: dict[str, str]) -> str:
    folders = front_matter(page).get("drew_on") or []
    used = [names.get(str(folder), str(folder)) for folder in folders] if isinstance(folders, list) else []
    return f" · uses {', '.join(used)}" if used else ""


LEGACY_ABOUT = "KT.md"


def migrate(wiki: Path) -> None:
    """Older wikis kept work across resources in shared/ (now cross/) and an account's info in KT.md (now About.md)."""
    for kt in wiki.glob(f"*/{LEGACY_ABOUT}"):
        about = kt.with_name(ABOUT)
        if not kt.is_symlink() and not about.exists():
            about.write_text(re.sub(r"\A# Account Knowledge\b", "# Account Info", kt.read_text(errors="replace")),
                             encoding="utf-8")
            kt.unlink()
    legacy = wiki / LEGACY_SHARED
    if not legacy.is_dir() or legacy.is_symlink():
        return
    target = wiki / CROSS
    target.mkdir(parents=True, exist_ok=True)
    for entry in legacy.iterdir():
        if entry.name != INDEX and not (target / entry.name).exists():
            shutil.move(str(entry), target / entry.name)
    shutil.rmtree(legacy, ignore_errors=True)


def _folders(wiki: Path, names: dict[str, str]) -> list[tuple[str, str]]:
    known = [(CLIENT, KERNEL_FOLDERS[CLIENT]), (METRICS, KERNEL_FOLDERS[METRICS])]
    known += sorted(names.items(), key=lambda item: item[1].casefold())
    known.append((CROSS, KERNEL_FOLDERS[CROSS]))
    return known


def _pages(folder: Path) -> list[Path]:
    if not folder.is_dir():
        return []
    pages = [page for page in folder.rglob("*.md") if page.is_file() and not page.is_symlink()
             and not any(part.startswith(".") or part.endswith(".files") for part in page.relative_to(folder).parts)
             and page.name != INDEX]
    return sorted(pages, key=lambda page: page.stat().st_mtime, reverse=True)


def _title(page: Path) -> str:
    title = front_matter(page).get("title")
    if title:
        return str(title)
    for line in page.read_text(errors="replace").splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return page.stem.replace("-", " ")


# ----------------------------------------------------------------------------------------------- view

def build_view(view: Path, wiki: Path, writable: list[str], names: dict[str, str] | None = None) -> None:
    """A conversation's wiki: a read-only copy of the whole client wiki, except the `writable` folders
    (the resources a built-in plugin works on this turn) and Bob's own corners, which are linked so
    Bob's built-in commands can write there."""
    remove(view)
    wiki.mkdir(parents=True, exist_ok=True)
    write_index(wiki, names or {})
    linked = {*writable, *KERNEL_WRITABLE}
    view.mkdir(parents=True)
    for name in sorted(linked):
        (wiki / name).mkdir(exist_ok=True)
        (view / name).symlink_to(wiki / name, target_is_directory=True)
    for entry in sorted(wiki.iterdir()):
        if entry.name in linked or entry.name.startswith(".") or entry.is_symlink():
            continue
        _copy(entry, view / entry.name)
    _read_only(view, linked)


def show_in_view(view: Path, wiki: Path, relative: str) -> None:
    """Put a page Bob just saved (and its files, and the index) into the conversation's read-only copy."""
    if not view.is_dir():
        return
    page = Path(relative)
    top = view / page.parts[0]
    if top.is_symlink():
        return   # a writable folder: already the real one
    for item in (page, page.with_suffix(".files")):
        source, target = wiki / item, view / item
        if not source.exists():
            continue
        _writable_path(view, target.parent)
        if target.exists():
            remove(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        _copy(source, target)
    _writable_path(view, view)
    if (view / INDEX).exists():
        (view / INDEX).chmod(0o644)
        (view / INDEX).unlink()
    shutil.copyfile(wiki / INDEX, view / INDEX)
    _read_only(view, {entry.name for entry in view.iterdir() if entry.is_symlink()})


def _writable_path(view: Path, folder: Path) -> None:
    """Open the folders from the view down to `folder` for writing (the view is re-sealed afterwards)."""
    for here in [view, *(view / part for part in _prefixes(folder.relative_to(view)))]:
        if here.is_dir() and not here.is_symlink():
            here.chmod(0o755)


def _prefixes(relative: Path) -> list[Path]:
    return [Path(*relative.parts[:index]) for index in range(1, len(relative.parts) + 1)]


def _copy(source: Path, target: Path) -> None:
    if source.is_dir():
        target.mkdir()
        for entry in source.iterdir():
            if not entry.is_symlink() and entry.name != HISTORY:
                _copy(entry, target / entry.name)
    elif source.stat().st_size <= LARGEST_COPIED_FILE:
        shutil.copyfile(source, target)


def _read_only(view: Path, linked: set[str]) -> None:
    for folder, dirs, files in os.walk(view, topdown=True):
        here = Path(folder)
        if here == view:
            dirs[:] = [d for d in dirs if d not in linked]
        for name in files:
            if here != view or name not in linked:
                (here / name).chmod(0o444)
        here.chmod(0o555)


def remove(path: Path) -> None:
    """Remove a path, including a read-only view."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        for folder, dirs, _files in os.walk(path):
            for name in dirs:
                inner = Path(folder) / name
                if not inner.is_symlink():
                    inner.chmod(inner.stat().st_mode | stat.S_IWUSR | stat.S_IXUSR | stat.S_IRUSR)
        path.chmod(path.stat().st_mode | stat.S_IWUSR | stat.S_IXUSR)
        shutil.rmtree(path)
