import asyncio
from pathlib import Path

import pytest
from telethon import errors

from koerelay.db.repository import DatabaseRepository, TrackLocation
from koerelay.telegram.chunk_engine import MTProtoChunkEngine
from koerelay.telegram.client_pool import BotCdnRestrictedError


def _make_payload(size: int) -> bytes:
    # Deterministic non-repeating pattern across block boundaries
    return bytes((i * 31 + 7) % 251 for i in range(size))


@pytest.mark.asyncio
async def test_chunk_engine_range_coalescing_eviction_and_recovery(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "chunk_test.db")
    await repo.init()

    block_kb = 64  # 64KB = 16 * 4096 bytes (valid aligned block)
    block_size = block_kb * 1024
    total_size = block_size * 2 + 12345  # ~140KB across 3 blocks
    full_blob = _make_payload(total_size)

    fetch_calls: list[tuple[int, int, bool]] = []
    raise_ref_once = True
    raise_cdn_once = True

    async def fake_fetcher(dc_id, loc, offset: int, limit: int, prefer_user: bool) -> bytes:
        nonlocal raise_ref_once, raise_cdn_once
        fetch_calls.append((offset, limit, prefer_user))
        if raise_cdn_once:
            raise_cdn_once = False
            raise BotCdnRestrictedError("CDN redirect forbidden for bot")
        if raise_ref_once:
            raise_ref_once = False
            raise errors.FileReferenceExpiredError(request=None)
        return full_blob[offset : offset + limit]

    async def fake_refresher(chat_id: int, msg_id: int) -> bytes:
        return b"refreshed-file-ref"

    # Cache cap = 1MB; let's override cache max_bytes to 1 block for strict eviction test after streaming
    engine = MTProtoChunkEngine(
        repo=repo,
        pool=None,
        chunk_size_kb=block_kb,
        cache_max_mb=1,
        prefetch_blocks=0,
        chunk_fetcher=fake_fetcher,
        ref_refresher=fake_refresher,
    )

    track = TrackLocation(
        work_id=1,
        file_index=0,
        chat_id=-1001,
        msg_id=50,
        media_kind="audio",
        title="audio.flac",
        ext="flac",
        mime_type="audio/flac",
        size=total_size,
        duration=10.0,
        tg_type="document",
        doc_id=999,
        access_hash=888,
        dc_id=4,
        file_reference=b"stale-ref",
        file_ref_updated_at=0,
        thumb_size_type="",
    )

    try:
        # 1. Exact cross-block Range [block_size - 10, block_size + 25] (36 bytes)
        parts = [
            chunk
            async for chunk in engine.stream_range(track, block_size - 10, block_size + 25)
        ]
        assert b"".join(parts) == full_blob[block_size - 10 : block_size + 26]
        # Verify recovery switched to prefer_user=True and refreshed file_reference
        assert any(call[2] is True for call in fetch_calls)

        # 2. Single-flight coalescing on uncached block 2 (offset = 2 * block_size)
        before_calls = len(fetch_calls)
        gate = asyncio.Event()
        real_fetcher = fake_fetcher

        async def slow_fetcher(dc_id, loc, offset: int, limit: int, prefer_user: bool) -> bytes:
            await asyncio.sleep(0.03)
            return await real_fetcher(dc_id, loc, offset, limit, prefer_user)

        engine._chunk_fetcher = slow_fetcher
        tail_start = 2 * block_size + 100
        tail_end = total_size - 1

        async def read_all(s: int, e: int) -> bytes:
            return b"".join([c async for c in engine.stream_range(track, s, e)])

        r1, r2, r3 = await asyncio.gather(
            read_all(tail_start, tail_end),
            read_all(tail_start + 5, tail_end),
            read_all(tail_start + 10, tail_end),
        )
        assert r1 == full_blob[tail_start : tail_end + 1]
        assert r2 == full_blob[tail_start + 5 : tail_end + 1]
        assert r3 == full_blob[tail_start + 10 : tail_end + 1]
        # All 3 concurrent readers shared a single MTProto fetch for block 2!
        assert len(fetch_calls) - before_calls == 1

        # 3. Cache LRU cap check
        assert engine.cache.stats()["bytes"] <= engine.cache.max_bytes

        # 4. Partial Telegram sub-block response (< block_size before EOF) loops cleanly
        await engine.cache.clear()

        async def short_read_fetcher(dc_id, loc, offset: int, limit: int, prefer_user: bool) -> bytes:
            # Return at most 16KB per MTProto getFile call even if 64KB was requested.
            step = min(16384, limit)
            return full_blob[offset : offset + step]

        engine._chunk_fetcher = short_read_fetcher
        assembled = await read_all(0, total_size - 1)
        assert len(assembled) == total_size
        assert assembled == full_blob
    finally:
        await engine.close()
        await repo.close()


