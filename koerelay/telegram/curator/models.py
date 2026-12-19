"""投稿 Bot 数据模型、TL 媒体二进制序列化与排序辅助函数。"""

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



def _serialize_tl_media(obj: Any) -> Optional[dict[str, Any]]:
    if obj is None:
        return None
    if isinstance(obj, (str, int, float, bool)):
        return {"k": "prim", "v": obj}
    if hasattr(obj, "_bytes") or hasattr(obj, "__bytes__"):
        try:
            raw = bytes(obj)
            return {"k": "tl", "v": base64.b64encode(raw).decode("ascii")}
        except Exception:
            return None
    return None


def _deserialize_tl_media(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    kind = payload.get("k")
    val = payload.get("v")
    if kind == "prim":
        return val
    if kind == "tl" and isinstance(val, str):
        try:
            raw = base64.b64decode(val.encode("ascii"))
            return BinaryReader(raw).tgread_object()
        except Exception:
            return None
    return None


def _extract_media_doc_size(msg: Any) -> int:
    media = getattr(msg, "media", None)
    doc = getattr(media, "document", None) if media is not None else None
    if doc is None:
        return 0
    try:
        return max(0, int(getattr(doc, "size", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _stem_match_key(name: str) -> str:
    stem = Path(name or "").stem
    return re.sub(r"[\s_\-·•.()（）\[\]【】]+", "", stem).lower()

CURATOR_BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("help", "查看投稿流程与全部命令说明"),
    ("preview_card", "置底刷新并展示最新预览卡片"),
    ("set_title", "修改当前作品主标题"),
    ("set_rj", "绑定或更换 RJ/BJ/VJ 编号并重查 DLsite"),
    ("set_circle", "修改当前作品社团名"),
    ("add_voice", "追加声优（可用空格或逗号分隔）"),
    ("remove_voice", "删除指定声优"),
    ("add_tags", "追加内容标签（可用空格或逗号分隔）"),
    ("remove_tags", "屏蔽或删除指定标签"),
    ("clear_photos", "清空自传封面图，改用 DLsite 官方封面"),
    ("refresh_dlsite", "重新拉取当前番号 DLsite 元数据"),
    ("sync_channel", "立即同步频道新增、编辑与删除"),
    ("admin", "打开迷你管理后台（Mini App）"),
    ("backup", "热备份数据库与脱敏配置到私聊"),
    ("publish_work", "将当前草稿发布到频道"),
    ("cancel", "取消当前输入状态，保留已有草稿"),
    ("clear_draft", "清空整个草稿重新开始"),
)


def natural_sort_key(name: str) -> list[tuple[int, int | str]]:
    """Sort filenames naturally so 01, 02, ..., 10 stay in human numeric order."""
    parts = _NATURAL_SPLIT_RE.split((name or "").lower())
    key: list[tuple[int, int | str]] = []
    for p in parts:
        if not p:
            continue
        if p.isdigit():
            key.append((0, int(p)))
        else:
            key.append((1, p))
    return key


@dataclass(slots=True)
class CuratorMediaItem:
    msg_id: int
    doc_id: int
    media_kind: str  # "audio" | "video" | "subtitle"
    title: str
    ext: str
    size: int
    raw_media: Any  # Telethon InputMedia (zero download/upload)
    grouped_id: Optional[int] = None


@dataclass
class CuratorDraft:
    user_id: int
    raw_title: str = ""
    dlsite_title: str = ""
    use_dlsite_title: bool = True
    rj_code: Optional[str] = None
    dlsite_looked_up_code: Optional[str] = None
    dlsite_release: str = ""
    dlsite_age_label: str = ""
    circle_name: Optional[str] = None
    dlsite_circle: Optional[str] = None
    vas: list[str] = field(default_factory=list)
    dlsite_vas: list[str] = field(default_factory=list)
    raw_tags: list[str] = field(default_factory=list)
    dlsite_tags: list[str] = field(default_factory=list)
    excluded_tags: set[str] = field(default_factory=set)
    photos: list[Any] = field(default_factory=list)
    photo_group_ids: list[Optional[int]] = field(default_factory=list)
    photo_msg_ids: list[Optional[int]] = field(default_factory=list)
    photo_sizes: list[int] = field(default_factory=list)
    dlsite_cover_url: str = ""
    dlsite_cover_bytes: Optional[bytes] = None
    tracks: list[CuratorMediaItem] = field(default_factory=list)
    ignored_count: int = 0
    ignored_notes: list[str] = field(default_factory=list)
    status_note: str = ""
    sort_by_name: bool = True
    manual_title: bool = False
    manual_circle: bool = False
    dir_mode: str = "auto"  # "auto" | "flat" | "subfolder"
    dir_folder_name: str = ""
    duplicate_work: Optional[dict[str, Any]] = None
    subview: str = "main"  # "main" | "tags" | "vas" | "dup_confirm"
    awaiting_input: Optional[str] = None  # "title" | "rj" | "circle" | "va_add" | "va_rm" | "tag_add" | "tag_rm" | "dir_folder"
    awaiting_input_at: float = 0.0
    prompt_msg_id: Optional[int] = None
    preview_msg_id: Optional[int] = None
    preview_has_media: bool = False
    force_repost_preview: bool = False
    publishing: bool = False
    va_choice_cache: list[str] = field(default_factory=list)

    def effective_title(self) -> str:
        fallback = self.rj_code or ""
        if not fallback and not self.raw_title and not self.dlsite_title:
            media_stems = [
                Path(t.title).stem.strip()
                for t in self.ordered_tracks()
                if t.media_kind in ("audio", "video") and Path(t.title).stem.strip()
            ]
            if len(media_stems) >= 2:
                fallback = infer_common_series_title(media_stems)
            elif media_stems:
                fallback = media_stems[0]
        raw = (
            self.dlsite_title
            if (self.use_dlsite_title and self.dlsite_title)
            else (self.raw_title or self.dlsite_title or fallback or "未命名作品")
        )
        return strip_emojis(raw) or (fallback or "未命名作品")

    def effective_circle(self) -> Optional[str]:
        raw = self.circle_name or self.dlsite_circle
        if not raw:
            return None
        return normalize_circle_name(raw) or raw

    def merged_tags(self) -> list[str]:
        circle_low = (self.effective_circle() or "").lower()
        vas_low = {v.lower() for v in self.vas}
        seen: set[str] = set()
        merged: list[str] = []
        for raw in [*self.raw_tags, *self.dlsite_tags]:
            for clean in split_compound_tag(raw):
                low = clean.lower()
                if low in self.excluded_tags or low == circle_low or low in vas_low:
                    continue
                if self.rj_code and low == self.rj_code.lower():
                    continue
                if low not in seen:
                    seen.add(low)
                    merged.append(clean)
        return merged

    def ordered_tracks(self) -> list[CuratorMediaItem]:
        if self.sort_by_name:
            return sorted(self.tracks, key=lambda t: (natural_sort_key(t.title), t.msg_id))
        return list(self.tracks)


@dataclass(slots=True)
class ArchiveBatchItem:
    msg_id: int
    doc_id: int
    media_kind: str  # "audio" | "video" | "bundle"
    file_title: str
    display_title: str
    va_name: str  # VA name or "未分组"
    tags: list[str]
    raw_media: Any
    photos: list[Any] = field(default_factory=list)
    photo_msg_ids: list[Optional[int]] = field(default_factory=list)
    photo_sizes: list[int] = field(default_factory=list)
    extra_medias: list[CuratorMediaItem] = field(default_factory=list)
    grouped_id: Optional[int] = None
    extra_vas: list[str] = field(default_factory=list)
    circle_name: Optional[str] = None
    manual_tags: list[str] = field(default_factory=list)
    suggested_vas: list[str] = field(default_factory=list)
    file_size: int = 0
    duration: float = 0.0
    dir_mode: str = "auto"  # "auto" | "flat" | "subfolder"
    dir_folder_name: str = ""
    duplicate_work_id: Optional[int] = None
    duplicate_hint: str = ""

    def active_vas(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for raw in [self.va_name, *self.extra_vas]:
            clean = normalize_entity_name(raw)
            if not clean or clean == "未分组":
                continue
            low = clean.lower()
            if low not in seen:
                seen.add(low)
                out.append(clean)
        return out

    def media_items_count(self) -> int:
        return (1 if self.raw_media is not None else 0) + len(self.extra_medias)

    def all_media_entries(self) -> list[tuple[str, str, Any]]:
        entries: list[tuple[str, str, Any]] = []
        if self.raw_media is not None:
            entries.append((self.media_kind, self.file_title, self.raw_media))
        for m in self.extra_medias:
            entries.append((m.media_kind, m.title, m.raw_media))
        if len(entries) > 1:
            entries.sort(key=lambda e: natural_sort_key(e[1]))
        return entries

    def media_counts_summary(self) -> tuple[int, int, int]:
        audios = 0
        videos = 0
        for kind, _, _ in self.all_media_entries():
            if kind == "video":
                videos += 1
            elif kind == "audio":
                audios += 1
        return len(self.photos), audios, videos


@dataclass
class ArchiveBatchQueue:
    user_id: int
    items: list[ArchiveBatchItem] = field(default_factory=list)
    preview_msg_id: Optional[int] = None
    force_repost_preview: bool = False
    status_note: str = ""
    publishing: bool = False
    merge_as_single_work: bool = False
    merge_user_override: Optional[bool] = None
    custom_title: Optional[str] = None
    awaiting_title: bool = False
    circle_name: Optional[str] = None
    manual_tags: list[str] = field(default_factory=list)
    excluded_tags: set[str] = field(default_factory=set)
    subview: str = "main"  # "main" | "vas" | "tags" | "items" | "item_edit"
    awaiting_input: Optional[str] = None  # "title" | "rj" | "circle" | "va_set" | "va_add" | "va_rm" | "tag_add" | "tag_rm" | "item_title" | "item_va"
    awaiting_input_at: float = 0.0
    prompt_msg_id: Optional[int] = None
    editing_item_idx: Optional[int] = None
    item_page: int = 0
    pack_same_va_audios: bool = True
    dir_mode: str = "auto"  # "auto" | "flat" | "subfolder" (for merge_as_single_work)
    dir_folder_name: str = ""
    excluded_vas: set[str] = field(default_factory=set)
    _va_active_cache: list[str] = field(default_factory=list)
    _va_choice_cache: list[str] = field(default_factory=list)
    _quick_va_cache: list[str] = field(default_factory=list)
    _item_va_choice_cache: list[str] = field(default_factory=list)

    def pure_audio_pack_groups(self) -> list[tuple[str, list[ArchiveBatchItem]]]:
        """Return (va_name, items) groups eligible for 10-track same-VA audio album packing."""
        if not self.pack_same_va_audios or self.merge_as_single_work:
            return []
        packed: list[tuple[str, list[ArchiveBatchItem]]] = []
        for va_name, items in self.grouped_by_va():
            if va_name == "未分组":
                continue
            pure = [
                it
                for it in items
                if not it.photos and it.media_kind == "audio" and it.media_items_count() == 1
            ]
            if len(pure) >= 2:
                packed.append((va_name, pure))
        return packed

    def duplicate_items_count(self) -> int:
        return sum(1 for it in self.items if it.duplicate_work_id is not None)

    def has_bundled_items(self) -> bool:
        return any(it.media_items_count() >= 2 or len(it.photos) >= 2 for it in self.items)

    def effective_circle(self) -> Optional[str]:
        if self.circle_name:
            return normalize_circle_name(self.circle_name) or self.circle_name
        for it in self.items:
            if it.circle_name:
                return normalize_circle_name(it.circle_name) or it.circle_name
        return None

    def grouped_by_va(self) -> list[tuple[str, list[ArchiveBatchItem]]]:
        buckets: dict[str, list[ArchiveBatchItem]] = {}
        for item in self.items:
            va = item.va_name or "未分组"
            buckets.setdefault(va, []).append(item)
        ordered = [(va, lst) for va, lst in buckets.items() if va != "未分组"]
        if "未分组" in buckets:
            ordered.append(("未分组", buckets["未分组"]))
        return ordered

    def resolved_merged_vas(self) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for item in self.items:
            for va in item.active_vas():
                low = va.lower()
                if low not in seen:
                    seen.add(low)
                    out.append(va)
        return out

    def resolved_merged_va(self) -> str:
        vas = self.resolved_merged_vas()
        return vas[0] if vas else "未分组"

    def resolved_merged_title(self) -> str:
        if self.custom_title and self.custom_title.strip():
            return strip_emojis(self.custom_title.strip()) or self.custom_title.strip()
        titles = [it.display_title for it in self.items if it.display_title.strip()]
        inferred = infer_common_series_title(titles)
        if inferred:
            return inferred
        if titles:
            return titles[0]
        return "分段作品合集"

    def total_photos_count(self) -> int:
        return sum(len(it.photos) for it in self.items)

    def total_media_tracks_count(self) -> int:
        return sum(it.media_items_count() for it in self.items)

    def resolved_active_tags(self) -> list[str]:
        circle_low = (self.effective_circle() or "").lower()
        vas_low = {v.lower() for v in self.resolved_merged_vas()}
        seen: set[str] = set()
        out: list[str] = []
        for raw in [*self.manual_tags, *(t for it in self.items for t in it.manual_tags)]:
            for clean in split_compound_tag(raw):
                low = clean.lower()
                if low in self.excluded_tags or low == circle_low or low in vas_low:
                    continue
                if low not in seen:
                    seen.add(low)
                    out.append(clean)
        return out

    def candidate_tags(self) -> list[str]:
        circle_low = (self.effective_circle() or "").lower()
        vas_low = {v.lower() for v in self.resolved_merged_vas()}
        active_low = {t.lower() for t in self.resolved_active_tags()}
        seen: set[str] = set()
        out: list[str] = []
        for it in self.items:
            for raw in it.tags:
                for clean in split_compound_tag(raw):
                    low = clean.lower()
                    if low in self.excluded_tags or low == circle_low or low in vas_low or low in active_low:
                        continue
                    if low not in seen:
                        seen.add(low)
                        out.append(clean)
        return out

    def all_suggested_vas(self, known_vas: Iterable[str] = ()) -> list[str]:
        active_low = {v.lower() for v in self.resolved_merged_vas()}
        seen: set[str] = set(active_low) | set(self.excluded_vas)
        out: list[str] = []
        for it in self.items:
            for cand in [*it.suggested_vas, *it.tags]:
                clean = normalize_entity_name(cand)
                if not clean or clean == "未分组" or is_platform_or_format_token(clean):
                    continue
                if cand in it.tags and not is_plausible_va_tag(clean):
                    continue
                low = clean.lower()
                if low not in seen:
                    seen.add(low)
                    out.append(clean)
        for kv in known_vas:
            clean = normalize_entity_name(kv)
            if not clean or clean == "未分组":
                continue
            low = clean.lower()
            if low not in seen:
                seen.add(low)
                out.append(clean)
                if len(out) >= 10:
                    break
        return out

    def resolved_merged_tags(self) -> list[str]:
        va_tg_low = {format_telegram_hashtag(v).lower() for v in self.resolved_merged_vas()}
        circle_low = (self.effective_circle() or "").lower()
        seen: set[str] = set(va_tg_low)
        if circle_low:
            seen.add(circle_low)
        out: list[str] = []
        for tag in [*self.resolved_active_tags(), *(t for it in self.items for t in it.tags)]:
            if tag.lower() in self.excluded_tags:
                continue
            tg_tag = format_telegram_hashtag(tag)
            if not tg_tag or tg_tag.lower() in seen:
                continue
            seen.add(tg_tag.lower())
            out.append(tag)
        return out


def _dlsite_work_url(rj_code: str) -> str:
    code = rj_code.strip().upper()
    site = "books" if code.startswith("BJ") else ("pro" if code.startswith("VJ") else "maniax")
    return f"https://www.dlsite.com/{site}/work/=/product_id/{code}.html"


