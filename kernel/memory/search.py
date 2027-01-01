"""Finding and reading what Bob already knows: the client's wiki (every plugin's pages and proposals, and the shared
ones) and the decisions recorded for the resources of this conversation. One way in for every plugin (the
`bob_search` tool). Plain text search, built fresh on each call from the files themselves: no index to go stale.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
from pathlib import Path

from kernel.memory.wiki import ABOUT, INDEX, client_wiki, front_matter

LARGEST_SEARCHED = 1_000_000   # bytes of one file
LONGEST_PAGE = 12_000          # characters of a page in one reply: brains cut longer tool replies silently
_PLAN = re.compile(r'^\s*"?changes"?\s*:', re.M)


class SearchError(ValueError):
    """A message the agent can act on."""


def find(query: str, *, kind: str = "", since: str = "", limit: int = 10,
         environment: dict[str, str] | None = None) -> list[dict[str, object]]:
    """The pages and decisions that fit the words best: what each is, its date, the words around the match."""
    env = os.environ if environment is None else environment
    terms = re.findall(r"\w+", query, re.UNICODE)
    if not terms:
        raise SearchError("give words to look for, or a page to read")
    with sqlite3.connect(":memory:") as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE VIRTUAL TABLE documents USING fts5(path UNINDEXED, title, kind UNINDEXED, date UNINDEXED, body)")
        db.executemany("INSERT INTO documents VALUES (?,?,?,?,?)", [*_pages(_wiki(env)), *_decisions(env)])
        rows = db.execute("""SELECT path, title, kind, date, snippet(documents,4,'','',' … ',40) AS text FROM documents
                             WHERE documents MATCH ? AND (?='' OR kind=?) AND date>=?
                             ORDER BY bm25(documents, 0, 4, 0, 0, 1) LIMIT ?""",
                          (" OR ".join(f'"{term}"' for term in terms), kind, kind, since,
                           max(1, min(limit, 50)))).fetchall()
    return [dict(row, **_status(env, row["path"])) for row in rows]


def read_page(page: str, environment: dict[str, str] | None = None, offset: int = 0) -> dict[str, object]:
    """A page or decision, as a search names it (`wiki/...`, `decision:...`): a long page in parts, from `offset`,
    each with where the next one starts, so no reply is longer than a brain shows whole."""
    env = os.environ if environment is None else environment
    if page.startswith("decision:"):
        found = _decision(env, page)
        if not found:
            raise SearchError(f"there is no {page} in this conversation; search for it first")
        return {"page": page, "content": json.dumps(found, indent=2, ensure_ascii=False), **_status(env, page)}
    wiki = _wiki(env).resolve()
    relative = page.strip().removeprefix("wiki/")
    path = (wiki / relative).resolve()
    if not path.is_relative_to(wiki) or not path.is_file() or any(part.startswith(".") for part in Path(relative).parts):
        raise SearchError(f"there is no page {page}; search for it first")
    text = path.read_text(errors="replace")
    start = max(0, int(offset or 0))
    end = start + LONGEST_PAGE
    return {"page": f"wiki/{relative}", "content": text[start:end], **_status(env, f"wiki/{relative}"),
            **({"total_chars": len(text), "next_offset": end} if end < len(text) else {})}


def _wiki(env) -> Path:
    shared, client = env.get("BOB_SHARED_STATE_ROOT", ""), env.get("BOB_CLIENT_INSTANCE_ID", "")
    if not shared or not client:
        raise SearchError("the client wiki is not available in this conversation")
    return client_wiki(Path(shared), client)


def _pages(wiki: Path):
    """Every page, and every proposal saved as a file of its own. Attached files are found through their page."""
    for path in sorted(wiki.rglob("*")):
        relative = path.relative_to(wiki)
        folders = relative.parts[:-1]
        if path.suffix.lower() not in {".md", ".yaml", ".yml", ".json"} or relative.name == INDEX \
                or any(part.startswith(".") or part.endswith(".files") for part in folders) \
                or path.is_symlink() or not path.resolve().is_relative_to(wiki.resolve()) \
                or not path.is_file() or path.stat().st_size > LARGEST_SEARCHED:
            continue
        body, stamp = path.read_text(errors="replace"), dt.datetime.fromtimestamp(path.stat().st_mtime, dt.timezone.utc)
        if path.suffix.lower() == ".md":
            about = front_matter(path)
            title = str(about.get("title") or path.stem)
            kind = "about" if path.name == ABOUT else str(about.get("kind") or "analysis")
        elif _PLAN.search(body):
            title, kind = path.stem, "proposal"
        else:
            continue
        yield f"wiki/{relative.as_posix()}", title, kind, stamp.date().isoformat(), body


def _decisions(env):
    from kernel.memory.decisions.records import database

    root = env.get("BOB_STATE_ROOT", "")
    for folder in _folders(env) if root else []:
        with database(Path(root), folder) as journal:
            for row in journal.execute("SELECT id,created_at,record FROM decisions"):
                yield f"decision:{row['id']}", "decision", "decision", str(row["created_at"])[:10], row["record"]


def _folders(env) -> list[str]:
    """The wiki folders of the resources in this conversation: whose decisions this person may see."""
    try:
        packages = json.loads(Path(env.get("BOB_PACKAGES_FILE") or "/nonexistent").read_text())
    except (OSError, ValueError):
        return []
    found = {str(info.get("wiki_folder") or "") for package in packages.values()
             for info in (package.get("resource_info") or {}).values()}
    return sorted(found - {""})


def _decision(env, page: str) -> dict:
    return next((json.loads(record) for path, *_, record in _decisions(env) if path == page), {})


def _status(env, page: str) -> dict[str, object]:
    """Where it stands: a decision's review, or a proposal."""
    if not page.startswith("decision:"):
        return _proposal(_wiki(env), page)
    found = _decision(env, page)
    due = str(found.get("review_due") or (found.get("prediction") or {}).get("review_date") or "")
    return {"status": "reviewed" if found.get("review") else f"review due {due}" if due else "not reviewed"}


def _proposal(wiki: Path, page: str) -> dict[str, object]:
    """For a proposal's page: the file bob_make_live takes, its approval hash, and whether it is live."""
    from kernel.memory.store import PROPOSAL_FILE
    from kernel.runtime.make_live import MakeLiveError, plan_hash, read_plan

    path = wiki / Path(page.removeprefix("wiki/")).with_suffix(".files") / PROPOSAL_FILE
    if not page.endswith(".md") or not path.is_file():
        return {}
    try:
        plan = read_plan(path)
    except MakeLiveError:
        return {}
    status = "live" if plan.get("applied") else "partly live or uncertain: see its page" if plan.get("apply_results") else "not live"
    return {"proposal": f"wiki/{path.relative_to(wiki).as_posix()}", "approval_hash": plan_hash(plan), "status": status}