@pytest.mark.asyncio
async def test_chunk_engine_bot_uses_own_file_reference_and_user_fallback(tmp_path: Path) -> None:
    from koerelay.telegram.client_pool import PoolClientSlot

    repo = DatabaseRepository(tmp_path / "pool_ref_test.db")
    await repo.init()

    payload = _make_payload(8192)
    bot_slot = PoolClientSlot(key="bot_0", client=None, is_bot=True)  # type: ignore[arg-type]
    user_slot = PoolClientSlot(key="user", client=None, is_bot=False)  # type: ignore[arg-type]

    seen_calls: list[tuple[str, bytes]] = []
    bot_cdn_block = False

    class FakePool:
        def acquire_stream_slot(self, prefer_user: bool = False) -> PoolClientSlot:
            slot = user_slot if prefer_user else bot_slot
            slot.active_streams += 1
            return slot

        def release_stream_slot(self, slot: PoolClientSlot) -> None:
            slot.active_streams = max(0, slot.active_streams - 1)

        def mark_cooldown(self, slot: PoolClientSlot, seconds: int) -> None:
            pass

        async def get_slot_file_reference(
            self, slot: PoolClientSlot, chat_id: int, msg_id: int, *, force_refresh: bool = False
        ) -> bytes:
            assert slot.is_bot
            return b"bot-0-own-ref"

        async def get_file_chunk(
            self, *, slot: PoolClientSlot, dc_id: int, location, offset: int, limit: int
        ) -> bytes:
            seen_calls.append((slot.key, location.file_reference))
            if slot.is_bot:
                if location.file_reference != b"bot-0-own-ref":
                    raise errors.FileReferenceExpiredError(request=None)
                if bot_cdn_block:
                    raise BotCdnRestrictedError("CDN")
            else:
                if location.file_reference != b"user-own-ref":
                    raise errors.FileReferenceExpiredError(request=None)
            return payload[offset : offset + limit]

        async def refresh_message_media(self, chat_id: int, msg_id: int) -> bytes:
            return b"user-own-ref"

    engine = MTProtoChunkEngine(
        repo=repo,
        pool=FakePool(),  # type: ignore[arg-type]
        chunk_size_kb=64,
        cache_max_mb=1,
    )
    track = TrackLocation(
        work_id=10,
        file_index=152,
        chat_id=-1001234567890,
        msg_id=152,
        media_kind="audio",
        title="01.mp3",
        ext="mp3",
        mime_type="audio/mpeg",
        size=len(payload),
        duration=120.0,
        tg_type="document",
        doc_id=777,
        access_hash=888,
        dc_id=5,
        file_reference=b"user-own-ref",
        file_ref_updated_at=0,
        thumb_size_type="",
    )

    try:
        # 1. Bot stream gets bot-0-own-ref instead of user-own-ref and succeeds immediately
        got = b"".join([c async for c in engine.stream_range(track, 0, len(payload) - 1)])
        assert got == payload
        assert seen_calls[0] == ("bot_0", b"bot-0-own-ref")

        # 2. Bot hits FileCdnRedirect -> cleanly falls back to user slot with user-own-ref
        await engine.cache.clear()
        bot_cdn_block = True
        got2 = b"".join([c async for c in engine.stream_range(track, 0, 1023)])
        assert got2 == payload[:1024]
        assert seen_calls[-1] == ("user", b"user-own-ref")
    finally:
        await engine.close()
        await repo.close()


