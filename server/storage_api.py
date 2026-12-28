"""The Admin dashboard's STORAGE card: how full the disk is, and old downloaded data to clear.

Old data is what server.cleanup clears: files plugins pulled, run results and idle chat workspaces not written
for the chosen number of days (one of DAYS). A plugin pulls its data again when it needs it; the wiki, decisions
and chat history are never touched.
"""

from __future__ import annotations

import asyncio
import shutil

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from server import cleanup
from server.packages_api import admin_only, state_root

DAYS = (7, 14, 21, 30)   # only these: a mistyped age can never clear everything
DEFAULT_DAYS = 30

router = APIRouter()


class ClearIn(BaseModel):
    days: int = DEFAULT_DAYS


def _checked(days: int) -> int:
    if days not in DAYS:
        raise HTTPException(400, f"days must be one of {', '.join(map(str, DAYS))}")
    return days


def _old_data(request: Request, days: int, dry_run: bool) -> int:
    return cleanup.clear(str(request.app.state.store.path), state_root(), days, dry_run).size()


@router.get("/api/admin/storage")
async def get_storage(request: Request, days: int = DEFAULT_DAYS):
    await admin_only(request)
    days = _checked(days)
    disk = shutil.disk_usage(state_root())
    old = await asyncio.to_thread(_old_data, request, days, True)
    return {"used": disk.used, "total": disk.total, "old_data": old, "days": days, "choices": list(DAYS)}


@router.post("/api/admin/storage/clear")
async def clear_storage(request: Request, body: ClearIn | None = None):
    await admin_only(request)
    days = _checked((body or ClearIn()).days)
    return {"freed": await asyncio.to_thread(_old_data, request, days, False), "days": days}
