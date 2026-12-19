"""Kikoeru 全文关键词搜索与高级条件检索接口。"""

from __future__ import annotations

import json
import shlex
from typing import Optional
from urllib.parse import unquote

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from koerelay.api.auth import AuthenticatedUser, get_current_user
from koerelay.api.schemas import build_pagination

router = APIRouter()


def _parse_structured_expression(expr: str) -> dict:
    text_terms: list[str] = []
    exclude_terms: list[str] = []
    tag_names: list[str] = []
    va_names: list[str] = []
    circle_names: list[str] = []
    age_filter: Optional[str] = None

    try:
        tokens = shlex.split(expr)
    except ValueError:
        tokens = expr.split()

    for raw_tok in tokens:
        tok = raw_tok.strip()
        if not tok:
            continue
        if tok.startswith("$") and tok.endswith("$") and ":" in tok:
            inner = tok[1:-1]
            ns, val = inner.split(":", 1)
            ns_low = ns.lower().strip()
            val_clean = val.strip()
            if ns_low in ("tag", "tagw"):
                tag_names.append(val_clean)
            elif ns_low == "va":
                va_names.append(val_clean)
            elif ns_low == "circle":
                circle_names.append(val_clean)
            elif ns_low == "age":
                age_filter = val_clean.lower()
        elif tok.startswith("-") and len(tok) > 1:
            exclude_terms.append(tok[1:].strip().strip('"'))
        else:
            text_terms.append(tok.strip('"'))

    return {
        "text_terms": text_terms,
        "exclude_terms": exclude_terms,
        "tag_names": tag_names,
        "va_names": va_names,
        "circle_names": circle_names,
        "age_filter": age_filter,
    }


def parse_search_conditions(keyword: str, is_advance: int) -> dict:
    text_terms: list[str] = []
    exclude_terms: list[str] = []
    tag_ids: list[int] = []
    tag_names: list[str] = []
    va_ids: list[str] = []
    va_names: list[str] = []
    circle_ids: list[int] = []
    circle_names: list[str] = []
    age_filter: Optional[str] = None

    if is_advance == 1:
        try:
            conds = json.loads(keyword)
            if not isinstance(conds, list):
                raise ValueError("Expected list")
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid advance search JSON: {exc}")
        for cond in conds:
            if not isinstance(cond, dict):
                continue
            t = cond.get("t")
            d = cond.get("d")
            if t == 1 and d is not None:
                text_terms.append(str(d).strip())
            elif t == 2 and d is not None:
                va_ids.append(str(d).strip())
            elif t == 3 and d is not None:
                try:
                    tag_ids.append(int(d))
                except (TypeError, ValueError):
                    pass
            elif t == 4 and d is not None:
                try:
                    circle_ids.append(int(d))
                except (TypeError, ValueError):
                    pass
    else:
        parsed = _parse_structured_expression(keyword)
        text_terms = parsed["text_terms"]
        exclude_terms = parsed["exclude_terms"]
        tag_names = parsed["tag_names"]
        va_names = parsed["va_names"]
        circle_names = parsed["circle_names"]
        age_filter = parsed["age_filter"]

    return {
        "text_terms": text_terms,
        "exclude_terms": exclude_terms,
        "tag_ids": tag_ids,
        "tag_names": tag_names,
        "va_ids": va_ids,
        "va_names": va_names,
        "circle_ids": circle_ids,
        "circle_names": circle_names,
        "age_filter": age_filter,
    }


async def _execute_search(
    request: Request,
    *,
    keyword: str,
    is_advance: int,
    page: int,
    page_size: int,
    order: str,
    sort: str,
    subtitle: int,
    seed: int,
    user_name: str,
) -> dict:
    repo = request.app.state.container.repo
    conds = parse_search_conditions(keyword, is_advance)
    text_terms = conds["text_terms"]
    exclude_terms = conds["exclude_terms"]
    tag_ids = conds["tag_ids"]
    tag_names = conds["tag_names"]
    va_ids = conds["va_ids"]
    va_names = conds["va_names"]
    circle_ids = conds["circle_ids"]
    circle_names = conds["circle_names"]
    age_filter = conds["age_filter"]

    works, total = await repo.search_works(
        keyword=keyword if is_advance == 0 and not text_terms else None,
        text_terms=text_terms,
        exclude_terms=exclude_terms,
        tag_ids=tag_ids,
        tag_names=tag_names,
        va_ids=va_ids,
        va_names=va_names,
        circle_ids=circle_ids,
        circle_names=circle_names,
        age_filter=age_filter,
        page=page,
        page_size=page_size,
        order=order,
        sort=sort,
        subtitle=subtitle,
        seed=seed,
        user_name=user_name,
        rj_only=True,
    )
    return {"works": works, "pagination": build_pagination(page, page_size, total)}


@router.get("/api/search")
async def search_query(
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
    return await _execute_search(
        request,
        keyword=keyword,
        is_advance=isAdvance,
        page=page,
        page_size=pageSize,
        order=order,
        sort=sort,
        subtitle=subtitle,
        seed=seed,
        user_name=user.username,
    )


@router.get("/api/search/{expression:path}")
async def search_path(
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
    return await _execute_search(
        request,
        keyword=decoded,
        is_advance=0,
        page=page,
        page_size=pageSize,
        order=order,
        sort=sort,
        subtitle=subtitle,
        seed=seed,
        user_name=user.username,
    )
