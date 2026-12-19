"""投稿 Bot 核心服务入口：生命周期注册、私聊消息接收、指令与按钮回调分发。"""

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

from koerelay.telegram.curator.batch_mixin import CuratorBatchMixin
from koerelay.telegram.curator.publisher import CuratorPublisherMixin
from koerelay.telegram.curator.state_mixin import CuratorStateMixin


class CuratorBotService(CuratorStateMixin, CuratorBatchMixin, CuratorPublisherMixin):
    def __init__(
        self,
        *,
        curator_cfg: CuratorConfig,
        tg_cfg: TelegramConfig,
        parser_cfg: ParserConfig,
        repo: DatabaseRepository,
        dlsite_client: DLsiteMetadataClient,
        on_published: Optional[Callable[[], None]] = None,
        delete_work_messages: Optional[DeleteMessagesCallback] = None,
        on_sync_now: Optional[SyncChannelCallback] = None,
        public_base_url: str = "",
        app_config: Optional[AppConfig] = None,
    ) -> None:
        self.cfg = curator_cfg
        self.tg_cfg = tg_cfg
        self.parser_cfg = parser_cfg
        self.repo = repo
        self.dlsite_client = dlsite_client
        self.on_published = on_published
        self.delete_work_messages = delete_work_messages
        self.on_sync_now = on_sync_now
        self._app_config = app_config
        base = (public_base_url or "").strip().rstrip("/")
        self._mini_app_url = f"{base}/tg-admin" if base.startswith("https://") else ""
        self.admin_ids: set[int] = {int(uid) for uid in curator_cfg.admin_user_ids}

        self._client: Optional[TelegramClient] = None
        self._channel_entity: Any = None
        self._drafts: dict[int, CuratorDraft] = {}
        self._archive_batches: dict[int, ArchiveBatchQueue] = {}
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._refresh_tasks: dict[int, asyncio.Task[None]] = {}
        self._channel_send_lock = asyncio.Lock()
        self._last_channel_send_at: float = 0.0
        self._unauth_notice_until: OrderedDict[int, float] = OrderedDict()
        self._known_vas_cache: list[str] = []
        self._known_vas_fetched_at: float = 0.0
        self._stopped = False


    async def start(self) -> None:
        token = (self.cfg.bot_token or "").strip()
        if not self.cfg.enabled or not token:
            logger.info("Curator bot disabled or bot_token empty")
            return
        if not self.admin_ids:
            logger.warning("curator.admin_user_ids is empty; curator bot will ignore all users")

        if not self.tg_cfg.api_id or not self.tg_cfg.api_hash:
            logger.warning("telegram.api_id/api_hash missing; curator bot skipped")
            return

        session_dir = Path(self.tg_cfg.session_dir)
        session_dir.mkdir(parents=True, exist_ok=True)
        session_path = session_dir / self.cfg.session_name

        client = TelegramClient(
            str(session_path),
            self.tg_cfg.api_id,
            self.tg_cfg.api_hash,
            flood_sleep_threshold=self.tg_cfg.flood_sleep_threshold,
            entity_cache_limit=200,
        )
        await client.start(bot_token=token)
        self._client = client

        if self.tg_cfg.channel.chat_id:
            try:
                self._channel_entity = await client.get_entity(self.tg_cfg.channel.chat_id)
            except Exception as exc:
                logger.warning("Curator bot could not resolve target channel %s: %s", self.tg_cfg.channel.chat_id, exc)

        self._register_handlers(client)
        await self._restore_persisted_states()
        await self._register_bot_commands(client)
        await self._register_mini_app_menu_buttons(client)
        logger.info("Curator bot connected (whitelisted admins=%d)", len(self.admin_ids))


    async def _register_mini_app_menu_buttons(self, client: TelegramClient) -> None:
        if not self._mini_app_url:
            return
        configured = 0
        for uid in sorted(self.admin_ids):
            try:
                peer = await client.get_input_entity(uid)
                await client(
                    SetBotMenuButtonRequest(
                        user_id=peer,
                        button=BotMenuButton(text="管理", url=self._mini_app_url),
                    )
                )
                configured += 1
            except Exception as exc:
                logger.debug("Could not set menu button for admin uid=%s: %s", uid, exc)
        if configured:
            logger.info("Configured Mini App menu button for %d curator admins", configured)


    async def _register_bot_commands(self, client: TelegramClient) -> None:
        commands = [BotCommand(command=cmd, description=desc) for cmd, desc in CURATOR_BOT_COMMANDS]
        try:
            await client(
                SetBotCommandsRequest(
                    scope=BotCommandScopeDefault(),
                    lang_code="",
                    commands=commands,
                )
            )
            logger.info("Registered %d Telegram curator bot commands", len(commands))
        except Exception as exc:
            logger.warning("Failed to register Telegram bot commands: %s", exc)


    async def stop(self) -> None:
        self._stopped = True
        for task in list(self._refresh_tasks.values()):
            task.cancel()
        if self._refresh_tasks:
            await asyncio.gather(*self._refresh_tasks.values(), return_exceptions=True)
        self._refresh_tasks.clear()
        self._drafts.clear()
        self._archive_batches.clear()
        self._user_locks.clear()
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:
                pass
            self._client = None


    def _register_handlers(self, client: TelegramClient) -> None:
        @client.on(events.NewMessage(func=lambda e: e.is_private))
        async def _on_private_message(event: events.NewMessage.Event) -> None:
            uid = int(event.sender_id or 0)
            if uid not in self.admin_ids:
                if bool(getattr(self.cfg, "reject_unauthorized_notice", True)):
                    now = time.monotonic()
                    until = self._unauth_notice_until.get(uid, 0.0)
                    if now >= until:
                        self._unauth_notice_until[uid] = now + 3600.0
                        self._unauth_notice_until.move_to_end(uid)
                        while len(self._unauth_notice_until) > 1024:
                            self._unauth_notice_until.popitem(last=False)
                        try:
                            await event.reply(
                                f"本机器人仅限授权管理员使用。\n如需添加权限，请将你的 Telegram ID 告知管理员：`{uid}`"
                            )
                        except Exception:
                            pass
                return
            try:
                await self._handle_private_message(event, uid)
            except Exception as exc:
                logger.exception("Curator message error uid=%s: %s", uid, exc)
                await event.reply(f"[错误] 处理消息失败: {exc}")

        @client.on(events.CallbackQuery(pattern=b"^curator:"))
        async def _on_callback(event: events.CallbackQuery.Event) -> None:
            uid = int(event.sender_id or 0)
            if uid not in self.admin_ids:
                await event.answer("无权限操作", alert=True)
                return
            try:
                await self._handle_callback(event, uid)
            except Exception as exc:
                logger.exception("Curator callback error uid=%s: %s", uid, exc)
                await event.answer(f"操作失败: {exc}", alert=True)


    async def _start_new_draft_from_previous(self, uid: int, old_draft: CuratorDraft, note: str) -> CuratorDraft:
        self._cancel_refresh_task(uid)
        await self._cleanup_prompt_msg(uid, old_draft)
        if old_draft.preview_msg_id is not None and self._client is not None:
            try:
                await self._client.delete_messages(uid, [old_draft.preview_msg_id])
            except Exception:
                pass
        fresh = CuratorDraft(
            user_id=uid,
            sort_by_name=self.cfg.default_sort_by_name,
            status_note=note,
        )
        self._drafts[uid] = fresh
        return fresh


    async def _handle_private_message(self, event: events.NewMessage.Event, uid: int) -> None:
        msg = event.message
        raw_text = str(getattr(msg, "raw_text", None) or getattr(msg, "message", "") or "").strip()

        if raw_text.startswith("/"):
            await self._handle_command(event, uid, raw_text)
            return

        async with self._get_user_lock(uid):
            descriptor = classify_telethon_message(msg)
            has_bin_media = is_binary_raw_media(msg)
            is_forwarded = getattr(msg, "fwd_from", None) is not None
            incoming_rj = extract_rj_code(raw_text) if raw_text else None
            raw_gid = getattr(msg, "grouped_id", None)
            msg_grouped_id = int(raw_gid) if raw_gid is not None else None

            # Auto-promote single non-RJ draft to multi-work batch queue when a 2nd independent photo/album arrives after tracks.
            if uid not in self._archive_batches and uid in self._drafts:
                existing_draft = self._drafts[uid]
                if self._should_promote_draft_to_batch(
                    existing_draft,
                    descriptor=descriptor,
                    incoming_rj=incoming_rj,
                    msg_grouped_id=msg_grouped_id,
                ):
                    await self._promote_draft_to_archive_batch(uid, existing_draft)

            # Active multi-VA / multi-bundle batch archive queue takes precedence for incoming media batches.
            if uid in self._archive_batches:
                batch_q = self._archive_batches[uid]
                timeout_sec = float(getattr(self.cfg, "input_timeout_sec", 600) or 600)
                if (
                    (batch_q.awaiting_input or batch_q.awaiting_title)
                    and batch_q.awaiting_input_at > 0
                    and (time.monotonic() - batch_q.awaiting_input_at) > timeout_sec
                ):
                    batch_q.awaiting_input = None
                    batch_q.awaiting_title = False
                    batch_q.awaiting_input_at = 0.0
                    batch_q.status_note = "上次输入等待已超时，已自动取消并恢复接收作品"
                    await self._cleanup_batch_prompt_msg(uid, batch_q)
                pending_field = batch_q.awaiting_input or ("title" if batch_q.awaiting_title else None)
                if (
                    pending_field
                    and descriptor is None
                    and not has_bin_media
                    and not is_forwarded
                    and raw_text
                ):
                    await self._apply_batch_awaited_input(event, uid, batch_q, pending_field, raw_text)
                    return
                if descriptor is not None and descriptor.media_kind in ("image", "audio", "video", "subtitle", "text"):
                    if incoming_rj:
                        await event.reply(
                            f"[提示] 当前有 {len(batch_q.items)} 部归档队列待发布，请先点击「确认批量发往频道」或发送 /clear_draft 后再投稿 {incoming_rj}。"
                        )
                        return
                    known_vas = await self._get_known_vas()
                    await self._ingest_into_archive_batch_async(
                        batch_q,
                        msg=msg,
                        descriptor=descriptor,
                        raw_text=raw_text,
                        msg_grouped_id=msg_grouped_id,
                        known_vas=known_vas,
                    )
                    if batch_q.preview_msg_id is not None:
                        batch_q.force_repost_preview = True
                    await self._persist_user_state(uid)
                    self._schedule_debounced_batch_refresh(uid, delay=0.8)
                    return
                if descriptor is None and has_bin_media:
                    batch_q.status_note = f"跳过不支持文件: {describe_ignored_media(msg)}"
                    self._schedule_debounced_batch_refresh(uid, delay=0.8)
                    return
                await event.reply(
                    f"[提示] 当前处于批量归档队列（已收集 {len(batch_q.items)} 部），请继续转发图文/音频/视频，或点击预览卡片确认发布/清空队列。"
                )
                return

            draft = self._get_or_create_draft(uid)
            timeout_sec = float(getattr(self.cfg, "input_timeout_sec", 600) or 600)
            if (
                draft.awaiting_input
                and draft.awaiting_input_at > 0
                and (time.monotonic() - draft.awaiting_input_at) > timeout_sec
            ):
                draft.awaiting_input = None
                draft.awaiting_input_at = 0.0
                draft.status_note = "上次输入等待已超时，已自动取消并恢复接收作品"
                await self._cleanup_prompt_msg(uid, draft)

            # Auto-route standalone non-RJ audio/video posts or forwarded multi-audio albums into batch queue.
            is_forwarded_audio_followup = (
                descriptor is not None
                and descriptor.media_kind == "audio"
                and not incoming_rj
                and not draft.rj_code
                and not draft.photos
                and not draft.raw_title
                and not draft.manual_title
                and not draft.manual_circle
                and not draft.awaiting_input
                and len(draft.tracks) >= 1
                and all(t.media_kind in ("audio", "subtitle", "text") for t in draft.tracks)
                and any(t.media_kind == "audio" for t in draft.tracks)
                and (
                    is_forwarded
                    or (
                        msg_grouped_id is not None
                        and any(t.grouped_id == msg_grouped_id for t in draft.tracks)
                    )
                )
            )
            if (
                descriptor is not None
                and descriptor.media_kind in ("audio", "video")
                and not incoming_rj
                and (
                    self._should_route_to_archive_batch(draft, raw_text, descriptor.title)
                    or is_forwarded_audio_followup
                )
            ):
                batch_q = ArchiveBatchQueue(user_id=uid)
                known_vas = await self._get_known_vas()
                if draft.tracks and not draft.photos and not draft.rj_code:
                    fallback_va = draft.vas[0] if draft.vas else "未分组"
                    fallback_tags = draft.merged_tags()
                    pending_companions: list[CuratorMediaItem] = []
                    for old_tr in draft.tracks:
                        if old_tr.media_kind in ("subtitle", "text"):
                            pending_companions.append(old_tr)
                            continue
                        if old_tr.media_kind not in ("audio", "video"):
                            continue
                        old_va = (
                            extract_archive_va_from_filename(old_tr.title)
                            or (fallback_va if fallback_va != "未分组" else None)
                            or "未分组"
                        )
                        raw_old_stem = Path(
                            clean_media_filename(
                                old_tr.title,
                                cleanup_regexes=self.parser_cfg.cleanup_regexes,
                                preserve_ext=True,
                                fallback_stem=f"Archive-{old_tr.msg_id}",
                            )
                        ).stem.strip()
                        old_stem = raw_old_stem or f"Archive-{old_tr.msg_id}"
                        batch_q.items.append(
                            ArchiveBatchItem(
                                msg_id=old_tr.msg_id,
                                doc_id=old_tr.doc_id,
                                media_kind=old_tr.media_kind,
                                file_title=old_tr.title,
                                display_title=old_stem,
                                va_name=old_va,
                                tags=list(fallback_tags),
                                raw_media=old_tr.raw_media,
                                grouped_id=old_tr.grouped_id,
                            )
                        )
                    for comp in pending_companions:
                        if batch_q.items:
                            comp_key = _stem_match_key(comp.title)
                            target_it = next(
                                (it for it in batch_q.items if comp_key and _stem_match_key(it.file_title) == comp_key),
                                batch_q.items[-1],
                            )
                            target_it.extra_medias.append(comp)
                await self._cleanup_prompt_msg(uid, draft)
                self._drafts.pop(uid, None)
                await self._ingest_into_archive_batch_async(
                    batch_q,
                    msg=msg,
                    descriptor=descriptor,
                    raw_text=raw_text,
                    msg_grouped_id=msg_grouped_id,
                    known_vas=known_vas,
                )
                self._archive_batches[uid] = batch_q
                await self._persist_user_state(uid)
                self._schedule_debounced_batch_refresh(uid, delay=0.8)
                return

            # Conversational inline edit response (only when plain non-forwarded text arrives while awaiting input)
            if (
                draft.awaiting_input
                and descriptor is None
                and not has_bin_media
                and not is_forwarded
                and raw_text
            ):
                await self._apply_awaited_input(event, uid, draft, raw_text)
                return

            incoming_rj_checked = extract_rj_code(raw_text) if raw_text else None
            # When user forwards or posts a different RJ work while old draft has no media tracks yet,
            # auto-switch to a fresh draft instead of mixing old photos/tags/VAs with the new work.
            if (
                incoming_rj_checked
                and draft.rj_code
                and incoming_rj_checked != draft.rj_code
                and (is_forwarded or (descriptor is not None and descriptor.media_kind == "image"))
            ):
                if not draft.tracks:
                    old_rj = draft.rj_code
                    draft = await self._start_new_draft_from_previous(
                        uid,
                        draft,
                        note=f"检测到新作品 {incoming_rj_checked}，已自动新建草稿（替换原 {old_rj}）",
                    )
                else:
                    await event.reply(
                        f"[提示] 当前草稿已有 {len(draft.tracks)} 条媒体（{draft.rj_code}），未混入新作品 {incoming_rj_checked}。\n"
                        "如要更换当前作品番号请用 /set_rj；如要开始新作品请先发送 /clear_draft。"
                    )
                    return

            if descriptor is None and has_bin_media:
                reason = describe_ignored_media(msg)
                draft.ignored_count += 1
                if reason not in draft.ignored_notes:
                    draft.ignored_notes.append(reason)
                    draft.ignored_notes = draft.ignored_notes[-5:]
                if draft.preview_msg_id is not None:
                    draft.force_repost_preview = True
                logger.info("Curator ignored media uid=%s reason=%s", uid, reason)
                self._schedule_debounced_refresh(uid, delay=0.7)
                return

            if descriptor is not None:
                if descriptor.media_kind == "image":
                    if len(draft.photos) < 10:
                        draft.photos.append(utils.get_input_media(msg.media))
                        draft.photo_group_ids.append(msg_grouped_id)
                        draft.photo_msg_ids.append(int(msg.id))
                        draft.photo_sizes.append(_extract_media_doc_size(msg))
                    else:
                        draft.status_note = "封面图片已达 10 张相册上限，多余图片已忽略"
                    if raw_text and is_meaningful_text(raw_text):
                        await self._ingest_text_into_draft(draft, raw_text)
                    if draft.preview_msg_id is not None:
                        draft.force_repost_preview = True
                    logger.info("Curator added photo uid=%s total_photos=%d", uid, len(draft.photos))
                    await self._persist_user_state(uid)
                    self._schedule_debounced_refresh(uid, delay=0.6)
                    return

                if descriptor.media_kind in _MEDIA_ALL_KINDS:
                    cleaned_title = clean_media_filename(
                        descriptor.title,
                        cleanup_regexes=self.parser_cfg.cleanup_regexes,
                        preserve_ext=True,
                        fallback_stem=f"track_{int(msg.id)}",
                    )
                    if descriptor.doc_id and any(t.doc_id == descriptor.doc_id for t in draft.tracks):
                        draft.status_note = f"跳过重复文件: {cleaned_title}"
                        if draft.preview_msg_id is not None:
                            draft.force_repost_preview = True
                        await self._persist_user_state(uid)
                        self._schedule_debounced_refresh(uid, delay=0.7)
                        return
                    draft.tracks.append(
                        CuratorMediaItem(
                            msg_id=int(msg.id),
                            doc_id=descriptor.doc_id,
                            media_kind=descriptor.media_kind,
                            title=cleaned_title,
                            ext=descriptor.ext,
                            size=descriptor.size,
                            raw_media=utils.get_input_media(msg.media),
                            grouped_id=msg_grouped_id,
                        )
                    )
                    draft.status_note = ""
                    if raw_text and not draft.rj_code:
                        rj = extract_rj_code(raw_text)
                        if rj:
                            await self._ingest_text_into_draft(draft, raw_text)
                        elif descriptor.media_kind in ("audio", "video"):
                            await self._ingest_text_into_draft(draft, raw_text)
                    if not draft.rj_code and not draft.vas and descriptor.media_kind in ("audio", "video"):
                        fn_va = extract_archive_va_from_filename(cleaned_title)
                        if fn_va:
                            mapped_fn = await self.repo.resolve_va_names([fn_va])
                            draft.vas.append(mapped_fn[0] if mapped_fn else fn_va)
                    if draft.preview_msg_id is not None:
                        draft.force_repost_preview = True
                    logger.info(
                        "Curator added media uid=%s kind=%s title=%s total_tracks=%d",
                        uid,
                        descriptor.media_kind,
                        cleaned_title,
                        len(draft.tracks),
                    )
                    await self._persist_user_state(uid)
                    self._schedule_debounced_refresh(uid, delay=0.8)
                    return

            if not raw_text or is_skip_message(raw_text, self.parser_cfg.skip_markers) or not is_meaningful_text(raw_text):
                return

            if is_seal_message(raw_text, has_media=False, seal_markers=self.parser_cfg.seal_markers):
                rj = extract_rj_code(raw_text)
                if rj and rj != draft.rj_code:
                    await self._switch_draft_rj(draft, rj)
                    await self._refresh_preview_message(uid, draft)
                return

            await self._ingest_text_into_draft(draft, raw_text)
            await self._refresh_preview_message(uid, draft)


    async def _prompt_for_field(self, event: Any, uid: int, draft: CuratorDraft, field_name: str) -> None:
        draft.awaiting_input = field_name
        draft.awaiting_input_at = time.monotonic()
        html_text = render_prompt_html(draft, field_name)
        await self._cleanup_prompt_msg(uid, draft)
        try:
            sent = await event.reply(
                html_text,
                buttons=_build_prompt_buttons(draft, field_name, styled=True),
                parse_mode="html",
                link_preview=False,
            )
        except errors.RPCError:
            sent = await event.reply(
                html_text,
                buttons=_build_prompt_buttons(draft, field_name, styled=False),
                parse_mode="html",
                link_preview=False,
            )
        if sent is not None and hasattr(sent, "id"):
            draft.prompt_msg_id = int(sent.id)


    async def _switch_draft_rj(self, draft: CuratorDraft, rj: str) -> None:
        old_rj = draft.rj_code
        if old_rj and old_rj != rj:
            self._reset_dlsite_fields(draft, clear_auto_metadata=True)
            draft.status_note = f"已切换番号 {old_rj} -> {rj}" + (
                "（保留自传图与媒体，点「清自传图」可改用官方封面）" if draft.photos else ""
            )
        else:
            draft.status_note = f"已绑定番号 {rj}"
        draft.rj_code = rj
        draft.dlsite_looked_up_code = None
        await self._enrich_draft_from_dlsite(draft, force=True)


    async def _apply_awaited_input(
        self, event: events.NewMessage.Event, uid: int, draft: CuratorDraft, raw_text: str
    ) -> None:
        field_name = draft.awaiting_input
        draft.awaiting_input = None
        draft.awaiting_input_at = 0.0
        val = raw_text.strip()
        if val.lower() in ("取消", "cancel", "/cancel"):
            draft.status_note = "已取消输入，草稿内容已保留"
            await self._cleanup_prompt_msg(uid, draft)
            await self._refresh_preview_message(uid, draft)
            return

        if field_name == "title":
            draft.raw_title = val
            draft.manual_title = True
            draft.use_dlsite_title = False
            draft.status_note = ""
        elif field_name == "rj":
            rj = extract_rj_code(val)
            if not rj:
                draft.awaiting_input = "rj"
                draft.awaiting_input_at = time.monotonic()
                await event.reply("未识别到有效的 RJ/BJ/VJ 编号，请重新输入（发送 /cancel 或 取消 退出）：")
                return
            await self._switch_draft_rj(draft, rj)
        elif field_name == "circle":
            cleaned = normalize_circle_name(val)
            draft.circle_name = cleaned or None
            draft.manual_circle = bool(draft.circle_name)
            draft.status_note = ""
        elif field_name == "va_set":
            draft.vas.clear()
            self._add_vas(draft, val)
            draft.status_note = ""
        elif field_name == "va_add":
            self._add_vas(draft, val)
            draft.status_note = ""
        elif field_name == "va_rm":
            self._remove_vas(draft, val)
            draft.status_note = ""
        elif field_name == "tag_add":
            self._add_tags(draft, val)
            draft.status_note = ""
        elif field_name == "tag_rm":
            self._remove_tags(draft, val)
            draft.status_note = ""
        elif field_name == "dir_folder":
            cleaned_folder = strip_emojis(val) or val
            draft.dir_mode = "subfolder"
            draft.dir_folder_name = cleaned_folder
            draft.status_note = f"已设放入子文件夹：{cleaned_folder}"

        await self._cleanup_prompt_msg(uid, draft)
        await self._refresh_preview_message(uid, draft)


    async def _cleanup_prompt_msg(self, uid: int, draft: CuratorDraft) -> None:
        if draft.prompt_msg_id is not None and self._client is not None:
            try:
                await self._client.delete_messages(uid, [draft.prompt_msg_id])
            except Exception:
                pass
            draft.prompt_msg_id = None


    @staticmethod
    def _add_vas(draft: CuratorDraft, raw_arg: str) -> None:
        parts = re.split(r"[,，、/|·\s\u3000]+", raw_arg)
        existing_low = {v.lower() for v in draft.vas}
        for p in parts:
            name = normalize_entity_name(p)
            if name and name.lower() not in existing_low:
                draft.vas.append(name)
                existing_low.add(name.lower())


    @staticmethod
    def _remove_vas(draft: CuratorDraft, raw_arg: str, *, exact_only: bool = False) -> None:
        exact_clean = normalize_entity_name(raw_arg).lower()
        if not exact_clean:
            return
        if exact_only:
            draft.vas = [v for v in draft.vas if normalize_entity_name(v).lower() != exact_clean]
            return
        # Match full name first (preserving spaces inside names), then fallback to explicit separators.
        if any(normalize_entity_name(v).lower() == exact_clean for v in draft.vas):
            draft.vas = [v for v in draft.vas if normalize_entity_name(v).lower() != exact_clean]
            return
        targets = {
            normalize_entity_name(p).lower()
            for p in re.split(r"[,，、/|·]+|\s+", raw_arg)
            if normalize_entity_name(p)
        }
        draft.vas = [v for v in draft.vas if normalize_entity_name(v).lower() not in targets]


    @staticmethod
    def _add_tags(draft: CuratorDraft, raw_arg: str) -> None:
        parts = re.split(r"[,，、/|·\s\u3000]+", raw_arg)
        existing_low = {t.lower() for t in draft.raw_tags}
        for p in parts:
            t = normalize_entity_name(p)
            if not t:
                continue
            low = t.lower()
            draft.excluded_tags.discard(low)
            if low not in existing_low:
                draft.raw_tags.append(t)
                existing_low.add(low)


    @staticmethod
    def _remove_tags(draft: CuratorDraft, raw_arg: str) -> None:
        for p in re.split(r"[,，、/|·\s\u3000]+", raw_arg):
            t = normalize_entity_name(p)
            if t:
                draft.excluded_tags.add(t.lower())


    async def _handle_command(self, event: events.NewMessage.Event, uid: int, raw_text: str) -> None:
        cmd_part, _, arg = raw_text.partition(" ")
        cmd = cmd_part.lower().split("@")[0]
        arg = arg.strip()

        if cmd == "/sync_channel":
            if self.on_sync_now is None:
                await event.reply("[提示] 当前同步器未启用。")
                return
            full_sync = arg.lower() == "full"
            status_msg = await event.reply("正在同步频道消息，请稍候..." if not full_sync else "正在执行全量频道核对，请稍候...")
            try:
                counts = await self.on_sync_now(full_sync)
                summary = (
                    "[同步完成]\n"
                    f"新增消息: {counts.get('added', 0)}\n"
                    f"更新编辑: {counts.get('edited', 0)}\n"
                    f"清理删除: {counts.get('deleted', 0)}"
                )
                try:
                    await status_msg.edit(summary)
                except Exception:
                    await event.reply(summary)
            except Exception as exc:
                logger.exception("Manual /sync_channel failed uid=%s: %s", uid, exc)
                await event.reply(f"[同步失败] {exc}")
            return

        if cmd == "/backup":
            await self._run_backup_command(event, uid)
            return

        if cmd == "/admin":
            if not self._mini_app_url:
                await event.reply("[提示] 未配置 HTTPS public_base_url，暂无法拉起 Telegram Mini App。")
                return
            admin_html = (
                "<b>KoeRelay 迷你管理后台</b>\n"
                "<blockquote>可在面板内直接检索与编辑已入库作品（标题、番号、社团、声优、标签、封面重置）、"
                "查看 1+3 Bot 池状态，以及执行频道同步与清理缓存。</blockquote>"
            )
            try:
                await event.reply(
                    admin_html,
                    buttons=[[_web_app_button("打开迷你管理后台", self._mini_app_url, style="primary", styled=True)]],
                    parse_mode="html",
                    link_preview=False,
                )
            except errors.RPCError:
                await event.reply(
                    admin_html,
                    buttons=[[_web_app_button("打开迷你管理后台", self._mini_app_url, styled=False)]],
                    parse_mode="html",
                    link_preview=False,
                )
            return

        if cmd in ("/start", "/help"):
            has_draft = uid in self._drafts or uid in self._archive_batches
            start_html = render_start_html(has_draft=has_draft)
            try:
                await event.reply(
                    start_html,
                    buttons=_build_start_buttons(has_draft, styled=True, mini_app_url=self._mini_app_url),
                    parse_mode="html",
                    link_preview=False,
                )
            except errors.RPCError:
                await event.reply(
                    start_html,
                    buttons=_build_start_buttons(has_draft, styled=False, mini_app_url=self._mini_app_url),
                    parse_mode="html",
                    link_preview=False,
                )
            return

        if cmd == "/cancel":
            async with self._get_user_lock(uid):
                if uid in self._archive_batches:
                    batch_q = self._archive_batches[uid]
                    if batch_q.awaiting_input or batch_q.awaiting_title or batch_q.subview != "main":
                        batch_q.awaiting_input = None
                        batch_q.awaiting_title = False
                        batch_q.subview = "main"
                        batch_q.status_note = "已取消输入，队列内容已保留"
                        await self._cleanup_batch_prompt_msg(uid, batch_q)
                        batch_q.force_repost_preview = True
                        await self._refresh_batch_preview_message(uid, batch_q)
                        return
                draft = self._drafts.get(uid)
                if draft is None:
                    await event.reply("当前没有需要取消的输入操作。")
                    return
                draft.awaiting_input = None
                draft.subview = "main"
                draft.status_note = "已取消输入，草稿内容已保留"
                await self._cleanup_prompt_msg(uid, draft)
                draft.force_repost_preview = True
                await self._refresh_preview_message(uid, draft)
            return

        if cmd in ("/clear_draft", "/clear"):
            async with self._get_user_lock(uid):
                self._cancel_refresh_task(uid)
                draft = self._drafts.pop(uid, None)
                batch_q = self._archive_batches.pop(uid, None)
                await self._delete_persisted_state(uid)
                if draft is not None:
                    await self._cleanup_prompt_msg(uid, draft)
                    if draft.preview_msg_id is not None and self._client is not None:
                        try:
                            await self._client.delete_messages(uid, [draft.preview_msg_id])
                        except Exception:
                            pass
                if batch_q is not None and batch_q.preview_msg_id is not None and self._client is not None:
                    try:
                        await self._client.delete_messages(uid, [batch_q.preview_msg_id])
                    except Exception:
                        pass
            await event.reply("[已清空] 当前草稿/队列已完全清除，请发送下一部作品。")
            return

        async with self._get_user_lock(uid):
            if uid in self._archive_batches:
                batch_q = self._archive_batches[uid]
                batch_q.awaiting_input = None
                batch_q.awaiting_title = False
                if cmd == "/preview_card":
                    batch_q.subview = "main"
                    batch_q.force_repost_preview = True
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                if cmd in ("/set_title", "/title"):
                    if not arg:
                        await self._prompt_for_batch_field(event, uid, batch_q, "title")
                        return
                    self._batch_set_title(batch_q, arg)
                    batch_q.force_repost_preview = True
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                if cmd in ("/set_rj", "/rj"):
                    if len(batch_q.items) >= 2 and not batch_q.merge_as_single_work:
                        await event.reply("[提示] 当前队列包含多部独立作品，不可合并绑为一个 RJ 编号；请先通过「条目微调」只留 1 部。")
                        return
                    if not arg:
                        await self._prompt_for_batch_field(event, uid, batch_q, "rj")
                        return
                    rj = extract_rj_code(arg)
                    if not rj:
                        await event.reply("[提示] 未识别到有效的 RJ/BJ/VJ 编号，例如 /set_rj RJ01234567")
                        return
                    await self._convert_batch_to_draft(uid, batch_q, rj_code=rj)
                    return
                if cmd in ("/set_circle", "/circle"):
                    if not arg:
                        await self._prompt_for_batch_field(event, uid, batch_q, "circle")
                        return
                    self._batch_set_circle(batch_q, arg)
                    batch_q.force_repost_preview = True
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                if cmd == "/va" and arg:
                    self._batch_add_vas(batch_q, arg, replace=True)
                    batch_q.force_repost_preview = True
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                if cmd in ("/add_voice", "/va+"):
                    if not arg:
                        await self._prompt_for_batch_field(event, uid, batch_q, "va_add")
                        return
                    self._batch_add_vas(batch_q, arg, replace=False)
                    batch_q.force_repost_preview = True
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                if cmd in ("/remove_voice", "/va-"):
                    if not arg:
                        await self._prompt_for_batch_field(event, uid, batch_q, "va_rm")
                        return
                    self._batch_remove_vas(batch_q, arg)
                    batch_q.force_repost_preview = True
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                if cmd in ("/tags", "/tag") and arg:
                    self._batch_add_tags(batch_q, arg, replace=True)
                    batch_q.force_repost_preview = True
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                if cmd in ("/add_tags", "/tag+"):
                    if not arg:
                        await self._prompt_for_batch_field(event, uid, batch_q, "tag_add")
                        return
                    self._batch_add_tags(batch_q, arg, replace=False)
                    batch_q.force_repost_preview = True
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                if cmd in ("/remove_tags", "/tag-"):
                    if not arg:
                        await self._prompt_for_batch_field(event, uid, batch_q, "tag_rm")
                        return
                    self._batch_remove_tags(batch_q, arg)
                    batch_q.force_repost_preview = True
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                if cmd == "/publish_work":
                    await self._run_batch_publish_flow(event, uid, batch_q, from_callback=False)
                    return
                if cmd == "/merge_batch":
                    if len(batch_q.items) < 2:
                        await event.reply("至少需要 2 条媒体才能合并为同一部作品。")
                        return
                    batch_q.merge_user_override = True
                    batch_q.merge_as_single_work = True
                    batch_q.status_note = "已切换为「合并为同一作品」模式"
                    batch_q.force_repost_preview = True
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                if cmd == "/split_batch":
                    batch_q.merge_user_override = False
                    batch_q.merge_as_single_work = False
                    batch_q.status_note = "已拆回独立单集发布模式"
                    batch_q.force_repost_preview = True
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                await event.reply(
                    "当前处于归档队列，可直接发送或点击按钮：/set_title、/set_rj、/set_circle、/add_voice、/add_tags、/publish_work 或 /clear_draft。"
                )
                return

            draft = self._get_or_create_draft(uid)
            timeout_sec = float(getattr(self.cfg, "input_timeout_sec", 600) or 600)
            if (
                draft.awaiting_input
                and draft.awaiting_input_at > 0
                and (time.monotonic() - draft.awaiting_input_at) > timeout_sec
            ):
                draft.awaiting_input = None
                draft.awaiting_input_at = 0.0
                draft.status_note = "上次输入等待已超时，已自动取消并恢复接收作品"
                await self._cleanup_prompt_msg(uid, draft)
            draft.awaiting_input = None

            if cmd == "/preview_card":
                draft.subview = "main"
                draft.force_repost_preview = True
                await self._refresh_preview_message(uid, draft)
                return

            if cmd in ("/set_title", "/title"):
                if not arg:
                    await self._prompt_for_field(event, uid, draft, "title")
                    return
                draft.raw_title = arg
                draft.manual_title = True
                draft.use_dlsite_title = False
                draft.status_note = ""
            elif cmd in ("/set_rj", "/rj"):
                if not arg:
                    await self._prompt_for_field(event, uid, draft, "rj")
                    return
                rj = extract_rj_code(arg)
                if not rj:
                    await event.reply("[提示] 未识别到有效的 RJ/BJ/VJ 编号，例如 /set_rj RJ01234567")
                    return
                await self._switch_draft_rj(draft, rj)
                draft.force_repost_preview = True
            elif cmd in ("/set_circle", "/circle"):
                if not arg:
                    await self._prompt_for_field(event, uid, draft, "circle")
                    return
                draft.circle_name = normalize_circle_name(arg) or None
                draft.manual_circle = bool(draft.circle_name)
                draft.status_note = ""
            elif cmd == "/va" and arg:
                draft.vas = [v for v in draft.vas if v in set(draft.dlsite_vas)]
                draft.vas = []
                self._add_vas(draft, arg)
                draft.status_note = ""
            elif cmd in ("/add_voice", "/va+"):
                if not arg:
                    await self._prompt_for_field(event, uid, draft, "va_add")
                    return
                self._add_vas(draft, arg)
                draft.status_note = ""
            elif cmd in ("/remove_voice", "/va-"):
                if not arg:
                    await self._prompt_for_field(event, uid, draft, "va_rm")
                    return
                self._remove_vas(draft, arg)
                draft.status_note = ""
            elif cmd in ("/tags", "/tag") and arg:
                draft.raw_tags = []
                draft.dlsite_tags = []
                draft.excluded_tags.clear()
                self._add_tags(draft, arg)
                draft.status_note = ""
            elif cmd in ("/add_tags", "/tag+"):
                if not arg:
                    await self._prompt_for_field(event, uid, draft, "tag_add")
                    return
                self._add_tags(draft, arg)
                draft.status_note = ""
            elif cmd in ("/remove_tags", "/tag-"):
                if not arg:
                    await self._prompt_for_field(event, uid, draft, "tag_rm")
                    return
                self._remove_tags(draft, arg)
                draft.status_note = ""
            elif cmd == "/clear_photos":
                draft.photos.clear()
                if draft.dlsite_cover_url and draft.dlsite_cover_bytes is None:
                    draft.dlsite_cover_bytes = await self.dlsite_client.download_cover(draft.dlsite_cover_url)
                draft.status_note = "已清空自传封面图" + ("，改用 DLsite 官方封面" if draft.dlsite_cover_bytes else "")
                draft.force_repost_preview = True
            elif cmd == "/refresh_dlsite":
                if not draft.rj_code:
                    await event.reply("[提示] 当前草稿还没有 RJ/BJ/VJ 编号，请先发送 /set_rj RJ01234567")
                    return
                self._reset_dlsite_fields(draft, clear_auto_metadata=False)
                draft.dlsite_looked_up_code = None
                await self._enrich_draft_from_dlsite(draft, force=True)
                draft.status_note = f"已重新拉取 {draft.rj_code} 的 DLsite 元数据"
                draft.force_repost_preview = True
            elif cmd == "/publish_work":
                await self._execute_publish_from_command(event, uid, draft)
                return
            else:
                await event.reply(
                    "未知或缺少参数的命令，可点击输入框「/」菜单选择，或发送 /help 查看全部命令说明。"
                )
                return

            await self._refresh_preview_message(uid, draft)


    def _reset_dlsite_fields(self, draft: CuratorDraft, *, clear_auto_metadata: bool) -> None:
        dlsite_va_low = {v.lower() for v in draft.dlsite_vas}
        if dlsite_va_low:
            draft.vas = [v for v in draft.vas if v.lower() not in dlsite_va_low]
        draft.dlsite_vas = []
        draft.dlsite_title = ""
        draft.dlsite_circle = None
        draft.dlsite_release = ""
        draft.dlsite_age_label = ""
        draft.dlsite_tags = []
        draft.dlsite_cover_url = ""
        draft.dlsite_cover_bytes = None
        draft.duplicate_work = None
        if clear_auto_metadata:
            draft.raw_tags = []
            draft.excluded_tags.clear()
            if not draft.manual_circle:
                draft.circle_name = None
            if not draft.manual_title:
                draft.raw_title = ""


    async def _ingest_text_into_draft(self, draft: CuratorDraft, raw_text: str) -> None:
        cleaned_full, candidate_title = clean_message_text(
            raw_text,
            cleanup_regexes=self.parser_cfg.cleanup_regexes,
            seal_markers=self.parser_cfg.seal_markers,
        )
        rj = extract_rj_code(raw_text)
        if rj:
            if draft.rj_code and rj != draft.rj_code:
                self._reset_dlsite_fields(draft, clear_auto_metadata=True)
            draft.rj_code = rj

        vas, circle = extract_va_and_circle(cleaned_full)
        if vas:
            vas = await self.repo.resolve_va_names(vas)
        if circle and not draft.circle_name:
            draft.circle_name = circle
        existing_vas_low = {v.lower() for v in draft.vas}
        for v in vas:
            if v.lower() not in existing_vas_low:
                draft.vas.append(v)
                existing_vas_low.add(v.lower())

        existing_tags_low = {t.lower() for t in draft.raw_tags}
        for tag in extract_hashtags(raw_text, self.parser_cfg.seal_markers):
            if tag.lower() not in existing_tags_low:
                draft.raw_tags.append(tag)
                existing_tags_low.add(tag.lower())

        if candidate_title and not draft.raw_title:
            draft.raw_title = candidate_title

        if draft.rj_code and draft.dlsite_looked_up_code != draft.rj_code:
            await self._enrich_draft_from_dlsite(draft, force=False)

        if not draft.vas:
            alias_rows = await self.repo.list_va_aliases()
            if alias_rows and draft.raw_tags:
                alias_map = {str(r["alias_key"]): str(r["canonical_name"]) for r in alias_rows}
                for t in list(draft.raw_tags):
                    t_key = re.sub(r"[\s_]+", "", normalize_entity_name(t)).lower()
                    if t_key in alias_map:
                        canon = alias_map[t_key]
                        if canon.lower() not in {v.lower() for v in draft.vas}:
                            draft.vas.append(canon)
                        draft.raw_tags = [x for x in draft.raw_tags if x != t]
        if not draft.vas:
            known_vas = await self._get_known_vas()
            recovered_vas = infer_non_rj_va_candidates(
                raw_text, draft.effective_title(), draft.merged_tags(), known_vas=known_vas
            )
            if recovered_vas:
                recovered_vas = await self.repo.resolve_va_names(recovered_vas)
            for rv in recovered_vas:
                if rv.lower() not in {v.lower() for v in draft.vas}:
                    draft.vas.append(rv)


    async def _enrich_draft_from_dlsite(self, draft: CuratorDraft, *, force: bool) -> None:
        if not draft.rj_code:
            return
        if not force and draft.dlsite_looked_up_code == draft.rj_code:
            return
        draft.dlsite_looked_up_code = draft.rj_code
        draft.duplicate_work = await self.repo.find_work_by_rj(draft.rj_code)

        status, meta = await self.dlsite_client.fetch_work(draft.rj_code)
        if status == "done" and meta is not None:
            if meta.title:
                draft.dlsite_title = strip_emojis(meta.title) or meta.title
            if meta.release_date:
                draft.dlsite_release = meta.release_date
            draft.dlsite_age_label = "全年龄" if meta.nsfw == 0 else "R18"
            if meta.circle_name:
                draft.dlsite_circle = normalize_circle_name(meta.circle_name)
                if not draft.manual_circle:
                    draft.circle_name = draft.dlsite_circle
            existing_vas_low = {v.lower() for v in draft.vas}
            resolved_dlsite_vas = await self.repo.resolve_va_names(meta.vas)
            for vn in resolved_dlsite_vas:
                if vn.lower() not in {x.lower() for x in draft.dlsite_vas}:
                    draft.dlsite_vas.append(vn)
                if vn.lower() not in existing_vas_low:
                    draft.vas.append(vn)
                    existing_vas_low.add(vn.lower())
            existing_dtags = {t.lower() for t in draft.dlsite_tags}
            for t in meta.tags:
                tn = normalize_entity_name(t)
                if tn and tn.lower() not in existing_dtags:
                    draft.dlsite_tags.append(tn)
                    existing_dtags.add(tn.lower())
            if meta.cover_url:
                draft.dlsite_cover_url = meta.cover_url
                if not draft.photos and draft.dlsite_cover_bytes is None:
                    draft.dlsite_cover_bytes = await self.dlsite_client.download_cover(meta.cover_url)


    def _cancel_refresh_task(self, uid: int) -> None:
        existing = self._refresh_tasks.pop(uid, None)
        if existing is not None and not existing.done():
            existing.cancel()


    def _schedule_debounced_refresh(self, uid: int, *, delay: float = 0.8) -> None:
        self._cancel_refresh_task(uid)

        async def _runner() -> None:
            try:
                await asyncio.sleep(delay)
                if self._stopped:
                    return
                async with self._get_user_lock(uid):
                    draft = self._drafts.get(uid)
                    if draft is not None:
                        await self._refresh_preview_message(uid, draft)
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.exception("Debounced preview refresh failed uid=%s: %s", uid, exc)

        self._refresh_tasks[uid] = asyncio.create_task(_runner())


    async def _send_or_edit_preview(
        self,
        uid: int,
        draft: CuratorDraft,
        *,
        text: str,
        buttons: list[list[Any]],
        preview_photo: Any,
        need_media: bool,
    ) -> None:
        repost = draft.force_repost_preview
        if not repost and draft.preview_msg_id is not None and draft.preview_has_media == need_media:
            try:
                await self._client.edit_message(  # type: ignore[union-attr]
                    uid,
                    draft.preview_msg_id,
                    text=text,
                    buttons=buttons,
                    parse_mode="html",
                    link_preview=False,
                )
                return
            except errors.MessageNotModifiedError:
                return
            except errors.RPCError:
                raise
            except Exception as exc:
                logger.debug("Recreating preview message uid=%s: %s", uid, exc)

        if draft.preview_msg_id is not None:
            try:
                await self._client.delete_messages(uid, [draft.preview_msg_id])  # type: ignore[union-attr]
            except Exception:
                pass
            draft.preview_msg_id = None

        if need_media:
            if isinstance(preview_photo, io.BytesIO):
                preview_photo.seek(0)
            sent = await self._client.send_file(  # type: ignore[union-attr]
                uid,
                file=preview_photo,
                caption=text,
                buttons=buttons,
                parse_mode="html",
            )
        else:
            sent = await self._client.send_message(  # type: ignore[union-attr]
                uid,
                text,
                buttons=buttons,
                parse_mode="html",
                link_preview=False,
            )
        draft.preview_msg_id = int(sent.id)
        draft.preview_has_media = need_media
        draft.force_repost_preview = False


    async def _refresh_preview_message(self, uid: int, draft: CuratorDraft) -> None:
        if self._client is None:
            return
        text = render_preview_text(draft)
        preview_photo: Any = None
        if draft.photos:
            preview_photo = draft.photos[0]
        elif draft.dlsite_cover_bytes:
            bio = io.BytesIO(draft.dlsite_cover_bytes)
            bio.name = "cover.jpg"
            preview_photo = bio

        need_media = preview_photo is not None
        known_vas = (
            await self._get_known_vas()
            if (draft.subview == "vas" or (not draft.rj_code and not draft.vas))
            else ()
        )
        try:
            await self._send_or_edit_preview(
                uid,
                draft,
                text=text,
                buttons=_build_preview_buttons(draft, styled=True, known_vas=known_vas),
                preview_photo=preview_photo,
                need_media=need_media,
            )
        except errors.RPCError as exc:
            logger.warning("Styled preview buttons rejected by Telegram (retrying plain) uid=%s: %s", uid, exc)
            await self._send_or_edit_preview(
                uid,
                draft,
                text=text,
                buttons=_build_preview_buttons(draft, styled=False, known_vas=known_vas),
                preview_photo=preview_photo,
                need_media=need_media,
            )
        finally:
            await self._persist_user_state(uid)


    async def _handle_callback(self, event: events.CallbackQuery.Event, uid: int) -> None:
        data = (event.data or b"").decode("utf-8", errors="ignore")
        async with self._get_user_lock(uid):
            if data == "curator:batch_pub":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                await self._run_batch_publish_flow(event, uid, batch_q, from_callback=True)
                return

            if data == "curator:batch_refresh":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.force_repost_preview = True
                await event.answer("正在置底刷新队列...")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_clear":
                self._cancel_refresh_task(uid)
                old_q = self._archive_batches.pop(uid, None)
                await self._delete_persisted_state(uid)
                if old_q is not None:
                    await self._cleanup_batch_prompt_msg(uid, old_q)
                await event.answer("已清空批量队列")
                try:
                    await event.edit("[已清空] 批量归档队列已清除，请继续发送作品。", buttons=None)
                except Exception:
                    pass
                return

            if data.startswith("curator:batch_view:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.subview = data.split(":", 2)[2]
                await event.answer()
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:batch_ask:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                field_name = data.split(":", 2)[2]
                await event.answer()
                await self._prompt_for_batch_field(event, uid, batch_q, field_name)
                return

            if data == "curator:batch_cancel_input":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.awaiting_input = None
                batch_q.awaiting_title = False
                batch_q.subview = "main"
                batch_q.status_note = "已取消输入，队列内容已保留"
                await self._cleanup_batch_prompt_msg(uid, batch_q)
                await event.answer("已取消输入")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_merge":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                if len(batch_q.items) < 2 and batch_q.total_media_tracks_count() < 2:
                    await event.answer("至少需要 2 段媒体才可合并建子文件夹", alert=True)
                    return
                batch_q.merge_user_override = True
                batch_q.merge_as_single_work = True
                batch_q.awaiting_input = None
                batch_q.awaiting_title = False
                batch_q.status_note = "已合并为同一作品（将在声优下建立子文件夹），可点击「改子文件夹名」调整标题"
                await event.answer("已设为合并建子文件夹")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_rename":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.awaiting_input = "title"
                batch_q.awaiting_title = True
                batch_q.awaiting_input_at = time.monotonic()
                batch_q.status_note = "请直接发送新的子文件夹名称（发送 /cancel 取消）"
                await event.answer("请直接发送新的子文件夹名称")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_dir_auto":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.dir_mode = "auto"
                batch_q.dir_folder_name = ""
                if len(batch_q.items) == 1:
                    batch_q.items[0].dir_mode = "auto"
                    batch_q.items[0].dir_folder_name = ""
                batch_q.status_note = "目录层级已设为：默认自动"
                await event.answer("目录层级：默认自动")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_dir_flat":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.dir_mode = "flat"
                batch_q.dir_folder_name = ""
                if len(batch_q.items) == 1:
                    batch_q.items[0].dir_mode = "flat"
                    batch_q.items[0].dir_folder_name = ""
                batch_q.status_note = "目录层级已设为：直接平铺在声优目录（不建子文件夹）"
                await event.answer("已设为声优下平铺")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_dir_subfolder":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.dir_mode = "subfolder"
                if len(batch_q.items) == 1:
                    batch_q.items[0].dir_mode = "subfolder"
                await event.answer()
                await self._prompt_for_batch_field(event, uid, batch_q, "dir_folder")
                return

            if data == "curator:batch_dir_use_title":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.awaiting_input = None
                batch_q.awaiting_title = False
                batch_q.dir_mode = "subfolder"
                batch_q.dir_folder_name = ""
                if len(batch_q.items) == 1:
                    batch_q.items[0].dir_mode = "subfolder"
                    batch_q.items[0].dir_folder_name = ""
                batch_q.status_note = f"已设放入子文件夹（沿用标题：{batch_q.resolved_merged_title()}）"
                await self._cleanup_batch_prompt_msg(uid, batch_q)
                await event.answer("已设为放入子文件夹")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_dir_use_va":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                va_name = batch_q.resolved_merged_va()
                batch_q.awaiting_input = None
                batch_q.awaiting_title = False
                batch_q.dir_mode = "subfolder"
                if va_name and va_name != "未分组":
                    batch_q.dir_folder_name = va_name
                    if len(batch_q.items) == 1:
                        batch_q.items[0].dir_mode = "subfolder"
                        batch_q.items[0].dir_folder_name = va_name
                    batch_q.status_note = f"已设强制子文件夹：{va_name}"
                await self._cleanup_batch_prompt_msg(uid, batch_q)
                await event.answer("已设声优同名子文件夹")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_item_dir_auto":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None or batch_q.editing_item_idx is None or not (0 <= batch_q.editing_item_idx < len(batch_q.items)):
                    await event.answer()
                    return
                it = batch_q.items[batch_q.editing_item_idx]
                it.dir_mode = "auto"
                it.dir_folder_name = ""
                batch_q.status_note = "条目目录层级：默认自动"
                await event.answer("条目目录：默认自动")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_item_dir_flat":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None or batch_q.editing_item_idx is None or not (0 <= batch_q.editing_item_idx < len(batch_q.items)):
                    await event.answer()
                    return
                it = batch_q.items[batch_q.editing_item_idx]
                it.dir_mode = "flat"
                it.dir_folder_name = ""
                batch_q.status_note = "条目目录已设为：声优下平铺"
                await event.answer("已设为声优下平铺")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_item_dir_subfolder":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None or batch_q.editing_item_idx is None or not (0 <= batch_q.editing_item_idx < len(batch_q.items)):
                    await event.answer()
                    return
                batch_q.items[batch_q.editing_item_idx].dir_mode = "subfolder"
                await event.answer()
                await self._prompt_for_batch_field(event, uid, batch_q, "item_dir_folder")
                return

            if data == "curator:batch_item_dir_use_title":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None or batch_q.editing_item_idx is None or not (0 <= batch_q.editing_item_idx < len(batch_q.items)):
                    await event.answer()
                    return
                it = batch_q.items[batch_q.editing_item_idx]
                batch_q.awaiting_input = None
                it.dir_mode = "subfolder"
                it.dir_folder_name = ""
                batch_q.status_note = f"条目已设放入子文件夹（沿用标题：{it.display_title}）"
                await self._cleanup_batch_prompt_msg(uid, batch_q)
                await event.answer("已设为放入子文件夹")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_item_dir_use_va":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None or batch_q.editing_item_idx is None or not (0 <= batch_q.editing_item_idx < len(batch_q.items)):
                    await event.answer()
                    return
                it = batch_q.items[batch_q.editing_item_idx]
                va_name = it.active_vas()[0] if it.active_vas() else ""
                batch_q.awaiting_input = None
                it.dir_mode = "subfolder"
                if va_name:
                    it.dir_folder_name = va_name
                    batch_q.status_note = f"条目已设强制子文件夹：{va_name}"
                await self._cleanup_batch_prompt_msg(uid, batch_q)
                await event.answer("已设声优同名子文件夹")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_unpack":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.merge_user_override = False
                batch_q.merge_as_single_work = False
                batch_q.awaiting_input = None
                batch_q.awaiting_title = False
                unpacked = self._unpack_bundled_items(batch_q)
                batch_q.status_note = (
                    f"已拆分为 {unpacked} 条独立单曲，将直接平铺在对应声优文件夹下"
                    if unpacked
                    else "已切回平铺单曲模式"
                )
                await event.answer("已拆为平铺单曲")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:batch_pick_va:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                parts = data.split(":")
                if len(parts) != 4:
                    await event.answer()
                    return
                try:
                    item_idx = int(parts[2])
                    cand_idx = int(parts[3])
                except ValueError:
                    await event.answer()
                    return
                if not (0 <= item_idx < len(batch_q.items)):
                    await event.answer()
                    return
                src_item = batch_q.items[item_idx]
                if not (0 <= cand_idx < len(src_item.suggested_vas)):
                    await event.answer()
                    return
                picked = normalize_entity_name(src_item.suggested_vas[cand_idx])
                if not picked:
                    await event.answer()
                    return
                self._batch_assign_candidate_va(batch_q, src_item, picked)
                await event.answer(f"已设为声优: #{picked}")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:batch_set_va_choice:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                try:
                    idx = int(data.split(":", 2)[2])
                except ValueError:
                    await event.answer()
                    return
                if not (0 <= idx < len(batch_q._va_choice_cache)):
                    await event.answer()
                    return
                picked = normalize_entity_name(batch_q._va_choice_cache[idx])
                if not picked:
                    await event.answer()
                    return
                picked_low = picked.lower()
                for it in batch_q.items:
                    if (it.va_name or "未分组") == "未分组":
                        it.va_name = picked
                    elif picked_low not in {v.lower() for v in it.active_vas()}:
                        it.extra_vas.append(picked)
                    it.tags = [t for t in it.tags if normalize_entity_name(t).lower() != picked_low]
                    it.suggested_vas = [
                        s for s in it.suggested_vas if normalize_entity_name(s).lower() != picked_low
                    ]
                batch_q.status_note = f"已为本批作品添加声优 #{picked}"
                await event.answer(f"已添加声优: #{picked}")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:batch_rm_va:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                try:
                    idx = int(data.split(":", 2)[2])
                except ValueError:
                    await event.answer()
                    return
                active = batch_q._va_active_cache or batch_q.resolved_merged_vas()
                if 0 <= idx < len(active):
                    removed = active[idx]
                    self._batch_remove_vas(batch_q, removed, exact_only=True)
                    await event.answer(f"已移除声优: {removed}")
                    await self._refresh_batch_preview_message(uid, batch_q)
                else:
                    await event.answer()
                return

            if data == "curator:batch_va_reset":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                for v in batch_q.resolved_merged_vas():
                    clean_v = normalize_entity_name(v).lower()
                    if clean_v:
                        batch_q.excluded_vas.add(clean_v)
                for it in batch_q.items:
                    it.va_name = "未分组"
                    it.extra_vas.clear()
                batch_q.status_note = "已将所有条目声优清空为「未分组」"
                await event.answer("已清空声优")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:batch_adopt_tag:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                try:
                    idx = int(data.split(":", 2)[2])
                except ValueError:
                    await event.answer()
                    return
                cands = batch_q.candidate_tags()
                if 0 <= idx < len(cands):
                    picked = cands[idx]
                    self._batch_add_tags(batch_q, picked, replace=False)
                    await event.answer(f"已启用标签: #{picked}")
                    await self._refresh_batch_preview_message(uid, batch_q)
                else:
                    await event.answer()
                return

            if data.startswith("curator:batch_rm_mtag:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                try:
                    idx = int(data.split(":", 2)[2])
                except ValueError:
                    await event.answer()
                    return
                active = batch_q.resolved_active_tags()
                if 0 <= idx < len(active):
                    removed = active[idx]
                    self._batch_remove_tags(batch_q, removed)
                    await event.answer(f"已移除标签: {removed}")
                    await self._refresh_batch_preview_message(uid, batch_q)
                else:
                    await event.answer()
                return

            if data == "curator:batch_clear_tags":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.manual_tags.clear()
                for it in batch_q.items:
                    it.manual_tags.clear()
                batch_q.status_note = "已清空发往频道的标签"
                await event.answer("已清空启用标签")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:batch_va:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                parts = data.split(":")
                if len(parts) != 4:
                    await event.answer()
                    return
                try:
                    item_idx = int(parts[2])
                    tag_idx = int(parts[3])
                except ValueError:
                    await event.answer()
                    return
                if not (0 <= item_idx < len(batch_q.items)):
                    await event.answer()
                    return
                src_item = batch_q.items[item_idx]
                if not (0 <= tag_idx < len(src_item.tags)):
                    await event.answer()
                    return
                picked = normalize_entity_name(src_item.tags[tag_idx])
                if not picked:
                    await event.answer()
                    return
                self._batch_assign_candidate_va(batch_q, src_item, picked)
                await event.answer(f"已设为声优: #{picked}")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_split":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.merge_user_override = False
                batch_q.merge_as_single_work = False
                batch_q.awaiting_input = None
                batch_q.awaiting_title = False
                self._unpack_bundled_items(batch_q)
                batch_q.status_note = "已拆为平铺单曲模式（直接平铺在声优文件夹下，不建子文件夹）"
                await event.answer("已拆为平铺单曲")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:batch_item:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                try:
                    idx = int(data.split(":", 2)[2])
                except ValueError:
                    await event.answer()
                    return
                if not (0 <= idx < len(batch_q.items)):
                    await event.answer("该条目已不存在", alert=True)
                    return
                batch_q.editing_item_idx = idx
                batch_q.subview = "item_edit"
                await event.answer()
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:batch_items_page:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                try:
                    batch_q.item_page = max(0, int(data.split(":", 2)[2]))
                except ValueError:
                    await event.answer()
                    return
                batch_q.subview = "items"
                await event.answer()
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:batch_item_rm:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                try:
                    idx = int(data.split(":", 2)[2])
                except ValueError:
                    await event.answer()
                    return
                if not (0 <= idx < len(batch_q.items)):
                    await event.answer()
                    return
                removed_item = batch_q.items.pop(idx)
                if not batch_q.items:
                    self._cancel_refresh_task(uid)
                    self._archive_batches.pop(uid, None)
                    await self._cleanup_batch_prompt_msg(uid, batch_q)
                    await event.answer("已移除最后一条，队列已清空")
                    try:
                        await event.edit(f"[已清空] 已移除「{removed_item.display_title}」，批量队列已无剩余作品。", buttons=None)
                    except Exception:
                        pass
                    return
                batch_q.editing_item_idx = None
                batch_q.subview = "items" if len(batch_q.items) > 1 else "main"
                batch_q.status_note = f"已从队列移除：{removed_item.display_title}"
                await event.answer(f"已移除: {removed_item.display_title[:16]}")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_drop_dups":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                kept = [it for it in batch_q.items if it.duplicate_work_id is None]
                dropped_cnt = len(batch_q.items) - len(kept)
                if dropped_cnt <= 0:
                    await event.answer("当前队列没有检测到重复条目")
                    return
                if not kept:
                    self._cancel_refresh_task(uid)
                    self._archive_batches.pop(uid, None)
                    await self._cleanup_batch_prompt_msg(uid, batch_q)
                    await event.answer(f"已剔除全部 {dropped_cnt} 项重复条目")
                    try:
                        await event.edit(f"[已清空] 已剔除 {dropped_cnt} 项库内重复条目，队列已无剩余新作品。", buttons=None)
                    except Exception:
                        pass
                    return
                batch_q.items = kept
                batch_q.editing_item_idx = None
                if batch_q.subview == "item_edit":
                    batch_q.subview = "items"
                self._reevaluate_batch_merge_flag(batch_q)
                batch_q.status_note = f"已剔除 {dropped_cnt} 项疑似重复条目，保留 {len(kept)} 项新作品"
                await event.answer(f"已剔除 {dropped_cnt} 项重复")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_toggle_audio_pack":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                batch_q.pack_same_va_audios = not batch_q.pack_same_va_audios
                state_desc = "已开启同声优纯音频 10 首合并相册" if batch_q.pack_same_va_audios else "已关闭合并相册，改为逐首独立发送"
                batch_q.status_note = state_desc
                await event.answer(state_desc)
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:batch_quick_va:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                try:
                    idx = int(data.split(":", 2)[2])
                except ValueError:
                    await event.answer()
                    return
                if not (0 <= idx < len(batch_q._quick_va_cache)):
                    await event.answer()
                    return
                picked = normalize_entity_name(batch_q._quick_va_cache[idx])
                if not picked:
                    await event.answer()
                    return
                picked_low = picked.lower()
                updated = 0
                for it in batch_q.items:
                    if (it.va_name or "未分组") == "未分组":
                        it.va_name = picked
                        it.tags = [t for t in it.tags if normalize_entity_name(t).lower() != picked_low]
                        it.suggested_vas = [
                            s for s in it.suggested_vas if normalize_entity_name(s).lower() != picked_low
                        ]
                        updated += 1
                batch_q.status_note = f"已将 {updated} 部未分组作品声优设为 #{picked}"
                await event.answer(f"已设为声优: #{picked}")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:batch_item_pick_va:"):
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                parts = data.split(":")
                if len(parts) != 4:
                    await event.answer()
                    return
                try:
                    item_idx = int(parts[2])
                    choice_idx = int(parts[3])
                except ValueError:
                    await event.answer()
                    return
                if not (0 <= item_idx < len(batch_q.items)) or not (0 <= choice_idx < len(batch_q._item_va_choice_cache)):
                    await event.answer()
                    return
                picked = normalize_entity_name(batch_q._item_va_choice_cache[choice_idx])
                if not picked:
                    await event.answer()
                    return
                target_item = batch_q.items[item_idx]
                target_item.va_name = picked
                target_item.extra_vas.clear()
                picked_low = picked.lower()
                target_item.tags = [t for t in target_item.tags if normalize_entity_name(t).lower() != picked_low]
                target_item.suggested_vas = [
                    s for s in target_item.suggested_vas if normalize_entity_name(s).lower() != picked_low
                ]
                batch_q.editing_item_idx = item_idx
                batch_q.subview = "item_edit"
                batch_q.status_note = f"已将第 {item_idx + 1} 部作品声优设为 #{picked}"
                await event.answer(f"已设为声优: #{picked}")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data == "curator:batch_to_draft":
                batch_q = self._archive_batches.get(uid)
                if batch_q is None:
                    await event.answer("当前没有待发布的声优批量队列", alert=True)
                    return
                if len(batch_q.items) >= 2:
                    await event.answer(
                        "队列中有多部独立作品，为防混入同一消息已禁用全局转草稿；请点「条目微调」单独修改。",
                        alert=True,
                    )
                    return
                await self._convert_batch_to_draft(uid, batch_q)
                await event.answer("已转入完整作品草稿")
                return

            if data == "curator:open_preview":
                if uid in self._archive_batches:
                    batch_q = self._archive_batches[uid]
                    batch_q.force_repost_preview = True
                    await event.answer("正在置底刷新队列...")
                    await self._refresh_batch_preview_message(uid, batch_q)
                    return
                draft = self._drafts.get(uid)
                if draft is None:
                    await event.answer("当前没有待发布草稿，请直接发送作品图文。", alert=True)
                    return
                draft.subview = "main"
                draft.force_repost_preview = True
                await event.answer("正在置底刷新预览...")
                await self._refresh_preview_message(uid, draft)
                return

            if data == "curator:clear_from_start":
                self._cancel_refresh_task(uid)
                old_draft = self._drafts.pop(uid, None)
                await self._delete_persisted_state(uid)
                if old_draft is not None:
                    await self._cleanup_prompt_msg(uid, old_draft)
                    if old_draft.preview_msg_id is not None and self._client is not None:
                        try:
                            await self._client.delete_messages(uid, [old_draft.preview_msg_id])
                        except Exception:
                            pass
                await event.answer("已清空草稿")
                try:
                    await event.edit(render_start_html(has_draft=False), buttons=None, parse_mode="html", link_preview=False)
                except Exception:
                    pass
                return

            draft = self._drafts.get(uid)
            if draft is None:
                await event.answer("当前没有待发布草稿，请重新发送作品。", alert=True)
                return

            if data == "curator:cancel_input":
                draft.awaiting_input = None
                draft.subview = "main"
                draft.status_note = "已取消输入，草稿内容已保留"
                await self._cleanup_prompt_msg(uid, draft)
                await event.answer("已取消输入")
                await self._refresh_preview_message(uid, draft)
                return

            if data.startswith("curator:restore:"):
                target_field = data.split(":", 2)[2]
                draft.awaiting_input = None
                if target_field == "title" and draft.dlsite_title:
                    draft.use_dlsite_title = True
                    draft.manual_title = False
                    draft.status_note = "已还原为 DLsite 官方标题"
                elif target_field == "circle" and draft.dlsite_circle:
                    draft.circle_name = draft.dlsite_circle
                    draft.manual_circle = False
                    draft.status_note = "已还原为 DLsite 官方社团"
                await self._cleanup_prompt_msg(uid, draft)
                await event.answer("已还原官方字段")
                await self._refresh_preview_message(uid, draft)
                return

            if data == "curator:restore_tags":
                restored_cnt = len(draft.excluded_tags)
                draft.excluded_tags.clear()
                draft.status_note = f"已恢复 {restored_cnt} 个屏蔽标签" if restored_cnt else ""
                await event.answer("已恢复屏蔽标签")
                await self._refresh_preview_message(uid, draft)
                return

            if data == "curator:clear":
                self._cancel_refresh_task(uid)
                await self._cleanup_prompt_msg(uid, draft)
                self._drafts.pop(uid, None)
                await self._delete_persisted_state(uid)
                await event.answer("已清空草稿")
                try:
                    await event.edit("[已清空] 草稿已清除，请转发下一部作品。", buttons=None)
                except Exception:
                    pass
                return

            if data.startswith("curator:view:"):
                draft.subview = data.split(":", 2)[2]
                await event.answer()
                await self._refresh_preview_message(uid, draft)
                return

            if data.startswith("curator:ask:"):
                field_name = data.split(":", 2)[2]
                await event.answer()
                await self._prompt_for_field(event, uid, draft, field_name)
                return

            if data == "curator:clear_photos":
                draft.photos.clear()
                draft.photo_group_ids.clear()
                if draft.dlsite_cover_url and draft.dlsite_cover_bytes is None:
                    draft.dlsite_cover_bytes = await self.dlsite_client.download_cover(draft.dlsite_cover_url)
                draft.status_note = "已清空自传封面图" + ("，改用 DLsite 官方封面" if draft.dlsite_cover_bytes else "")
                await event.answer("已清空自传封面")
                await self._refresh_preview_message(uid, draft)
                return

            if data == "curator:dir_auto":
                draft.dir_mode = "auto"
                draft.dir_folder_name = ""
                draft.status_note = "目录层级已设为：默认自动"
                await event.answer("目录层级：默认自动")
                await self._refresh_preview_message(uid, draft)
                return

            if data == "curator:dir_flat":
                draft.dir_mode = "flat"
                draft.dir_folder_name = ""
                draft.status_note = "目录层级已设为：直接平铺在声优目录（不建子文件夹）"
                await event.answer("已设为声优下平铺")
                await self._refresh_preview_message(uid, draft)
                return

            if data == "curator:dir_subfolder":
                draft.dir_mode = "subfolder"
                await event.answer()
                await self._prompt_for_field(event, uid, draft, "dir_folder")
                return

            if data == "curator:dir_use_title":
                draft.awaiting_input = None
                draft.dir_mode = "subfolder"
                draft.dir_folder_name = ""
                draft.status_note = f"已设放入子文件夹（沿用标题：{draft.effective_title()}）"
                await self._cleanup_prompt_msg(uid, draft)
                await event.answer("已设为放入子文件夹")
                await self._refresh_preview_message(uid, draft)
                return

            if data == "curator:dir_use_va":
                draft.awaiting_input = None
                draft.dir_mode = "subfolder"
                if draft.vas:
                    draft.dir_folder_name = draft.vas[0]
                    draft.status_note = f"已设强制子文件夹：{draft.vas[0]}"
                await self._cleanup_prompt_msg(uid, draft)
                await event.answer("已设声优同名子文件夹")
                await self._refresh_preview_message(uid, draft)
                return

            if data == "curator:draft_unpack":
                playable_cnt = sum(1 for t in draft.tracks if t.media_kind in ("audio", "video"))
                if playable_cnt < 2:
                    await event.answer("至少需要 2 段媒体才可拆分", alert=True)
                    return
                batch_q = await self._promote_draft_to_archive_batch(uid, draft)
                batch_q.merge_user_override = False
                batch_q.merge_as_single_work = False
                unpacked = self._unpack_bundled_items(batch_q)
                batch_q.status_note = (
                    f"已拆分为 {unpacked} 条独立单曲，将直接平铺在对应声优文件夹下"
                    if unpacked
                    else "已切回平铺单曲模式"
                )
                await event.answer("已拆为平铺单曲")
                await self._refresh_batch_preview_message(uid, batch_q)
                return

            if data.startswith("curator:set_va_tag:"):
                idx = int(data.split(":", 2)[2])
                tags = draft.merged_tags()
                if 0 <= idx < len(tags):
                    picked = tags[idx]
                    self._add_vas(draft, picked)
                    draft.status_note = f"已将声优设为 #{picked}"
                    await event.answer(f"已设为声优: #{picked}")
                    await self._refresh_preview_message(uid, draft)
                else:
                    await event.answer()
                return

            if data.startswith("curator:rm_tag:"):
                idx = int(data.split(":", 2)[2])
                tags = draft.merged_tags()
                if 0 <= idx < len(tags):
                    removed = tags[idx]
                    draft.excluded_tags.add(removed.lower())
                    await event.answer(f"已移除标签: {removed}")
                    await self._refresh_preview_message(uid, draft)
                else:
                    await event.answer()
                return

            if data.startswith("curator:rm_va:"):
                idx = int(data.split(":", 2)[2])
                if 0 <= idx < len(draft.vas):
                    removed = draft.vas[idx]
                    self._remove_vas(draft, removed, exact_only=True)
                    await event.answer(f"已移除声优: {removed}")
                    await self._refresh_preview_message(uid, draft)
                else:
                    await event.answer()
                return

            if data == "curator:clear_vas":
                draft.vas.clear()
                draft.status_note = "已清空当前声优列表"
                await event.answer("已清空声优")
                await self._refresh_preview_message(uid, draft)
                return

            if data.startswith("curator:draft_pick_va:"):
                try:
                    idx = int(data.split(":", 2)[2])
                except ValueError:
                    await event.answer()
                    return
                if not (0 <= idx < len(draft.va_choice_cache)):
                    await event.answer()
                    return
                clean_pick = normalize_entity_name(draft.va_choice_cache[idx])
                if not clean_pick:
                    await event.answer()
                    return
                if clean_pick.lower() not in {normalize_entity_name(v).lower() for v in draft.vas}:
                    draft.vas.append(clean_pick)
                draft.status_note = f"已添加声优 #{clean_pick}"
                await event.answer(f"已添加声优: #{clean_pick}")
                await self._refresh_preview_message(uid, draft)
                return

            if data == "curator:toggle_title":
                draft.use_dlsite_title = not draft.use_dlsite_title
                await event.answer("已切换标题来源")
                await self._refresh_preview_message(uid, draft)
                return

            if data == "curator:toggle_sort":
                draft.sort_by_name = not draft.sort_by_name
                await event.answer("已切换音轨排序方式")
                await self._refresh_preview_message(uid, draft)
                return

            if data == "curator:refetch":
                if not draft.rj_code:
                    await event.answer("当前草稿没有 RJ/BJ/VJ 编号", alert=True)
                    return
                await event.answer("正在重查 DLsite...")
                self._reset_dlsite_fields(draft, clear_auto_metadata=False)
                await self._enrich_draft_from_dlsite(draft, force=True)
                draft.status_note = f"已重新拉取 {draft.rj_code} 的 DLsite 元数据"
                await self._refresh_preview_message(uid, draft)
                return

            if data in ("curator:pub", "curator:dup_replace", "curator:dup_keep"):
                await self._run_publish_flow(event, uid, draft, mode=data, from_callback=True)