@pytest.mark.asyncio
async def test_chunk_engine_read_ahead_prefetch_and_probe_skip(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "prefetch_test.db")
    await repo.init()

    block_kb = 64
    block_size = block_kb * 1024
    total_size = block_size * 4
    full_blob = _make_payload(total_size)
    fetched_offsets: list[int] = []

    async def fake_fetcher(dc_id, loc, offset: int, limit: int, prefer_user: bool) -> bytes:
        fetched_offsets.append(offset)
        await asyncio.sleep(0.01)
        return full_blob[offset : offset + limit]

    engine = MTProtoChunkEngine(
        repo=repo,
        pool=None,
        chunk_size_kb=block_kb,
        cache_max_mb=1,
        prefetch_blocks=2,
        chunk_fetcher=fake_fetcher,
    )
    track = TrackLocation(
        work_id=1,
        file_index=0,
        chat_id=-1001,
        msg_id=50,
        media_kind="audio",
        title="large.flac",
        ext="flac",
        mime_type="audio/flac",
        size=total_size,
        duration=600.0,
        tg_type="document",
        doc_id=333,
        access_hash=444,
        dc_id=4,
        file_reference=b"ref",
        file_ref_updated_at=0,
        thumb_size_type="",
    )

    try:
        # 1. Tiny 0-1 probe must NOT trigger background prefetch
        probe = b"".join([c async for c in engine.stream_range(track, 0, 1)])
        assert probe == full_blob[:2]
        await asyncio.sleep(0.03)
        assert fetched_offsets == [0]

        # 2. Sequential read on block 0..block_size-1 triggers prefetch of block 1 & block 2
        await engine.cache.clear()
        fetched_offsets.clear()
        b0 = b"".join([c async for c in engine.stream_range(track, 0, block_size - 1)])
        assert b0 == full_blob[:block_size]
        await asyncio.sleep(0.05)
        assert 0 in fetched_offsets
        assert block_size in fetched_offsets
        assert 2 * block_size in fetched_offsets

        # Reading block 1 immediately hits RAM cache with ZERO extra fetches
        count_before = len(fetched_offsets)
        b1 = b"".join([c async for c in engine.stream_range(track, block_size, 2 * block_size - 1)])
        assert b1 == full_blob[block_size : 2 * block_size]
        # Only block 3 might be newly prefetched; block 1 itself wasn't fetched again
        assert fetched_offsets[count_before:].count(block_size) == 0
    finally:
        await engine.close()
        await repo.close()


