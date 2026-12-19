"""用户自定义播放列表（收藏夹）管理与作品增删接口。"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from koerelay.api.auth import AuthenticatedUser, get_current_user

router = APIRouter()


class CreatePlaylistPayload(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: Optional[str] = None
    privacy: int = 0
    locale: str = "zh-CN"


class UpdatePlaylistPayload(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: Optional[str] = ""


class AddWorksPayload(BaseModel):
    workIds: list[int] = Field(default_factory=list)


@router.get("/api/playlists")
async def list_playlists(
    request: Request,
    workId: Optional[int] = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    playlists = await repo.list_playlists(user.username, work_id=workId)
    return {"playlists": playlists}


@router.post("/api/playlists")
async def create_playlist(
    body: CreatePlaylistPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    created = await repo.create_playlist(
        user.username,
        name=body.name.strip(),
        description=(body.description or "").strip(),
        privacy=body.privacy,
        locale=body.locale,
    )
    return {"playlist": created, "id": created["id"], "name": created["name"]}


@router.get("/api/playlists/{playlist_id}")
async def get_playlist_detail(
    playlist_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    detail = await repo.get_playlist_detail(user.username, playlist_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Playlist not found")
    summary, works = detail
    return {"playlist": summary, "works": works, "totalCount": len(works)}


@router.put("/api/playlists/{playlist_id}")
async def update_playlist(
    playlist_id: str,
    body: UpdatePlaylistPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    updated = await repo.update_playlist(
        user.username,
        playlist_id,
        name=body.name.strip(),
        description=(body.description or "").strip(),
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"playlist": updated}


@router.delete("/api/playlists/{playlist_id}")
async def delete_playlist(
    playlist_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, str]:
    repo = request.app.state.container.repo
    deleted = await repo.delete_playlist(user.username, playlist_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"id": playlist_id}


@router.post("/api/playlists/{playlist_id}/works")
async def add_works_to_playlist(
    playlist_id: str,
    body: AddWorksPayload,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, int]:
    repo = request.app.state.container.repo
    added = await repo.add_works_to_playlist(user.username, playlist_id, body.workIds)
    if added is None:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"added": added}


@router.delete("/api/playlists/{playlist_id}/works/{work_id}")
async def remove_work_from_playlist(
    playlist_id: str,
    work_id: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, bool]:
    repo = request.app.state.container.repo
    removed = await repo.remove_work_from_playlist(user.username, playlist_id, work_id)
    if removed is None:
        raise HTTPException(status_code=404, detail="Playlist not found")
    return {"removed": removed}
