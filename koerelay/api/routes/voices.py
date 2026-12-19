"""无番号声优合集接口（同时挂载于 /voices 与 /archive 路由前缀）。"""

from __future__ import annotations

from typing import Optional
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from koerelay.api.auth import AuthenticatedUser, get_current_user
from koerelay.api.routes.media import serve_cover_by_work_id, serve_track_location
from koerelay.api.routes.search import parse_search_conditions
from koerelay.api.schemas import build_pagination, build_track_tree

router = APIRouter()


def _mount_prefix(request: Request) -> str:
    path = request.url.path or ""
    if path.startswith("/archive/"):
        return "/archive"
    return "/voices"


@router.get("/api/works")
async def list_voice_works(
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
    works, total = await repo.list_voice_collections(
        page=page,
        page_size=pageSize,
        order=order,
        sort=sort,
        subtitle=subtitle,
        nsfw=nsfw,
        seed=seed,
    )
    return {"works": works, "pagination": build_pagination(page, pageSize, total)}


@router.get("/api/work/{archive_id}")
async def get_voice_work(
    archive_id: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    work = await repo.get_voice_collection(archive_id)
    if work is None:
        raise HTTPException(status_code=404, detail="Voice collection not found")
    return work


@router.get("/api/tracks/{archive_id}")
async def get_voice_tracks(
    archive_id: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[dict]:
    repo = request.app.state.container.repo
    result = await repo.get_voice_work_bundles(archive_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Voice collection not found")

    _collection, bundles = result
    prefix = _mount_prefix(request)
    tree: list[dict] = []
    for work_row, track_rows in bundles:
        if not track_rows:
            continue
        work_id = int(work_row["id"])
        work_title = str(work_row["title"])
        inner_nodes = build_track_tree(work_id, work_title, track_rows)
        track_id_by_hash = {
            f"{work_id}/{int(tr['file_index'])}": int(tr["id"])
            for tr in track_rows
        }
        _rewrite_voice_node_urls(inner_nodes, archive_id, prefix, track_id_by_hash)
        tree.append(
            {
                "type": "folder",
                "title": work_title,
                "hash": f"folder:{archive_id}:{work_id}",
                "children": inner_nodes,
            }
        )
    return tree


def _rewrite_voice_node_urls(
    nodes: list[dict],
    archive_id: int,
    prefix: str,
    track_id_by_hash: dict[str, int],
) -> None:
    for node in nodes:
        if node.get("type") == "folder":
            children = node.get("children") or []
            _rewrite_voice_node_urls(children, archive_id, prefix, track_id_by_hash)
            continue
        track_id = track_id_by_hash.get(str(node.get("hash") or ""))
        if track_id is not None:
            node["hash"] = f"{archive_id}/{track_id}"
            node["mediaStreamUrl"] = f"{prefix}/api/media/stream/{archive_id}/{track_id}"
            node["mediaDownloadUrl"] = f"{prefix}/api/media/download/{archive_id}/{track_id}"


@router.get("/api/cover/{archive_id}")
async def get_voice_cover(
    archive_id: int,
    request: Request,
    type: str = "main",
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    repo = request.app.state.container.repo
    real_work_id = await repo.get_voice_cover_work_id(archive_id)
    if real_work_id is None:
        raise HTTPException(status_code=404, detail="Cover not found")
    return await serve_cover_by_work_id(real_work_id, request)


@router.api_route("/api/media/stream/{archive_id}/{track_id}", methods=["GET", "HEAD"])
async def stream_voice_media(
    archive_id: int,
    track_id: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    repo = request.app.state.container.repo
    track = await repo.get_voice_track_location(archive_id, track_id)
    return await serve_track_location(
        track,
        request,
        download=False,
        label=f"voice={archive_id} track={track_id}",
    )


@router.api_route("/api/media/download/{archive_id}/{track_id}", methods=["GET", "HEAD"])
async def download_voice_media(
    archive_id: int,
    track_id: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    repo = request.app.state.container.repo
    track = await repo.get_voice_track_location(archive_id, track_id)
    return await serve_track_location(
        track,
        request,
        download=True,
        label=f"voice={archive_id} track={track_id}",
    )


@router.get("/api/tags/")
@router.get("/api/tags")
async def list_voice_tags(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[dict]:
    return await request.app.state.container.repo.list_tags(rj_only=False)


@router.get("/api/tags/{tag_id}/works")
async def voice_works_by_tag(
    tag_id: int,
    request: Request,
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    order: str = Query(default="created_at"),
    sort: str = Query(default="desc"),
    subtitle: int = Query(default=0),
    seed: int = Query(default=21),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    works, total = await repo.list_voice_collections(
        page=page,
        page_size=pageSize,
        order=order,
        sort=sort,
        subtitle=subtitle,
        nsfw=None,
        tag_id=tag_id,
        seed=seed,
    )
    return {"works": works, "pagination": build_pagination(page, pageSize, total)}


@router.get("/api/vas/")
@router.get("/api/vas")
async def list_voice_vas(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[dict]:
    return await request.app.state.container.repo.list_vas(rj_only=False)


@router.get("/api/vas/{va_id}/works")
async def voice_works_by_va(
    va_id: str,
    request: Request,
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    order: str = Query(default="created_at"),
    sort: str = Query(default="desc"),
    subtitle: int = Query(default=0),
    seed: int = Query(default=21),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    works, total = await repo.list_voice_collections(
        page=page,
        page_size=pageSize,
        order=order,
        sort=sort,
        subtitle=subtitle,
        nsfw=None,
        va_id=va_id,
        seed=seed,
    )
    return {"works": works, "pagination": build_pagination(page, pageSize, total)}


@router.get("/api/circles/")
@router.get("/api/circles")
async def list_voice_circles(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[dict]:
    return []


@router.get("/api/search")
async def search_voice_query(
    request: Request,
    keyword: str = Query(default=""),
    isAdvance: int = Query(default=0),
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    order: str = Query(default="created_at"),
    sort: str = Query(default="desc"),
    subtitle: int = Query(default=0),
    seed: int = Query(default=21),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    conds = parse_search_conditions(keyword, isAdvance)
    works, total = await request.app.state.container.repo.search_voice_collections(
        keyword=keyword if isAdvance == 0 and not conds["text_terms"] else None,
        text_terms=conds["text_terms"],
        exclude_terms=conds["exclude_terms"],
        tag_ids=conds["tag_ids"],
        tag_names=conds["tag_names"],
        va_ids=conds["va_ids"],
        va_names=conds["va_names"],
        age_filter=conds["age_filter"],
        page=page,
        page_size=pageSize,
        order=order,
        sort=sort,
        subtitle=subtitle,
        seed=seed,
    )
    return {"works": works, "pagination": build_pagination(page, pageSize, total)}


@router.get("/api/search/{expression:path}")
async def search_voice_path(
    expression: str,
    request: Request,
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    order: str = Query(default="created_at"),
    sort: str = Query(default="desc"),
    subtitle: int = Query(default=0),
    seed: int = Query(default=21),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    decoded = unquote(expression)
    conds = parse_search_conditions(decoded, 0)
    works, total = await request.app.state.container.repo.search_voice_collections(
        keyword=decoded if not conds["text_terms"] else None,
        text_terms=conds["text_terms"],
        exclude_terms=conds["exclude_terms"],
        tag_ids=conds["tag_ids"],
        tag_names=conds["tag_names"],
        va_ids=conds["va_ids"],
        va_names=conds["va_names"],
        age_filter=conds["age_filter"],
        page=page,
        page_size=pageSize,
        order=order,
        sort=sort,
        subtitle=subtitle,
        seed=seed,
    )
    return {"works": works, "pagination": build_pagination(page, pageSize, total)}


@router.get("/api/review")
async def list_voice_reviews(
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    return {"works": [], "pagination": build_pagination(page, pageSize, 0)}


@router.get("/api/playlists")
async def list_voice_playlists(
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    return {"playlists": []}