@pytest.mark.asyncio
async def test_chunk_engine_transient_failover_and_disk_lru_cache(tmp_path: Path) -> None:
    from koerelay.telegram.client_pool import PoolClientSlot

    repo = DatabaseRepository(tmp_path / "failover_disk.db")
    await repo.init()

    block_size = 65536
    total_size = 3 * block_size
    full_blob = _make_payload(total_size)
    bot_slot = PoolClientSlot(key="bot_0", client=None, is_bot=True)  # type: ignore[arg-type]
    user_slot = PoolClientSlot(key="user", client=None, is_bot=False)  # type: ignore[arg-type]

    calls: list[tuple[str, int]] = []

    class FakePool:
        def acquire_stream_slot(self, prefer_user: bool = False) -> PoolClientSlot:
            slot = user_slot if prefer_user else bot_slot
            slot.active_streams += 1
            return slot

        def release_stream_slot(self, slot: PoolClientSlot) -> None:
            slot.active_streams = max(0, slot.active_streams - 1)

        def mark_cooldown(self, slot: PoolClientSlot, seconds: int) -> None:
            pass

        async def get_slot_file_reference(
            self, slot: PoolClientSlot, chat_id: int, msg_id: int, *, force_refresh: bool = False
        ) -> bytes:
            return b"bot_ref"

        async def get_file_chunk(self, *, slot: PoolClientSlot, dc_id: int, location, offset: int, limit: int) -> bytes:
            calls.append((slot.key, offset))
            if slot.is_bot:
                raise TimeoutError("simulated DC5 stall on bot_0")
            return full_blob[offset : offset + limit]

        async def refresh_message_media(self, chat_id: int, msg_id: int) -> bytes:
            return b"user_ref"

    # Configure tiny 128KB (<= 2 blocks) disk cache to verify strict LRU eviction & persistence across RAM clears
    disk_dir = tmp_path / "stream_cache"
    engine = MTProtoChunkEngine(
        repo=repo,
        pool=FakePool(),  # type: ignore[arg-type]
        chunk_size_kb=64,
        cache_max_mb=1,
        disk_cache_dir=disk_dir,
        disk_cache_max_mb=1,
        prefetch_blocks=0,
    )
    engine.disk_cache.max_bytes = 2 * block_size

    track = TrackLocation(
        work_id=1,
        file_index=0,
        chat_id=-1001,
        msg_id=88,
        media_kind="audio",
        title="big.wav",
        ext="wav",
        mime_type="audio/wav",
        size=total_size,
        duration=300.0,
        tg_type="document",
        doc_id=777,
        access_hash=888,
        dc_id=5,
        file_reference=b"user_ref",
        file_ref_updated_at=0,
        thumb_size_type="",
    )

    try:
        got = b"".join([c async for c in engine.stream_range(track, 0, total_size - 1)])
        assert got == full_blob
        assert ("bot_0", 0) in calls
        assert ("user", 0) in calls
        assert engine.disk_cache.stats()["bytes"] == 2 * block_size
        assert engine.disk_cache.stats()["entries"] == 2

        calls_before = len(calls)
        await engine.cache.clear()
        got_tail = b"".join([c async for c in engine.stream_range(track, block_size, total_size - 1)])
        assert got_tail == full_blob[block_size:]
        assert len(calls) == calls_before
    finally:
        await engine.close()
        await repo.close()


