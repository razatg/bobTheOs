"""Download one plugin from a public GitHub link, at one exact commit, into a conversation's folder.

Bob does this itself (the Plugin Builder's `bob_plugin_fetch` tool), so adding a plugin by link works whichever
brain the client uses: the agent's own sandbox never needs the internet. <link> is a repository (https://github.com/OWNER/REPO), a branch or tag of it (.../tree/v1.4.0), or a folder in
it (.../tree/main/growthos, .../tree/growthos/v1.4.0/growthos). Branch and tag names may contain "/", so
the longest name GitHub knows wins. Prints one line of JSON: the commit, the folder, and the source to submit
(https://github.com/OWNER/REPO@SHA, with :FOLDER when the plugin is a folder of the repository). Refuses a link
whose folder has no package.yaml at its top: only a plugin can be submitted.
"""

from __future__ import annotations

import io
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath

LINK = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:/tree/(.+?))?/?$")
MAX_BYTES = 200 * 1024 * 1024


def _api() -> str:
    """GitHub's API, or a stand-in for it in Bob's own tests (BOB_GITHUB_URL serves /api and /codeload)."""
    base = os.environ.get("BOB_GITHUB_URL", "")
    return f"{base}/api" if base else "https://api.github.com"


def _codeload() -> str:
    base = os.environ.get("BOB_GITHUB_URL", "")
    return f"{base}/codeload" if base else "https://codeload.github.com"


class FetchError(Exception):
    pass


def _get(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": "bob", "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            body = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise FetchError("not found: the repository is private or the link is wrong. A private repository "
                             "needs the Admin to upload the plugin as a zip for now.") from exc
        raise FetchError(f"GitHub answered {exc.code} for {url}") from exc
    if len(body) > MAX_BYTES:
        raise FetchError("the download is larger than 200 MB")
    return body


def _commit(owner: str, repo: str, ref: str) -> str | None:
    try:
        return json.loads(_get(f"{_api()}/repos/{owner}/{repo}/commits/{urllib.parse.quote(ref, safe='')}"))["sha"]
    except FetchError:
        return None


def resolve(link: str) -> tuple[str, str, str, str]:
    """(owner, repo, commit, folder) for a link."""
    match = LINK.match(link.strip())
    if not match:
        raise FetchError("this is not a GitHub repository or folder link (https://github.com/OWNER/REPO/tree/REF/FOLDER)")
    owner, repo, rest = match[1], match[2], match[3]
    if not rest:
        default = json.loads(_get(f"{_api()}/repos/{owner}/{repo}"))["default_branch"]
        return owner, repo, _commit(owner, repo, default) or "", ""
    parts = rest.split("/")
    for cut in range(len(parts), 0, -1):          # the longest branch or tag name that exists
        sha = _commit(owner, repo, "/".join(parts[:cut]))
        if sha:
            return owner, repo, sha, "/".join(parts[cut:])
    raise FetchError(f"no branch, tag or commit named in {rest}")


def fetch(link: str, target: Path) -> dict[str, str]:
    owner, repo, sha, folder = resolve(link)
    if not sha:
        raise FetchError("the repository has no commits")
    if target.exists() and any(target.iterdir()):
        raise FetchError(f"{target} is not empty")
    archive = zipfile.ZipFile(io.BytesIO(_get(f"{_codeload()}/{owner}/{repo}/zip/{sha}")))
    top = archive.namelist()[0].split("/")[0]       # codeload puts everything under REPO-SHA/
    prefix = f"{top}/{folder.strip('/')}/" if folder else f"{top}/"
    names = [n for n in archive.namelist() if n.startswith(prefix) and not n.endswith("/")]
    if not names:
        raise FetchError(f"the folder {folder} is not in that commit")
    if f"{prefix}package.yaml" not in names:
        where = f"the folder {folder}" if folder else "the top of the repository"
        raise FetchError(f"not a Bob plugin: {where} has no package.yaml. Only a plugin can be submitted; "
                         "its author starts from Bob's plugin template (contract/template) and checks it with "
                         "python -m contract.check (contract/ver_1.3.md in Bob's repository).")
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    for name in names:
        relative = PurePosixPath(name[len(prefix):])
        destination = (target / relative).resolve()
        if relative.is_absolute() or ".." in relative.parts or root not in destination.parents:
            raise FetchError(f"unsafe path in the download: {name}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(archive.read(name))
    source = f"https://github.com/{owner}/{repo}@{sha}" + (f":{folder.strip('/')}" if folder else "")
    return {"commit": sha, "folder": folder.strip("/"), "source": source, "files": str(len(names))}
