"""KoeRelay 应用容器与 FastAPI 实例装配入口（统一管理数据库、缓存、MTProto 池与路由生命周期）。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import secrets
import tempfile
import time
from typing import Any, Optional
import zipfile

from fastapi import FastAPI
import pyaes

from koerelay.api.auth import router as auth_router
from koerelay.api.routes.console import ops_router as admin_router
from koerelay.api.routes.console import router as console_router
from koerelay.api.routes.directories import router as directories_router
from koerelay.api.routes.media import router as media_router
from koerelay.api.routes.playlists import router as playlists_router
from koerelay.api.routes.reviews import router as reviews_router
from koerelay.api.routes.search import router as search_router
from koerelay.api.routes.voices import router as voices_router
from koerelay.api.routes.works import router as works_router
from koerelay.config import AppConfig
from koerelay.db.repository import DatabaseRepository
from koerelay.metadata.dlsite import DLsiteEnricher, DLsiteMetadataClient
from koerelay.parser.grouper import ChannelWorkGrouper
from koerelay.parser.post_formatter import format_channel_post_html
from koerelay.storage.cover_cache import CoverLRUCache
from koerelay.telegram.chunk_engine import MTProtoChunkEngine
from koerelay.telegram.client_pool import TelegramClientPool
from koerelay.telegram.curator_bot import CuratorBotService
from koerelay.telegram.sync_worker import ChannelSyncWorker

logger = logging.getLogger(__name__)


class AppContainer:
    """Owns lifecycle of DB, caches, MTProto pool, chunk engine, and sync worker."""

    def __init__(self, config: AppConfig, enable_telegram: bool = True) -> None:
        self.started_at = time.time()
        self.config = config
        self.enable_telegram = enable_telegram
        self.repo = DatabaseRepository(config.storage.db_path)
        self.cover_cache = CoverLRUCache(
            cache_dir=config.storage.cover_cache_dir,
            max_disk_mb=config.storage.cover_disk_max_mb,
            max_mem_mb=config.storage.cover_mem_max_mb,
        )
        self.cover_locks: dict[int, asyncio.Lock] = {}
        self.tg_pool: Optional[TelegramClientPool] = (
            TelegramClientPool(config.telegram) if enable_telegram else None
        )
        self.chunk_engine = MTProtoChunkEngine(
            repo=self.repo,
            pool=self.tg_pool,
            chunk_size_kb=config.storage.stream_chunk_size_kb,
            cache_max_mb=config.storage.stream_chunk_cache_mb,
            disk_cache_dir=config.storage.stream_disk_cache_dir,
            disk_cache_max_mb=config.storage.stream_disk_cache_mb,
            prefetch_blocks=config.storage.stream_prefetch_blocks,
            flood_sleep_threshold=config.telegram.flood_sleep_threshold,
        )
        self.grouper = ChannelWorkGrouper(
            repo=self.repo,
            parser_cfg=config.parser,
            channel_alias_tag=config.telegram.channel.alias_tag,
            on_cover_invalidated=self.cover_cache.invalidate,
        )
        self.dlsite_client = DLsiteMetadataClient(config.metadata)
        self.dlsite_enricher = DLsiteEnricher(
            cfg=config.metadata,
            repo=self.repo,
            client=self.dlsite_client,
            fallback_circle_names=(config.telegram.channel.alias_tag, "TG Archive"),
        )
        self.curator_bot: Optional[CuratorBotService] = (
            CuratorBotService(
                curator_cfg=config.curator,
                tg_cfg=config.telegram,
                parser_cfg=config.parser,
                repo=self.repo,
                dlsite_client=self.dlsite_client,
                on_published=self.dlsite_enricher.notify,
                delete_work_messages=self._delete_channel_messages_and_sync,
                on_sync_now=self._sync_channel_now,
                public_base_url=config.server.public_base_url,
                app_config=config,
            )
            if enable_telegram and config.curator.enabled and config.curator.bot_token
            else None
        )
        self.sync_worker: Optional[ChannelSyncWorker] = None
        self._sync_write_lock = asyncio.Lock()
        self._warmup_task: Optional[asyncio.Task[None]] = None
        self._ref_warmed_works: set[int] = set()

    @staticmethod
    def redact_config_dict(cfg_obj: Any) -> dict[str, Any]:
        raw = cfg_obj.model_dump() if hasattr(cfg_obj, "model_dump") else dict(cfg_obj or {})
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

    async def build_hot_backup_package(self) -> tuple[str, bytes, bool, dict[str, Any], int]:
        """Create sanitized hot backup archive (encrypted .krbak if backup_password is set, else .zip)."""
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_root = Path(tmpdir)
            db_snap = tmp_root / "koerelay.db"
            await self.repo.create_hot_backup(db_snap)
            redacted_cfg = self.redact_config_dict(self.config)
            cfg_snap = tmp_root / "config.redacted.json"
            cfg_snap.write_text(
                json.dumps(redacted_cfg, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            zip_path = tmp_root / f"koerelay_backup_{ts}.zip"
            with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.write(db_snap, arcname="koerelay.db")
                zf.write(cfg_snap, arcname="config.redacted.json")

            payload = zip_path.read_bytes()
            filename = f"koerelay_backup_{ts}.zip"
            encrypted = False
            backup_pw = (self.config.curator.backup_password or "").strip()
            if backup_pw:
                salt = secrets.token_bytes(16)
                nonce = secrets.token_bytes(16)
                key_mat = hashlib.pbkdf2_hmac("sha256", backup_pw.encode("utf-8"), salt, 120_000, dklen=64)
                enc_key, mac_key = key_mat[:32], key_mat[32:]
                aes = pyaes.AESModeOfOperationCTR(enc_key, pyaes.Counter(int.from_bytes(nonce, "big")))
                ciphertext = aes.encrypt(payload)
                header = b"KRBK1" + salt + nonce
                mac = hmac.new(mac_key, header + ciphertext, hashlib.sha256).digest()
                payload = header + ciphertext + mac
                filename = f"koerelay_backup_{ts}.krbak"
                encrypted = True

        counts = await self.repo.get_admin_counts()
        aliases = await self.repo.list_va_aliases()
        return filename, payload, encrypted, counts, len(aliases)

    async def delete_channel_messages(self, chat_id: int, msg_ids: list[int]) -> None:
        if not msg_ids:
            return
        deleted_ok = False
        bot_client = getattr(self.curator_bot, "_client", None) if self.curator_bot is not None else None
        bot_channel = getattr(self.curator_bot, "_channel_entity", None) if self.curator_bot is not None else None
        if bot_client is not None and bot_channel is not None:
            try:
                await bot_client.delete_messages(bot_channel, msg_ids)
                deleted_ok = True
            except Exception as exc:
                err_name = type(exc).__name__
                err_low = str(exc).lower()
                if "messageidinvalid" in err_name.lower() or "not found" in err_low:
                    logger.info("Channel messages already absent %s: %s", msg_ids, exc)
                    deleted_ok = True
                else:
                    logger.debug("Curator bot delete failed, falling back to user_client: %s", exc)
        if not deleted_ok and self.tg_pool is not None:
            try:
                entity = await self.tg_pool.user_client.get_entity(chat_id)
                await self.tg_pool.user_client.delete_messages(entity, msg_ids)
            except Exception as exc:
                err_name = type(exc).__name__
                err_low = str(exc).lower()
                if "messageidinvalid" in err_name.lower() or "not found" in err_low:
                    logger.info("Channel messages already absent %s: %s", msg_ids, exc)
                else:
                    logger.warning("Failed deleting channel messages %s: %s", msg_ids, exc)
                    raise RuntimeError(f"删除频道旧帖失败: {exc}") from exc

    async def _delete_channel_messages_and_sync(self, chat_id: int, msg_ids: list[int]) -> None:
        if msg_ids:
            await self.delete_channel_messages(chat_id, msg_ids)
        lock = self.sync_worker._sync_lock if self.sync_worker is not None else self._sync_write_lock
        async with lock:
            await self.grouper.handle_delete(chat_id, msg_ids)

    async def _sync_channel_now(self, full: bool = False) -> dict[str, int]:
        if self.sync_worker is None:
            return {"added": 0, "edited": 0, "deleted": 0}
        result = await self.sync_worker.sync_now(full=full)
        self.dlsite_enricher.notify()
        return result

    async def edit_channel_work_caption(self, work_id: int) -> dict[str, Any]:
        work = await self.repo.admin_get_work(work_id)
        target = await self.repo.get_work_caption_target(work_id)
        if work is None or target is None:
            return {"synced": False, "note": "未找到对应的频道原帖"}
        bot_client = getattr(self.curator_bot, "_client", None) if self.curator_bot is not None else None
        bot_channel = getattr(self.curator_bot, "_channel_entity", None) if self.curator_bot is not None else None
        if self.tg_pool is None and (bot_client is None or bot_channel is None):
            return {"synced": False, "note": "当前运行模式未连接 Telegram"}

        alias_tag = (self.config.telegram.channel.alias_tag or "").strip()
        fallback_circles = {alias_tag, "TG Archive", "TG精选", "未分组"}
        raw_circle = str(work.get("circle_name") or "").strip()
        circle = raw_circle if raw_circle and raw_circle not in fallback_circles else None
        raw_tags = [
            str(t)
            for t in (work.get("tags") or [])
            if str(t).strip() and str(t).strip() != alias_tag
        ]
        new_html = format_channel_post_html(
            title=str(work.get("title") or ""),
            rj_code=work.get("rj_code") or None,
            circle=circle,
            vas=work.get("vas") or (),
            tags=raw_tags,
            max_len=1024 if target.get("has_media") else 4096,
        )
        chat_id = int(target["chat_id"])
        msg_id = int(target["msg_id"])
        if bot_client is not None and bot_channel is not None:
            try:
                await bot_client.edit_message(
                    bot_channel,
                    msg_id,
                    new_html,
                    parse_mode="html",
                    link_preview=False,
                )
                await self.repo.update_channel_message_text(chat_id, msg_id, new_html)
                return {"synced": True, "note": "已通过投稿 Bot 同步更新频道原帖文案"}
            except Exception as exc:
                if "MessageNotModifiedError" in type(exc).__name__ or "not modified" in str(exc).lower():
                    await self.repo.update_channel_message_text(chat_id, msg_id, new_html)
                    return {"synced": True, "note": "频道原帖文案已是最新"}
                logger.debug("Curator bot caption edit failed, falling back to user_client: %s", exc)
        if self.tg_pool is None:
            return {"synced": False, "note": "当前运行模式未连接 Telegram user 会话"}
        try:
            entity = await self.tg_pool.user_client.get_entity(chat_id)
            await self.tg_pool.user_client.edit_message(
                entity,
                msg_id,
                new_html,
                parse_mode="html",
                link_preview=False,
            )
            await self.repo.update_channel_message_text(chat_id, msg_id, new_html)
            return {"synced": True, "note": "已同步更新频道原帖文案"}
        except Exception as exc:
            if "MessageNotModifiedError" in type(exc).__name__ or "not modified" in str(exc).lower():
                await self.repo.update_channel_message_text(chat_id, msg_id, new_html)
                return {"synced": True, "note": "频道原帖文案已是最新"}
            logger.warning("Failed syncing channel caption work_id=%s msg_id=%s: %s", work_id, msg_id, exc)
            return {"synced": False, "note": f"数据库已保存，但频道原帖未更新（{exc}）"}

    async def startup(self) -> None:
        await self.repo.init()
        orphans = await self.repo.cleanup_orphan_works()
        if orphans:
            logger.info("Cleaned up %d orphaned work record(s) at startup", orphans)
        if self.config.telegram.channel.alias_tag:
            merged_alias = await self.repo.reconcile_alias_tag(self.config.telegram.channel.alias_tag)
            if merged_alias:
                logger.info(
                    "Unified %d works to canonical alias_tag '%s'",
                    merged_alias,
                    self.config.telegram.channel.alias_tag,
                )
        if self.tg_pool is not None:
            await self.tg_pool.start()
            self.sync_worker = ChannelSyncWorker(
                cfg=self.config.telegram,
                repo=self.repo,
                pool=self.tg_pool,
                grouper=self.grouper,
                on_work_changed=self.dlsite_enricher.notify,
            )
            await self.sync_worker.start()
            self._warmup_task = asyncio.create_task(self._warm_dc_links())
        if self.curator_bot is not None:
            await self.curator_bot.start()
        self.dlsite_enricher.start()

    async def _warm_dc_links(self) -> None:
        if self.tg_pool is None:
            return
        try:
            await asyncio.sleep(1.5)
            samples = await self.repo.get_dc_warmup_samples()
            if samples:
                await self.tg_pool.warm_up(samples)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("DC warmup task skipped: %s", exc)

    def schedule_work_ref_warmup(self, work_id: int) -> None:
        if self.tg_pool is None or work_id <= 0 or work_id in self._ref_warmed_works:
            return
        if len(self._ref_warmed_works) > 1000:
            self._ref_warmed_works.clear()
        self._ref_warmed_works.add(work_id)

        async def _run() -> None:
            try:
                chat_id, msg_ids = await self.repo.get_work_media_msg_ids(work_id)
                if chat_id and len(msg_ids) > 1 and self.tg_pool is not None:
                    await self.tg_pool.warm_work_file_references(chat_id, msg_ids)
            except Exception:
                pass

        asyncio.create_task(_run())

    async def shutdown(self) -> None:
        if self._warmup_task is not None:
            self._warmup_task.cancel()
            try:
                await self._warmup_task
            except asyncio.CancelledError:
                pass
            self._warmup_task = None
        await self.dlsite_enricher.stop()
        if self.curator_bot is not None:
            await self.curator_bot.stop()
        if self.sync_worker is not None:
            await self.sync_worker.stop()
        await self.chunk_engine.close()
        await self.cover_cache.clear_mem()
        self.cover_locks.clear()
        if self.tg_pool is not None:
            await self.tg_pool.stop()
        await self.repo.close()


def create_app(config: AppConfig, enable_telegram: bool = True) -> FastAPI:
    container = AppContainer(config=config, enable_telegram=enable_telegram)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        try:
            await container.startup()
            yield
        finally:
            await container.shutdown()

    app = FastAPI(title="KoeRelay", version="0.1.0", lifespan=lifespan)
    app.state.container = container
    app.include_router(auth_router)
    app.include_router(works_router)
    app.include_router(search_router)
    app.include_router(reviews_router)
    app.include_router(playlists_router)
    app.include_router(media_router)
    app.include_router(directories_router)
    app.include_router(admin_router)
    app.include_router(console_router)
    for prefix in ("/voices", "/archive"):
        app.include_router(auth_router, prefix=prefix)
        app.include_router(voices_router, prefix=prefix)
        app.include_router(admin_router, prefix=prefix)
    return app
