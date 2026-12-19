from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import time
from typing import Any, Optional

from telethon import TelegramClient, errors, functions, types
from telethon.tl.types import InputDocumentFileLocation, InputPhotoFileLocation

from koerelay.config import TelegramConfig

logger = logging.getLogger(__name__)


class BotCdnRestrictedError(Exception):
    """Raised when a bot worker encounters FileCdnRedirect and needs user fallback."""


@dataclass(slots=True)
class PoolClientSlot:
    key: str
    client: TelegramClient
    is_bot: bool
    active_streams: int = 0
    cooldown_until: float = 0.0
    reads: int = 0
    read_bytes: int = 0
    floods: int = 0
    failures: int = 0
    last_active_at: float = 0.0


class TelegramClientPool:
    """Manages 1 User Session + 0..N Bot clients with least-loaded selection and DC sender reuse."""

    def __init__(self, cfg: TelegramConfig) -> None:
        self.cfg = cfg
        self.session_dir = Path(cfg.session_dir)
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self._chmod_safe(self.session_dir, 0o700)
        self._slots: dict[str, PoolClientSlot] = {}
        self._dc_senders: dict[tuple[str, int], Any] = {}
        self._dc_refs: dict[int, int] = {}
        self._dc_retired: set[int] = set()
        self._dc_lock = asyncio.Lock()
        self._dc_init_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self._reconnect_locks: dict[str, asyncio.Lock] = {}
        self._last_force_reconnect: dict[str, float] = {}
        self._slot_refs: OrderedDict[tuple[str, int, int], bytes] = OrderedDict()
        self._slot_ref_locks: dict[tuple[str, int, int], asyncio.Lock] = {}
        self._max_slot_refs = 2000
        self._started = False

    @staticmethod
    def _chmod_safe(path: Path, mode: int) -> None:
        if os.name == "nt":
            return
        try:
            os.chmod(path, mode)
        except OSError:
            pass

    @staticmethod
    def _is_slot_connected(slot: PoolClientSlot) -> bool:
        if slot.client is None:
            return True
        try:
            return bool(slot.client.is_connected())
        except Exception:
            return False

    @property
    def slot_count(self) -> int:
        return len(self._slots)

    @property
    def bot_count(self) -> int:
        return sum(1 for s in self._slots.values() if s.is_bot)

    def has_healthy_bot(self, exclude_key: str = "") -> bool:
        now = time.monotonic()
        return any(
            s.is_bot
            and s.key != exclude_key
            and self._is_slot_connected(s)
            and s.cooldown_until <= now
            for s in self._slots.values()
        )

    def status_snapshot(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        return [
            {
                "key": slot.key,
                "is_bot": slot.is_bot,
                "connected": bool(slot.client.is_connected()),
                "active_streams": int(slot.active_streams),
                "cooldown_sec": max(0.0, round(slot.cooldown_until - now, 1)),
                "reads": int(slot.reads),
                "read_bytes": int(slot.read_bytes),
                "floods": int(slot.floods),
                "failures": int(slot.failures),
                "last_active_at": float(slot.last_active_at),
            }
            for slot in self._slots.values()
        ]

    @property
    def user_client(self) -> TelegramClient:
        slot = self._slots.get("user")
        if not slot:
            raise RuntimeError("Telegram user client is not initialized")
        return slot.client

    async def start(self) -> None:
        if self._started:
            return
        if not self.cfg.api_id or not self.cfg.api_hash:
            raise RuntimeError("telegram.api_id and telegram.api_hash must be configured")

        user_session_path = self.session_dir / self.cfg.user_session_name
        user_client = TelegramClient(
            str(user_session_path),
            self.cfg.api_id,
            self.cfg.api_hash,
            flood_sleep_threshold=self.cfg.flood_sleep_threshold,
            entity_cache_limit=2000,
        )
        await user_client.connect()
        for suf in (".session", ".session-journal", ".session-wal", ".session-shm"):
            p = Path(f"{user_session_path}{suf}")
            if p.exists():
                self._chmod_safe(p, 0o600)
        if not await user_client.is_user_authorized():
            await user_client.disconnect()
            raise RuntimeError(
                f"Telegram user session '{user_session_path}.session' is not authorized. "
                "Run scripts/login_session.py first."
            )
        self._slots["user"] = PoolClientSlot(key="user", client=user_client, is_bot=False)
        logger.info("Telegram user session connected")

        for idx, token in enumerate(self.cfg.bot_tokens):
            tok = token.strip()
            if not tok:
                continue
            key = f"bot_{idx}"
            bot_session = self.session_dir / key
            bot = TelegramClient(
                str(bot_session),
                self.cfg.api_id,
                self.cfg.api_hash,
                flood_sleep_threshold=self.cfg.flood_sleep_threshold,
                entity_cache_limit=500,
                receive_updates=False,
            )
            try:
                await bot.start(bot_token=tok)
                for suf in (".session", ".session-journal", ".session-wal", ".session-shm"):
                    p = Path(f"{bot_session}{suf}")
                    if p.exists():
                        self._chmod_safe(p, 0o600)
                self._slots[key] = PoolClientSlot(key=key, client=bot, is_bot=True)
                logger.info("Telegram bot worker %s connected", key)
            except Exception as exc:
                logger.warning("Failed to start bot worker %s: %s", key, exc)
                await bot.disconnect()

        self._started = True

    async def stop(self) -> None:
        async with self._dc_lock:
            for (client_key, _dc), sender in list(self._dc_senders.items()):
                slot = self._slots.get(client_key)
                if slot and sender is not slot.client._sender:
                    try:
                        await slot.client._return_exported_sender(sender)
                    except Exception:
                        try:
                            await sender.disconnect()
                        except Exception:
                            pass
            self._dc_senders.clear()

        for slot in list(self._slots.values()):
            try:
                await slot.client.disconnect()
            except Exception:
                pass
        self._slots.clear()
        self._slot_refs.clear()
        self._slot_ref_locks.clear()
        self._started = False

    def acquire_stream_slot(self, prefer_user: bool = False) -> PoolClientSlot:
        """Pick least-loaded healthy worker (bots first unless prefer_user=True)."""
        if not self._slots:
            raise RuntimeError("No Telegram client available")

        now = time.monotonic()
        all_slots = list(self._slots.values())
        if prefer_user and "user" in self._slots:
            user_slot = self._slots["user"]
            if self._is_slot_connected(user_slot) and user_slot.cooldown_until <= now:
                user_slot.active_streams += 1
                return user_slot
            # If user is disconnected/cooling down, prefer healthy cooled bots before falling back to user.
            healthy_bots = [
                s for s in all_slots if s.is_bot and self._is_slot_connected(s) and s.cooldown_until <= now
            ]
            if healthy_bots:
                slot = min(healthy_bots, key=lambda s: (s.active_streams, s.cooldown_until))
                slot.active_streams += 1
                return slot
            user_slot.active_streams += 1
            return user_slot

        bots_all = [s for s in all_slots if s.is_bot]
        protect_user = bool(bots_all) and not bool(
            getattr(self.cfg, "allow_user_fallback_on_bot_flood", False)
        )

        if protect_user:
            healthy_bots = [
                s for s in bots_all if self._is_slot_connected(s) and s.cooldown_until <= now
            ]
            pool = healthy_bots if healthy_bots else bots_all
        else:
            healthy = [s for s in all_slots if self._is_slot_connected(s) and s.cooldown_until <= now]
            if not healthy:
                connected = [s for s in all_slots if self._is_slot_connected(s)]
                pool_base = connected if connected else all_slots
                healthy = sorted(pool_base, key=lambda s: (s.cooldown_until, s.active_streams))

            bots = [s for s in healthy if s.is_bot]
            pool = bots if bots else healthy
        slot = min(pool, key=lambda s: (s.cooldown_until, s.active_streams))
        slot.active_streams += 1
        return slot

    def release_stream_slot(self, slot: PoolClientSlot) -> None:
        slot.active_streams = max(0, slot.active_streams - 1)

    def mark_cooldown(self, slot: PoolClientSlot, seconds: int, *, is_flood: bool = True) -> None:
        slot.cooldown_until = max(slot.cooldown_until, time.monotonic() + max(1, seconds))
        if is_flood:
            slot.floods += 1
        else:
            slot.failures += 1

    def record_slot_read(self, slot: PoolClientSlot, num_bytes: int) -> None:
        slot.reads += 1
        slot.read_bytes += max(0, int(num_bytes))
        slot.last_active_at = time.time()

    def record_slot_failure(self, slot: PoolClientSlot) -> None:
        slot.failures += 1
        slot.last_active_at = time.time()

    async def _acquire_sender_for_dc(self, slot: PoolClientSlot, dc_id: int) -> tuple[Any, bool]:
        client = slot.client
        if not dc_id or client.session.dc_id == dc_id:
            if not self._is_slot_connected(slot):
                await self._ensure_slot_connected(slot)
            return client._sender, False

        key = (slot.key, dc_id)
        async with self._dc_lock:
            sender = self._dc_senders.get(key)
            if sender is not None:
                is_conn = getattr(sender, "is_connected", None)
                if callable(is_conn) and not is_conn():
                    self._dc_senders.pop(key, None)
                    self._dc_retired.add(id(sender))
                else:
                    sid = id(sender)
                    self._dc_refs[sid] = self._dc_refs.get(sid, 0) + 1
                    return sender, True
            init_lock = self._dc_init_locks.setdefault(key, asyncio.Lock())

        async with init_lock:
            async with self._dc_lock:
                sender = self._dc_senders.get(key)
                if sender is not None:
                    sid = id(sender)
                    self._dc_refs[sid] = self._dc_refs.get(sid, 0) + 1
                    return sender, True
            new_sender = await client._borrow_exported_sender(dc_id)
            async with self._dc_lock:
                existing = self._dc_senders.get(key)
                if existing is not None:
                    sid = id(existing)
                    self._dc_refs[sid] = self._dc_refs.get(sid, 0) + 1
                    to_return = new_sender
                    chosen = existing
                else:
                    self._dc_senders[key] = new_sender
                    sid = id(new_sender)
                    self._dc_refs[sid] = 1
                    to_return = None
                    chosen = new_sender
            if to_return is not None:
                try:
                    await client._return_exported_sender(to_return)
                except Exception:
                    pass
            return chosen, True

    async def _release_sender_for_dc(
        self, slot: PoolClientSlot, dc_id: int, sender: Any, is_exported: bool, *, drop: bool = False
    ) -> None:
        if not is_exported:
            if drop:
                await self._ensure_slot_connected(slot, force_reconnect=True)
            return

        key = (slot.key, dc_id)
        sid = id(sender)
        should_return = False
        async with self._dc_lock:
            if drop:
                if self._dc_senders.get(key) is sender:
                    self._dc_senders.pop(key, None)
                self._dc_retired.add(sid)
            remaining = max(0, self._dc_refs.get(sid, 1) - 1)
            if remaining == 0:
                self._dc_refs.pop(sid, None)
                if sid in self._dc_retired:
                    self._dc_retired.discard(sid)
                    should_return = True
            else:
                self._dc_refs[sid] = remaining

        if should_return and sender is not slot.client._sender:
            try:
                await slot.client._return_exported_sender(sender)
            except Exception:
                try:
                    await sender.disconnect()
                except Exception:
                    pass

    async def _ensure_slot_connected(self, slot: PoolClientSlot, *, force_reconnect: bool = False) -> None:
        if slot.client is None:
            return
        lock = self._reconnect_locks.setdefault(slot.key, asyncio.Lock())
        async with lock:
            if force_reconnect and self._is_slot_connected(slot):
                now = time.monotonic()
                if (now - self._last_force_reconnect.get(slot.key, 0.0)) < 2.0:
                    return
                self._last_force_reconnect[slot.key] = now
                if hasattr(slot.client, "disconnect"):
                    try:
                        await slot.client.disconnect()
                    except Exception:
                        pass
            if not self._is_slot_connected(slot):
                try:
                    await slot.client.connect()
                except Exception as exc:
                    logger.warning("Failed reconnecting slot %s: %s", slot.key, exc)

    async def get_file_chunk(
        self,
        *,
        slot: PoolClientSlot,
        dc_id: int,
        location: InputDocumentFileLocation | InputPhotoFileLocation,
        offset: int,
        limit: int,
    ) -> bytes:
        """Fetch one aligned MTProto chunk, handling DC migration and Bot CDN fallback."""
        client = slot.client
        current_dc = dc_id or client.session.dc_id
        for _ in range(3):
            acq_dc = current_dc
            sender, is_exported = await self._acquire_sender_for_dc(slot, acq_dc)
            req = functions.upload.GetFileRequest(
                location=location,
                offset=offset,
                limit=limit,
                precise=True,
            )
            drop_sender = False
            try:
                result = await asyncio.wait_for(client._call(sender, req), timeout=18.0)
            except errors.FileMigrateError as exc:
                drop_sender = True
                current_dc = exc.new_dc
                continue
            except (ConnectionError, OSError, asyncio.TimeoutError, errors.TimedOutError):
                drop_sender = True
                raise
            finally:
                await self._release_sender_for_dc(
                    slot, acq_dc, sender, is_exported, drop=drop_sender
                )

            if isinstance(result, types.upload.FileCdnRedirect):
                if slot.is_bot:
                    raise BotCdnRestrictedError("Bot workers cannot access FileCdnRedirect")
                # Use Telethon's built-in CDN decrypter path via download_file on user client.
                buf = bytearray()
                async for part in client._iter_download(
                    location,
                    offset=offset,
                    limit=limit,
                    request_size=limit,
                    dc_id=result.dc_id,
                    cdn_redirect=result,
                ):
                    buf.extend(part)
                    if len(buf) >= limit:
                        break
                return bytes(buf[:limit])

            if isinstance(result, types.upload.File):
                return bytes(result.bytes)
            raise RuntimeError(f"Unexpected upload.getFile result: {type(result).__name__}")
        raise RuntimeError("Exceeded DC migration retries")

    async def get_slot_file_reference(
        self,
        slot: PoolClientSlot,
        chat_id: int,
        msg_id: int,
        *,
        force_refresh: bool = False,
    ) -> Optional[bytes]:
        """Get a session-specific file_reference for a slot (bots cannot reuse user file_reference)."""
        key = (slot.key, chat_id, msg_id)
        if not force_refresh:
            cached = self._slot_refs.get(key)
            if cached is not None:
                self._slot_refs.move_to_end(key)
                return cached

        lock = self._slot_ref_locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                if not force_refresh:
                    cached = self._slot_refs.get(key)
                    if cached is not None:
                        self._slot_refs.move_to_end(key)
                        return cached

                ref = await self.refresh_message_media(chat_id, msg_id, client=slot.client)
                if ref:
                    self._slot_refs[key] = ref
                    self._slot_refs.move_to_end(key)
                    while len(self._slot_refs) > self._max_slot_refs:
                        self._slot_refs.popitem(last=False)
                return ref
        finally:
            if not lock.locked():
                self._slot_ref_locks.pop(key, None)

    @staticmethod
    def _extract_media_ref(msg: Any) -> Optional[bytes]:
        if not msg or not getattr(msg, "media", None):
            return None
        doc = getattr(msg.media, "document", None)
        if doc is not None:
            return bytes(getattr(doc, "file_reference", b"") or b"")
        photo = getattr(msg.media, "photo", None)
        if photo is not None:
            return bytes(getattr(photo, "file_reference", b"") or b"")
        return None

    def _store_slot_ref(self, key: tuple[str, int, int], ref: bytes) -> None:
        self._slot_refs[key] = ref
        self._slot_refs.move_to_end(key)
        while len(self._slot_refs) > self._max_slot_refs:
            self._slot_refs.popitem(last=False)

    async def refresh_message_media(
        self,
        chat_id: int,
        msg_id: int,
        *,
        client: Optional[TelegramClient] = None,
    ) -> Optional[bytes]:
        """Re-fetch a message using target client (defaults to user_client) for a fresh file_reference."""
        target = client or self.user_client
        try:
            msg = await target.get_messages(chat_id, ids=msg_id)
        except Exception as exc:
            logger.warning("Failed to refresh file_reference chat=%s msg=%s: %s", chat_id, msg_id, exc)
            return None
        return self._extract_media_ref(msg)

    async def warm_work_file_references(self, chat_id: int, msg_ids: list[int]) -> None:
        """Batch-fetch file_references (up to 100 msgs per RPC) across bot slots for sibling tracks."""
        clean_ids = sorted({int(mid) for mid in msg_ids if int(mid) > 0})
        if not chat_id or len(clean_ids) < 2:
            return
        bot_slots = [s for s in self._slots.values() if s.is_bot and self._is_slot_connected(s)]
        if not bot_slots:
            return

        async def _warm_bot(slot: PoolClientSlot) -> None:
            missing = [mid for mid in clean_ids if (slot.key, chat_id, mid) not in self._slot_refs]
            if not missing:
                return
            for i in range(0, len(missing), 100):
                batch = missing[i : i + 100]
                try:
                    fetched = await asyncio.wait_for(
                        slot.client.get_messages(chat_id, ids=batch), timeout=15.0
                    )
                except errors.FloodWaitError as exc:
                    self.mark_cooldown(slot, exc.seconds)
                    return
                except Exception:
                    return
                for mid, msg in zip(batch, fetched or []):
                    ref = self._extract_media_ref(msg)
                    if ref:
                        self._store_slot_ref((slot.key, chat_id, mid), ref)

        await asyncio.gather(*(_warm_bot(s) for s in bot_slots), return_exceptions=True)

    async def warm_up(self, samples: list[Any]) -> int:
        """Pre-open exported DC connections on startup with a tiny 4KB read per distinct DC."""
        if not samples:
            return 0
        bot_slots = [s for s in self._slots.values() if s.is_bot and self._is_slot_connected(s)]
        target_slots = bot_slots if bot_slots else list(self._slots.values())
        warmed = 0

        async def _warm_one(slot: PoolClientSlot, track: Any) -> bool:
            try:
                ref = (
                    await self.get_slot_file_reference(slot, track.chat_id, track.msg_id)
                    if slot.is_bot
                    else track.file_reference
                )
                if not ref:
                    return False
                loc = InputDocumentFileLocation(
                    id=track.doc_id,
                    access_hash=track.access_hash,
                    file_reference=ref,
                    thumb_size="",
                )
                data = await self.get_file_chunk(
                    slot=slot,
                    dc_id=track.dc_id,
                    location=loc,
                    offset=0,
                    limit=4096,
                )
                if data:
                    self.record_slot_read(slot, len(data))
                    return True
            except errors.FloodWaitError as exc:
                self.mark_cooldown(slot, exc.seconds)
            except Exception as exc:
                logger.debug("DC warmup skipped slot=%s dc=%s: %s", slot.key, getattr(track, "dc_id", 0), exc)
            return False

        for slot in target_slots:
            for track in samples:
                if await _warm_one(slot, track):
                    warmed += 1
            await asyncio.sleep(0.15)
        if warmed:
            logger.info("Warmed %d Telegram DC sender link(s) across %d slot(s)", warmed, len(target_slots))
        return warmed

    async def fetch_messages_batch(self, chat_id: Any, msg_ids: list[int]) -> list[Any]:
        """Batch lookup channel messages (channels.getMessages) via Bot pool first, keeping user idle."""
        if not msg_ids:
            return []
        bots_exist = any(s.is_bot for s in self._slots.values())
        attempts = max(2, len(self._slots) + 1)
        prefer_user = False
        last_exc: Optional[Exception] = None
        for _ in range(attempts):
            slot = self.acquire_stream_slot(prefer_user=prefer_user)
            try:
                res = await asyncio.wait_for(
                    slot.client.get_messages(chat_id, ids=msg_ids), timeout=20.0
                )
                slot.last_active_at = time.time()
                return list(res or [])
            except errors.FloodWaitError as exc:
                self.mark_cooldown(slot, exc.seconds)
                last_exc = exc
                if not slot.is_bot:
                    raise
                if not self.has_healthy_bot(exclude_key=slot.key):
                    if not bots_exist:
                        prefer_user = True
                    else:
                        raise
            except Exception as exc:
                self.mark_cooldown(slot, 5, is_flood=False)
                last_exc = exc
                if slot.is_bot and getattr(self.cfg, "allow_user_fallback_on_bot_flood", False):
                    prefer_user = True
            finally:
                self.release_stream_slot(slot)
        if last_exc is not None:
            raise last_exc
        return []

    async def download_cover_bytes(
        self, chat_id: int, msg_id: int, is_photo: bool, thumb_size_type: str = ""
    ) -> Optional[bytes]:
        """Download full photo or document thumbnail via Bot pool first, falling back to user only if needed."""
        thumb_arg: Any = thumb_size_type if thumb_size_type else -1
        attempts = max(2, min(6, len(self._slots) + 2))
        prefer_user = False
        for _ in range(attempts):
            slot = self.acquire_stream_slot(prefer_user=prefer_user)
            try:
                msg = await asyncio.wait_for(slot.client.get_messages(chat_id, ids=msg_id), timeout=15.0)
                if not msg or not getattr(msg, "media", None):
                    return None
                if is_photo:
                    data = await asyncio.wait_for(slot.client.download_media(msg, file=bytes), timeout=20.0)
                else:
                    data = await asyncio.wait_for(
                        slot.client.download_media(msg, file=bytes, thumb=thumb_arg), timeout=20.0
                    )
                if data:
                    raw = bytes(data)
                    self.record_slot_read(slot, len(raw))
                    return raw
                return None
            except errors.FloodWaitError as exc:
                self.mark_cooldown(slot, exc.seconds)
                if slot.is_bot and not self.has_healthy_bot(exclude_key=slot.key):
                    prefer_user = True
            except Exception as exc:
                self.mark_cooldown(slot, 5, is_flood=False)
                logger.debug("Cover download failed on slot=%s msg=%s: %s", slot.key, msg_id, exc)
                if slot.is_bot:
                    prefer_user = True
            finally:
                self.release_stream_slot(slot)
        return None
