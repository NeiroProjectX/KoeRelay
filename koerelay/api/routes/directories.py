"""Neiro 虚拟目录树浏览与检索接口（无番号作品按声优与子目录组织）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from koerelay.api.auth import AuthenticatedUser, get_current_user
from koerelay.api.routes.media import has_default_cover_configured
from koerelay.api.schemas import build_pagination

router = APIRouter()


@router.get("/api/directories")
async def list_directories(
    request: Request,
    path: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=60, ge=1, le=200),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    container = request.app.state.container
    if not container.config.server.directories_enabled:
        raise HTTPException(status_code=404, detail="Directories disabled")
    default_cover = has_default_cover_configured(container)
    normalized_path = path.strip().strip("/")
    items, total = await container.repo.list_directories(
        path=normalized_path,
        page=page,
        page_size=pageSize,
        default_cover_available=default_cover,
    )
    if normalized_path and total == 0 and not items:
        raise HTTPException(status_code=404, detail="Directory not found")
    label = (container.config.server.directories_label or "").strip() or "目录"
    return {
        "path": normalized_path,
        "label": label,
        "items": items,
        "pagination": build_pagination(page, pageSize, total),
    }


@router.get("/api/directories/search")
async def search_directories(
    request: Request,
    keyword: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=60, ge=1, le=200),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    container = request.app.state.container
    if not container.config.server.directories_enabled:
        raise HTTPException(status_code=404, detail="Directories disabled")
    default_cover = has_default_cover_configured(container)
    items, total = await container.repo.search_directories(
        keyword=keyword,
        page=page,
        page_size=pageSize,
        default_cover_available=default_cover,
    )
    label = (container.config.server.directories_label or "").strip() or "目录"
    return {
        "path": "",
        "label": label,
        "keyword": keyword,
        "items": items,
        "pagination": build_pagination(page, pageSize, total),
    }
