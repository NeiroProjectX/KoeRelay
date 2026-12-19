import pytest

from koerelay.storage.cover_cache import CoverLRUCache


@pytest.mark.asyncio
async def test_cover_cache_mem_and_disk_lru_eviction(tmp_path) -> None:
    # 1MB disk, 1MB mem caps via direct byte override to keep test tiny & fast
    cache = CoverLRUCache(cache_dir=tmp_path / "covers", max_disk_mb=1, max_mem_mb=1)
    cache.max_disk_bytes = 250
    cache.max_mem_bytes = 150

    await cache.put(1, b"a" * 100)
    await cache.put(2, b"b" * 100)
    # Mem limit (150) evicts work 1 from RAM, while both 1 and 2 fit on disk (200 <= 250)
    assert cache.stats()["mem_bytes"] == 100
    assert cache.stats()["disk_bytes"] == 200

    # Reading work 1 restores it from disk into RAM (evicting 2 from RAM)
    got1 = await cache.get(1)
    assert got1 == b"a" * 100
    assert cache.stats()["mem_bytes"] == 100

    # Putting work 3 (100B) pushes disk from 300 > 250 -> evicts LRU disk entry (work 2)
    await cache.put(3, b"c" * 100)
    assert cache.stats()["disk_bytes"] == 200
    assert await cache.get(2) is None
    assert await cache.get(3) == b"c" * 100

    await cache.invalidate(3)
    assert await cache.get(3) is None
    assert cache.stats()["disk_bytes"] == 100
