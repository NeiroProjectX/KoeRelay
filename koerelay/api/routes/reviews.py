"""用户作品评分、听音进度与个人评语接口。"""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from koerelay.api.auth import AuthenticatedUser, get_current_user
from koerelay.api.schemas import build_pagination

router = APIRouter()


class ReviewPayload(BaseModel):
    work_id: int
    progress: Optional[str] = None
    rating: Optional[int] = Field(default=None, ge=1, le=5)
    review_text: Optional[str] = None


@router.get("/api/review")
async def list_reviews(
    request: Request,
    order: str = Query(default="updated_at"),
    sort: str = Query(default="desc"),
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=100),
    filter: Optional[str] = Query(default=None),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    repo = request.app.state.container.repo
    works, total = await repo.list_reviewed_works(
        user.username,
        filter_progress=filter.strip() if filter and filter.strip() else None,
        order=order,
        sort=sort,
        page=page,
        page_size=pageSize,
        rj_only=True,
    )
    return {"works": works, "pagination": build_pagination(page, pageSize, total)}


@router.put("/api/review")
async def put_review(
    body: ReviewPayload,
    request: Request,
    starOnly: bool = Query(default=False),
    progressOnly: bool = Query(default=False),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, str]:
    repo = request.app.state.container.repo
    ok = await repo.upsert_review(
        user.username,
        body.work_id,
        progress=body.progress,
        rating=body.rating,
        review_text=body.review_text,
        star_only=starOnly,
        progress_only=progressOnly,
    )
    if not ok:
        raise HTTPException(status_code=404, detail="Work not found")
    return {"message": "ok"}


@router.delete("/api/review")
async def remove_review(
    request: Request,
    work_id: int = Query(...),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict[str, str]:
    repo = request.app.state.container.repo
    await repo.delete_review(user.username, work_id)
    return {"message": "ok"}
