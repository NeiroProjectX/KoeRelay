"""统一后台控制台与网页预览路由（整合原 admin / tg_admin，同时服务 Telegram Mini App 与网页登录）。"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import platform
import re
import shutil
import time
from typing import Any, Optional
from urllib.parse import parse_qsl, quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from koerelay.api.auth import (
    AuthenticatedUser,
    _find_user,
    get_current_user,
    _password_ver,
    create_jwt,
    decode_jwt,
)
from koerelay.api.routes.media import (
    get_default_cover_payload,
    has_default_cover_configured,
    serve_cover_by_work_id,
    serve_track_location,
)
from koerelay.api.schemas import build_pagination
from koerelay.parser.text_cleaner import extract_rj_code

router = APIRouter()
ops_router = APIRouter()

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
_UI_HTML_PATH = _STATIC_DIR / "console.html"
_MAX_INIT_DATA_AGE_SEC = 3600
_LRC_TS_RE = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")


def verify_telegram_webapp_init_data(
    init_data: str,
    bot_token: str,
    admin_user_ids: list[int],
    *,
    now_ts: Optional[int] = None,
    max_age_sec: int = _MAX_INIT_DATA_AGE_SEC,
) -> dict[str, Any]:
    """Verify official Telegram Mini App initData HMAC-SHA256 signature and admin whitelist."""
    raw = (init_data or "").strip()
    token = (bot_token or "").strip()
    if not raw or not token:
        raise HTTPException(status_code=401, detail="Missing Telegram Mini App credentials")

    pairs = parse_qsl(raw, keep_blank_values=True)
    data_map: dict[str, str] = {}
    received_hash = ""
    for k, v in pairs:
        if k == "hash":
            received_hash = v
        else:
            data_map[k] = v

    if not received_hash:
        raise HTTPException(status_code=401, detail="Missing Telegram signature hash")

    check_lines = [f"{k}={data_map[k]}" for k in sorted(data_map.keys())]
    data_check_string = "\n".join(check_lines)

    secret_key = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_hash.lower(), received_hash.lower()):
        raise HTTPException(status_code=401, detail="Invalid Telegram initData signature")

    try:
        auth_date = int(data_map.get("auth_date", "0"))
    except ValueError:
        auth_date = 0
    current = int(time.time()) if now_ts is None else int(now_ts)
    if auth_date <= 0 or auth_date > (current + 60) or (current - auth_date) > max_age_sec:
        raise HTTPException(status_code=401, detail="Telegram session expired, please reopen Mini App")

    user_raw = data_map.get("user")
    if not user_raw:
        raise HTTPException(status_code=401, detail="Missing Telegram user payload")
    try:
        user_obj = json.loads(user_raw)
        uid = int(user_obj["id"])
    except Exception:
        raise HTTPException(status_code=401, detail="Malformed Telegram user payload")

    allowed = {int(x) for x in admin_user_ids}
    if uid not in allowed:
        raise HTTPException(status_code=403, detail="Telegram user is not in curator admin whitelist")

    return {
        "id": uid,
        "username": str(user_obj.get("username") or ""),
        "first_name": str(user_obj.get("first_name") or ""),
    }


def require_tg_admin(request: Request) -> dict[str, Any]:
    container = request.app.state.container
    cfg = container.config
    init_data = request.headers.get("X-Telegram-Init-Data", "").strip()
    if init_data:
        verified = verify_telegram_webapp_init_data(
            init_data,
            cfg.curator.bot_token,
            cfg.curator.admin_user_ids,
        )
        return {**verified, "auth_mode": "telegram"}

    auth_header = request.headers.get("Authorization", "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        payload = decode_jwt(token, cfg.server.jwt_secret)
        if not payload or not payload.get("sub"):
            raise HTTPException(status_code=401, detail="登录已过期，请重新登录")
        username = str(payload["sub"])
        user_cfg = _find_user(cfg, username)
        if user_cfg is None or payload.get("ver") != _password_ver(user_cfg.password):
            raise HTTPException(status_code=401, detail="凭据已失效，请重新登录")
        if user_cfg.group != "administrator":
            raise HTTPException(status_code=403, detail="需要管理员权限账号才可访问后台")
        return {
            "id": 0,
            "username": user_cfg.username,
            "first_name": user_cfg.username,
            "auth_mode": "web",
        }

    raise HTTPException(status_code=401, detail="请先验证管理员身份")


def _verify_media_token(request: Request, token: str) -> None:
    container = request.app.state.container
    payload = decode_jwt(token, container.config.server.jwt_secret) if token else None
    if not payload or payload.get("grp") != "tg_admin":
        raise HTTPException(status_code=401, detail="Invalid media token")


class WorkPatchRequest(BaseModel):
    title: Optional[str] = None
    rj_code: Optional[str] = None
    circle_name: Optional[str] = None
    vas: Optional[list[str]] = None
    tags: Optional[list[str]] = None
    nsfw: Optional[bool] = None
    release_date: Optional[str] = None
    manual_edited: Optional[bool] = None
    cover_action: Optional[str] = None  # "keep" | "dlsite" | "default" | "own"
    reset_cover: bool = False
    sync_channel: bool = True
    dir_mode: Optional[str] = None  # "auto" | "flat" | "subfolder"
    dir_folder_name: Optional[str] = None
    dlsite_status: Optional[str] = None


class TrackRenameRequest(BaseModel):
    title: str


class EntityRenameRequest(BaseModel):
    kind: str  # "va" | "circle"
    old_name: str
    new_name: str
    remember_alias: bool = True


def _read_process_rss_bytes() -> Optional[int]:
    statm = Path("/proc/self/statm")
    if statm.is_file():
        try:
            parts = statm.read_text(encoding="ascii").strip().split()
            if len(parts) >= 2:
                return int(parts[1]) * os.sysconf("SC_PAGE_SIZE")
        except Exception:
            pass
    return None


def _read_host_telemetry(container: Any) -> dict[str, Any]:
    cfg = container.config
    started_at = float(getattr(container, "started_at", time.time()) or time.time())
    db_path = Path(cfg.storage.db_path)
    wal_path = Path(f"{db_path}-wal")
    db_bytes = db_path.stat().st_size if db_path.is_file() else 0
    wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
    disk_total = 0
    disk_used = 0
    disk_free = 0
    try:
        target_dir = db_path.parent if db_path.parent.exists() else Path(".")
        du = shutil.disk_usage(target_dir)
        disk_total = int(du.total)
        disk_used = int(du.used)
        disk_free = int(du.free)
    except OSError:
        pass
    return {
        "uptime_sec": max(0, int(time.time() - started_at)),
        "process_rss_bytes": _read_process_rss_bytes(),
        "db_bytes": int(db_bytes),
        "wal_bytes": int(wal_bytes),
        "disk_total_bytes": disk_total,
        "disk_used_bytes": disk_used,
        "disk_free_bytes": disk_free,
        "python_version": platform.python_version(),
    }


def _system_snapshot(container: Any, counts: dict[str, Any], facets: dict[str, Any]) -> dict[str, Any]:
    tg_pool = container.tg_pool
    slots = tg_pool.status_snapshot() if tg_pool is not None else []
    curator = container.curator_bot
    curator_connected = bool(
        curator is not None and curator._client is not None and curator._client.is_connected()
    )
    stream_ram = container.chunk_engine.cache.stats()
    stream_disk = container.chunk_engine.disk_cache.stats()
    cover_stats = container.cover_cache.stats()
    traffic = {
        "total_reads": sum(int(s.get("reads") or 0) for s in slots),
        "total_read_bytes": sum(int(s.get("read_bytes") or 0) for s in slots),
        "total_floods": sum(int(s.get("floods") or 0) for s in slots),
        "total_failures": sum(int(s.get("failures") or 0) for s in slots),
        "active_streams": sum(int(s.get("active_streams") or 0) for s in slots),
        "connected_slots": sum(1 for s in slots if s.get("connected")),
        "cooling_slots": sum(1 for s in slots if float(s.get("cooldown_sec") or 0) > 0),
    }
    return {
        "counts": {
            **counts,
            "rj_works_count": facets.get("rj_works_count", 0),
            "non_rj_works_count": facets.get("non_rj_works_count", 0),
            "duplicate_rj_groups": len(facets.get("duplicate_rjs") or []),
            "dlsite_missing_count": facets.get("dlsite_missing_count", 0),
            "ungrouped_count": facets.get("ungrouped_count", 0),
            "no_cover_count": facets.get("no_cover_count", 0),
        },
        "slots": slots,
        "traffic": traffic,
        "host": _read_host_telemetry(container),
        "curator": {
            "enabled": bool(container.config.curator.enabled),
            "connected": curator_connected,
            "admins_count": len(container.config.curator.admin_user_ids),
        },
        "sync_running": bool(container.sync_worker is not None and container.sync_worker.is_syncing),
        "cache": {
            "stream_ram": stream_ram,
            "stream_disk": stream_disk,
            "cover": {
                **cover_stats,
                "max_disk_bytes": container.config.storage.cover_disk_max_mb * 1024 * 1024,
                "max_mem_bytes": container.config.storage.cover_mem_max_mb * 1024 * 1024,
            },
        },
        "runtime": {
            "alias_tag": container.config.telegram.channel.alias_tag,
            "directory_label": container.config.server.directories_label or "声优",
            "default_cover_configured": has_default_cover_configured(container),
            "dlsite_enabled": bool(container.config.metadata.dlsite_enabled),
            "stream_chunk_size_kb": int(container.config.storage.stream_chunk_size_kb),
            "stream_prefetch_blocks": int(container.config.storage.stream_prefetch_blocks),
            "stream_chunk_cache_mb": int(container.config.storage.stream_chunk_cache_mb),
            "stream_disk_cache_mb": int(container.config.storage.stream_disk_cache_mb),
            "dlsite_overwrite_title": bool(container.config.metadata.dlsite_overwrite_title),
            "dlsite_prefer_channel_cover": bool(container.config.metadata.dlsite_prefer_channel_cover),
        },
    }


def _render_console_html() -> HTMLResponse:
    if not _UI_HTML_PATH.is_file():
        raise HTTPException(status_code=500, detail="Mini App template missing")
    return HTMLResponse(
        content=_UI_HTML_PATH.read_text(encoding="utf-8"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/", response_class=HTMLResponse)
async def console_root_page() -> HTMLResponse:
    return _render_console_html()


@router.get("/admin", response_class=HTMLResponse)
async def console_admin_page() -> HTMLResponse:
    return _render_console_html()


@router.get("/tg-admin", response_class=HTMLResponse)
async def tg_admin_page() -> HTMLResponse:
    return _render_console_html()

@router.get("/static/console.css")
async def console_css() -> Response:
    p = _STATIC_DIR / "console.css"
    if not p.is_file():
        raise HTTPException(status_code=404, detail="Console CSS missing")
    return Response(content=p.read_text(encoding="utf-8"), media_type="text/css; charset=utf-8", headers={"Cache-Control": "no-store"})


@router.get("/static/console.js")
async def console_js() -> Response:
    p = _STATIC_DIR / "console.js"
    if not p.is_file():
        raise HTTPException(status_code=404, detail="Console JS missing")
    return Response(content=p.read_text(encoding="utf-8"), media_type="application/javascript; charset=utf-8", headers={"Cache-Control": "no-store"})


def _serve_static_image(filename: str, media_type: str, max_age: int = 86400) -> Response:
    p = _STATIC_DIR / filename
    if not p.is_file():
        raise HTTPException(status_code=404, detail="Brand asset missing")
    return Response(
        content=p.read_bytes(),
        media_type=media_type,
        headers={"Cache-Control": f"public, max-age={max_age}"},
    )


@router.get("/favicon.ico")
async def console_favicon_ico() -> Response:
    return _serve_static_image("favicon.png", "image/png")


@router.get("/static/favicon.png")
async def console_favicon_png() -> Response:
    return _serve_static_image("favicon.png", "image/png")


@router.get("/static/apple-touch-icon.png")
async def console_apple_touch_icon() -> Response:
    return _serve_static_image("apple-touch-icon.png", "image/png")


@router.get("/static/brand-witch.jpg")
async def console_brand_witch() -> Response:
    return _serve_static_image("brand-witch.jpg", "image/jpeg")



@router.post("/api/tg-admin/bootstrap")
async def tg_admin_bootstrap(
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    counts = await container.repo.get_admin_counts()
    facets = await container.repo.admin_facets()
    subject = (
        f"tg:{admin_user['id']}"
        if admin_user.get("auth_mode") == "telegram"
        else f"web:{admin_user.get('username') or 'admin'}"
    )
    cover_token = create_jwt(
        subject,
        "tg_admin",
        container.config.server.jwt_secret,
        1,
        expire_seconds=7200,
    )
    return {
        "admin": admin_user,
        "cover_token": cover_token,
        "facets": facets,
        "system": _system_snapshot(container, counts, facets),
    }


@router.get("/api/tg-admin/cover/{work_id}")
async def tg_admin_cover(
    work_id: int,
    request: Request,
    token: str = Query(default=""),
    override: str = Query(default=""),
) -> Response:
    _verify_media_token(request, token)
    return await serve_cover_by_work_id(work_id, request, override=override, no_http_cache=True)


@router.get("/api/tg-admin/default-cover")
async def tg_admin_default_cover(
    request: Request,
    token: str = Query(default=""),
) -> Response:
    _verify_media_token(request, token)
    payload = get_default_cover_payload(request.app.state.container)
    if payload is None:
        raise HTTPException(status_code=404, detail="Default cover not configured")
    data, media_type = payload
    return Response(
        content=data,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.api_route("/api/tg-admin/stream/{work_id}/{file_index}", methods=["GET", "HEAD"])
async def tg_admin_stream_media(
    work_id: int,
    file_index: int,
    request: Request,
    token: str = Query(default=""),
) -> Response:
    _verify_media_token(request, token)
    container = request.app.state.container
    track = await container.repo.get_track_location(work_id, file_index)
    if track is not None and hasattr(container, "schedule_work_ref_warmup"):
        container.schedule_work_ref_warmup(work_id)
    return await serve_track_location(
        track,
        request,
        download=False,
        label=f"tg_admin work={work_id} file={file_index}",
    )


def _decode_subtitle_text(raw_bytes: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "shift_jis", "big5"):
        try:
            return raw_bytes.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


def _parse_lrc_lines(text: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for raw_line in text.splitlines():
        matches = list(_LRC_TS_RE.finditer(raw_line))
        if not matches:
            continue
        lyric = _LRC_TS_RE.sub("", raw_line).strip()
        if not lyric:
            continue
        for m in matches:
            mins = int(m.group(1))
            secs = int(m.group(2))
            frac_str = m.group(3) or "0"
            frac = int(frac_str) / (10 ** len(frac_str))
            entries.append({"time": round(mins * 60 + secs + frac, 3), "text": lyric})
    entries.sort(key=lambda item: item["time"])
    return entries


@router.get("/api/tg-admin/works/{work_id}/lyrics/{file_index}")
async def tg_admin_track_lyrics(
    work_id: int,
    file_index: int,
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    track = await container.repo.get_track_location(work_id, file_index)
    if track is None:
        raise HTTPException(status_code=404, detail="Subtitle track not found")
    if track.size <= 0 or track.size > 2 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="Unsupported lyric file size")
    buf = bytearray()
    try:
        async for chunk in container.chunk_engine.stream_range(track, 0, track.size - 1):
            buf.extend(chunk)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"读取歌词失败: {exc}")
    raw_text = _decode_subtitle_text(bytes(buf))
    return {
        "title": track.title,
        "ext": track.ext,
        "raw": raw_text,
        "lines": _parse_lrc_lines(raw_text),
    }


@router.get("/api/tg-admin/works")
async def tg_admin_list_works(
    request: Request,
    q: str = Query(default=""),
    scope: str = Query(default="all"),
    sort: str = Query(default="created_at"),
    issue: str = Query(default="all"),
    circle: str = Query(default=""),
    va: str = Query(default=""),
    page: int = Query(default=1, ge=1),
    pageSize: int = Query(default=20, ge=1, le=50),
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    items, total = await request.app.state.container.repo.admin_list_works(
        q=q,
        scope=scope,
        sort=sort,
        issue=issue,
        circle=circle,
        va=va,
        page=page,
        page_size=pageSize,
    )
    return {"items": items, "pagination": build_pagination(page, pageSize, total)}


@router.get("/api/tg-admin/works/{work_id}")
async def tg_admin_get_work(
    work_id: int,
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    item = await request.app.state.container.repo.admin_get_work(work_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Work not found")
    return item


@router.patch("/api/tg-admin/works/{work_id}")
async def tg_admin_update_work(
    work_id: int,
    body: WorkPatchRequest,
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    rj_val: Optional[str] = None
    if body.rj_code is not None:
        stripped = body.rj_code.strip()
        if stripped:
            parsed = extract_rj_code(stripped)
            if not parsed:
                raise HTTPException(status_code=400, detail="番号格式无效，应为 RJ/BJ/VJ + 6~8位数字")
            rj_val = parsed
        else:
            rj_val = ""

    updated = await container.repo.admin_update_work(
        work_id,
        title=body.title,
        rj_code=rj_val,
        circle_name=body.circle_name,
        va_names=body.vas,
        tag_names=body.tags,
        nsfw=body.nsfw,
        release_date=body.release_date,
        manual_edited=body.manual_edited,
        cover_action=body.cover_action,
        reset_cover=body.reset_cover,
        dir_mode=body.dir_mode,
        dir_folder_name=body.dir_folder_name,
        dlsite_status=body.dlsite_status,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="Work not found")
    if body.reset_cover or (body.cover_action and body.cover_action != "keep") or rj_val is not None:
        await container.cover_cache.invalidate(work_id)
    channel_synced = False
    channel_sync_note = ""
    if body.sync_channel:
        sync_fn = getattr(container, "edit_channel_work_caption", None)
        if sync_fn is not None:
            sync_res = await sync_fn(work_id)
            channel_synced = bool(sync_res.get("synced"))
            channel_sync_note = str(sync_res.get("note") or "")
    return {
        "item": updated,
        "channel_synced": channel_synced,
        "channel_sync_note": channel_sync_note,
    }


@router.post("/api/tg-admin/works/{work_id}/enrich")
async def tg_admin_enrich_work(
    work_id: int,
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    item = await container.repo.admin_get_work(work_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Work not found")
    rj = item.get("rj_code")
    if not rj:
        raise HTTPException(status_code=400, detail="无番号作品不支持查询 DLsite")
    status, meta = await container.dlsite_client.fetch_work(str(rj))
    if status != "done" or meta is None:
        await container.repo.apply_dlsite_metadata(work_id, status=status)
        raise HTTPException(status_code=404 if status == "not_found" else 502, detail=f"DLsite 查询结果: {status}")

    await container.repo.apply_dlsite_metadata(
        work_id,
        status="done",
        title=meta.title,
        circle_name=meta.circle_name,
        age=meta.age,
        nsfw=meta.nsfw,
        release_date=meta.release_date,
        rate_average_2dp=meta.rate_average_2dp,
        dl_count=meta.dl_count,
        price=meta.price,
        review_count=meta.review_count,
        rate_count=meta.rate_count,
        extra_tags=meta.tags,
        extra_vas=meta.vas,
        dlsite_cover_url=meta.cover_url,
        overwrite_title=container.config.metadata.dlsite_overwrite_title,
        fallback_circle_names=(container.config.telegram.channel.alias_tag, "TG Archive"),
    )
    await container.cover_cache.invalidate(work_id)
    refreshed = await container.repo.admin_get_work(work_id)
    return {"item": refreshed}


@router.patch("/api/tg-admin/works/{work_id}/tracks/{file_index}")
async def tg_admin_rename_track(
    work_id: int,
    file_index: int,
    body: TrackRenameRequest,
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    if not body.title.strip():
        raise HTTPException(status_code=400, detail="音轨名称不能为空")
    updated = await request.app.state.container.repo.admin_rename_track(work_id, file_index, body.title)
    if updated is None:
        raise HTTPException(status_code=404, detail="Track not found")
    return {"item": updated}


@router.delete("/api/tg-admin/works/{work_id}/tracks/{file_index}")
async def tg_admin_delete_track(
    work_id: int,
    file_index: int,
    request: Request,
    delete_channel: bool = Query(default=False),
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    res = await container.repo.admin_delete_track(work_id, file_index)
    if res is None:
        raise HTTPException(status_code=404, detail="Track not found")
    if delete_channel and res.get("msg_id"):
        try:
            await container.delete_channel_messages(int(res["chat_id"]), [int(res["msg_id"])])
        except Exception:
            pass
    if res.get("work_deleted") or res.get("item") is not None:
        await container.cover_cache.invalidate(work_id)
    return res


@router.delete("/api/tg-admin/works/{work_id}")
async def tg_admin_delete_work(
    work_id: int,
    request: Request,
    delete_channel: bool = Query(default=False),
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    item = await container.repo.admin_get_work(work_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Work not found")

    if delete_channel and item.get("msg_ids"):
        await container._delete_channel_messages_and_sync(int(item["chat_id"]), [int(m) for m in item["msg_ids"]])
    else:
        await container.repo.admin_delete_work(work_id)
    await container.cover_cache.invalidate(work_id)
    return {"deleted": True, "work_id": work_id, "deleted_channel": bool(delete_channel)}


@router.post("/api/tg-admin/entities/rename")
async def tg_admin_rename_entity(
    body: EntityRenameRequest,
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    if body.kind not in ("va", "circle"):
        raise HTTPException(status_code=400, detail="Unsupported entity kind")
    if not body.old_name.strip() or not body.new_name.strip():
        raise HTTPException(status_code=400, detail="名称不能为空")
    affected = await request.app.state.container.repo.admin_rename_entity(
        kind=body.kind,
        old_name=body.old_name,
        new_name=body.new_name,
        remember_alias=body.remember_alias,
    )
    facets = await request.app.state.container.repo.admin_facets()
    aliases = await request.app.state.container.repo.list_va_aliases()
    return {"affected": affected, "facets": facets, "va_aliases": aliases}


@router.get("/api/tg-admin/va-aliases")
async def tg_admin_list_va_aliases(
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    items = await request.app.state.container.repo.list_va_aliases()
    return {"items": items}


@router.delete("/api/tg-admin/va-aliases/{alias_key}")
async def tg_admin_delete_va_alias(
    alias_key: str,
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    repo = request.app.state.container.repo
    deleted = await repo.delete_va_alias(alias_key)
    if not deleted:
        raise HTTPException(status_code=404, detail="Alias rule not found")
    items = await repo.list_va_aliases()
    return {"deleted": True, "items": items}


@router.get("/api/tg-admin/voices/detail")
async def tg_admin_voice_detail(
    request: Request,
    name: str = Query(..., min_length=1),
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    detail = await request.app.state.container.repo.admin_get_voice_directory(name)
    if detail is None:
        raise HTTPException(status_code=404, detail="Voice directory not found")
    return detail


@router.post("/api/tg-admin/voices/merge")
async def tg_admin_merge_voice_works(
    request: Request,
    name: str = Query(..., min_length=1),
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    res = await container.repo.admin_merge_voice_works(name)
    if res is None:
        raise HTTPException(status_code=404, detail="Voice directory not found")
    facets = await container.repo.admin_facets()
    return {**res, "facets": facets}


@router.get("/api/tg-admin/system")
async def tg_admin_system(
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    counts = await container.repo.get_admin_counts()
    facets = await container.repo.admin_facets()
    aliases = await container.repo.list_va_aliases()
    return {
        "facets": facets,
        "va_aliases": aliases,
        "system": _system_snapshot(container, counts, facets),
    }


@router.post("/api/tg-admin/sync")
async def tg_admin_sync(
    request: Request,
    full: bool = Query(default=False),
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    if container.sync_worker is None:
        return {"status": "disabled", "added": 0, "edited": 0, "deleted": 0}
    res = await container._sync_channel_now(full=full)
    return {"status": "ok", **res}


@router.post("/api/tg-admin/enrich-pending")
async def tg_admin_enrich_pending(
    request: Request,
    include_failed: bool = Query(default=True),
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    res = await container.dlsite_enricher.enrich_pending_once(limit=30, include_failed=include_failed)
    return {"status": "ok", **res}


@router.post("/api/tg-admin/dlsite-mark-all-done")
async def tg_admin_mark_all_dlsite_done(
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    updated = await request.app.state.container.repo.admin_mark_all_dlsite_done()
    return {"status": "ok", "updated": updated}


@router.post("/api/tg-admin/cleanup-drafts")
async def tg_admin_cleanup_drafts(
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    removed = await request.app.state.container.repo.admin_cleanup_drafts()
    return {"removed": removed}


@router.post("/api/tg-admin/rebuild-fts")
async def tg_admin_rebuild_fts(
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    indexed = await request.app.state.container.repo.admin_rebuild_fts()
    return {"indexed": indexed}


@router.post("/api/tg-admin/cache/clear")
async def tg_admin_clear_cache(
    request: Request,
    target: str = Query(default="all"),
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    out: dict[str, Any] = {"target": target}
    if target == "ram":
        mem_entries = int(container.chunk_engine.cache.stats().get("entries", 0))
        await container.chunk_engine.cache.clear()
        out["stream"] = {"mem_cleared": mem_entries, "disk_cleared": 0}
    elif target == "disk":
        disk_entries = int(await container.chunk_engine.disk_cache.clear())
        out["stream"] = {"mem_cleared": 0, "disk_cleared": disk_entries}
    elif target in ("all", "stream"):
        out["stream"] = await container.chunk_engine.clear_caches()
    if target in ("all", "cover"):
        out["cover_removed"] = await container.cover_cache.clear_all()
    counts = await container.repo.get_admin_counts()
    facets = await container.repo.admin_facets()
    out["system"] = _system_snapshot(container, counts, facets)
    return out


@router.post("/api/tg-admin/backup")
async def tg_admin_send_backup(
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> dict[str, Any]:
    container = request.app.state.container
    curator = getattr(container, "curator_bot", None)
    if curator is None:
        raise HTTPException(status_code=503, detail="Curator bot 未启用")
    target_uid = int(admin_user.get("id") or 0)
    if target_uid <= 0:
        admins = list(getattr(container.config.curator, "admin_user_ids", []) or [])
        if not admins:
            raise HTTPException(status_code=400, detail="未配置 Telegram 管理员白名单，请改用本地下载备份")
        target_uid = int(admins[0])
    try:
        res = await curator.send_hot_backup_to(target_uid)
        return {"status": "ok", **res}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"发送备份失败: {exc}")


@router.get("/api/tg-admin/backup/download")
async def tg_admin_download_backup(
    request: Request,
    admin_user: dict[str, Any] = Depends(require_tg_admin),
) -> Response:
    container = request.app.state.container
    filename, payload, encrypted, _, _ = await container.build_hot_backup_package()
    media_type = "application/octet-stream" if encrypted else "application/zip"
    return Response(
        content=payload,
        media_type=media_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "no-store",
        },
    )


@ops_router.get("/api/admin/stats")
async def admin_stats(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    if user.group != "administrator":
        raise HTTPException(status_code=403, detail="Administrator required")
    c = request.app.state.container
    counts = await c.repo.get_admin_counts()
    return {
        **counts,
        "tg_slots": c.tg_pool.slot_count if c.tg_pool is not None else 0,
        "sync_running": c.sync_worker.is_syncing if c.sync_worker is not None else False,
        "chunk_cache": c.chunk_engine.cache.stats(),
        "cover_cache": c.cover_cache.stats(),
    }


@ops_router.post("/api/admin/resync")
async def trigger_resync(
    request: Request,
    full: bool = Query(default=False),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    if user.group != "administrator":
        raise HTTPException(status_code=403, detail="Administrator required")
    sync_worker = request.app.state.container.sync_worker
    if sync_worker is None:
        return {"status": "disabled"}
    result = await sync_worker.sync_now(full=full)
    return {"status": "ok", **result}


@ops_router.post("/api/admin/enrich")
async def trigger_enrich(
    request: Request,
    include_failed: bool = Query(default=False),
    limit: int = Query(default=20, ge=1, le=100),
    user: AuthenticatedUser = Depends(get_current_user),
) -> dict:
    if user.group != "administrator":
        raise HTTPException(status_code=403, detail="Administrator required")
    enricher = request.app.state.container.dlsite_enricher
    result = await enricher.enrich_pending_once(limit=limit, include_failed=include_failed)
    return {"status": "ok", **result}
