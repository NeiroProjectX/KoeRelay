from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging
import math
import re
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

import httpx

from koerelay.config import MetadataConfig
from koerelay.db.repository import DatabaseRepository
from koerelay.parser.text_cleaner import (
    normalize_circle_name,
    normalize_entity_name,
    split_compound_tag,
    strip_emojis,
)

logger = logging.getLogger(__name__)


def _locale_query_value(locale: str) -> str:
    low = (locale or "zh-cn").strip().lower().replace("-", "_")
    if low in ("zh_cn", "zh_hans", "zh"):
        return "zh_CN"
    if low in ("zh_tw", "zh_hant"):
        return "zh_TW"
    if low.startswith("en"):
        return "en_US"
    return "ja_JP"


def _site_candidates(rj_code: str) -> list[str]:
    prefix = rj_code[:2].upper()
    if prefix == "BJ":
        return ["books", "maniax", "home"]
    if prefix == "VJ":
        return ["pro", "maniax", "home"]
    return ["maniax", "home"]


def _normalize_dlsite_url(raw: str) -> str:
    url = (raw or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        return f"https:{url}"
    return url


def _is_allowed_dlsite_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    return (
        host == "dlsite.jp"
        or host.endswith(".dlsite.jp")
        or host == "dlsite.com"
        or host.endswith(".dlsite.com")
    )


def _looks_like_image(data: bytes) -> bool:
    if len(data) < 12:
        return False
    return (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or data.startswith((b"GIF87a", b"GIF89a"))
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )


def _safe_int(val: Any) -> Optional[int]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return int(f) if math.isfinite(f) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        f = float(val)
        return round(f, 2) if math.isfinite(f) else None
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass(slots=True)
class DLsiteWorkMetadata:
    rj_code: str
    title: Optional[str] = None
    circle_name: Optional[str] = None
    age: str = "adult"
    nsfw: int = 1
    release_date: Optional[str] = None
    rate_average_2dp: Optional[float] = None
    dl_count: Optional[int] = None
    price: Optional[int] = None
    review_count: Optional[int] = None
    rate_count: Optional[int] = None
    tags: list[str] = field(default_factory=list)
    vas: list[str] = field(default_factory=list)
    cover_url: str = ""


def parse_dlsite_product_payload(rj_code: str, item: dict[str, Any]) -> DLsiteWorkMetadata:
    """Parse one product object returned by DLsite product.json API."""
    title = strip_emojis(str(item.get("work_name") or "")) or None
    raw_circle = str(item.get("maker_name") or "").strip()
    circle = normalize_circle_name(raw_circle) or None if raw_circle else None

    raw_age_cat = _safe_int(item.get("age_category"))
    age_str = str(item.get("age_category_string") or "").upper()
    if raw_age_cat in (1, 2) or age_str in ("GEN", "ALL", "R15"):
        age = "general"
        nsfw = 0
    else:
        age = "adult"
        nsfw = 1

    raw_date = str(item.get("regist_date") or "").strip()
    release_date = raw_date[:10] if len(raw_date) >= 10 else None

    tags: list[str] = []
    seen_tags: set[str] = set()
    genres = item.get("genres") or []
    if isinstance(genres, list):
        for g in genres:
            if isinstance(g, dict) and g.get("name"):
                for t in split_compound_tag(str(g["name"])):
                    low = t.lower()
                    if low not in seen_tags:
                        seen_tags.add(low)
                        tags.append(t)

    vas: list[str] = []
    seen_vas: set[str] = set()
    creaters = item.get("creaters") or item.get("creators") or {}
    if isinstance(creaters, dict):
        voice_by = creaters.get("voice_by") or []
        if isinstance(voice_by, list):
            for v in voice_by:
                if isinstance(v, dict) and v.get("name"):
                    for part in re.split(r"[/／|｜、,，]+", str(v["name"])):
                        name = normalize_entity_name(part)
                        low = name.lower()
                        if name and low not in seen_vas:
                            seen_vas.add(low)
                            vas.append(name)

    cover_url = ""
    img_main = item.get("image_main")
    if isinstance(img_main, dict):
        cover_url = _normalize_dlsite_url(str(img_main.get("url") or ""))
    if not cover_url:
        img_thumb = item.get("image_thum")
        if isinstance(img_thumb, dict):
            cover_url = _normalize_dlsite_url(str(img_thumb.get("url") or ""))

    return DLsiteWorkMetadata(
        rj_code=rj_code.upper(),
        title=title,
        circle_name=circle,
        age=age,
        nsfw=nsfw,
        release_date=release_date,
        rate_average_2dp=_safe_float(item.get("rate_average_2dp")),
        dl_count=_safe_int(item.get("dl_count")),
        price=_safe_int(item.get("price")),
        review_count=_safe_int(item.get("review_count")),
        rate_count=_safe_int(item.get("rate_count")),
        tags=tags,
        vas=vas,
        cover_url=cover_url,
    )


class DLsiteMetadataClient:
    """Async DLsite metadata and fallback cover fetcher with bounded concurrency."""

    def __init__(
        self,
        cfg: MetadataConfig,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.cfg = cfg
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None
        self._sem = asyncio.Semaphore(max(1, cfg.dlsite_concurrency))

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            kwargs: dict[str, Any] = {
                "timeout": httpx.Timeout(self.cfg.dlsite_timeout_sec),
                "follow_redirects": True,
                "cookies": {"locale": _locale_query_value(self.cfg.dlsite_locale)},
                "headers": {
                    "User-Agent": "Mozilla/5.0 (compatible; KoeRelay/0.2)",
                    "Accept": "application/json, text/plain, */*",
                },
            }
            if self._transport is not None:
                kwargs["transport"] = self._transport
            elif self.cfg.dlsite_proxy:
                kwargs["proxy"] = self.cfg.dlsite_proxy
            self._client = httpx.AsyncClient(**kwargs)
        return self._client

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def fetch_work(self, rj_code: str) -> tuple[str, Optional[DLsiteWorkMetadata]]:
        """Fetch metadata for RJ/BJ/VJ code. Returns (status, metadata)."""
        code = (rj_code or "").strip().upper()
        if not code:
            return "not_found", None

        locale = _locale_query_value(self.cfg.dlsite_locale)
        client = self._get_client()

        async with self._sem:
            saw_network_error = False
            for site in _site_candidates(code):
                url = f"https://www.dlsite.com/{site}/api/=/product.json"
                try:
                    resp = await client.get(
                        url,
                        params={"workno": code, "locale": locale},
                    )
                except (httpx.HTTPError, OSError) as exc:
                    logger.warning("DLsite request failed for %s (%s): %s", code, site, exc)
                    saw_network_error = True
                    continue

                if resp.status_code == 404:
                    continue
                if resp.status_code in (403, 406, 429) or resp.status_code >= 500 or resp.status_code != 200:
                    saw_network_error = True
                    continue

                try:
                    data = resp.json()
                except ValueError:
                    saw_network_error = True
                    continue

                if isinstance(data, list) and data and isinstance(data[0], dict):
                    return "done", parse_dlsite_product_payload(code, data[0])

            return ("failed" if saw_network_error else "not_found"), None

    async def download_cover(self, cover_url: str) -> Optional[bytes]:
        url = _normalize_dlsite_url(cover_url)
        if not url or not _is_allowed_dlsite_url(url):
            return None
        client = self._get_client()
        max_bytes = 15 * 1024 * 1024
        async with self._sem:
            curr = url
            for _ in range(4):
                if not _is_allowed_dlsite_url(curr):
                    logger.warning("Rejected non-DLsite cover URL/redirect: %s", curr)
                    return None
                try:
                    async with client.stream("GET", curr, follow_redirects=False) as resp:
                        if resp.status_code in (301, 302, 303, 307, 308):
                            loc = resp.headers.get("location") or ""
                            if not loc:
                                return None
                            curr = urljoin(curr, loc)
                            continue
                        if resp.status_code != 200:
                            return None
                        ctype = (resp.headers.get("content-type") or "").lower().split(";")[0].strip()
                        if ctype and not (ctype.startswith("image/") or ctype == "application/octet-stream"):
                            logger.warning("Rejected non-image DLsite cover Content-Type %r from %s", ctype, curr)
                            return None
                        cl_raw = resp.headers.get("content-length")
                        if cl_raw and cl_raw.isdigit() and int(cl_raw) > max_bytes:
                            logger.warning("Rejected oversized DLsite cover header %s bytes from %s", cl_raw, curr)
                            return None
                        buf = bytearray()
                        async for chunk in resp.aiter_bytes(65536):
                            if not chunk:
                                continue
                            buf.extend(chunk)
                            if len(buf) > max_bytes:
                                logger.warning("Aborted oversized DLsite cover stream > %d bytes from %s", max_bytes, curr)
                                return None
                        data = bytes(buf)
                        if not data or not _looks_like_image(data):
                            logger.warning("Rejected invalid DLsite cover payload from %s (%d bytes)", curr, len(data))
                            return None
                        return data
                except (httpx.HTTPError, OSError) as exc:
                    logger.warning("Failed to download DLsite cover %s: %s", curr, exc)
                    return None
        return None


class DLsiteEnricher:
    """Background worker that enriches RJ/BJ/VJ works without blocking sync or leaking tasks."""

    def __init__(
        self,
        *,
        cfg: MetadataConfig,
        repo: DatabaseRepository,
        client: DLsiteMetadataClient,
        fallback_circle_names: tuple[str, ...] = ("TG精选", "TG Archive"),
    ) -> None:
        self.cfg = cfg
        self.repo = repo
        self.client = client
        self.fallback_circle_names = fallback_circle_names
        self._wakeup = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None
        self._run_lock = asyncio.Lock()
        self._stopped = False

    def start(self) -> None:
        if not self.cfg.dlsite_enabled or self._task is not None:
            return
        self._stopped = False
        self._task = asyncio.create_task(self._loop())
        self._wakeup.set()

    async def stop(self) -> None:
        self._stopped = True
        self._wakeup.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self.client.close()

    def notify(self) -> None:
        if self.cfg.dlsite_enabled:
            self._wakeup.set()

    async def enrich_pending_once(self, *, limit: int = 20, include_failed: bool = False) -> dict[str, int]:
        if not self.cfg.dlsite_enabled:
            return {"processed": 0, "done": 0, "not_found": 0, "failed": 0}

        async with self._run_lock:
            if include_failed:
                await self.repo.reset_failed_dlsite_works()

            stats = {"processed": 0, "done": 0, "not_found": 0, "failed": 0}
            pending = await self.repo.list_pending_dlsite_works(limit=limit)
            for item in pending:
                if self._stopped:
                    break
                work_id = int(item["id"])
                rj_code = str(item["rj_code"])
                try:
                    status, meta = await self.client.fetch_work(rj_code)
                    stats["processed"] += 1
                    if status == "done" and meta is not None:
                        await self.repo.apply_dlsite_metadata(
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
                            overwrite_title=self.cfg.dlsite_overwrite_title,
                            fallback_circle_names=self.fallback_circle_names,
                        )
                        stats["done"] += 1
                    else:
                        await self.repo.apply_dlsite_metadata(work_id, status=status)
                        stats[status] = stats.get(status, 0) + 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("DLsite enrichment failed for %s (work=%s): %s", rj_code, work_id, exc)
                    stats["processed"] += 1
                    stats["failed"] += 1
                    await self.repo.apply_dlsite_metadata(work_id, status="failed")
                await asyncio.sleep(0.4)
            return stats

    async def _loop(self) -> None:
        timeout = self.cfg.dlsite_poll_interval_sec if self.cfg.dlsite_poll_interval_sec > 0 else None
        while not self._stopped:
            try:
                await asyncio.wait_for(self._wakeup.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
            self._wakeup.clear()
            if self._stopped:
                break
            try:
                while not self._stopped:
                    res = await self.enrich_pending_once(limit=20, include_failed=False)
                    if res["processed"] < 20:
                        break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("DLsite background enrichment error: %s", exc)
