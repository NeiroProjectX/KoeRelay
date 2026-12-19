"""投稿 Bot 频道发布、相册合并/回滚、防限流发送与热备份 Mixin。"""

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

class CuratorPublisherMixin:
    async def send_hot_backup_to(self, uid: int) -> dict[str, Any]:
        if self._client is None or (hasattr(self._client, "is_connected") and not self._client.is_connected()):
            raise RuntimeError("Curator bot is not connected")
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            db_snap = tmp_root / "koerelay.db"
            await self.repo.create_hot_backup(db_snap)

            redacted_cfg = self._build_redacted_config_dict()
            cfg_snap = tmp_root / "config.redacted.json"
            cfg_snap.write_text(
                json.dumps(redacted_cfg, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )

            zip_path = tmp_root / f"koerelay_backup_{ts}.zip"
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(db_snap, arcname="koerelay.db")
                zf.write(cfg_snap, arcname="config.redacted.json")

            backup_pw = (self.cfg.backup_password or "").strip()
            send_path = zip_path
            encrypted = False
            if backup_pw:
                plain_zip = zip_path.read_bytes()
                salt = secrets.token_bytes(16)
                nonce = secrets.token_bytes(16)
                key_mat = hashlib.pbkdf2_hmac("sha256", backup_pw.encode("utf-8"), salt, 120_000, dklen=64)
                enc_key, mac_key = key_mat[:32], key_mat[32:]
                aes = pyaes.AESModeOfOperationCTR(enc_key, pyaes.Counter(int.from_bytes(nonce, "big")))
                ciphertext = aes.encrypt(plain_zip)
                header = b"KRBK1" + salt + nonce
                mac = hmac.new(mac_key, header + ciphertext, hashlib.sha256).digest()
                enc_path = tmp_root / f"koerelay_backup_{ts}.krbak"
                enc_path.write_bytes(header + ciphertext + mac)
                send_path = enc_path
                encrypted = True

            counts = await self.repo.get_admin_counts()
            aliases = await self.repo.list_va_aliases()
            size_kb = max(1, send_path.stat().st_size // 1024)
            enc_hint = (
                "已用 AES-256-CTR+HMAC 加密（可用 scripts/decrypt_backup.py 解密）"
                if encrypted
                else "已脱敏配置凭据；数据库明文打包，建议配置 curator.backup_password"
            )
            caption = (
                "<b>[KoeRelay 数据库热备份]</b>\n"
                f"<blockquote><b>时间(UTC)</b>　{ts}\n"
                f"<b>作品总数</b>　{counts.get('works_count', 0)} 部（媒体 {counts.get('tracks_count', 0)} 轨）\n"
                f"<b>声优别名</b>　{len(aliases)} 条规则\n"
                f"<b>压缩包体积</b>　{size_kb} KB（{enc_hint}）</blockquote>"
            )
            await self._send_with_flood_guard(
                self._client.send_file,
                uid,
                file=str(send_path),
                caption=caption,
                parse_mode="html",
            )
            return {
                "sent": True,
                "encrypted": encrypted,
                "size_kb": size_kb,
                "works_count": int(counts.get("works_count", 0)),
                "tracks_count": int(counts.get("tracks_count", 0)),
                "aliases_count": len(aliases),
            }


    async def _run_backup_command(self, event: events.NewMessage.Event, uid: int) -> None:
        if self._client is None:
            return
        status_msg = await event.reply("正在生成数据库热备份与脱敏配置，请稍候...")
        try:
            await self.send_hot_backup_to(uid)
            if status_msg is not None and hasattr(status_msg, "delete"):
                try:
                    await status_msg.delete()
                except Exception:
                    pass
        except Exception as exc:
            logger.exception("Hot backup command failed uid=%s: %s", uid, exc)
            err_txt = f"[备份失败] {exc}"
            if status_msg is not None and hasattr(status_msg, "edit"):
                try:
                    await status_msg.edit(err_txt)
                    return
                except Exception:
                    pass
            await event.reply(err_txt)


    def _build_redacted_config_dict(self) -> dict[str, Any]:
        if self._app_config is not None:
            raw = self._app_config.model_dump()
        else:
            raw = {
                "telegram": self.tg_cfg.model_dump(),
                "parser": self.parser_cfg.model_dump(),
                "curator": self.cfg.model_dump(),
            }
        server = raw.get("server")
        if isinstance(server, dict) and server.get("jwt_secret"):
            server["jwt_secret"] = "***REDACTED***"
        users = raw.get("users")
        if isinstance(users, list):
            for u in users:
                if isinstance(u, dict) and "password" in u:
                    u["password"] = "***REDACTED***"
        tg = raw.get("telegram")
        if isinstance(tg, dict):
            if tg.get("api_hash"):
                tg["api_hash"] = "***REDACTED***"
            tokens = tg.get("bot_tokens")
            if isinstance(tokens, list):
                tg["bot_tokens"] = [f"***REDACTED_BOT_{i + 1}***" for i, _ in enumerate(tokens)]
        cur = raw.get("curator")
        if isinstance(cur, dict):
            if cur.get("bot_token"):
                cur["bot_token"] = "***REDACTED***"
            if cur.get("backup_password"):
                cur["backup_password"] = "***REDACTED***"
        meta = raw.get("metadata")
        if isinstance(meta, dict) and meta.get("dlsite_proxy"):
            meta["dlsite_proxy"] = re.sub(r"://[^/@]+@", "://***:***@", str(meta["dlsite_proxy"]))
        return raw


    async def _execute_publish_from_command(self, event: events.NewMessage.Event, uid: int, draft: CuratorDraft) -> None:
        await self._run_publish_flow(event, uid, draft, mode="curator:pub", from_callback=False)


    async def _run_publish_flow(
        self,
        event: Any,
        uid: int,
        draft: CuratorDraft,
        *,
        mode: str,
        from_callback: bool,
    ) -> None:
        async def _notify(msg_text: str, *, alert: bool = False) -> None:
            if from_callback:
                await event.answer(msg_text, alert=alert)
            elif alert or msg_text:
                await event.reply(msg_text)

        if draft.publishing:
            await _notify("正在发布中，请勿重复操作", alert=True)
            return
        ordered = draft.ordered_tracks()
        if not any(t.media_kind in ("audio", "video") for t in ordered):
            await _notify("请先发送至少一条音频或视频文件后再发布", alert=True)
            return
        if self._channel_entity is None:
            await _notify("目标频道未配置或当前投稿 Bot 不是频道管理员", alert=True)
            return

        if draft.rj_code and mode == "curator:pub":
            draft.duplicate_work = await self.repo.find_work_by_rj(draft.rj_code)
            if draft.duplicate_work is not None:
                draft.subview = "dup_confirm"
                draft.force_repost_preview = not from_callback
                await _notify("检测到重复作品，请在预览按钮中选择处理方式")
                await self._refresh_preview_message(uid, draft)
                return

        draft.publishing = True
        sent_ids: list[int] = []
        dup_target = draft.duplicate_work if mode == "curator:dup_replace" else None
        try:
            await _notify(
                "正在发布新版并替换旧贴..."
                if dup_target is not None
                else "正在直发到私人频道..."
            )
            await self._publish_draft_to_channel(draft, sent_ids_out=sent_ids)
        except Exception as exc:
            draft.publishing = False
            rolled_back = await self._rollback_sent_messages(sent_ids)
            logger.exception("Failed publishing curator draft uid=%s (rolled_back=%s): %s", uid, rolled_back, exc)
            rb_note = "\n已自动清理本轮已发出的半成品消息。" if rolled_back else ("\n注意：部分已发消息自动撤回失败，请手动检查频道。" if sent_ids else "")
            await event.reply(f"[发布失败] {exc}\n请确认该投稿 Bot 已在频道拥有“发布消息”管理员权限。{rb_note}")
            return

        if dup_target is not None:
            try:
                await self._delete_duplicate_from_channel(dup_target)
            except Exception as exc:
                logger.warning("New post published but failed deleting old duplicate %s: %s", dup_target.get("id"), exc)

        total_tracks = len(ordered)
        title_done = draft.effective_title()
        self._cancel_refresh_task(uid)
        await self._cleanup_prompt_msg(uid, draft)
        self._drafts.pop(uid, None)
        await self._delete_persisted_state(uid)
        self._known_vas_fetched_at = 0.0
        summary = f"[已发布到频道]\n作品: {title_done}\n媒体数量: {total_tracks} 条\nKoeRelay 正在自动同步入库。"
        if from_callback:
            try:
                await event.edit(summary, buttons=None)
                return
            except Exception:
                pass
        elif draft.preview_msg_id is not None and self._client is not None:
            try:
                await self._client.delete_messages(uid, [draft.preview_msg_id])
            except Exception:
                pass
        await event.reply(summary)


    async def _delete_duplicate_from_channel(self, dup_work: dict[str, Any]) -> None:
        chat_id = int(dup_work.get("chat_id") or 0)
        msg_ids = [int(mid) for mid in (dup_work.get("msg_ids") or []) if mid]
        if not chat_id or not msg_ids:
            return
        if self.delete_work_messages is not None:
            await self.delete_work_messages(chat_id, msg_ids)
        elif self._client is not None and self._channel_entity is not None:
            await self._client.delete_messages(self._channel_entity, msg_ids)


    @staticmethod
    def _extract_sent_msg_ids(sent_obj: Any) -> list[int]:
        if sent_obj is None:
            return []
        seq = sent_obj if isinstance(sent_obj, (list, tuple)) else [sent_obj]
        ids: list[int] = []
        for item in seq:
            mid = getattr(item, "id", None)
            if mid is not None:
                ids.append(int(mid))
        return ids


    def _resolve_channel_chat_id(self) -> int:
        cfg_id = getattr(self.tg_cfg.channel, "chat_id", None)
        if cfg_id:
            return int(cfg_id)
        if isinstance(self._channel_entity, int):
            return int(self._channel_entity)
        return int(utils.get_peer_id(self._channel_entity))


    async def _record_dir_hints_if_needed(
        self,
        sent_ids: list[int],
        *,
        dir_mode: str,
        dir_folder_name: str,
    ) -> None:
        if dir_mode not in ("flat", "subfolder") or not sent_ids:
            return
        await self.repo.save_dir_hints(
            self._resolve_channel_chat_id(),
            sent_ids,
            dir_mode=dir_mode,
            dir_folder_name=dir_folder_name,
        )


    async def _send_album_or_fallback(
        self,
        files: list[Any],
        captions: Optional[list[str]] = None,
        *,
        parse_mode: Optional[str] = None,
        sent_ids_out: Optional[list[int]] = None,
    ) -> list[int]:
        if not files:
            return []
        assert self._client is not None and self._channel_entity is not None
        cap_list = captions if captions is not None else [""] * len(files)
        if len(files) == 1:
            kwargs: dict[str, Any] = {"file": files[0], "caption": cap_list[0]}
            if parse_mode and cap_list[0]:
                kwargs["parse_mode"] = parse_mode
            sent = await self._send_with_flood_guard(self._client.send_file, self._channel_entity, **kwargs)
            ids = self._extract_sent_msg_ids(sent)
            if sent_ids_out is not None:
                sent_ids_out.extend(ids)
            return ids

        try:
            kwargs = {"file": files, "caption": cap_list}
            if parse_mode and any(cap_list):
                kwargs["parse_mode"] = parse_mode
            sent = await self._send_with_flood_guard(self._client.send_file, self._channel_entity, **kwargs)
            ids = self._extract_sent_msg_ids(sent)
            if sent_ids_out is not None:
                sent_ids_out.extend(ids)
            return ids
        except errors.RPCError as exc:
            logger.warning("Album send rejected by Telegram (%s), falling back to sequential sends", exc)
            sent_ids: list[int] = []
            for idx, (f_item, cap) in enumerate(zip(files, cap_list)):
                if idx > 0:
                    await asyncio.sleep(self.cfg.send_delay_sec)
                single_kw: dict[str, Any] = {"file": f_item, "caption": cap}
                if parse_mode and cap:
                    single_kw["parse_mode"] = parse_mode
                sent = await self._send_with_flood_guard(self._client.send_file, self._channel_entity, **single_kw)
                one_ids = self._extract_sent_msg_ids(sent)
                sent_ids.extend(one_ids)
                if sent_ids_out is not None:
                    sent_ids_out.extend(one_ids)
            return sent_ids


    async def _rollback_sent_messages(self, sent_ids: list[int]) -> bool:
        clean_ids = sorted({int(mid) for mid in sent_ids if int(mid) > 0})
        if not clean_ids or self._client is None or self._channel_entity is None:
            return False
        try:
            await self._client.delete_messages(self._channel_entity, clean_ids)
            return True
        except Exception as exc:
            logger.warning("Failed rolling back channel messages %s: %s", clean_ids, exc)
            return False


    async def _coerce_photos_for_album(
        self,
        photos: list[Any],
        photo_sizes: Optional[list[int]] = None,
    ) -> list[Any]:
        """Convert document-wrapped images (InputMediaDocument) into compressed photo bytes for album merging."""
        if not photos or self._client is None:
            return list(photos)
        max_doc_bytes = 15 * 1024 * 1024
        result: list[Any] = []
        for idx, p in enumerate(photos):
            cls_name = type(p).__name__
            if "Document" in cls_name:
                known_sz = photo_sizes[idx] if (photo_sizes and idx < len(photo_sizes)) else 0
                if known_sz > max_doc_bytes:
                    logger.info("Skipping oversized document image %d bytes (>15MiB) before download", known_sz)
                    result.append(p)
                    continue
                try:
                    raw_bytes = await self._client.download_media(p, bytes)
                    if isinstance(raw_bytes, (bytes, bytearray)) and 0 < len(raw_bytes) <= max_doc_bytes:
                        bio = io.BytesIO(bytes(raw_bytes))
                        bio.name = f"cover_{idx + 1}.jpg"
                        result.append(bio)
                        continue
                except Exception as exc:
                    logger.debug("Failed converting document image for album merge: %s", exc)
            result.append(p)
        return result


    async def _try_publish_compact_non_rj_album(
        self,
        *,
        caption_html: str,
        photos: list[Any],
        videos: list[Any],
        audios: list[Any],
        has_subtitles: bool = False,
        sent_ids_out: Optional[list[int]] = None,
    ) -> Optional[list[int]]:
        """Publish <=10-item non-RJ video (or photo+video) group in a single MediaGroup with caption."""
        if videos and not audios and not has_subtitles and (len(photos) + len(videos)) <= 10:
            ready_photos = (
                await self._coerce_photos_for_album(photos[:10])
                if photos and (len(photos) > 1 or any("Document" in type(p).__name__ for p in photos))
                else list(photos)
            )
            combined = [*ready_photos, *videos]
            return await self._send_album_or_fallback(
                combined,
                [caption_html, *[""] * (len(combined) - 1)],
                parse_mode="html",
                sent_ids_out=sent_ids_out,
            )
        return None


    async def _publish_draft_to_channel(
        self, draft: CuratorDraft, *, sent_ids_out: Optional[list[int]] = None
    ) -> None:
        assert self._client is not None and self._channel_entity is not None
        if not draft.photos and draft.dlsite_cover_bytes is None and draft.dlsite_cover_url:
            try:
                draft.dlsite_cover_bytes = await self.dlsite_client.download_cover(draft.dlsite_cover_url)
            except Exception:
                pass

        caption = render_channel_caption(draft, max_len=1024)
        ordered = draft.ordered_tracks()
        sent_ids: list[int] = sent_ids_out if sent_ids_out is not None else []
        if not draft.rj_code:
            videos_only = [it.raw_media for it in ordered if it.media_kind == "video"]
            audios_only = [it.raw_media for it in ordered if it.media_kind == "audio"]
            has_sub = any(it.media_kind in ("subtitle", "text") for it in ordered)
            compact_ids = await self._try_publish_compact_non_rj_album(
                caption_html=caption,
                photos=list(draft.photos),
                videos=videos_only,
                audios=audios_only,
                has_subtitles=has_sub,
                sent_ids_out=sent_ids,
            )
            if compact_ids is not None:
                await self._record_dir_hints_if_needed(
                    compact_ids, dir_mode=draft.dir_mode, dir_folder_name=draft.dir_folder_name
                )
                if self.on_published is not None:
                    self.on_published()
                return

        if draft.photos:
            photo_batch = draft.photos[:10]
            if len(photo_batch) > 1:
                photo_batch = await self._coerce_photos_for_album(photo_batch, draft.photo_sizes[:10])
            photo_caps = [caption, *[""] * (len(photo_batch) - 1)]
            await self._send_album_or_fallback(
                photo_batch, photo_caps, parse_mode="html", sent_ids_out=sent_ids
            )
        elif draft.dlsite_cover_bytes:
            bio = io.BytesIO(draft.dlsite_cover_bytes)
            bio.name = f"{draft.rj_code or 'cover'}.jpg"
            sent = await self._send_with_flood_guard(
                self._client.send_file,
                self._channel_entity,
                file=bio,
                caption=caption,
                parse_mode="html",
            )
            sent_ids.extend(self._extract_sent_msg_ids(sent))
        else:
            sent = await self._send_with_flood_guard(
                self._client.send_message,
                self._channel_entity,
                caption,
                parse_mode="html",
                link_preview=False,
            )
            sent_ids.extend(self._extract_sent_msg_ids(sent))

        # Group by media_kind (audio, video, subtitle, text) so interleaved .lrc/.txt files don't fragment 10-item audio albums.
        batches: list[tuple[str, list[CuratorMediaItem]]] = []
        for kind in _MEDIA_ALL_KINDS:
            kind_items = [it for it in ordered if it.media_kind == kind]
            for i in range(0, len(kind_items), 10):
                batches.append((kind, kind_items[i : i + 10]))

        seal_batch_idx: Optional[int] = len(batches) - 1 if (draft.rj_code and batches) else None

        for idx, (_, batch) in enumerate(batches):
            await asyncio.sleep(self.cfg.send_delay_sec)
            batch_caps: Optional[list[str]] = None
            if draft.rj_code and idx == seal_batch_idx and batch:
                batch_caps = [""] * len(batch)
                batch_caps[-1] = f"#{draft.rj_code}"
            await self._send_album_or_fallback(
                [it.raw_media for it in batch], captions=batch_caps, sent_ids_out=sent_ids
            )

        if not draft.rj_code:
            await self._record_dir_hints_if_needed(
                sent_ids, dir_mode=draft.dir_mode, dir_folder_name=draft.dir_folder_name
            )
        if self.on_published is not None:
            self.on_published()


    async def _send_with_flood_guard(self, fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        async with self._channel_send_lock:
            min_gap = float(getattr(self.cfg, "send_delay_sec", 0.4) or 0.4)
            for attempt in range(3):
                if self._last_channel_send_at > 0:
                    wait_gap = (self._last_channel_send_at + min_gap) - time.monotonic()
                    if wait_gap > 0:
                        await asyncio.sleep(wait_gap)
                try:
                    res = await fn(*args, **kwargs)
                    self._last_channel_send_at = time.monotonic()
                    return res
                except errors.FloodWaitError as exc:
                    if exc.seconds <= self.tg_cfg.flood_sleep_threshold and attempt < 2:
                        logger.warning("Curator Bot FloodWait %ss, sleeping", exc.seconds)
                        await asyncio.sleep(exc.seconds + 0.5)
                        continue
                    raise


    async def _run_batch_publish_flow(
        self,
        event: Any,
        uid: int,
        queue: ArchiveBatchQueue,
        *,
        from_callback: bool,
    ) -> None:
        async def _notify(msg_text: str, *, alert: bool = False) -> None:
            if from_callback:
                await event.answer(msg_text, alert=alert)
            elif alert or msg_text:
                await event.reply(msg_text)

        if queue.publishing:
            await _notify("正在批量发布中，请勿重复点击", alert=True)
            return
        if not any(it.media_items_count() > 0 for it in queue.items):
            await _notify("当前队列没有可发布的音频或视频（仅收到图片），请先转发媒体文件", alert=True)
            return
        if self._channel_entity is None:
            await _notify("目标频道未配置或当前投稿 Bot 不是频道管理员", alert=True)
            return

        queue.publishing = True
        if queue.merge_as_single_work:
            await _notify("正在合并分段为同一作品发往频道...")
        elif queue.pure_audio_pack_groups():
            await _notify("正在按声优分组发布（同声优纯音频每 10 首打包相册）...")
        else:
            await _notify("正在按声优分组逐条独立发布到频道...")
        sent_ids: list[int] = []
        try:
            await self._publish_archive_batch_to_channel(queue, sent_ids_out=sent_ids)
        except Exception as exc:
            queue.publishing = False
            rolled_back = await self._rollback_sent_messages(sent_ids)
            logger.exception("Failed publishing batch archive uid=%s (rolled_back=%s): %s", uid, rolled_back, exc)
            rb_note = "\n已自动清理本轮已发出的半成品消息。" if rolled_back else ("\n注意：部分已发消息自动撤回失败，请手动检查频道。" if sent_ids else "")
            await event.reply(f"[批量发布失败] {exc}{rb_note}")
            return

        total_items = len(queue.items)
        was_merged = queue.merge_as_single_work
        merged_va = queue.resolved_merged_va()
        merged_title = queue.resolved_merged_title()
        groups = queue.grouped_by_va()
        self._cancel_refresh_task(uid)
        self._archive_batches.pop(uid, None)
        await self._delete_persisted_state(uid)
        self._known_vas_fetched_at = 0.0
        if was_merged:
            summary = (
                "[已合并为 1 部作品发布到频道]\n"
                f"作品标题: {merged_title}\n"
                f"声优分类: {merged_va}\n"
                f"分段数量: {total_items} 段\n"
                "KoeRelay 正在自动入库并折叠为作品子文件夹。"
            )
        else:
            va_summary = " · ".join(f"{va}({len(lst)})" for va, lst in groups[:8])
            if len(groups) > 8:
                va_summary += f" 等 {len(groups)} 组"
            summary = (
                f"[已发布到频道]\n"
                f"作品数量: {total_items} 份\n"
                f"声优归类: {va_summary}\n"
                "KoeRelay 正在自动入库并更新声优目录。"
            )
        if from_callback:
            try:
                await event.edit(summary, buttons=None)
                return
            except Exception:
                pass
        elif queue.preview_msg_id is not None and self._client is not None:
            try:
                await self._client.delete_messages(uid, [queue.preview_msg_id])
            except Exception:
                pass
        await event.reply(summary)


    async def _publish_archive_batch_to_channel(
        self, queue: ArchiveBatchQueue, *, sent_ids_out: Optional[list[int]] = None
    ) -> None:
        assert self._client is not None and self._channel_entity is not None
        all_sent = sent_ids_out if sent_ids_out is not None else []
        if queue.merge_as_single_work:
            header_html = render_archive_merged_caption(queue)
            collected_photos: list[Any] = []
            collected_photo_sizes: list[int] = []
            collected_media: list[tuple[str, str, Any]] = []
            for it in queue.items:
                for p_idx, p in enumerate(it.photos):
                    if len(collected_photos) < 10:
                        collected_photos.append(p)
                        collected_photo_sizes.append(it.photo_sizes[p_idx] if p_idx < len(it.photo_sizes) else 0)
                collected_media.extend(it.all_media_entries())
            if len(collected_media) > 1:
                collected_media.sort(key=lambda e: natural_sort_key(e[1]))

            videos_only = [raw for mkind, _, raw in collected_media if mkind == "video"]
            audios_only = [raw for mkind, _, raw in collected_media if mkind == "audio"]
            has_sub = any(mkind in ("subtitle", "text") for mkind, _, _ in collected_media)
            compact_ids = await self._try_publish_compact_non_rj_album(
                caption_html=header_html,
                photos=collected_photos,
                videos=videos_only,
                audios=audios_only,
                has_subtitles=has_sub,
                sent_ids_out=all_sent,
            )
            if compact_ids is not None:
                await self._record_dir_hints_if_needed(
                    compact_ids, dir_mode=queue.dir_mode, dir_folder_name=queue.dir_folder_name
                )
                if self.on_published is not None:
                    self.on_published()
                return

            merged_sent_ids: list[int] = []
            if collected_photos:
                ready_photos = (
                    await self._coerce_photos_for_album(collected_photos, collected_photo_sizes)
                    if len(collected_photos) > 1
                    else collected_photos
                )
                batch_ids = await self._send_album_or_fallback(
                    ready_photos,
                    [header_html, *[""] * (len(ready_photos) - 1)],
                    parse_mode="html",
                    sent_ids_out=all_sent,
                )
                merged_sent_ids.extend(batch_ids)
            else:
                sent = await self._send_with_flood_guard(
                    self._client.send_message,
                    self._channel_entity,
                    header_html,
                    parse_mode="html",
                    link_preview=False,
                )
                s_ids = self._extract_sent_msg_ids(sent)
                merged_sent_ids.extend(s_ids)
                all_sent.extend(s_ids)
            for kind in _MEDIA_ALL_KINDS:
                kind_items = [raw for mkind, _, raw in collected_media if mkind == kind]
                for i in range(0, len(kind_items), 10):
                    await asyncio.sleep(self.cfg.send_delay_sec)
                    b_ids = await self._send_album_or_fallback(kind_items[i : i + 10], sent_ids_out=all_sent)
                    merged_sent_ids.extend(b_ids)
            await self._record_dir_hints_if_needed(
                merged_sent_ids, dir_mode=queue.dir_mode, dir_folder_name=queue.dir_folder_name
            )
            if self.on_published is not None:
                self.on_published()
            return

        sent_any = False
        for va_name, items in queue.grouped_by_va():
            eligible = [it for it in items if it.media_items_count() > 0]
            if not eligible:
                continue

            pure_audios: list[ArchiveBatchItem] = []
            if queue.pack_same_va_audios and va_name != "未分组":
                pure_audios = [
                    it
                    for it in eligible
                    if not it.photos and it.media_kind == "audio" and it.media_items_count() == 1
                ]

            if len(pure_audios) >= 2:
                pure_ids = {id(it) for it in pure_audios}
                others = [it for it in eligible if id(it) not in pure_ids]
                for i in range(0, len(pure_audios), 10):
                    chunk = pure_audios[i : i + 10]
                    if sent_any:
                        await asyncio.sleep(self.cfg.send_delay_sec)
                    sent_any = True
                    explicit_tags: list[str] = []
                    seen_t: set[str] = set()
                    for it in chunk:
                        for t in it.manual_tags:
                            clean = normalize_entity_name(t)
                            if clean and clean.lower() not in queue.excluded_tags and clean.lower() not in seen_t:
                                seen_t.add(clean.lower())
                                explicit_tags.append(clean)
                    for t in queue.manual_tags:
                        clean = normalize_entity_name(t)
                        if clean and clean.lower() not in queue.excluded_tags and clean.lower() not in seen_t:
                            seen_t.add(clean.lower())
                            explicit_tags.append(clean)
                    pack_circle = queue.circle_name or next((it.circle_name for it in chunk if it.circle_name), None)
                    album_caption = format_channel_post_html(
                        title=va_name,
                        circle=pack_circle,
                        vas=[va_name],
                        tags=explicit_tags,
                        max_len=1000,
                    )
                    raw_files = [it.raw_media for it in chunk]
                    await self._send_album_or_fallback(
                        raw_files,
                        [*([""] * (len(raw_files) - 1)), album_caption],
                        parse_mode="html",
                        sent_ids_out=all_sent,
                    )
            else:
                others = eligible

            for item in others:
                if sent_any:
                    await asyncio.sleep(self.cfg.send_delay_sec)
                sent_any = True
                caption = render_archive_item_caption(
                    item,
                    queue_circle=queue.circle_name,
                    queue_manual_tags=queue.manual_tags,
                )
                medias = item.all_media_entries()
                item_sent_ids: list[int] = []
                if item.photos:
                    videos_only = [raw for kind, _, raw in medias if kind == "video"]
                    has_audio_or_sub = any(kind in ("audio", "subtitle", "text") for kind, _, _ in medias)
                    if (
                        videos_only
                        and not has_audio_or_sub
                        and len(item.photos) + len(videos_only) <= 10
                    ):
                        ready_photos = await self._coerce_photos_for_album(item.photos[:10], item.photo_sizes[:10])
                        combined = [*ready_photos, *videos_only]
                        item_sent_ids.extend(
                            await self._send_album_or_fallback(
                                combined,
                                [caption, *[""] * (len(combined) - 1)],
                                parse_mode="html",
                                sent_ids_out=all_sent,
                            )
                        )
                    else:
                        photos = (
                            await self._coerce_photos_for_album(item.photos[:10], item.photo_sizes[:10])
                            if len(item.photos) > 1
                            else item.photos[:10]
                        )
                        item_sent_ids.extend(
                            await self._send_album_or_fallback(
                                photos,
                                [caption, *[""] * (len(photos) - 1)],
                                parse_mode="html",
                                sent_ids_out=all_sent,
                            )
                        )
                        for kind in _MEDIA_ALL_KINDS:
                            kind_raws = [raw for mkind, _, raw in medias if mkind == kind]
                            for i in range(0, len(kind_raws), 10):
                                await asyncio.sleep(self.cfg.send_delay_sec)
                                item_sent_ids.extend(
                                    await self._send_album_or_fallback(
                                        kind_raws[i : i + 10], sent_ids_out=all_sent
                                    )
                                )
                else:
                    has_sub_or_text = any(kind in ("subtitle", "text") for kind, _, _ in medias)
                    if len(medias) == 1:
                        sent = await self._send_with_flood_guard(
                            self._client.send_file,
                            self._channel_entity,
                            file=medias[0][2],
                            caption=caption,
                            parse_mode="html",
                        )
                        one_ids = self._extract_sent_msg_ids(sent)
                        item_sent_ids.extend(one_ids)
                        all_sent.extend(one_ids)
                    elif len(medias) <= 10 and not has_sub_or_text:
                        item_videos = [raw for kind, _, raw in medias if kind == "video"]
                        item_audios = [raw for kind, _, raw in medias if kind == "audio"]
                        compact_ids = await self._try_publish_compact_non_rj_album(
                            caption_html=caption,
                            photos=[],
                            videos=item_videos,
                            audios=item_audios,
                            has_subtitles=False,
                            sent_ids_out=all_sent,
                        )
                        if compact_ids is not None:
                            item_sent_ids.extend(compact_ids)
                        else:
                            raws = [raw for _, _, raw in medias]
                            item_sent_ids.extend(
                                await self._send_album_or_fallback(
                                    raws,
                                    [caption, *[""] * (len(raws) - 1)],
                                    parse_mode="html",
                                    sent_ids_out=all_sent,
                                )
                            )
                    else:
                        sent = await self._send_with_flood_guard(
                            self._client.send_message,
                            self._channel_entity,
                            caption,
                            parse_mode="html",
                            link_preview=False,
                        )
                        txt_ids = self._extract_sent_msg_ids(sent)
                        item_sent_ids.extend(txt_ids)
                        all_sent.extend(txt_ids)
                        for kind in _MEDIA_ALL_KINDS:
                            kind_raws = [raw for mkind, _, raw in medias if mkind == kind]
                            for i in range(0, len(kind_raws), 10):
                                await asyncio.sleep(self.cfg.send_delay_sec)
                                item_sent_ids.extend(
                                    await self._send_album_or_fallback(
                                        kind_raws[i : i + 10], sent_ids_out=all_sent
                                    )
                                )
                await self._record_dir_hints_if_needed(
                    item_sent_ids, dir_mode=item.dir_mode, dir_folder_name=item.dir_folder_name
                )

        if self.on_published is not None:
            self.on_published()

