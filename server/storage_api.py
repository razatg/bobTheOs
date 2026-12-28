"""The Admin dashboard's STORAGE card: how full the disk is, and old downloaded data to clear.

Old data is what server.cleanup clears: files plugins pulled, run results and idle chat workspaces not written
for OLD_DAYS. A plugin pulls its data again when it needs it; the wiki, decisions and chat history are never
touched.
"""

from __future__ import annotations

import asyncio
import shutil

from fastapi import APIRouter, Request

from server import cleanup
from server.packages_api import admin_only, state_root

OLD_DAYS = 30

router = APIRouter()


def _old_data(request: Request, dry_run: bool) -> int:
    return cleanup.clear(str(request.app.state.store.path), state_root(), OLD_DAYS, dry_run).size()


@router.get("/api/admin/storage")
async def get_storage(request: Request):
    await admin_only(request)
    disk = shutil.disk_usage(state_root())
    old = await asyncio.to_thread(_old_data, request, True)
    return {"used": disk.used, "total": disk.total, "old_data": old, "days": OLD_DAYS}


@router.post("/api/admin/storage/clear")
async def clear_storage(request: Request):
    await admin_only(request)
    return {"freed": await asyncio.to_thread(_old_data, request, False)}
