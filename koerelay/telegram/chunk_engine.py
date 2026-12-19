from __future__ import annotations

import asyncio
from collections import OrderedDict
import hashlib
import logging
import os
from pathlib import Path
import time
from typing import AsyncIterator, Awaitable, Callable, Optional
import zlib

from telethon import errors
from telethon.tl.types import InputDocumentFileLocation, InputPhotoFileLocation

from koerelay.db.repository import DatabaseRepository, TrackLocation
from koerelay.telegram.client_pool import BotCdnRestrictedError, TelegramClientPool

logger = logging.getLogger(__name__)
ChunkCacheKey = tuple[int, int, str, str, int]
_DISK_MAGIC = b"KR01"
_DISK_HEADER_LEN = 8
_MB = 1024 * 1024


def _variant_tag(tg_type: str, thumb_size_type: str) -> str:
    raw = f"{tg_type}:{thumb_size_type}".encode("utf-8")
    return hashlib.blake2b(raw, digest_size=4).hexdigest()


class ByteLRUCache:
    """Strictly byte-bounded in-memory LRU cache with head-block protection on production RAM sizes."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max(0, max_bytes)
        self._entries: OrderedDict[ChunkCacheKey, bytes] = OrderedDict()
        self._current_bytes = 0
        self._lock = asyncio.Lock()

    async def get(self, key: ChunkCacheKey) -> Optional[bytes]:
        async with self._lock:
            val = self._entries.get(key)
            if val is not None:
                self._entries.move_to_end(key)
            return val

    def _evict_one_locked(self) -> None:
        # When running with >=16MB RAM cache, protect offset=0 head blocks up to 25% of RAM budget
        # so large video playback never wipes instant-start headers of frequently played tracks.
        if self.max_bytes >= 16 * _MB and len(self._entries) > 1:
            head_budget = self.max_bytes // 4
            head_bytes = sum(len(v) for k, v in self._entries.items() if k[4] == 0)
            for k in list(self._entries.keys()):
                if k[4] != 0 or head_bytes > head_budget:
                    evicted = self._entries.pop(k)
                    self._current_bytes = max(0, self._current_bytes - len(evicted))
                    return
        _, evicted = self._entries.popitem(last=False)
        self._current_bytes = max(0, self._current_bytes - len(evicted))

    async def put(self, key: ChunkCacheKey, data: bytes) -> None:
        if not data or self.max_bytes <= 0:
            return
        # Guard against single oversized payload evicting the entire hot window.
        if len(data) > max(1024 * 1024, self.max_bytes // 2):
            return
        async with self._lock:
            if key in self._entries:
                old = self._entries.pop(key)
                self._current_bytes = max(0, self._current_bytes - len(old))
            self._entries[key] = data
            self._current_bytes += len(data)
            while self._current_bytes > self.max_bytes and self._entries:
                self._evict_one_locked()

    async def clear(self) -> None:
        async with self._lock:
            self._entries.clear()
            self._current_bytes = 0

    def stats(self) -> dict[str, int]:
        return {
            "entries": len(self._entries),
            "bytes": self._current_bytes,
            "max_bytes": self.max_bytes,
        }


ChunkFetcher = Callable[[int, InputDocumentFileLocation | InputPhotoFileLocation, int, int, bool], Awaitable[bytes]]
RefRefresher = Callable[[int, int], Awaitable[Optional[bytes]]]


def _drain_fut_exception(fut: asyncio.Future[bytes]) -> None:
    if not fut.cancelled():
        try:
            fut.exception()
        except Exception:
            pass


class DiskChunkLRUCache:
    """Strictly byte-bounded NVMe/disk LRU cache for aligned MTProto media blocks with CRC32 verification."""

    def __init__(self, cache_dir: str | Path, max_bytes: int) -> None:
        self.cache_dir = Path(cache_dir)
        self.max_bytes = max(0, max_bytes)
        self._entries: OrderedDict[ChunkCacheKey, int] = OrderedDict()
        self._current_bytes = 0
        self._lock = asyncio.Lock()
        if self.max_bytes > 0:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            self._scan_existing()

    def _scan_existing(self) -> None:
        items: list[tuple[float, ChunkCacheKey, int]] = []
        for entry in self.cache_dir.iterdir():
            if not entry.is_file():
                continue
            if entry.suffix == ".tmp":
                try:
                    entry.unlink()
                except OSError:
                    pass
                continue
            if entry.suffix != ".blk":
                continue
            parts = entry.stem.split("_")
            if len(parts) != 4 or not parts[0].lstrip("-").isdigit() or not parts[1].lstrip("-").isdigit() or not parts[3].lstrip("-").isdigit():
                try:
                    entry.unlink()
                except OSError:
                    pass
                continue
            try:
                st = entry.stat()
                key: ChunkCacheKey = (int(parts[0]), int(parts[1]), parts[2], "", int(parts[3]))
                items.append((st.st_mtime, key, st.st_size))
            except OSError:
                continue
        items.sort(key=lambda item: item[0])
        for _, key, sz in items:
            payload_sz = max(0, sz - _DISK_HEADER_LEN)
            self._entries[key] = payload_sz
            self._current_bytes += payload_sz
        self._evict_locked()

    @staticmethod
    def _disk_key(key: ChunkCacheKey) -> ChunkCacheKey:
        return (key[0], key[1], _variant_tag(key[2], key[3]), "", key[4])

    def _path_for(self, dkey: ChunkCacheKey) -> Path:
        return self.cache_dir / f"{dkey[0]}_{dkey[1]}_{dkey[2]}_{dkey[4]}.blk"

    async def get(self, key: ChunkCacheKey) -> Optional[bytes]:
        if self.max_bytes <= 0:
            return None
        dkey = self._disk_key(key)
        async with self._lock:
            if dkey not in self._entries:
                return None
            p = self._path_for(dkey)
            if not p.exists():
                self._current_bytes = max(0, self._current_bytes - self._entries.pop(dkey, 0))
                return None
            try:
                raw = await asyncio.to_thread(p.read_bytes)
                if len(raw) <= _DISK_HEADER_LEN or raw[:4] != _DISK_MAGIC:
                    raise ValueError("Missing disk chunk header")
                expected_crc = int.from_bytes(raw[4:8], "big")
                payload = raw[_DISK_HEADER_LEN:]
                if (zlib.crc32(payload) & 0xFFFFFFFF) != expected_crc:
                    raise ValueError("Disk chunk CRC32 mismatch")
                self._entries.move_to_end(dkey)
                return payload
            except (OSError, ValueError):
                self._current_bytes = max(0, self._current_bytes - self._entries.pop(dkey, 0))
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
                return None

    async def put(self, key: ChunkCacheKey, data: bytes) -> None:
        if not data or self.max_bytes <= 0 or len(data) > self.max_bytes:
            return
        dkey = self._disk_key(key)
        framed = _DISK_MAGIC + (zlib.crc32(data) & 0xFFFFFFFF).to_bytes(4, "big") + data
        async with self._lock:
            p = self._path_for(dkey)
            tmp = self.cache_dir / f"{dkey[0]}_{dkey[1]}_{dkey[2]}_{dkey[4]}.{os.getpid()}.tmp"

            def _write_atomic() -> None:
                try:
                    tmp.write_bytes(framed)
                    os.replace(tmp, p)
                finally:
                    tmp.unlink(missing_ok=True)

            try:
                await asyncio.to_thread(_write_atomic)
            except OSError as exc:
                logger.warning("Disk chunk write failed %s: %s", p, exc)
                return
            if dkey in self._entries:
                self._current_bytes = max(0, self._current_bytes - self._entries.pop(dkey))
            self._entries[dkey] = len(data)
            self._current_bytes += len(data)
            self._evict_locked()

    async def invalidate(self, key: ChunkCacheKey) -> None:
        if self.max_bytes <= 0:
            return
        dkey = self._disk_key(key)
        async with self._lock:
            if dkey in self._entries:
                self._current_bytes = max(0, self._current_bytes - self._entries.pop(dkey, 0))
            p = self._path_for(dkey)
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    def _evict_locked(self) -> None:
        while self._current_bytes > self.max_bytes and self._entries:
            dkey, sz = self._entries.popitem(last=False)
            self._current_bytes = max(0, self._current_bytes - sz)
            p = self._path_for(dkey)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    def stats(self) -> dict[str, int]:
        return {
            "entries": len(self._entries),
            "bytes": self._current_bytes,
            "max_bytes": self.max_bytes,
        }

    async def clear(self) -> int:
        if self.max_bytes <= 0 or not self.cache_dir.exists():
            return 0
        async with self._lock:
            removed = len(self._entries)
            self._entries.clear()
            self._current_bytes = 0
            for entry in self.cache_dir.iterdir():
                if entry.is_file() and entry.suffix in (".blk", ".tmp"):
                    try:
                        entry.unlink()
                    except OSError:
                        pass
            return removed


_MOOV_TAIL_EXTS = frozenset({"mp4", "m4a", "m4v", "mov", "m4b"})


class MTProtoChunkEngine:
    """512KB/1MB-aligned MTProto byte-range streamer with RAM+Disk LRU, single-flight coalescing & auto failover."""

    def __init__(
        self,
        *,
        repo: DatabaseRepository,
        pool: Optional[TelegramClientPool],
        chunk_size_kb: int = 512,
        cache_max_mb: int = 64,
        disk_cache_dir: str | Path = "./data/stream_cache",
        disk_cache_max_mb: int = 0,
        prefetch_blocks: int = 2,
        flood_sleep_threshold: int = 60,
        chunk_fetcher: Optional[ChunkFetcher] = None,
        ref_refresher: Optional[RefRefresher] = None,
    ) -> None:
        self.repo = repo
        self.pool = pool
        self.block_size = chunk_size_kb * 1024
        if self.block_size % 4096 != 0:
            raise ValueError("block_size must be a multiple of 4096")
        self.cache = ByteLRUCache(cache_max_mb * 1024 * 1024)
        self.disk_cache = DiskChunkLRUCache(disk_cache_dir, disk_cache_max_mb * 1024 * 1024)
        self.prefetch_blocks = max(0, prefetch_blocks)
        self.flood_sleep_threshold = flood_sleep_threshold
        self._chunk_fetcher = chunk_fetcher
        self._ref_refresher = ref_refresher

        bot_count = max(1, int(getattr(pool, "bot_count", 0) or 0))
        self._inflight: dict[ChunkCacheKey, asyncio.Future[bytes]] = {}
        self._inflight_lock = asyncio.Lock()
        self._fetch_sem = asyncio.Semaphore(max(16, bot_count * 4))
        self._prefetch_sem = asyncio.Semaphore(max(6, bot_count * 2))
        self._max_bg_tasks = max(16, bot_count * 6)
        self._track_last_block: OrderedDict[tuple[int, int, str], int] = OrderedDict()
        self._track_seq_gen: dict[tuple[int, int, str], int] = {}
        self._ref_locks: dict[tuple[int, int], asyncio.Lock] = {}
        self._bg_tasks: set[asyncio.Task[None]] = set()

    async def close(self) -> None:
        tasks = list(self._bg_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()
        self._inflight.clear()
        self._ref_locks.clear()
        await self.cache.clear()

    async def clear_caches(self) -> dict[str, int]:
        mem_entries = self.cache.stats().get("entries", 0)
        await self.cache.clear()
        disk_entries = await self.disk_cache.clear()
        return {"mem_cleared": int(mem_entries), "disk_cleared": int(disk_entries)}

    async def stream_range(
        self, track: TrackLocation, start: int, end: int
    ) -> AsyncIterator[bytes]:
        """Yield exact byte slice [start, end] (inclusive) from aligned MTProto chunks."""
        if start < 0 or end < start or end >= track.size:
            raise ValueError(f"Invalid range {start}-{end} for size {track.size}")

        is_sequential_or_bulk = (end - start + 1) >= min(65536, track.size)
        track_seq_key = (track.dc_id, track.doc_id, track.tg_type)
        cursor = start
        while cursor <= end:
            block_offset = (cursor // self.block_size) * self.block_size
            block_data = await self._get_block(track, block_offset)
            expected_len = min(self.block_size, track.size - block_offset)
            if len(block_data) < expected_len and track.tg_type != "photo":
                raise RuntimeError(f"Short media block at offset={block_offset}: {len(block_data)} < {expected_len}")
            if not block_data:
                break

            prev_offset = self._track_last_block.get(track_seq_key)
            is_seek_jump = (
                cursor == start
                and block_offset != 0
                and prev_offset is not None
                and block_offset != prev_offset
                and block_offset != prev_offset + self.block_size
            )
            if is_seek_jump:
                self._track_seq_gen[track_seq_key] = self._track_seq_gen.get(track_seq_key, 0) + 1
            seq_gen = self._track_seq_gen.get(track_seq_key, 0)
            is_advancing = (
                block_offset == 0
                or cursor > start
                or (prev_offset is not None and block_offset == prev_offset + self.block_size)
            )
            self._track_last_block[track_seq_key] = block_offset
            self._track_last_block.move_to_end(track_seq_key)
            while len(self._track_last_block) > 512:
                evicted_key, _ = self._track_last_block.popitem(last=False)
                self._track_seq_gen.pop(evicted_key, None)

            if (is_sequential_or_bulk or cursor > start) and self.prefetch_blocks > 0:
                ahead = self.prefetch_blocks if is_advancing else min(1, self.prefetch_blocks)
                tail_offset: Optional[int] = None
                if (
                    block_offset == 0
                    and track.size > self.block_size
                    and track.ext.lower().lstrip(".") in _MOOV_TAIL_EXTS
                ):
                    tail_offset = ((track.size - 1) // self.block_size) * self.block_size
                await self._schedule_prefetch(
                    track,
                    block_offset,
                    max_ahead=ahead,
                    seq_key=track_seq_key,
                    seq_gen=seq_gen,
                    extra_offset=tail_offset,
                )

            slice_start = cursor - block_offset
            slice_end_excl = min(len(block_data), end - block_offset + 1)
            if slice_end_excl <= slice_start:
                if track.tg_type == "photo":
                    break
                raise RuntimeError(f"Invalid slice bounds at offset={block_offset}")

            chunk = block_data[slice_start:slice_end_excl]
            yield chunk
            cursor += len(chunk)

    @staticmethod
    def _cache_key(track: TrackLocation, block_offset: int) -> ChunkCacheKey:
        return (track.dc_id, track.doc_id, track.tg_type, track.thumb_size_type, block_offset)

    async def _schedule_prefetch(
        self,
        track: TrackLocation,
        current_block_offset: int,
        *,
        max_ahead: Optional[int] = None,
        seq_key: Optional[tuple[int, int, str]] = None,
        seq_gen: int = 0,
        extra_offset: Optional[int] = None,
    ) -> None:
        """Warm the next 1..N aligned blocks asynchronously without blocking current chunk delivery."""
        if len(self._bg_tasks) >= self._max_bg_tasks:
            return
        steps = self.prefetch_blocks if max_ahead is None else max(0, min(self.prefetch_blocks, max_ahead))
        if steps <= 0 and extra_offset is None:
            return
        target_offsets: list[int] = []
        for step in range(1, steps + 1):
            next_offset = current_block_offset + step * self.block_size
            if next_offset >= track.size:
                break
            target_offsets.append(next_offset)
        if (
            extra_offset is not None
            and 0 < extra_offset < track.size
            and extra_offset not in target_offsets
        ):
            target_offsets.append(extra_offset)
        loop = asyncio.get_running_loop()
        for next_offset in target_offsets:
            cache_key = self._cache_key(track, next_offset)
            if await self.cache.get(cache_key) is not None:
                continue
            async with self._inflight_lock:
                existing = self._inflight.get(cache_key)
                if existing is not None and not existing.done():
                    continue
                if len(self._bg_tasks) >= self._max_bg_tasks:
                    break
                task = loop.create_task(
                    self._prefetch_block_safe(
                        track,
                        next_offset,
                        seq_key=seq_key,
                        expected_gen=seq_gen,
                    )
                )
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

    async def _prefetch_block_safe(
        self,
        track: TrackLocation,
        block_offset: int,
        *,
        seq_key: Optional[tuple[int, int, str]] = None,
        expected_gen: int = 0,
    ) -> None:
        try:
            if seq_key is not None and self._track_seq_gen.get(seq_key, 0) != expected_gen:
                return
            async with self._prefetch_sem:
                if seq_key is not None and self._track_seq_gen.get(seq_key, 0) != expected_gen:
                    return
                await self._get_block(track, block_offset)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Background prefetch skipped offset=%s: %s", block_offset, exc)

    async def _get_block(self, track: TrackLocation, block_offset: int) -> bytes:
        cache_key = self._cache_key(track, block_offset)
        cached = await self.cache.get(cache_key)
        if cached is not None:
            return cached
        disk_cached = await self.disk_cache.get(cache_key)
        if disk_cached is not None:
            expected_len = min(self.block_size, track.size - block_offset) if track.size > block_offset else len(disk_cached)
            if track.tg_type != "photo" and len(disk_cached) < expected_len:
                await self.disk_cache.invalidate(cache_key)
            else:
                await self.cache.put(cache_key, disk_cached)
                return disk_cached

        async with self._inflight_lock:
            fut = self._inflight.get(cache_key)
            if fut is None or fut.done():
                loop = asyncio.get_running_loop()
                fut = loop.create_future()
                fut.add_done_callback(_drain_fut_exception)
                self._inflight[cache_key] = fut
                task = loop.create_task(self._populate_block(track, block_offset, cache_key, fut))
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)

        # Shield so one aborted HTTP Range request does not cancel the fetch for sibling waiters.
        return await asyncio.shield(fut)

    async def _populate_block(
        self,
        track: TrackLocation,
        block_offset: int,
        cache_key: ChunkCacheKey,
        fut: asyncio.Future[bytes],
    ) -> None:
        try:
            async with self._fetch_sem:
                data = await self._fetch_block_with_recovery(track, block_offset)
            expected_len = min(self.block_size, track.size - block_offset) if track.size > block_offset else len(data)
            if len(data) < expected_len and track.tg_type != "photo":
                raise RuntimeError(f"Short chunk received ({len(data)} < {expected_len})")
            if not data:
                raise RuntimeError("Empty chunk received")
            await self.cache.put(cache_key, data)
            await self.disk_cache.put(cache_key, data)
            if not fut.done():
                fut.set_result(data)
        except BaseException as exc:
            if not fut.done():
                fut.set_exception(exc)
        finally:
            async with self._inflight_lock:
                if self._inflight.get(cache_key) is fut:
                    self._inflight.pop(cache_key, None)

    @staticmethod
    def _build_location(
        track: TrackLocation, file_reference: bytes
    ) -> InputDocumentFileLocation | InputPhotoFileLocation:
        if track.tg_type == "photo":
            return InputPhotoFileLocation(
                id=track.doc_id,
                access_hash=track.access_hash,
                file_reference=file_reference,
                thumb_size=track.thumb_size_type or "y",
            )
        return InputDocumentFileLocation(
            id=track.doc_id,
            access_hash=track.access_hash,
            file_reference=file_reference,
            thumb_size="",
        )

    @staticmethod
    def _aligned_req_limit(cur_offset: int, rem: int, block_size: int) -> int:
        mb_rem = _MB - (cur_offset % _MB)
        cap = min(block_size, mb_rem, _MB)
        # Pick largest 4KB-aligned power-of-2 divisor of 1MB <= cap (or smallest >= rem if possible).
        limit = 4096
        while limit * 2 <= cap and limit < rem:
            limit *= 2
        return limit

    async def _fetch_block_with_recovery(
        self, track: TrackLocation, block_offset: int
    ) -> bytes:
        prefer_user = False
        refreshed_user_ref = False
        force_bot_ref_refresh = False
        user_ref = track.file_reference

        expected_len = (
            min(self.block_size, track.size - block_offset)
            if track.size > block_offset
            else self.block_size
        )
        buf = bytearray()

        while len(buf) < expected_len:
            cur_offset = block_offset + len(buf)
            rem = expected_len - len(buf)
            req_limit = self._aligned_req_limit(cur_offset, rem, self.block_size)
            part: Optional[bytes] = None

            for attempt in range(6):
                if self._chunk_fetcher is not None:
                    loc = self._build_location(track, user_ref)
                    try:
                        fetched = await self._chunk_fetcher(
                            track.dc_id, loc, cur_offset, req_limit, prefer_user
                        )
                        if not fetched:
                            if track.tg_type == "photo" and len(buf) > 0:
                                part = b""
                                break
                            raise ConnectionError("Empty chunk returned by upstream")
                        part = fetched
                        break
                    except BotCdnRestrictedError:
                        prefer_user = True
                        continue
                    except (errors.FileReferenceExpiredError, errors.FilerefUpgradeNeededError):
                        if refreshed_user_ref:
                            raise
                        refreshed_user_ref = True
                        new_ref = await self._refresh_file_reference(track.chat_id, track.msg_id)
                        if not new_ref:
                            raise
                        user_ref = new_ref
                        track.file_reference = new_ref
                        continue
                    except errors.FloodWaitError as exc:
                        if exc.seconds <= self.flood_sleep_threshold and attempt < 5:
                            logger.warning("FloodWait %ss during chunk fetch, sleeping", exc.seconds)
                            await asyncio.sleep(exc.seconds + 0.5)
                            continue
                        raise
                    except (
                        ConnectionError,
                        OSError,
                        TimeoutError,
                        asyncio.TimeoutError,
                        errors.TimedOutError,
                        errors.ServerError,
                        errors.RpcCallFailError,
                    ) as exc:
                        if attempt >= 5:
                            raise
                        logger.warning("Transient chunk fetch error (attempt %d): %s", attempt + 1, exc)
                        prefer_user = True
                        await asyncio.sleep(min(2.0, 0.3 * (attempt + 1)))
                        continue

                if self.pool is None:
                    raise RuntimeError("TelegramClientPool is not configured")

                slot = self.pool.acquire_stream_slot(prefer_user=prefer_user)
                allow_user_fb = bool(
                    getattr(getattr(self.pool, "cfg", None), "allow_user_fallback_on_bot_flood", True)
                )
                try:
                    cooldown_rem = float(getattr(slot, "cooldown_until", 0.0)) - time.monotonic()
                    if slot.is_bot and cooldown_rem > 0:
                        if cooldown_rem > self.flood_sleep_threshold:
                            raise errors.FloodWaitError(request=None, capture=int(cooldown_rem))
                        await asyncio.sleep(min(cooldown_rem, 5.0))
                    if slot.is_bot:
                        # Telegram file_reference is per-session; never reuse user_client's ref on bot slots.
                        bot_ref = await self.pool.get_slot_file_reference(
                            slot,
                            track.chat_id,
                            track.msg_id,
                            force_refresh=force_bot_ref_refresh,
                        )
                        if not bot_ref:
                            prefer_user = True
                            continue
                        active_ref = bot_ref
                    else:
                        active_ref = user_ref

                    loc = self._build_location(track, active_ref)
                    fetched = await self.pool.get_file_chunk(
                        slot=slot,
                        dc_id=track.dc_id,
                        location=loc,
                        offset=cur_offset,
                        limit=req_limit,
                    )
                    if not fetched:
                        if track.tg_type == "photo" and len(buf) > 0:
                            part = b""
                            break
                        raise ConnectionError("Empty chunk returned by Telegram")
                    if hasattr(self.pool, "record_slot_read"):
                        self.pool.record_slot_read(slot, len(fetched))
                    part = fetched
                    break
                except BotCdnRestrictedError:
                    prefer_user = True
                    continue
                except (errors.FileReferenceExpiredError, errors.FilerefUpgradeNeededError):
                    if slot.is_bot:
                        if not force_bot_ref_refresh:
                            force_bot_ref_refresh = True
                        else:
                            prefer_user = True
                        continue
                    if refreshed_user_ref:
                        raise
                    refreshed_user_ref = True
                    new_ref = await self._refresh_file_reference(track.chat_id, track.msg_id)
                    if not new_ref:
                        raise
                    user_ref = new_ref
                    track.file_reference = new_ref
                    continue
                except errors.FloodWaitError as exc:
                    self.pool.mark_cooldown(slot, exc.seconds)
                    if slot.is_bot:
                        has_healthy = hasattr(self.pool, "has_healthy_bot") and self.pool.has_healthy_bot(
                            exclude_key=slot.key
                        )
                        if has_healthy:
                            logger.warning(
                                "Bot %s FloodWait %ss; switching immediately to healthy bot",
                                slot.key,
                                exc.seconds,
                            )
                            continue
                        logger.warning("Bot %s FloodWait %ss; cooling bot down", slot.key, exc.seconds)
                        if exc.seconds <= self.flood_sleep_threshold and attempt < 5:
                            await asyncio.sleep(min(exc.seconds + 0.5, 5.0))
                            continue
                        raise
                    if exc.seconds <= self.flood_sleep_threshold and attempt < 5:
                        logger.warning("User FloodWait %ss during chunk fetch, sleeping", exc.seconds)
                        await asyncio.sleep(exc.seconds + 0.5)
                        continue
                    raise
                except (
                    ConnectionError,
                    OSError,
                    TimeoutError,
                    asyncio.TimeoutError,
                    errors.TimedOutError,
                    errors.ServerError,
                    errors.RpcCallFailError,
                ) as exc:
                    self.pool.mark_cooldown(slot, 5)
                    if hasattr(self.pool, "record_slot_failure"):
                        self.pool.record_slot_failure(slot)
                    if slot.is_bot and allow_user_fb:
                        prefer_user = True
                    if attempt >= 5:
                        raise
                    logger.warning(
                        "Stream slot=%s transient error at offset=%s (attempt %d/6): %s",
                        slot.key,
                        cur_offset,
                        attempt + 1,
                        exc,
                    )
                    await asyncio.sleep(min(2.0, 0.25 * (attempt + 1)))
                    continue
                finally:
                    self.pool.release_stream_slot(slot)

            if part is None:
                raise RuntimeError("Failed to fetch chunk after retries")
            if not part:
                break
            buf.extend(part)
            # Stop if Telegram reached EOF before requested length.
            if len(part) < req_limit and (cur_offset + len(part)) >= track.size:
                break

        if len(buf) < expected_len and track.tg_type != "photo":
            raise RuntimeError(f"Incomplete chunk at offset={block_offset}: {len(buf)} < {expected_len}")
        if not buf:
            raise RuntimeError(f"Empty chunk at offset={block_offset}")
        return bytes(buf[:expected_len])

    async def _refresh_file_reference(self, chat_id: int, msg_id: int) -> Optional[bytes]:
        key = (chat_id, msg_id)
        lock = self._ref_locks.setdefault(key, asyncio.Lock())
        async with lock:
            if self._ref_refresher is not None:
                new_ref = await self._ref_refresher(chat_id, msg_id)
            elif self.pool is not None:
                new_ref = await self.pool.refresh_message_media(chat_id, msg_id)
            else:
                new_ref = None
            if new_ref:
                await self.repo.update_file_reference(chat_id, msg_id, new_ref)
            self._ref_locks.pop(key, None)
            return new_ref
