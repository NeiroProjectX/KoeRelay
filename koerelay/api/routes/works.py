"""Kikoeru 作品目录、标签/社团/声优索引及单作品详情与音轨树接口。"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from koerelay.api.auth import AuthenticatedUser, get_current_user
from koerelay.api.schemas import build_pagination, build_track_tree

router = APIRouter()


@router.get("/api/works")
async def list_works(
    request: Request,
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    order: str = Query(default="created_at"),
    sort: str = Query(default="desc"),
    subtitle: int = Query(default=0),
    nsfw: Optional[int] = Query(default=None),
    seed: int = Query(default=21),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    works, total = await repo.list_works(
        page=page,
        page_size=pageSize,
        order=order,
        sort=sort,
        subtitle=subtitle,
        nsfw=nsfw,
        seed=seed,
        user_name=user.username,
        rj_only=True,
    )
    return {"works": works, "pagination": build_pagination(page, pageSize, total)}


@router.get("/api/work/{work_id}")
async def get_work(
    work_id: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    work = await repo.get_work(work_id, user_name=user.username)
    if work is None:
        raise HTTPException(status_code=404, detail="Work not found")
    return work


@router.get("/api/tracks/{work_id}")
async def get_tracks(
    work_id: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[dict]:
    repo = request.app.state.container.repo
    work = await repo.get_work(work_id, user_name=user.username)
    if work is None:
        raise HTTPException(status_code=404, detail="Work not found")
    rows = await repo.get_tracks(work_id)
    if rows is None:
        raise HTTPException(status_code=404, detail="Tracks not found")
    return build_track_tree(work_id, work["title"], rows)


@router.get("/api/tags/")
@router.get("/api/tags")
async def list_tags(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[dict]:
    return await request.app.state.container.repo.list_tags(rj_only=True)


@router.get("/api/tags/{tag_id}/works")
async def works_by_tag(
    tag_id: int,
    request: Request,
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    order: str = Query(default="release"),
    sort: str = Query(default="desc"),
    subtitle: int = Query(default=0),
    seed: int = Query(default=21),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    works, total = await repo.list_works(
        page=page,
        page_size=pageSize,
        order=order,
        sort=sort,
        subtitle=subtitle,
        nsfw=None,
        tag_id=tag_id,
        seed=seed,
        user_name=user.username,
        rj_only=True,
    )
    return {"works": works, "pagination": build_pagination(page, pageSize, total)}


@router.get("/api/vas/")
@router.get("/api/vas")
async def list_vas(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[dict]:
    return await request.app.state.container.repo.list_vas(rj_only=True)


@router.get("/api/vas/{va_id}/works")
async def works_by_va(
    va_id: str,
    request: Request,
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    order: str = Query(default="release"),
    sort: str = Query(default="desc"),
    subtitle: int = Query(default=0),
    seed: int = Query(default=21),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    works, total = await repo.list_works(
        page=page,
        page_size=pageSize,
        order=order,
        sort=sort,
        subtitle=subtitle,
        nsfw=None,
        va_id=va_id,
        seed=seed,
        user_name=user.username,
        rj_only=True,
    )
    return {"works": works, "pagination": build_pagination(page, pageSize, total)}


@router.get("/api/circles/")
@router.get("/api/circles")
async def list_circles(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[dict]:
    return await request.app.state.container.repo.list_circles(rj_only=True)


@router.get("/api/circles/{circle_id}/works")
async def works_by_circle(
    circle_id: int,
    request: Request,
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    order: str = Query(default="release"),
    sort: str = Query(default="desc"),
    subtitle: int = Query(default=0),
    seed: int = Query(default=21),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    works, total = await repo.list_works(
        page=page,
        page_size=pageSize,
        order=order,
        sort=sort,
        subtitle=subtitle,
        nsfw=None,
        circle_id=circle_id,
        seed=seed,
        user_name=user.username,
        rj_only=True,
    )
    return {"works": works, "pagination": build_pagination(page, pageSize, total)}
