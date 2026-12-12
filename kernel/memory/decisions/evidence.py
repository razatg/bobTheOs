"""Copy cited evidence, rather than depending on mutable processed filenames."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
from pathlib import Path


def account_dir(root: Path, account: str) -> Path:
    """The decisions of one resource, by its wiki folder name (kernel.memory.wiki.wiki_folder)."""
    account = account.replace("-", "") if account.replace("-", "").isdigit() else account
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", account):
        raise ValueError("a resource's wiki folder name is required")
    return root / "decisions" / account


def preserve(root: Path, account: str, source: str, operation: dict, data_dir: Path | None = None) -> dict:
    """An immutable copy of one evidence file: from the resource's wiki folder or its own data folder."""
    path = (root / source).resolve()
    allowed = ((root / "data" / "processed" / account).resolve(),
               (root / "wiki" / account).resolve(), *((data_dir.resolve(),) if data_dir else ()))
    if not any(path.is_relative_to(directory) for directory in allowed):
        raise ValueError("evidence must belong to the selected account")
    if path.stat().st_size > 25_000_000:
        raise ValueError("evidence exceeds snapshot size limit")
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    target = account_dir(root, account) / "evidence" / digest
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(temporary, target)
        except FileExistsError:
            if target.read_bytes() != data:
                raise ValueError("immutable evidence integrity failure")
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
    code = hashlib.sha256()
    repo = Path(__file__).resolve().parents[3]
    modules = [m for folder in ("lib", "kernel", "packages") for m in (repo / folder).rglob("*.py")]
    for module in sorted(modules):
        code.update(str(module.relative_to(repo)).encode())
        code.update(module.read_bytes())
    return {"sha256": digest, "source": source, "operation": operation,
            "bytes": len(data), "code_version": os.getenv("BOB_RELEASE_SHA") or code.hexdigest()}


def read(root: Path, account: str, digest: str) -> bytes:
    if not re.fullmatch(r"[a-f0-9]{64}", digest):
        raise ValueError("invalid evidence identity")
    data = (account_dir(root, account) / "evidence" / digest).read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError("immutable evidence integrity failure")
    return data