@pytest.mark.asyncio
async def test_chunk_engine_instant_bot_failover_mp4_moov_tail_and_head_protection(tmp_path: Path) -> None:
    import time as _time
    from koerelay.config import TelegramConfig
    from koerelay.telegram.chunk_engine import ByteLRUCache
    from koerelay.telegram.client_pool import PoolClientSlot, TelegramClientPool

    repo = DatabaseRepository(tmp_path / "fast_failover.db")
    await repo.init()

    block_size = 65536
    total_size = 4 * block_size
    full_blob = _make_payload(total_size)

    pool = TelegramClientPool(TelegramConfig(session_dir=str(tmp_path / "sess"), allow_user_fallback_on_bot_flood=False))

    class _DummyClient:
        def is_connected(self) -> bool:
            return True

    bot0 = PoolClientSlot(key="bot_0", client=_DummyClient(), is_bot=True)  # type: ignore[arg-type]
    bot1 = PoolClientSlot(key="bot_1", client=_DummyClient(), is_bot=True)  # type: ignore[arg-type]
    user_slot = PoolClientSlot(key="user", client=_DummyClient(), is_bot=False)  # type: ignore[arg-type]
    pool._slots = {"bot_0": bot0, "bot_1": bot1, "user": user_slot}

    fetched: list[tuple[str, int]] = []

    async def fake_get_slot_ref(slot: PoolClientSlot, chat_id: int, msg_id: int, *, force_refresh: bool = False) -> bytes:
        return b"bot_ref"

    async def fake_get_chunk(*, slot: PoolClientSlot, dc_id: int, location, offset: int, limit: int) -> bytes:
        fetched.append((slot.key, offset))
        if slot.key == "bot_0" and offset == 0:
            raise errors.FloodWaitError(request=None, capture=30)
        return full_blob[offset : offset + limit]

    pool.get_slot_file_reference = fake_get_slot_ref  # type: ignore[method-assign]
    pool.get_file_chunk = fake_get_chunk  # type: ignore[method-assign]

    engine = MTProtoChunkEngine(
        repo=repo,
        pool=pool,  # type: ignore[arg-type]
        chunk_size_kb=64,
        cache_max_mb=1,
        prefetch_blocks=1,
    )
    track = TrackLocation(
        work_id=1,
        file_index=0,
        chat_id=-1001,
        msg_id=99,
        media_kind="video",
        title="movie.mp4",
        ext="mp4",
        mime_type="video/mp4",
        size=total_size,
        duration=120.0,
        tg_type="document",
        doc_id=555,
        access_hash=666,
        dc_id=4,
        file_reference=b"user_ref",
        file_ref_updated_at=0,
        thumb_size_type="",
    )

    try:
        t0 = _time.monotonic()
        b0 = b"".join([c async for c in engine.stream_range(track, 0, block_size - 1)])
        elapsed = _time.monotonic() - t0
        assert b0 == full_blob[:block_size]
        assert elapsed < 0.8  # Instant switch to bot_1 with zero FloodWait sleep
        assert bot0.floods == 1
        assert bot1.read_bytes >= block_size
        assert user_slot.read_bytes == 0

        await asyncio.sleep(0.06)
        # Reading block 0 of an .mp4 prefetches block 1 AND the final moov-tail block (3 * block_size).
        offsets_seen = {off for _, off in fetched}
        assert block_size in offsets_seen
        assert 3 * block_size in offsets_seen

        # Verify large ByteLRUCache (>=16MB) protects offset=0 head blocks from sequential block eviction.
        large_cache = ByteLRUCache(16 * 1024 * 1024)
        head_payload = b"H" * (2 * 1024 * 1024)
        await large_cache.put((4, 100, "document", "", 0), head_payload)
        for idx in range(1, 10):
            await large_cache.put((4, 200 + idx, "document", "", 1024 * 1024), b"V" * (2 * 1024 * 1024))
        assert await large_cache.get((4, 100, "document", "", 0)) == head_payload
    finally:
        await engine.close()
        await repo.close()


@pytest.mark.asyncio
async def test_client_pool_cover_and_reconcile_use_bots_first(tmp_path: Path) -> None:
    from koerelay.config import TelegramConfig
    from koerelay.telegram.client_pool import PoolClientSlot, TelegramClientPool

    pool = TelegramClientPool(TelegramConfig(session_dir=str(tmp_path / "sess"), allow_user_fallback_on_bot_flood=False))
    called_by: list[str] = []

    class _MockTGClient:
        def __init__(self, key: str) -> None:
            self.key = key

        def is_connected(self) -> bool:
            return True

        async def get_messages(self, chat_id, ids):
            called_by.append(f"{self.key}:get_messages")
            if isinstance(ids, list):
                return [type("M", (), {"id": mid})() for mid in ids]
            return type("M", (), {"media": type("Med", (), {"photo": True})()})()

        async def download_media(self, msg, file=bytes, thumb=None):
            called_by.append(f"{self.key}:download_media")
            return b"\xff\xd8\xff\xe0BOT_COVER"

    pool._slots = {
        "user": PoolClientSlot(key="user", client=_MockTGClient("user"), is_bot=False),  # type: ignore[arg-type]
        "bot_0": PoolClientSlot(key="bot_0", client=_MockTGClient("bot_0"), is_bot=True),  # type: ignore[arg-type]
    }
    cov = await pool.download_cover_bytes(-1001, 55, is_photo=True)
    assert cov == b"\xff\xd8\xff\xe0BOT_COVER"
    msgs = await pool.fetch_messages_batch(-1001, [1, 2, 3])
    assert len(msgs) == 3
    assert all(c.startswith("bot_0:") for c in called_by)
    assert not any(c.startswith("user:") for c in called_by)
