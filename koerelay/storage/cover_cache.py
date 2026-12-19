from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
import os
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


class CoverLRUCache:
    """Strictly byte-bounded two-tier (RAM + disk) LRU cache for work covers."""

    def __init__(
        self,
        cache_dir: str | Path,
        max_disk_mb: int = 200,
        max_mem_mb: int = 16,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.max_disk_bytes = max(0, max_disk_mb) * 1024 * 1024
        self.max_mem_bytes = max(0, max_mem_mb) * 1024 * 1024

        self._lock = asyncio.Lock()
        self._mem: OrderedDict[int, bytes] = OrderedDict()
        self._mem_bytes = 0
        self._disk: OrderedDict[int, int] = OrderedDict()
        self._disk_bytes = 0
        self._scan_existing_disk()

    def _scan_existing_disk(self) -> None:
        files: list[tuple[float, int, int]] = []
        for entry in self.cache_dir.iterdir():
            if not entry.is_file() or entry.suffix != ".bin":
                continue
            stem = entry.stem
            if not stem.isdigit():
                continue
            try:
                st = entry.stat()
                files.append((st.st_mtime, int(stem), st.st_size))
            except OSError:
                continue
        # Oldest first so newest stay at the tail of OrderedDict.
        files.sort(key=lambda item: item[0])
        for _, work_id, size in files:
            self._disk[work_id] = size
            self._disk_bytes += size
        self._evict_disk_locked()

    def _path_for(self, work_id: int) -> Path:
        return self.cache_dir / f"{work_id}.bin"

    async def get(self, work_id: int) -> Optional[bytes]:
        async with self._lock:
            if work_id in self._mem:
                self._mem.move_to_end(work_id)
                return self._mem[work_id]

            if work_id in self._disk:
                p = self._path_for(work_id)
                if p.exists():
                    data = await asyncio.to_thread(p.read_bytes)
                    self._disk.move_to_end(work_id)
                    self._put_mem_locked(work_id, data)
                    return data
                old_sz = self._disk.pop(work_id, 0)
                self._disk_bytes = max(0, self._disk_bytes - old_sz)
            return None

    async def put(self, work_id: int, data: bytes) -> None:
        if not data:
            return
        async with self._lock:
            self._put_mem_locked(work_id, data)
            if self.max_disk_bytes > 0 and len(data) <= self.max_disk_bytes:
                p = self._path_for(work_id)
                tmp = self.cache_dir / f"{work_id}.tmp"

                def _write_atomic() -> None:
                    try:
                        tmp.write_bytes(data)
                        os.replace(tmp, p)
                    finally:
                        tmp.unlink(missing_ok=True)

                try:
                    await asyncio.to_thread(_write_atomic)
                except OSError as exc:
                    logger.warning("Cover disk write failed %s: %s", p, exc)
                    return
                if work_id in self._disk:
                    self._disk_bytes = max(0, self._disk_bytes - self._disk.pop(work_id))
                self._disk[work_id] = len(data)
                self._disk_bytes += len(data)
                self._evict_disk_locked()

    async def invalidate(self, work_id: int) -> None:
        async with self._lock:
            if work_id in self._mem:
                removed = self._mem.pop(work_id)
                self._mem_bytes = max(0, self._mem_bytes - len(removed))
            if work_id in self._disk:
                sz = self._disk.pop(work_id)
                self._disk_bytes = max(0, self._disk_bytes - sz)
            p = self._path_for(work_id)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass

    async def clear_mem(self) -> None:
        async with self._lock:
            self._mem.clear()
            self._mem_bytes = 0

    async def clear_all(self) -> int:
        async with self._lock:
            removed = len(self._disk)
            self._mem.clear()
            self._mem_bytes = 0
            self._disk.clear()
            self._disk_bytes = 0
            for entry in self.cache_dir.iterdir():
                if entry.is_file() and entry.suffix == ".bin":
                    try:
                        entry.unlink()
                    except OSError:
                        pass
            return removed

    def stats(self) -> dict[str, int]:
        return {
            "mem_entries": len(self._mem),
            "mem_bytes": self._mem_bytes,
            "disk_entries": len(self._disk),
            "disk_bytes": self._disk_bytes,
        }

    def _put_mem_locked(self, work_id: int, data: bytes) -> None:
        if self.max_mem_bytes <= 0 or len(data) > self.max_mem_bytes:
            return
        if work_id in self._mem:
            old = self._mem.pop(work_id)
            self._mem_bytes = max(0, self._mem_bytes - len(old))
        self._mem[work_id] = data
        self._mem_bytes += len(data)
        while self._mem_bytes > self.max_mem_bytes and self._mem:
            _, evicted = self._mem.popitem(last=False)
            self._mem_bytes = max(0, self._mem_bytes - len(evicted))

    def _evict_disk_locked(self) -> None:
        while self._disk_bytes > self.max_disk_bytes and self._disk:
            wid, sz = self._disk.popitem(last=False)
            self._disk_bytes = max(0, self._disk_bytes - sz)
            p = self._path_for(wid)
            if p.exists():
                try:
                    p.unlink()
                except OSError:
                    pass
