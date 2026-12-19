"""封面读取缓存兜底与 HTTP 206 Range 音视频零落盘流式传输接口。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import re
from typing import Any, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from koerelay.api.auth import AuthenticatedUser, get_current_user
from koerelay.db.repository import TrackLocation

logger = logging.getLogger(__name__)
router = APIRouter()

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$", re.IGNORECASE)


def parse_byte_range(range_header: Optional[str], total_size: int) -> Optional[tuple[int, int]]:
    """Parse HTTP Range header into inclusive (start, end). Returns None if no Range header."""
    if not range_header:
        return None
    header = range_header.strip()
    if "," in header and header.lower().startswith("bytes="):
        header = header.split(",", 1)[0].strip()
    m = _RANGE_RE.match(header)
    if not m:
        raise ValueError("Unsupported range format")
    raw_start, raw_end = m.group(1), m.group(2)
    if not raw_start and not raw_end:
        raise ValueError("Empty range bounds")
    if total_size <= 0:
        raise ValueError("Empty resource")

    if not raw_start:
        suffix_len = int(raw_end)
        if suffix_len <= 0:
            raise ValueError("Non-positive suffix range")
        start = max(0, total_size - suffix_len)
        end = total_size - 1
    else:
        start = int(raw_start)
        end = int(raw_end) if raw_end else total_size - 1

    if start < 0 or start >= total_size or end < start:
        raise ValueError("Range out of bounds")
    end = min(end, total_size - 1)
    return start, end


def _guess_image_media_type(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".png":
        return "image/png"
    if ext == ".webp":
        return "image/webp"
    return "image/jpeg"


def has_default_cover_configured(container: Any) -> bool:
    raw = str(getattr(container.config.storage, "default_cover_path", "") or "").strip()
    if not raw:
        return False
    return Path(raw).is_file()


def get_default_cover_payload(container: Any) -> Optional[tuple[bytes, str]]:
    raw = str(getattr(container.config.storage, "default_cover_path", "") or "").strip()
    if not raw:
        return None
    p = Path(raw)
    try:
        st = p.stat()
    except OSError:
        return None
    if not p.is_file():
        return None
    cached = getattr(container, "_default_cover_memo", None)
    key = (str(p), st.st_mtime_ns, st.st_size)
    if cached is not None and cached[0] == key:
        return cached[1], cached[2]
    data = p.read_bytes()
    media_type = _guess_image_media_type(p)
    container._default_cover_memo = (key, data, media_type)
    return data, media_type


@router.get("/api/cover/default")
async def get_default_cover(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    payload = get_default_cover_payload(request.app.state.container)
    if payload is None:
        raise HTTPException(status_code=404, detail="Default cover not configured")
    data, media_type = payload
    return Response(
        content=data,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.get("/api/cover/{work_id}")
async def get_cover(
    work_id: int,
    request: Request,
    type: str = "main",
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await serve_cover_by_work_id(work_id, request)


async def serve_cover_by_work_id(
    work_id: int,
    request: Request,
    *,
    override: str = "",
    no_http_cache: bool = False,
) -> Response:
    container = request.app.state.container
    override_norm = (override or "").strip().lower()
    use_cache = override_norm not in ("own", "default", "dlsite")
    http_cache_ctrl = "no-store" if (no_http_cache or not use_cache) else "private, max-age=300"
    if use_cache:
        cached = await container.cover_cache.get(work_id)
        if cached is not None:
            return Response(
                content=cached,
                media_type="image/jpeg",
                headers={"Cache-Control": http_cache_ctrl},
            )

    cover_src = await container.repo.get_cover_source(work_id, override=override_norm)
    if cover_src is None:
        raise HTTPException(status_code=404, detail="Cover not found")

    cover_override = override_norm if override_norm in ("own", "default", "dlsite") else str(cover_src.get("cover_override") or "")
    has_tg_cover = bool(cover_src.get("cover_msg_id"))
    dlsite_url = str(cover_src.get("dlsite_cover_url") or "")
    rj_code = str(cover_src.get("rj_code") or "")
    cover_kind = str(cover_src.get("cover_kind") or "")
    if cover_override == "default":
        has_tg_cover = False
        dlsite_url = ""
    elif cover_override == "dlsite":
        has_tg_cover = False
    elif cover_override == "own":
        pass  # Keep embedded thumb or channel photo even on non-RJ archive works
    else:
        # Auto mode: non-RJ archive works default to configured default cover rather than ad/QR thumbs.
        if not rj_code and cover_kind == "thumb":
            has_tg_cover = False

    if not has_tg_cover and not dlsite_url and (not rj_code or cover_override == "default"):
        default_payload = get_default_cover_payload(container)
        if default_payload is not None:
            data, media_type = default_payload
            return Response(
                content=data,
                media_type=media_type,
                headers={"Cache-Control": http_cache_ctrl},
            )
        raise HTTPException(status_code=404, detail="Cover not found")

    # Single-flight cover download per work_id.
    lock = container.cover_locks.setdefault(work_id, asyncio.Lock())
    try:
        async with lock:
            if use_cache:
                cached_again = await container.cover_cache.get(work_id)
                if cached_again is not None:
                    return Response(
                        content=cached_again,
                        media_type="image/jpeg",
                        headers={"Cache-Control": http_cache_ctrl},
                    )

            prefer_channel = (
                True
                if cover_override == "own"
                else (False if cover_override == "dlsite" else container.config.metadata.dlsite_prefer_channel_cover)
            )
            data: Optional[bytes] = None

            async def _fetch_tg() -> Optional[bytes]:
                if not has_tg_cover or container.tg_pool is None:
                    return None
                media_info = cover_src.get("media") or {}
                is_photo = cover_src.get("cover_kind") == "photo" or media_info.get("tg_type") == "photo"
                thumb_type = str(media_info.get("thumb_size_type") or "")
                return await container.tg_pool.download_cover_bytes(
                    int(cover_src["chat_id"]),
                    int(cover_src["cover_msg_id"]),
                    is_photo=is_photo,
                    thumb_size_type=thumb_type,
                )

            async def _fetch_dlsite() -> Optional[bytes]:
                url = dlsite_url
                if not url and rj_code and container.config.metadata.dlsite_enabled:
                    status, meta = await container.dlsite_client.fetch_work(rj_code)
                    if status == "done" and meta is not None and meta.cover_url:
                        url = meta.cover_url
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
                if url:
                    return await container.dlsite_client.download_cover(url)
                return None

            if prefer_channel:
                data = await _fetch_tg() or await _fetch_dlsite()
            else:
                data = await _fetch_dlsite() or await _fetch_tg()

            if not data:
                default_payload = get_default_cover_payload(container)
                if default_payload is not None:
                    data, media_type = default_payload
                    return Response(
                        content=data,
                        media_type=media_type,
                        headers={"Cache-Control": http_cache_ctrl},
                    )
                raise HTTPException(status_code=404, detail="Cover unavailable")
            if use_cache:
                await container.cover_cache.put(work_id, data)
            return Response(
                content=data,
                media_type="image/jpeg",
                headers={"Cache-Control": http_cache_ctrl},
            )
    finally:
        if not lock.locked():
            container.cover_locks.pop(work_id, None)


@router.api_route("/api/media/stream/{work_id}/{file_index}", methods=["GET", "HEAD"])
async def stream_media(
    work_id: int,
    file_index: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _serve_media(work_id, file_index, request, download=False)


@router.api_route("/api/media/download/{work_id}/{file_index}", methods=["GET", "HEAD"])
async def download_media(
    work_id: int,
    file_index: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    return await _serve_media(work_id, file_index, request, download=True)


async def _serve_media(
    work_id: int,
    file_index: int,
    request: Request,
    *,
    download: bool,
) -> Response:
    container = request.app.state.container
    track = await container.repo.get_track_location(work_id, file_index)
    if track is not None and hasattr(container, "schedule_work_ref_warmup"):
        container.schedule_work_ref_warmup(work_id)
    return await serve_track_location(
        track,
        request,
        download=download,
        label=f"work={work_id} file={file_index}",
    )


async def serve_track_location(
    track: Optional[TrackLocation],
    request: Request,
    *,
    download: bool,
    label: str = "",
) -> Response:
    container = request.app.state.container
    if track is None:
        raise HTTPException(status_code=404, detail="Track not found")

    total_size = track.size
    if total_size <= 0:
        raise HTTPException(status_code=404, detail="Empty media")

    range_header = request.headers.get("Range")
    try:
        parsed_range = parse_byte_range(range_header, total_size)
    except ValueError:
        return Response(
            status_code=416,
            headers={
                "Content-Range": f"bytes */{total_size}",
                "Accept-Ranges": "bytes",
            },
        )

    if parsed_range is not None:
        start, end = parsed_range
        status_code = 206
    else:
        start, end = 0, total_size - 1
        status_code = 200

    content_length = end - start + 1
    headers: dict[str, str] = {
        "Accept-Ranges": "bytes",
        "Content-Length": str(content_length),
        "Cache-Control": "no-transform",
        "X-Accel-Buffering": "no",
    }
    if status_code == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{total_size}"
    if download:
        encoded_name = quote(track.title)
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{encoded_name}"

    if request.method == "HEAD":
        return Response(
            status_code=status_code,
            media_type=track.mime_type,
            headers=headers,
        )

    stream_gen = container.chunk_engine.stream_range(track, start, end)
    try:
        first_chunk = await anext(stream_gen, None)
    except Exception as exc:
        await stream_gen.aclose()
        logger.exception("Failed initial chunk stream %s: %s", label, exc)
        raise HTTPException(status_code=502, detail="Failed to read media chunk from Telegram")

    if first_chunk is None:
        await stream_gen.aclose()
        raise HTTPException(status_code=502, detail="Empty media stream from Telegram")

    async def body_iter():
        try:
            yield first_chunk
            async for chunk in stream_gen:
                yield chunk
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Mid-stream chunk error %s: %s", label, exc)
            raise
        finally:
            await stream_gen.aclose()

    return StreamingResponse(
        body_iter(),
        status_code=status_code,
        media_type=track.mime_type,
        headers=headers,
    )
