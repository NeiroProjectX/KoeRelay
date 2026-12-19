"""投稿 Bot 批量归档（无番号/混杂多媒体智能合并与查重）Mixin。"""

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

class CuratorBatchMixin:
    @staticmethod
    def _should_route_to_archive_batch(
        draft: CuratorDraft, raw_text: str, file_title: str
    ) -> bool:
        if draft.rj_code is not None or draft.photos or draft.raw_title:
            return False
        if is_standalone_archive_media(raw_text):
            return True
        if extract_archive_va_from_filename(file_title) is not None:
            return True
        return False


    @staticmethod
    def _should_promote_draft_to_batch(
        draft: CuratorDraft,
        *,
        descriptor: Any,
        incoming_rj: Optional[str],
        msg_grouped_id: Optional[int],
    ) -> bool:
        if descriptor is None or draft.rj_code or incoming_rj:
            return False
        if draft.manual_title or draft.manual_circle or draft.awaiting_input:
            return False
        playable_tracks = [t for t in draft.tracks if t.media_kind in ("audio", "video")]
        if not playable_tracks:
            return False
        if descriptor.media_kind == "image":
            return True
        if descriptor.media_kind in ("audio", "video"):
            draft_gids = {g for g in draft.photo_group_ids if g is not None}
            draft_gids.update(t.grouped_id for t in playable_tracks if t.grouped_id is not None)
            if draft_gids and msg_grouped_id not in draft_gids:
                return True
            if msg_grouped_id is not None and not draft_gids and draft.photos:
                return True
        return False


    async def _promote_draft_to_archive_batch(
        self, uid: int, draft: CuratorDraft
    ) -> ArchiveBatchQueue:
        self._cancel_refresh_task(uid)
        await self._cleanup_prompt_msg(uid, draft)
        if draft.preview_msg_id is not None and self._client is not None:
            try:
                await self._client.delete_messages(uid, [draft.preview_msg_id])
            except Exception:
                pass
        self._drafts.pop(uid, None)

        playable_ordered = [t for t in draft.ordered_tracks() if t.media_kind in ("audio", "video")]
        companion_ordered = [t for t in draft.ordered_tracks() if t.media_kind in ("subtitle", "text")]
        first_tr = playable_ordered[0]
        extra = [*playable_ordered[1:], *companion_ordered]
        gid = next((g for g in draft.photo_group_ids if g is not None), first_tr.grouped_id)
        promoted_title = draft.effective_title()
        if not draft.manual_title and not draft.raw_title and promoted_title:
            _, cleaned_p = clean_message_text(
                promoted_title,
                cleanup_regexes=self.parser_cfg.cleanup_regexes,
                seal_markers=(),
            )
            if cleaned_p:
                promoted_title = cleaned_p
        bundle = ArchiveBatchItem(
            msg_id=first_tr.msg_id,
            doc_id=first_tr.doc_id,
            media_kind=first_tr.media_kind,
            file_title=first_tr.title,
            display_title=promoted_title,
            va_name=draft.vas[0] if draft.vas else (extract_archive_va_from_filename(first_tr.title) or "未分组"),
            tags=draft.merged_tags(),
            raw_media=first_tr.raw_media,
            photos=list(draft.photos),
            photo_msg_ids=list(draft.photo_msg_ids),
            photo_sizes=list(draft.photo_sizes),
            extra_medias=extra,
            grouped_id=gid,
            dir_mode=draft.dir_mode,
            dir_folder_name=draft.dir_folder_name,
        )
        batch_q = ArchiveBatchQueue(
            user_id=uid,
            items=[bundle],
            dir_mode=draft.dir_mode,
            dir_folder_name=draft.dir_folder_name,
        )
        self._archive_batches[uid] = batch_q
        await self._persist_user_state(uid)
        return batch_q


    @staticmethod
    def _extract_audio_performer(msg: Any) -> str:
        media = getattr(msg, "media", None)
        doc = getattr(media, "document", None) if media is not None else None
        if doc is None:
            return ""
        for attr in getattr(doc, "attributes", []) or []:
            if type(attr).__name__ == "DocumentAttributeAudio":
                perf = normalize_entity_name(str(getattr(attr, "performer", "") or ""))
                if perf and is_plausible_va_tag(perf):
                    return perf
        return ""


    def _extract_caption_meta(
        self,
        raw_text: str,
        fallback_filename: str = "",
        known_vas: list[str] | tuple[str, ...] = (),
    ) -> tuple[str, str, list[str]]:
        if not raw_text:
            va = extract_archive_va_from_filename(fallback_filename) or "未分组"
            return "", va, []
        cleaned_full, inferred_title = clean_message_text(
            raw_text,
            cleanup_regexes=self.parser_cfg.cleanup_regexes,
            seal_markers=self.parser_cfg.seal_markers,
        )
        vas, _ = extract_va_and_circle(cleaned_full)
        tags = extract_hashtags(cleaned_full, self.parser_cfg.seal_markers)
        display_title = strip_emojis(inferred_title) if inferred_title else ""
        if not vas:
            va_fn = extract_archive_va_from_filename(fallback_filename)
            if va_fn:
                vas = [va_fn]
            else:
                vas = infer_non_rj_va_candidates(
                    raw_text, display_title, tags, known_vas=known_vas
                )
        va_name = vas[0] if vas else "未分组"
        va_low = va_name.lower() if va_name != "未分组" else ""
        filtered_tags = [t for t in tags if not va_low or t.lower() != va_low]
        return display_title, va_name, filtered_tags


    @staticmethod
    def _build_archive_suggested_vas(
        *,
        va_name: str,
        display_title: str,
        fallback_filename: str,
        audio_performer: str,
        tags: list[str],
    ) -> list[str]:
        active_low = va_name.lower() if va_name and va_name != "未分组" else ""
        seen: set[str] = {active_low} if active_low else set()
        suggested: list[str] = []
        raw_candidates: list[Optional[str]] = [
            audio_performer,
            extract_trailing_artist_candidate(display_title),
            extract_trailing_artist_candidate(Path(fallback_filename or "").stem),
            extract_archive_va_from_filename(fallback_filename),
            *[t for t in tags if is_plausible_va_tag(t)],
        ]
        for cand in raw_candidates:
            clean = normalize_entity_name(cand or "")
            if not clean or clean == "未分组" or is_platform_or_format_token(clean):
                continue
            low = clean.lower()
            if low not in seen:
                seen.add(low)
                suggested.append(clean)
        return suggested


    def _parse_archive_batch_item(
        self,
        msg: Any,
        descriptor: Any,
        raw_text: str,
        *,
        grouped_id: Optional[int] = None,
        known_vas: list[str] | tuple[str, ...] = (),
    ) -> ArchiveBatchItem:
        fallback_name = "" if descriptor.media_kind == "image" else descriptor.title
        display_title, va_name, tags = self._extract_caption_meta(
            raw_text, fallback_name, known_vas=known_vas
        )
        audio_performer = "" if descriptor.media_kind == "image" else self._extract_audio_performer(msg)
        if va_name == "未分组" and audio_performer:
            va_name = audio_performer
        elif va_name == "未分组":
            trailing = extract_trailing_artist_candidate(display_title or Path(fallback_name).stem)
            if trailing:
                known_map = {
                    re.sub(r"[\s_]+", "", normalize_entity_name(kv)).lower(): normalize_entity_name(kv)
                    for kv in known_vas
                    if normalize_entity_name(kv)
                }
                t_key = re.sub(r"[\s_]+", "", trailing).lower()
                if t_key in known_map:
                    va_name = known_map[t_key]

        if va_name != "未分组":
            va_low = va_name.lower()
            tags = [t for t in tags if t.lower() != va_low]

        clean_desc_title = (
            clean_media_filename(
                descriptor.title,
                cleanup_regexes=self.parser_cfg.cleanup_regexes,
                preserve_ext=True,
                fallback_stem=f"Archive-{msg.id}",
            )
            if descriptor.media_kind != "image"
            else descriptor.title
        )
        if not display_title:
            if descriptor.media_kind == "image":
                display_title = f"图文作品-{msg.id}"
            else:
                raw_stem = Path(clean_desc_title or "").stem.strip()
                display_title = raw_stem or f"Archive-{msg.id}"
        suggested_vas = self._build_archive_suggested_vas(
            va_name=va_name,
            display_title=display_title,
            fallback_filename=clean_desc_title if descriptor.media_kind != "image" else fallback_name,
            audio_performer=audio_performer,
            tags=tags,
        )
        if descriptor.media_kind == "image":
            return ArchiveBatchItem(
                msg_id=int(msg.id),
                doc_id=0,
                media_kind="video",
                file_title="",
                display_title=display_title,
                va_name=va_name,
                tags=tags,
                raw_media=None,
                photos=[utils.get_input_media(msg.media)],
                photo_msg_ids=[int(msg.id)],
                photo_sizes=[_extract_media_doc_size(msg)],
                grouped_id=grouped_id,
                suggested_vas=suggested_vas,
            )
        return ArchiveBatchItem(
            msg_id=int(msg.id),
            doc_id=int(descriptor.doc_id or 0),
            media_kind=descriptor.media_kind,
            file_title=clean_desc_title,
            display_title=display_title,
            va_name=va_name,
            tags=tags,
            raw_media=utils.get_input_media(msg.media),
            grouped_id=grouped_id,
            suggested_vas=suggested_vas,
            file_size=int(getattr(descriptor, "size", 0) or 0),
            duration=float(getattr(descriptor, "duration", 0.0) or 0.0),
        )


    async def _cleanup_batch_prompt_msg(self, uid: int, queue: ArchiveBatchQueue) -> None:
        if queue.prompt_msg_id is not None and self._client is not None:
            try:
                await self._client.delete_messages(uid, [queue.prompt_msg_id])
            except Exception:
                pass
            queue.prompt_msg_id = None


    async def _prompt_for_batch_field(
        self, event: Any, uid: int, queue: ArchiveBatchQueue, field_name: str
    ) -> None:
        queue.awaiting_input = field_name
        queue.awaiting_title = field_name == "title"
        queue.awaiting_input_at = time.monotonic()
        html_text = render_batch_prompt_html(queue, field_name)
        await self._cleanup_batch_prompt_msg(uid, queue)
        try:
            sent = await event.reply(
                html_text,
                buttons=_build_batch_prompt_buttons(queue, field_name, styled=True),
                parse_mode="html",
                link_preview=False,
            )
        except errors.RPCError:
            sent = await event.reply(
                html_text,
                buttons=_build_batch_prompt_buttons(queue, field_name, styled=False),
                parse_mode="html",
                link_preview=False,
            )
        if sent is not None and hasattr(sent, "id"):
            queue.prompt_msg_id = int(sent.id)


    async def _apply_batch_awaited_input(
        self,
        event: events.NewMessage.Event,
        uid: int,
        queue: ArchiveBatchQueue,
        field_name: str,
        raw_text: str,
    ) -> None:
        queue.awaiting_input = None
        queue.awaiting_title = False
        queue.awaiting_input_at = 0.0
        val = raw_text.strip()
        if val.lower() in ("取消", "cancel", "/cancel"):
            queue.status_note = "已取消输入，队列内容已保留"
            await self._cleanup_batch_prompt_msg(uid, queue)
            queue.force_repost_preview = True
            await self._refresh_batch_preview_message(uid, queue)
            return

        if field_name == "item_title":
            idx = queue.editing_item_idx
            clean_title = strip_emojis(val) or val
            if idx is not None and 0 <= idx < len(queue.items) and clean_title:
                queue.items[idx].display_title = clean_title
                queue.status_note = f"已更新第 {idx + 1} 部作品标题"
                queue.subview = "item_edit"
        elif field_name == "item_va":
            idx = queue.editing_item_idx
            if idx is not None and 0 <= idx < len(queue.items):
                it = queue.items[idx]
                parts = [
                    normalize_entity_name(p)
                    for p in re.split(r"[,，、/|·\s\u3000]+", val)
                    if normalize_entity_name(p)
                ]
                if not parts or parts == ["未分组"]:
                    it.va_name = "未分组"
                    it.extra_vas.clear()
                else:
                    it.va_name = parts[0]
                    it.extra_vas = parts[1:]
                queue.status_note = f"已更新第 {idx + 1} 部作品声优"
                queue.subview = "item_edit"
        elif field_name == "title":
            self._batch_set_title(queue, val)
        elif field_name == "rj":
            rj = extract_rj_code(val)
            if not rj:
                queue.awaiting_input = "rj"
                queue.awaiting_input_at = time.monotonic()
                await event.reply("未识别到有效的 RJ/BJ/VJ 编号，请重新输入（发送 /cancel 或 取消 退出）：")
                return
            await self._cleanup_batch_prompt_msg(uid, queue)
            await self._convert_batch_to_draft(uid, queue, rj_code=rj)
            return
        elif field_name == "circle":
            self._batch_set_circle(queue, val)
        elif field_name == "va_set":
            self._batch_add_vas(queue, val, replace=True)
        elif field_name == "va_add":
            self._batch_add_vas(queue, val, replace=False)
        elif field_name == "va_rm":
            self._batch_remove_vas(queue, val)
        elif field_name == "tag_add":
            self._batch_add_tags(queue, val, replace=False)
        elif field_name == "tag_rm":
            self._batch_remove_tags(queue, val)
        elif field_name == "dir_folder":
            cleaned_folder = strip_emojis(val) or val
            queue.dir_mode = "subfolder"
            queue.dir_folder_name = cleaned_folder
            if len(queue.items) == 1:
                queue.items[0].dir_mode = "subfolder"
                queue.items[0].dir_folder_name = cleaned_folder
            queue.status_note = f"已设放入子文件夹：{cleaned_folder}"
        elif field_name == "item_dir_folder":
            idx = queue.editing_item_idx
            cleaned_folder = strip_emojis(val) or val
            if idx is not None and 0 <= idx < len(queue.items):
                queue.items[idx].dir_mode = "subfolder"
                queue.items[idx].dir_folder_name = cleaned_folder
                queue.status_note = f"第 {idx + 1} 部已设放入子文件夹：{cleaned_folder}"
                queue.subview = "item_edit"

        await self._cleanup_batch_prompt_msg(uid, queue)
        queue.force_repost_preview = True
        await self._refresh_batch_preview_message(uid, queue)


    @staticmethod
    def _batch_set_title(queue: ArchiveBatchQueue, raw_title: str) -> None:
        clean_title = strip_emojis(raw_title.strip()) or raw_title.strip()
        if not clean_title:
            return
        if len(queue.items) == 1:
            queue.items[0].display_title = clean_title
            queue.custom_title = clean_title
            queue.status_note = f"已将标题设为：{clean_title}"
        elif queue.merge_as_single_work:
            queue.custom_title = clean_title
            queue.status_note = f"已将合集标题设为：{clean_title}"
        else:
            queue.status_note = "多部独立作品无法共用同一标题，请点「条目微调」选择对应作品单独改标题"


    @staticmethod
    def _batch_set_circle(queue: ArchiveBatchQueue, raw_arg: str) -> None:
        cleaned = normalize_circle_name(raw_arg) or None
        queue.circle_name = cleaned
        for it in queue.items:
            it.circle_name = cleaned
        queue.status_note = f"已将社团设为：{cleaned}" if cleaned else "已清空社团设置"


    @staticmethod
    def _batch_assign_candidate_va(
        queue: ArchiveBatchQueue, src_item: ArchiveBatchItem, picked: str
    ) -> None:
        picked_low = picked.lower()
        updated = 0
        for it in queue.items:
            if (it.va_name or "未分组") != "未分组":
                continue
            has_tag = any(normalize_entity_name(t).lower() == picked_low for t in it.tags)
            has_sug = any(normalize_entity_name(s).lower() == picked_low for s in it.suggested_vas)
            if it is src_item or has_tag or has_sug:
                it.va_name = picked
                it.tags = [t for t in it.tags if normalize_entity_name(t).lower() != picked_low]
                it.suggested_vas = [
                    s for s in it.suggested_vas if normalize_entity_name(s).lower() != picked_low
                ]
                updated += 1
        queue.status_note = f"已将 {updated} 部未分组作品声优设为 #{picked}"


    @staticmethod
    def _batch_add_vas(queue: ArchiveBatchQueue, raw_arg: str, *, replace: bool = False) -> None:
        parts = [
            normalize_entity_name(p)
            for p in re.split(r"[,，、/|·\s\u3000]+", raw_arg)
            if normalize_entity_name(p)
        ]
        if not parts:
            return
        if replace:
            for it in queue.items:
                it.va_name = "未分组"
                it.extra_vas.clear()
        for name in parts:
            low = name.lower()
            for it in queue.items:
                if (it.va_name or "未分组") == "未分组":
                    it.va_name = name
                elif low not in {v.lower() for v in it.active_vas()}:
                    it.extra_vas.append(name)
                it.tags = [t for t in it.tags if normalize_entity_name(t).lower() != low]
                it.suggested_vas = [
                    s for s in it.suggested_vas if normalize_entity_name(s).lower() != low
                ]
        queue.status_note = f"已设置声优：{' / '.join(parts)}"


    @staticmethod
    def _batch_remove_vas(
        queue: ArchiveBatchQueue,
        raw_arg: str,
        *,
        exact_only: bool = False,
    ) -> None:
        exact_clean = normalize_entity_name(raw_arg).lower()
        if not exact_clean:
            return
        if exact_only:
            targets = {exact_clean}
        else:
            existing_low = {normalize_entity_name(v).lower() for v in queue.resolved_merged_vas()}
            if exact_clean in existing_low:
                targets = {exact_clean}
            else:
                targets = {
                    normalize_entity_name(p).lower()
                    for p in re.split(r"[,，、/|·]+|\s+", raw_arg)
                    if normalize_entity_name(p)
                }
        if not targets:
            return
        queue.excluded_vas.update(targets)
        for it in queue.items:
            remaining = [v for v in it.active_vas() if normalize_entity_name(v).lower() not in targets]
            it.va_name = remaining[0] if remaining else "未分组"
            it.extra_vas = remaining[1:] if len(remaining) > 1 else []
            it.tags = [t for t in it.tags if normalize_entity_name(t).lower() not in targets]
            it.suggested_vas = [
                s for s in it.suggested_vas if normalize_entity_name(s).lower() not in targets
            ]
        queue.status_note = "已更新声优列表"


    @staticmethod
    def _batch_add_tags(queue: ArchiveBatchQueue, raw_arg: str, *, replace: bool = False) -> None:
        if replace:
            queue.manual_tags.clear()
            queue.excluded_tags.clear()
            for it in queue.items:
                it.manual_tags.clear()
        existing_low = {t.lower() for t in queue.manual_tags}
        added: list[str] = []
        for p in re.split(r"[,，、/|·\s\u3000]+", raw_arg):
            t = normalize_entity_name(p)
            if not t:
                continue
            low = t.lower()
            queue.excluded_tags.discard(low)
            if low not in existing_low:
                queue.manual_tags.append(t)
                existing_low.add(low)
                added.append(t)
        if added:
            queue.status_note = f"已启用标签：{' '.join('#' + a for a in added)}"


    @staticmethod
    def _batch_remove_tags(queue: ArchiveBatchQueue, raw_arg: str) -> None:
        targets = {
            normalize_entity_name(p).lower()
            for p in re.split(r"[,，、/|·\s\u3000]+", raw_arg)
            if normalize_entity_name(p)
        }
        if not targets:
            return
        queue.excluded_tags.update(targets)
        queue.manual_tags = [t for t in queue.manual_tags if t.lower() not in targets]
        for it in queue.items:
            it.manual_tags = [t for t in it.manual_tags if t.lower() not in targets]
            it.tags = [t for t in it.tags if normalize_entity_name(t).lower() not in targets]
        queue.status_note = "已移除指定标签"


    async def _convert_batch_to_draft(
        self,
        uid: int,
        batch_q: ArchiveBatchQueue,
        *,
        rj_code: Optional[str] = None,
    ) -> CuratorDraft:
        self._cancel_refresh_task(uid)
        self._archive_batches.pop(uid, None)
        await self._cleanup_batch_prompt_msg(uid, batch_q)
        if batch_q.preview_msg_id is not None and self._client is not None:
            try:
                await self._client.delete_messages(uid, [batch_q.preview_msg_id])
            except Exception:
                pass
        vas = batch_q.resolved_merged_vas()
        collected_photos: list[Any] = []
        collected_tracks: list[CuratorMediaItem] = []
        for it in batch_q.items:
            for p in it.photos:
                if len(collected_photos) < 10:
                    collected_photos.append(p)
            for kind, mtitle, mraw in it.all_media_entries():
                collected_tracks.append(
                    CuratorMediaItem(
                        msg_id=it.msg_id,
                        doc_id=it.doc_id if len(it.all_media_entries()) == 1 else 0,
                        media_kind=kind,
                        title=mtitle,
                        ext=Path(mtitle).suffix.lstrip(".").lower(),
                        size=0,
                        raw_media=mraw,
                        grouped_id=it.grouped_id,
                    )
                )
        single_title = (
            batch_q.items[0].display_title
            if len(batch_q.items) == 1 and not batch_q.custom_title
            else batch_q.resolved_merged_title()
        )
        circle = batch_q.effective_circle()
        draft = CuratorDraft(
            user_id=uid,
            raw_title=single_title,
            circle_name=circle,
            manual_circle=bool(circle),
            vas=vas,
            raw_tags=batch_q.resolved_merged_tags(),
            excluded_tags=set(batch_q.excluded_tags),
            photos=collected_photos,
            photo_sizes=[sz for it in batch_q.items for sz in it.photo_sizes][:10],
            sort_by_name=self.cfg.default_sort_by_name,
            tracks=collected_tracks,
            status_note="已转入作品草稿，可修改标题、补充封面图或继续追加分段",
        )
        self._drafts[uid] = draft
        if rj_code:
            await self._switch_draft_rj(draft, rj_code)
            draft.force_repost_preview = True
        await self._refresh_preview_message(uid, draft)
        return draft


    def _unpack_bundled_items(self, queue: ArchiveBatchQueue) -> int:
        """Flatten multi-track/multi-photo bundled items into independent 1-track flat entries."""
        flat_items: list[ArchiveBatchItem] = []
        changed = False
        for it in queue.items:
            entries = it.all_media_entries()
            if len(entries) <= 1 and len(it.photos) <= 1:
                flat_items.append(it)
                continue
            changed = True
            if not entries:
                it.photos = it.photos[:1]
                flat_items.append(it)
                continue
            cover_slice = it.photos[:1]
            for idx, (mkind, mtitle, mraw) in enumerate(entries):
                cleaned_mtitle = clean_media_filename(
                    mtitle,
                    cleanup_regexes=self.parser_cfg.cleanup_regexes,
                    preserve_ext=True,
                )
                stem = Path(cleaned_mtitle or "").stem.strip()
                item_title = stem or (it.display_title if idx == 0 else f"{it.display_title}-{idx + 1}")
                extra_obj = it.extra_medias[idx - 1] if idx > 0 and (idx - 1) < len(it.extra_medias) else None
                flat_items.append(
                    ArchiveBatchItem(
                        msg_id=extra_obj.msg_id if extra_obj is not None else it.msg_id,
                        doc_id=extra_obj.doc_id if extra_obj is not None else it.doc_id,
                        media_kind=mkind,
                        file_title=cleaned_mtitle,
                        display_title=item_title,
                        va_name=it.va_name,
                        tags=list(it.tags),
                        raw_media=mraw,
                        photos=list(cover_slice),
                        extra_medias=[],
                        grouped_id=it.grouped_id,
                    )
                )
        if changed:
            queue.items = flat_items
            return len(flat_items)
        return 0


    async def _ingest_into_archive_batch_async(
        self,
        queue: ArchiveBatchQueue,
        *,
        msg: Any,
        descriptor: Any,
        raw_text: str,
        msg_grouped_id: Optional[int],
        known_vas: list[str] | tuple[str, ...] = (),
    ) -> None:
        self._ingest_into_archive_batch(
            queue,
            msg=msg,
            descriptor=descriptor,
            raw_text=raw_text,
            msg_grouped_id=msg_grouped_id,
            known_vas=known_vas,
        )
        await self._resolve_queue_va_aliases(queue)


    async def _resolve_queue_va_aliases(self, queue: ArchiveBatchQueue) -> None:
        raw_names: list[str] = []
        for it in queue.items:
            if it.va_name and it.va_name != "未分组":
                raw_names.append(it.va_name)
            raw_names.extend(it.extra_vas)
            raw_names.extend(it.suggested_vas)
            raw_names.extend(it.tags)
        if not raw_names:
            return
        rows = await self.repo.list_va_aliases()
        if not rows:
            return
        alias_map = {str(r["alias_key"]): str(r["canonical_name"]) for r in rows}

        def _map_one(v: str) -> str:
            clean = normalize_entity_name(v)
            if not clean or clean == "未分组":
                return clean
            key = re.sub(r"[\s_]+", "", clean).lower()
            return alias_map.get(key, clean)

        for it in queue.items:
            if it.va_name and it.va_name != "未分组":
                it.va_name = _map_one(it.va_name) or "未分组"
            elif it.tags:
                for idx_t, t in enumerate(list(it.tags)):
                    t_key = re.sub(r"[\s_]+", "", normalize_entity_name(t)).lower()
                    if t_key in alias_map:
                        it.va_name = alias_map[t_key]
                        it.tags.pop(idx_t)
                        break
            if it.extra_vas:
                mapped_ex: list[str] = []
                seen_ex = {it.va_name.lower()} if it.va_name != "未分组" else set()
                for ev in it.extra_vas:
                    mv = _map_one(ev)
                    if mv and mv != "未分组" and mv.lower() not in seen_ex:
                        seen_ex.add(mv.lower())
                        mapped_ex.append(mv)
                it.extra_vas = mapped_ex
            if it.suggested_vas:
                mapped_sg: list[str] = []
                seen_sg = {v.lower() for v in it.active_vas()}
                for sv in it.suggested_vas:
                    mv = _map_one(sv)
                    if mv and mv != "未分组" and mv.lower() not in seen_sg:
                        seen_sg.add(mv.lower())
                        mapped_sg.append(mv)
                it.suggested_vas = mapped_sg


    async def _annotate_batch_duplicates(self, queue: ArchiveBatchQueue) -> None:
        if not queue.items:
            return
        payload = [
            {
                "doc_id": it.doc_id,
                "display_title": it.display_title,
                "file_title": it.file_title,
                "va_name": it.va_name,
                "size": it.file_size,
                "duration": it.duration,
            }
            for it in queue.items
        ]
        matches = await self.repo.find_duplicate_archive_candidates(payload)
        for idx, it in enumerate(queue.items):
            hit = matches.get(idx)
            if hit is not None:
                it.duplicate_work_id = int(hit["work_id"])
                it.duplicate_hint = f"{hit['reason']} · {str(hit['title'])[:24]}"
            else:
                it.duplicate_work_id = None
                it.duplicate_hint = ""


    def _ingest_into_archive_batch(
        self,
        queue: ArchiveBatchQueue,
        *,
        msg: Any,
        descriptor: Any,
        raw_text: str,
        msg_grouped_id: Optional[int],
        known_vas: list[str] | tuple[str, ...] = (),
    ) -> None:
        # 1. Check existing grouped album (e.g. [Photo + Video] pair vs pure multi-audio album vs companion subtitle/text).
        if msg_grouped_id is not None:
            siblings = [it for it in queue.items if it.grouped_id == msg_grouped_id]
            if siblings:
                if descriptor.media_kind in ("subtitle", "text"):
                    comp_key = _stem_match_key(descriptor.title)
                    target_sib = next(
                        (s for s in siblings if comp_key and (_stem_match_key(s.file_title) == comp_key or _stem_match_key(s.display_title) == comp_key)),
                        siblings[0],
                    )
                    self._merge_message_into_batch_item(
                        queue,
                        target_sib,
                        msg=msg,
                        descriptor=descriptor,
                        raw_text=raw_text,
                        known_vas=known_vas,
                    )
                    self._reevaluate_batch_merge_flag(queue)
                    return
                is_pure_audio_album = (
                    descriptor.media_kind == "audio"
                    and all(s.media_kind == "audio" and not s.photos for s in siblings)
                )
                if not is_pure_audio_album:
                    self._merge_message_into_batch_item(
                        queue,
                        siblings[0],
                        msg=msg,
                        descriptor=descriptor,
                        raw_text=raw_text,
                        known_vas=known_vas,
                    )
                    self._reevaluate_batch_merge_flag(queue)
                    return

                # Option A: Pure multi-audio album splits into independent flat entries while sharing VA/tags.
                new_item = self._parse_archive_batch_item(
                    msg, descriptor, raw_text, grouped_id=msg_grouped_id, known_vas=known_vas
                )
                shared_va = next(
                    (s.va_name for s in siblings if s.va_name and s.va_name != "未分组"),
                    None,
                )
                if new_item.va_name == "未分组" and shared_va:
                    new_item.va_name = shared_va
                elif new_item.va_name != "未分组":
                    for sib in siblings:
                        if sib.va_name == "未分组":
                            sib.va_name = new_item.va_name
                shared_tags = next((list(s.tags) for s in siblings if s.tags), [])
                if not new_item.tags and shared_tags:
                    new_item.tags = list(shared_tags)
                elif new_item.tags:
                    for sib in siblings:
                        if not sib.tags:
                            sib.tags = list(new_item.tags)
                self._append_batch_item(queue, new_item)
                return
        elif descriptor.media_kind in ("subtitle", "text") and queue.items:
            comp_key = _stem_match_key(descriptor.title)
            target_item = next(
                (it for it in reversed(queue.items) if comp_key and (_stem_match_key(it.file_title) == comp_key or _stem_match_key(it.display_title) == comp_key)),
                next((it for it in reversed(queue.items) if it.raw_media is None), queue.items[-1]),
            )
            self._merge_message_into_batch_item(
                queue,
                target_item,
                msg=msg,
                descriptor=descriptor,
                raw_text=raw_text,
                known_vas=known_vas,
            )
            self._reevaluate_batch_merge_flag(queue)
            return
        elif descriptor.media_kind in ("audio", "video") and queue.items:
            last = queue.items[-1]
            if last.grouped_id is None and last.photos and last.raw_media is None:
                self._merge_message_into_batch_item(
                    queue,
                    last,
                    msg=msg,
                    descriptor=descriptor,
                    raw_text=raw_text,
                    known_vas=known_vas,
                )
                self._reevaluate_batch_merge_flag(queue)
                return

        new_item = self._parse_archive_batch_item(
            msg, descriptor, raw_text, grouped_id=msg_grouped_id, known_vas=known_vas
        )
        self._append_batch_item(queue, new_item)


    def _merge_message_into_batch_item(
        self,
        queue: ArchiveBatchQueue,
        target: ArchiveBatchItem,
        *,
        msg: Any,
        descriptor: Any,
        raw_text: str,
        known_vas: list[str] | tuple[str, ...] = (),
    ) -> None:
        if descriptor.media_kind == "image":
            if len(target.photos) < 10:
                target.photos.append(utils.get_input_media(msg.media))
                target.photo_msg_ids.append(int(msg.id))
                target.photo_sizes.append(_extract_media_doc_size(msg))
        else:
            doc_id = int(descriptor.doc_id or 0)
            existing_doc_ids = {target.doc_id} if target.doc_id else set()
            existing_doc_ids.update(m.doc_id for m in target.extra_medias if m.doc_id)
            if doc_id and doc_id in existing_doc_ids:
                queue.status_note = f"跳过重复文件: {descriptor.title}"
                return
            cleaned_desc_title = clean_media_filename(
                descriptor.title,
                cleanup_regexes=self.parser_cfg.cleanup_regexes,
                preserve_ext=True,
                fallback_stem=f"track_{int(msg.id)}",
            )
            if target.raw_media is None and descriptor.media_kind in ("audio", "video"):
                target.msg_id = int(msg.id)
                target.doc_id = doc_id
                target.media_kind = descriptor.media_kind
                target.file_title = cleaned_desc_title
                target.raw_media = utils.get_input_media(msg.media)
                target.file_size = int(getattr(descriptor, "size", 0) or 0)
                target.duration = float(getattr(descriptor, "duration", 0.0) or 0.0)
                if target.display_title.startswith("图文作品-"):
                    stem = Path(cleaned_desc_title or "").stem.strip()
                    if stem:
                        target.display_title = stem
            else:
                target.extra_medias.append(
                    CuratorMediaItem(
                        msg_id=int(msg.id),
                        doc_id=doc_id,
                        media_kind=descriptor.media_kind,
                        title=cleaned_desc_title,
                        ext=descriptor.ext,
                        size=descriptor.size,
                        raw_media=utils.get_input_media(msg.media),
                        grouped_id=target.grouped_id,
                    )
                )

        if raw_text:
            parsed_title, parsed_va, parsed_tags = self._extract_caption_meta(
                raw_text,
                "" if descriptor.media_kind == "image" else descriptor.title,
                known_vas=known_vas,
            )
            if parsed_title and (
                target.display_title.startswith(("图文作品-", "Archive-"))
                or descriptor.media_kind == "image"
            ):
                target.display_title = parsed_title
            if parsed_va != "未分组" and target.va_name == "未分组":
                target.va_name = parsed_va
            existing_tag_low = {t.lower() for t in target.tags}
            for t in parsed_tags:
                if t.lower() not in existing_tag_low:
                    target.tags.append(t)
                    existing_tag_low.add(t.lower())
        elif target.va_name == "未分组" and descriptor.media_kind != "image":
            fn_va = extract_archive_va_from_filename(descriptor.title)
            if fn_va:
                target.va_name = fn_va


    @staticmethod
    def _items_look_like_multipart_series(items: list[ArchiveBatchItem]) -> bool:
        if len(items) < 2:
            return False
        # Distinct message groups or posts carrying their own cover photos must NEVER auto-merge.
        if any(it.photos for it in items):
            return False
        distinct_gids = {it.grouped_id for it in items if it.grouped_id is not None}
        if len(distinct_gids) >= 2:
            return False
        if any(it.grouped_id is not None for it in items) and any(it.grouped_id is None for it in items):
            return False
        explicit_vas = {
            it.va_name.strip().lower()
            for it in items
            if it.va_name and it.va_name.strip() != "未分组"
        }
        if len(explicit_vas) > 1:
            return False
        pure_audio_only = all(
            it.media_kind == "audio" and not it.photos and it.media_items_count() == 1
            for it in items
        )
        explicit_part_re = re.compile(
            r"(?:part|pt|ep|vol|disc|cd)\s*0*\d{1,3}|第\s*0*\d{1,3}\s*[话話部集回段]|[上中下]|[前后前後][篇編话話部]",
            re.IGNORECASE,
        )
        bases: list[str] = []
        suffix_hits = 0
        for it in items:
            raw_title = (it.display_title or Path(it.file_title).stem).strip()
            base, matched = split_multipart_suffix(raw_title)
            if not matched:
                stem_base, stem_matched = split_multipart_suffix(Path(it.file_title).stem.strip())
                if stem_matched:
                    base, matched = stem_base, True
            if pure_audio_only and matched:
                matched = bool(
                    explicit_part_re.search(raw_title) or explicit_part_re.search(it.file_title)
                )
            if matched:
                suffix_hits += 1
            norm_base = re.sub(r"[\s_\-·]+", "", base).lower()
            if not norm_base:
                return False
            bases.append(norm_base)
        return suffix_hits >= 2 and len(set(bases)) == 1


    @classmethod
    def _reevaluate_batch_merge_flag(cls, queue: ArchiveBatchQueue) -> None:
        if queue.merge_user_override is not None:
            return
        if cls._items_look_like_multipart_series(queue.items):
            queue.merge_as_single_work = True
            queue.status_note = "检测到同名分段系列，已自动设为「合并为同一作品」（不需要可点拆回）"
        else:
            queue.merge_as_single_work = False


    @classmethod
    def _append_batch_item(cls, queue: ArchiveBatchQueue, item: ArchiveBatchItem) -> None:
        if item.doc_id:
            for existing in queue.items:
                doc_ids = {existing.doc_id} if existing.doc_id else set()
                doc_ids.update(m.doc_id for m in existing.extra_medias if m.doc_id)
                if item.doc_id in doc_ids:
                    queue.status_note = f"跳过重复文件: {item.file_title}"
                    return
        queue.items.append(item)
        queue.status_note = ""
        cls._reevaluate_batch_merge_flag(queue)


    def _schedule_debounced_batch_refresh(self, uid: int, *, delay: float = 0.8) -> None:
        self._cancel_refresh_task(uid)

        async def _runner() -> None:
            try:
                await asyncio.sleep(delay)
                if self._stopped:
                    return
                async with self._get_user_lock(uid):
                    batch_q = self._archive_batches.get(uid)
                    if batch_q is not None:
                        await self._refresh_batch_preview_message(uid, batch_q)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.exception("Debounced batch refresh failed uid=%s: %s", uid, exc)

        self._refresh_tasks[uid] = asyncio.create_task(_runner())


    async def _refresh_batch_preview_message(
        self, uid: int, queue: ArchiveBatchQueue
    ) -> None:
        if self._client is None:
            return
        await self._resolve_queue_va_aliases(queue)
        await self._annotate_batch_duplicates(queue)
        text = render_batch_preview_html(queue)
        repost = queue.force_repost_preview
        known_vas = (
            await self._get_known_vas()
            if queue.subview in ("main", "vas", "item_edit")
            else ()
        )
        try:
            for styled in (True, False):
                buttons = _build_batch_buttons(queue, styled=styled, known_vas=known_vas)
                try:
                    if not repost and queue.preview_msg_id is not None:
                        try:
                            await self._client.edit_message(
                                uid,
                                queue.preview_msg_id,
                                text=text,
                                buttons=buttons,
                                parse_mode="html",
                                link_preview=False,
                            )
                            return
                        except errors.MessageNotModifiedError:
                            return
                        except errors.RPCError:
                            if styled:
                                raise
                        except Exception:
                            pass

                    if queue.preview_msg_id is not None:
                        try:
                            await self._client.delete_messages(uid, [queue.preview_msg_id])
                        except Exception:
                            pass
                        queue.preview_msg_id = None

                    sent = await self._client.send_message(
                        uid,
                        text,
                        buttons=buttons,
                        parse_mode="html",
                        link_preview=False,
                    )
                    queue.preview_msg_id = int(sent.id)
                    queue.force_repost_preview = False
                    return
                except errors.RPCError as exc:
                    if styled:
                        logger.warning("Styled batch preview rejected uid=%s: %s", uid, exc)
                        continue
                    raise
        finally:
            await self._persist_user_state(uid)

