from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Callable, Optional

from telethon import errors, events

from koerelay.config import TelegramConfig
from koerelay.db.repository import DatabaseRepository
from koerelay.parser.grouper import ChannelWorkGrouper, parse_message_record
from koerelay.parser.media_classifier import classify_telethon_message, is_binary_raw_media
from koerelay.telegram.client_pool import TelegramClientPool

logger = logging.getLogger(__name__)


class ChannelSyncWorker:
    """Backfills channel history, listens to real-time new/edit/delete, and reconciles offline gaps."""

    def __init__(
        self,
        *,
        cfg: TelegramConfig,
        repo: DatabaseRepository,
        pool: TelegramClientPool,
        grouper: ChannelWorkGrouper,
        on_work_changed: Optional[Callable[[], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.repo = repo
        self.pool = pool
        self.grouper = grouper
        self._on_work_changed = on_work_changed
        self._chat_id: Optional[int] = None
        self._entity: Any = None
        self._handlers_registered = False
        self._reconcile_task: Optional[asyncio.Task[None]] = None
        self._sync_lock = asyncio.Lock()
        self._backfill_cooldown_until: float = 0.0
        self._last_full_reconcile_at: float = time.monotonic()

    @property
    def is_syncing(self) -> bool:
        return self._sync_lock.locked()

    @property
    def target_chat_id(self) -> Optional[int]:
        return self._chat_id

    async def start(self) -> None:
        if not self.cfg.channel.chat_id:
            logger.warning("telegram.channel.chat_id is empty; sync worker disabled")
            return

        entity = await self.pool.user_client.get_entity(self.cfg.channel.chat_id)
        self._entity = entity
        self._chat_id = int(entity.id)
        # Telethon events & get_messages accept peer entity or channel id; normalize negative -100 ID for storage.
        from telethon import utils

        peer_id = int(utils.get_peer_id(entity))
        self._chat_id = peer_id

        title = str(getattr(entity, "title", "") or "")
        username = str(getattr(entity, "username", "") or "")
        last_id = await self.repo.get_channel_last_msg_id(peer_id)
        await self.repo.upsert_channel_state(
            peer_id, title, username, self.cfg.channel.alias_tag, last_id
        )

        self._register_handlers(entity)
        # Run initial backfill + periodic reconcile in the background so Uvicorn binds port 8888 immediately.
        self._reconcile_task = asyncio.create_task(self._background_sync_loop())

    async def stop(self) -> None:
        if self._reconcile_task is not None:
            self._reconcile_task.cancel()
            try:
                await self._reconcile_task
            except asyncio.CancelledError:
                pass
            self._reconcile_task = None

    def _register_handlers(self, entity: Any) -> None:
        if self._handlers_registered:
            return
        client = self.pool.user_client

        @client.on(events.NewMessage(chats=entity))
        async def _on_new_message(event: events.NewMessage.Event) -> None:
            try:
                async with self._sync_lock:
                    parsed = self._convert_message(event.message)
                    await self.grouper.ingest_message(parsed)
                    await self._advance_last_msg_id(parsed.msg_id)
                if self._on_work_changed is not None:
                    self._on_work_changed()
            except Exception as exc:
                logger.exception("Error handling NewMessage id=%s: %s", getattr(event.message, "id", "?"), exc)

        @client.on(events.MessageEdited(chats=entity))
        async def _on_message_edited(event: events.MessageEdited.Event) -> None:
            try:
                async with self._sync_lock:
                    parsed = self._convert_message(event.message)
                    work_id = await self.grouper.handle_edit(parsed)
                    logger.info("Processed live channel edit msg_id=%s -> work_id=%s", parsed.msg_id, work_id)
                if self._on_work_changed is not None:
                    self._on_work_changed()
            except Exception as exc:
                logger.exception("Error handling MessageEdited id=%s: %s", getattr(event.message, "id", "?"), exc)

        @client.on(events.MessageDeleted(chats=entity))
        async def _on_message_deleted(event: events.MessageDeleted.Event) -> None:
            try:
                if self._chat_id is None:
                    return
                deleted_ids = [int(mid) for mid in (event.deleted_ids or [])]
                if deleted_ids:
                    async with self._sync_lock:
                        await self.grouper.handle_delete(self._chat_id, deleted_ids)
                        logger.info("Processed %d deleted channel message(s)", len(deleted_ids))
            except Exception as exc:
                logger.exception("Error handling MessageDeleted: %s", exc)

        self._handlers_registered = True

    async def sync_now(self, *, full: bool = False) -> dict[str, int]:
        """Run incremental backfill and delete/edit reconciliation."""
        if self._entity is None or self._chat_id is None:
            return {"added": 0, "edited": 0, "deleted": 0}

        async with self._sync_lock:
            added = await self._backfill_new_messages()
            edited, deleted = await self._reconcile_window(full=full)
            if (edited or deleted) and self._on_work_changed is not None:
                self._on_work_changed()
            return {"added": added, "edited": edited, "deleted": deleted}

    async def _backfill_new_messages(self) -> int:
        assert self._entity is not None and self._chat_id is not None
        now = time.monotonic()
        if now < self._backfill_cooldown_until:
            logger.debug(
                "Skipping backfill during active FloodWait cooldown (%.1fs left)",
                self._backfill_cooldown_until - now,
            )
            return 0
        last_id = await self.repo.get_channel_last_msg_id(self._chat_id)
        # Look back a small overlap window so any low-ID message skipped by out-of-order live updates is healed idempotently.
        scan_min_id = max(0, last_id - 50)
        added = 0
        batch_count = 0

        try:
            async for msg in self.pool.user_client.iter_messages(
                self._entity,
                min_id=scan_min_id,
                reverse=True,
                wait_time=self.cfg.history_batch_delay_sec,
            ):
                parsed = self._convert_message(msg)
                existing = await self.repo.get_message(parsed.chat_id, parsed.msg_id)
                was_present = existing is not None and not existing.is_deleted
                await self.grouper.ingest_message(parsed)
                await self._advance_last_msg_id(parsed.msg_id)
                if not was_present:
                    added += 1
                batch_count += 1
                if batch_count >= self.cfg.history_batch_size:
                    batch_count = 0
                    await asyncio.sleep(self.cfg.history_batch_delay_sec)
        except errors.FloodWaitError as exc:
            wait_sec = max(1, int(exc.seconds)) + 1
            # Never hold _sync_lock during long FloodWait sleeps; defer next backfill cleanly instead.
            self._backfill_cooldown_until = time.monotonic() + wait_sec
            logger.warning(
                "FloodWait %ss during backfill; releasing sync lock and deferring backfill for %ss",
                exc.seconds,
                wait_sec,
            )

        if added:
            logger.info("Channel backfill ingested %d new message(s)", added)
            if self._on_work_changed is not None:
                self._on_work_changed()
        return added

    async def _reconcile_window(self, *, full: bool = False) -> tuple[int, int]:
        """Verify stored messages against Telegram to catch deletions/edits missed while offline."""
        assert self._entity is not None and self._chat_id is not None
        recent = (
            await self.repo.get_all_active_messages(self._chat_id)
            if full
            else await self.repo.get_recent_messages(self._chat_id, self.cfg.reconcile_window)
        )
        if not recent:
            return 0, 0

        stored_by_id = {m.msg_id: m for m in recent}
        all_ids = sorted(stored_by_id.keys())
        deleted_ids: list[int] = []
        edited_count = 0

        for i in range(0, len(all_ids), 100):
            chunk_ids = all_ids[i : i + 100]
            try:
                if hasattr(self.pool, "fetch_messages_batch"):
                    target_chat: Any = self._chat_id
                    fetched = await self.pool.fetch_messages_batch(target_chat, chunk_ids)
                else:
                    fetched = await self.pool.user_client.get_messages(self._entity, ids=chunk_ids)
            except errors.FloodWaitError as exc:
                logger.warning("FloodWait %ss during reconcile; stopping early after %d/%d", exc.seconds, i, len(all_ids))
                self._backfill_cooldown_until = max(
                    self._backfill_cooldown_until,
                    time.monotonic() + max(1, int(exc.seconds)) + 1,
                )
                break

            for msg_id, tg_msg in zip(chunk_ids, fetched):
                if tg_msg is None:
                    deleted_ids.append(msg_id)
                    continue
                old = stored_by_id[msg_id]
                tg_edit_ts = int(tg_msg.edit_date.timestamp()) if getattr(tg_msg, "edit_date", None) else None
                tg_text = str(getattr(tg_msg, "raw_text", None) or getattr(tg_msg, "message", "") or "")
                raw_gid = getattr(tg_msg, "grouped_id", None)
                tg_grouped_id = int(raw_gid) if raw_gid is not None else None
                parsed = self._convert_message(tg_msg)
                new_doc_id = parsed.media.doc_id if parsed.media else None
                old_doc_id = old.media_json.get("doc_id") if old.media_json else None
                new_title = parsed.media.title if parsed.media else None
                old_title = old.media_json.get("title") if old.media_json else None
                if (
                    tg_edit_ts != old.edit_date_ts
                    or tg_text != old.text
                    or tg_grouped_id != old.grouped_id
                    or new_doc_id != old_doc_id
                    or new_title != old_title
                ):
                    await self.grouper.handle_edit(parsed)
                    edited_count += 1

            if i + 100 < len(all_ids):
                await asyncio.sleep(0.5)

        if deleted_ids:
            await self.grouper.handle_delete(self._chat_id, deleted_ids)
            logger.info("Reconcile pruned %d offline-deleted message(s)", len(deleted_ids))
        if edited_count:
            logger.info("Reconcile updated %d offline-edited message(s)", edited_count)
        return edited_count, len(deleted_ids)

    async def _background_sync_loop(self) -> None:
        try:
            await self.sync_now(full=False)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Initial background sync failed: %s", exc)

        if self.cfg.reconcile_interval_sec <= 0:
            return

        full_interval = max(0, int(getattr(self.cfg, "full_reconcile_interval_sec", 0) or 0))
        while True:
            await asyncio.sleep(self.cfg.reconcile_interval_sec)
            try:
                now = time.monotonic()
                run_full = full_interval > 0 and (now - self._last_full_reconcile_at) >= full_interval
                await self.sync_now(full=run_full)
                if run_full:
                    self._last_full_reconcile_at = time.monotonic()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Periodic reconcile failed: %s", exc)

    async def _advance_last_msg_id(self, msg_id: int) -> None:
        if self._chat_id is None or self._entity is None:
            return
        title = str(getattr(self._entity, "title", "") or "")
        username = str(getattr(self._entity, "username", "") or "")
        await self.repo.upsert_channel_state(
            self._chat_id, title, username, self.cfg.channel.alias_tag, msg_id
        )

    def _convert_message(self, msg: Any) -> Any:
        assert self._chat_id is not None
        descriptor = classify_telethon_message(msg)
        text = str(getattr(msg, "raw_text", None) or getattr(msg, "message", "") or "")
        date_dt = getattr(msg, "date", None)
        date_ts = int(date_dt.timestamp()) if date_dt else 0
        edit_dt = getattr(msg, "edit_date", None)
        edit_ts = int(edit_dt.timestamp()) if edit_dt else None
        grouped_id = getattr(msg, "grouped_id", None)
        return parse_message_record(
            chat_id=self._chat_id,
            msg_id=int(msg.id),
            grouped_id=int(grouped_id) if grouped_id is not None else None,
            date_ts=date_ts,
            edit_date_ts=edit_ts,
            text=text,
            media=descriptor,
            parser_cfg=self.grouper.parser_cfg,
            had_raw_media=is_binary_raw_media(msg),
        )
