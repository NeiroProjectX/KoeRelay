"""投稿 Bot 草稿状态 SQLite 持久化与恢复 Mixin。"""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
import logging
from pathlib import Path
import re
import secrets
import tempfile
import time
from typing import Any, Awaitable, Callable, Iterable, Optional
import zipfile

import pyaes
from telethon import Button, TelegramClient, errors, events, utils
from telethon.extensions import BinaryReader
from telethon.tl.functions.bots import SetBotCommandsRequest, SetBotMenuButtonRequest
from telethon.tl.types import (
    BotCommand,
    BotCommandScopeDefault,
    BotMenuButton,
    InlineButtonTypeWebView,
    KeyboardInlineButton,
)

from koerelay.config import AppConfig, CuratorConfig, ParserConfig, TelegramConfig
from koerelay.db.repository import DatabaseRepository
from koerelay.metadata.dlsite import DLsiteMetadataClient
from koerelay.parser.media_classifier import (
    classify_telethon_message,
    describe_ignored_media,
    is_binary_raw_media,
)
from koerelay.parser.post_formatter import _esc, _plain_text_len, format_channel_post_html
from koerelay.parser.text_cleaner import (
    clean_media_filename,
    clean_message_text,
    extract_archive_va_from_filename,
    extract_hashtags,
    extract_rj_code,
    extract_trailing_artist_candidate,
    extract_va_and_circle,
    format_telegram_hashtag,
    infer_common_series_title,
    infer_non_rj_va_candidates,
    is_meaningful_text,
    is_platform_or_format_token,
    is_plausible_va_tag,
    is_seal_message,
    is_skip_message,
    is_standalone_archive_media,
    is_trailing_summary_line,
    normalize_circle_name,
    normalize_entity_name,
    split_compound_tag,
    split_multipart_suffix,
    strip_emojis,
)

logger = logging.getLogger(__name__)

_NATURAL_SPLIT_RE = re.compile(r"(\d+)")
_MEDIA_ALL_KINDS = ("audio", "video", "subtitle", "text")
DeleteMessagesCallback = Callable[[int, list[int]], Awaitable[None]]
SyncChannelCallback = Callable[[bool], Awaitable[dict[str, int]]]



from koerelay.telegram.curator.models import (
    CURATOR_BOT_COMMANDS,
    _MEDIA_ALL_KINDS,
    ArchiveBatchItem,
    ArchiveBatchQueue,
    CuratorDraft,
    CuratorMediaItem,
    DeleteMessagesCallback,
    SyncChannelCallback,
    _deserialize_tl_media,
    _extract_media_doc_size,
    _serialize_tl_media,
    _stem_match_key,
    natural_sort_key,
)
from koerelay.telegram.curator.views import (
    _build_batch_buttons,
    _build_batch_prompt_buttons,
    _build_preview_buttons,
    _build_prompt_buttons,
    _build_start_buttons,
    _format_dir_mode_summary,
    _web_app_button,
    render_archive_item_caption,
    render_archive_merged_caption,
    render_batch_preview_html,
    render_batch_prompt_html,
    render_channel_caption,
    render_preview_text,
    render_prompt_html,
    render_start_html,
)

class CuratorStateMixin:
    def _get_or_create_draft(self, user_id: int) -> CuratorDraft:
        draft = self._drafts.get(user_id)
        if draft is None:
            draft = CuratorDraft(
                user_id=user_id,
                sort_by_name=self.cfg.default_sort_by_name,
            )
            self._drafts[user_id] = draft
        return draft


    @staticmethod
    def _serialize_media_item(item: CuratorMediaItem) -> dict[str, Any]:
        return {
            "msg_id": int(item.msg_id),
            "doc_id": int(item.doc_id),
            "media_kind": item.media_kind,
            "title": item.title,
            "ext": item.ext,
            "size": int(item.size),
            "raw_media": _serialize_tl_media(item.raw_media),
            "grouped_id": item.grouped_id,
        }


    @staticmethod
    def _deserialize_media_item(raw: dict[str, Any]) -> Optional[CuratorMediaItem]:
        media_obj = _deserialize_tl_media(raw.get("raw_media"))
        if media_obj is None:
            return None
        return CuratorMediaItem(
            msg_id=int(raw.get("msg_id") or 0),
            doc_id=int(raw.get("doc_id") or 0),
            media_kind=str(raw.get("media_kind") or "audio"),
            title=str(raw.get("title") or ""),
            ext=str(raw.get("ext") or ""),
            size=int(raw.get("size") or 0),
            raw_media=media_obj,
            grouped_id=int(raw["grouped_id"]) if raw.get("grouped_id") is not None else None,
        )


    @classmethod
    def _serialize_draft(cls, draft: CuratorDraft) -> dict[str, Any]:
        return {
            "user_id": int(draft.user_id),
            "raw_title": draft.raw_title,
            "dlsite_title": draft.dlsite_title,
            "use_dlsite_title": bool(draft.use_dlsite_title),
            "rj_code": draft.rj_code,
            "dlsite_looked_up_code": draft.dlsite_looked_up_code,
            "dlsite_release": draft.dlsite_release,
            "dlsite_age_label": draft.dlsite_age_label,
            "circle_name": draft.circle_name,
            "dlsite_circle": draft.dlsite_circle,
            "vas": list(draft.vas),
            "dlsite_vas": list(draft.dlsite_vas),
            "raw_tags": list(draft.raw_tags),
            "dlsite_tags": list(draft.dlsite_tags),
            "excluded_tags": sorted(draft.excluded_tags),
            "photos": [_serialize_tl_media(p) for p in draft.photos],
            "photo_group_ids": list(draft.photo_group_ids),
            "photo_msg_ids": list(draft.photo_msg_ids),
            "photo_sizes": list(draft.photo_sizes),
            "dlsite_cover_url": draft.dlsite_cover_url,
            "tracks": [cls._serialize_media_item(t) for t in draft.tracks],
            "ignored_count": int(draft.ignored_count),
            "ignored_notes": list(draft.ignored_notes),
            "status_note": draft.status_note,
            "sort_by_name": bool(draft.sort_by_name),
            "manual_title": bool(draft.manual_title),
            "manual_circle": bool(draft.manual_circle),
            "dir_mode": draft.dir_mode,
            "dir_folder_name": draft.dir_folder_name,
            "preview_msg_id": draft.preview_msg_id,
            "preview_has_media": bool(draft.preview_has_media),
        }


    @classmethod
    def _deserialize_draft(cls, raw: dict[str, Any]) -> CuratorDraft:
        photos: list[Any] = []
        photo_gids: list[Optional[int]] = []
        photo_mids: list[Optional[int]] = []
        photo_sizes: list[int] = []
        raw_gids = raw.get("photo_group_ids") or []
        raw_mids = raw.get("photo_msg_ids") or []
        raw_szs = raw.get("photo_sizes") or []
        for idx, p_blob in enumerate(raw.get("photos") or []):
            p_obj = _deserialize_tl_media(p_blob)
            if p_obj is None:
                continue
            photos.append(p_obj)
            photo_gids.append(raw_gids[idx] if idx < len(raw_gids) else None)
            photo_mids.append(raw_mids[idx] if idx < len(raw_mids) else None)
            photo_sizes.append(int(raw_szs[idx]) if idx < len(raw_szs) else 0)
        tracks: list[CuratorMediaItem] = []
        for t_raw in raw.get("tracks") or []:
            if isinstance(t_raw, dict):
                item = cls._deserialize_media_item(t_raw)
                if item is not None:
                    tracks.append(item)
        return CuratorDraft(
            user_id=int(raw.get("user_id") or 0),
            raw_title=str(raw.get("raw_title") or ""),
            dlsite_title=str(raw.get("dlsite_title") or ""),
            use_dlsite_title=bool(raw.get("use_dlsite_title", True)),
            rj_code=raw.get("rj_code"),
            dlsite_looked_up_code=raw.get("dlsite_looked_up_code"),
            dlsite_release=str(raw.get("dlsite_release") or ""),
            dlsite_age_label=str(raw.get("dlsite_age_label") or ""),
            circle_name=raw.get("circle_name"),
            dlsite_circle=raw.get("dlsite_circle"),
            vas=list(raw.get("vas") or []),
            dlsite_vas=list(raw.get("dlsite_vas") or []),
            raw_tags=list(raw.get("raw_tags") or []),
            dlsite_tags=list(raw.get("dlsite_tags") or []),
            excluded_tags=set(raw.get("excluded_tags") or []),
            photos=photos,
            photo_group_ids=photo_gids,
            photo_msg_ids=photo_mids,
            photo_sizes=photo_sizes,
            dlsite_cover_url=str(raw.get("dlsite_cover_url") or ""),
            tracks=tracks,
            ignored_count=int(raw.get("ignored_count") or 0),
            ignored_notes=list(raw.get("ignored_notes") or []),
            status_note=str(raw.get("status_note") or ""),
            sort_by_name=bool(raw.get("sort_by_name", True)),
            manual_title=bool(raw.get("manual_title", False)),
            manual_circle=bool(raw.get("manual_circle", False)),
            dir_mode=str(raw.get("dir_mode") or "auto"),
            dir_folder_name=str(raw.get("dir_folder_name") or ""),
            preview_msg_id=int(raw["preview_msg_id"]) if raw.get("preview_msg_id") is not None else None,
            preview_has_media=bool(raw.get("preview_has_media", False)),
        )


    @classmethod
    def _serialize_batch(cls, queue: ArchiveBatchQueue) -> dict[str, Any]:
        items_out: list[dict[str, Any]] = []
        for it in queue.items:
            items_out.append(
                {
                    "msg_id": int(it.msg_id),
                    "doc_id": int(it.doc_id),
                    "media_kind": it.media_kind,
                    "file_title": it.file_title,
                    "display_title": it.display_title,
                    "va_name": it.va_name,
                    "tags": list(it.tags),
                    "raw_media": _serialize_tl_media(it.raw_media),
                    "photos": [_serialize_tl_media(p) for p in it.photos],
                    "photo_msg_ids": list(it.photo_msg_ids),
                    "photo_sizes": list(it.photo_sizes),
                    "extra_medias": [cls._serialize_media_item(m) for m in it.extra_medias],
                    "grouped_id": it.grouped_id,
                    "extra_vas": list(it.extra_vas),
                    "circle_name": it.circle_name,
                    "manual_tags": list(it.manual_tags),
                    "suggested_vas": list(it.suggested_vas),
                    "file_size": int(it.file_size),
                    "duration": float(it.duration),
                    "dir_mode": it.dir_mode,
                    "dir_folder_name": it.dir_folder_name,
                }
            )
        return {
            "user_id": int(queue.user_id),
            "items": items_out,
            "preview_msg_id": queue.preview_msg_id,
            "status_note": queue.status_note,
            "merge_as_single_work": bool(queue.merge_as_single_work),
            "merge_user_override": queue.merge_user_override,
            "custom_title": queue.custom_title,
            "circle_name": queue.circle_name,
            "manual_tags": list(queue.manual_tags),
            "excluded_tags": sorted(queue.excluded_tags),
            "pack_same_va_audios": bool(queue.pack_same_va_audios),
            "dir_mode": queue.dir_mode,
            "dir_folder_name": queue.dir_folder_name,
            "excluded_vas": sorted(queue.excluded_vas),
        }


    @classmethod
    def _deserialize_batch(cls, raw: dict[str, Any]) -> ArchiveBatchQueue:
        items_out: list[ArchiveBatchItem] = []
        for it_raw in raw.get("items") or []:
            if not isinstance(it_raw, dict):
                continue
            raw_media_obj = _deserialize_tl_media(it_raw.get("raw_media"))
            photos: list[Any] = []
            photo_mids: list[Optional[int]] = []
            photo_sizes: list[int] = []
            raw_mids = it_raw.get("photo_msg_ids") or []
            raw_szs = it_raw.get("photo_sizes") or []
            for idx, p_blob in enumerate(it_raw.get("photos") or []):
                p_obj = _deserialize_tl_media(p_blob)
                if p_obj is not None:
                    photos.append(p_obj)
                    photo_mids.append(raw_mids[idx] if idx < len(raw_mids) else None)
                    photo_sizes.append(int(raw_szs[idx]) if idx < len(raw_szs) else 0)
            extras: list[CuratorMediaItem] = []
            for ex_raw in it_raw.get("extra_medias") or []:
                if isinstance(ex_raw, dict):
                    ex_obj = cls._deserialize_media_item(ex_raw)
                    if ex_obj is not None:
                        extras.append(ex_obj)
            if raw_media_obj is None and not photos and not extras:
                continue
            items_out.append(
                ArchiveBatchItem(
                    msg_id=int(it_raw.get("msg_id") or 0),
                    doc_id=int(it_raw.get("doc_id") or 0),
                    media_kind=str(it_raw.get("media_kind") or "audio"),
                    file_title=str(it_raw.get("file_title") or ""),
                    display_title=str(it_raw.get("display_title") or ""),
                    va_name=str(it_raw.get("va_name") or "未分组"),
                    tags=list(it_raw.get("tags") or []),
                    raw_media=raw_media_obj,
                    photos=photos,
                    photo_msg_ids=photo_mids,
                    photo_sizes=photo_sizes,
                    extra_medias=extras,
                    grouped_id=int(it_raw["grouped_id"]) if it_raw.get("grouped_id") is not None else None,
                    extra_vas=list(it_raw.get("extra_vas") or []),
                    circle_name=it_raw.get("circle_name"),
                    manual_tags=list(it_raw.get("manual_tags") or []),
                    suggested_vas=list(it_raw.get("suggested_vas") or []),
                    file_size=int(it_raw.get("file_size") or 0),
                    duration=float(it_raw.get("duration") or 0.0),
                    dir_mode=str(it_raw.get("dir_mode") or "auto"),
                    dir_folder_name=str(it_raw.get("dir_folder_name") or ""),
                )
            )
        return ArchiveBatchQueue(
            user_id=int(raw.get("user_id") or 0),
            items=items_out,
            preview_msg_id=int(raw["preview_msg_id"]) if raw.get("preview_msg_id") is not None else None,
            status_note=str(raw.get("status_note") or ""),
            merge_as_single_work=bool(raw.get("merge_as_single_work", False)),
            merge_user_override=raw.get("merge_user_override"),
            custom_title=raw.get("custom_title"),
            circle_name=raw.get("circle_name"),
            manual_tags=list(raw.get("manual_tags") or []),
            excluded_tags=set(raw.get("excluded_tags") or []),
            pack_same_va_audios=bool(raw.get("pack_same_va_audios", True)),
            dir_mode=str(raw.get("dir_mode") or "auto"),
            dir_folder_name=str(raw.get("dir_folder_name") or ""),
            excluded_vas=set(raw.get("excluded_vas") or []),
        )


    async def _persist_user_state(self, uid: int) -> None:
        try:
            if uid in self._archive_batches:
                batch_q = self._archive_batches[uid]
                if not batch_q.items:
                    await self.repo.delete_curator_state(uid)
                    return
                payload = json.dumps(self._serialize_batch(batch_q), ensure_ascii=False)
                await self.repo.save_curator_state(uid, "batch", payload)
                return
            draft = self._drafts.get(uid)
            if draft is not None and (
                draft.tracks
                or draft.photos
                or draft.raw_title
                or draft.rj_code
                or draft.circle_name
                or draft.vas
                or draft.raw_tags
            ):
                payload = json.dumps(self._serialize_draft(draft), ensure_ascii=False)
                await self.repo.save_curator_state(uid, "draft", payload)
                return
            await self.repo.delete_curator_state(uid)
        except Exception as exc:
            logger.debug("Skipping curator state persist uid=%s: %s", uid, exc)


    async def _delete_persisted_state(self, uid: int) -> None:
        try:
            await self.repo.delete_curator_state(uid)
        except Exception as exc:
            logger.debug("Skipping curator state delete uid=%s: %s", uid, exc)


    async def _restore_persisted_states(self) -> None:
        try:
            rows = await self.repo.load_all_curator_states()
        except Exception as exc:
            logger.debug("Failed loading persisted curator states: %s", exc)
            return
        restored = 0
        for row in rows:
            uid = int(row["user_id"])
            if self.admin_ids and uid not in self.admin_ids:
                continue
            try:
                data = json.loads(row["payload_json"])
            except Exception:
                continue
            if row["mode"] == "batch":
                queue = self._deserialize_batch(data)
                if queue.items:
                    queue.status_note = queue.status_note or "服务重启后已自动恢复上次未发布队列"
                    self._archive_batches[uid] = queue
                    restored += 1
            elif row["mode"] == "draft":
                draft = self._deserialize_draft(data)
                if draft.tracks or draft.photos or draft.raw_title or draft.rj_code:
                    draft.status_note = draft.status_note or "服务重启后已自动恢复上次未发布草稿"
                    self._drafts[uid] = draft
                    restored += 1
        if restored:
            logger.info("Restored %d persisted curator draft/batch state(s)", restored)


    async def _get_known_vas(self) -> list[str]:
        import time
        now = time.monotonic()
        if now - self._known_vas_fetched_at > 30.0:
            try:
                non_rj_rows = await self.repo.list_vas(rj_only=False)
                all_rows = await self.repo.list_vas(rj_only=None)
                merged: list[str] = []
                seen: set[str] = set()
                for row in (*non_rj_rows, *all_rows):
                    name = str(row.get("name") or "").strip()
                    if not name:
                        continue
                    low = name.lower()
                    if low not in seen:
                        seen.add(low)
                        merged.append(name)
                self._known_vas_cache = merged
                self._known_vas_fetched_at = now
            except Exception:
                pass
        return self._known_vas_cache


    def _get_user_lock(self, user_id: int) -> asyncio.Lock:
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

