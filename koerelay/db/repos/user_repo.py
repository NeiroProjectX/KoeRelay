"""用户评分评论与播放列表持久化仓库方法。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Iterable, Optional, TypeVar
import uuid
from koerelay.db.repos.base import (
    ARCHIVE_VA_OFFSET,
    UNGROUPED_VOICE_ID,
    UNGROUPED_VOICE_NAME,
    StoredMessage,
    TrackLocation,
    _RJ_SEAL_ONLY_RE,
    _normalize_dup_title,
    _normalize_entity_token,
    _rj_clause,
    normalize_va_alias_key,
)

class UserRepoMixin:
    async def upsert_review(
        self,
        user_name: str,
        work_id: int,
        *,
        progress: Optional[str] = None,
        rating: Optional[int] = None,
        review_text: Optional[str] = None,
        star_only: bool = False,
        progress_only: bool = False,
    ) -> bool:
        return await self._run(
            self._upsert_review_sync,
            user_name,
            work_id,
            progress,
            rating,
            review_text,
            star_only,
            progress_only,
        )


    def _upsert_review_sync(
        self,
        user_name: str,
        work_id: int,
        progress: Optional[str],
        rating: Optional[int],
        review_text: Optional[str],
        star_only: bool,
        progress_only: bool,
    ) -> bool:
        conn = self._require_conn()
        exists = conn.execute("SELECT 1 FROM works WHERE id = ?", (work_id,)).fetchone()
        if not exists:
            return False

        existing = conn.execute(
            "SELECT progress, rating, review_text FROM user_reviews WHERE user_name = ? AND work_id = ?",
            (user_name, work_id),
        ).fetchone()

        if progress_only:
            final_progress = progress
            final_rating = existing["rating"] if existing else None
            final_text = existing["review_text"] if existing else None
        elif star_only:
            final_progress = existing["progress"] if existing else None
            final_rating = rating
            final_text = existing["review_text"] if existing else None
        else:
            final_progress = progress
            final_rating = rating
            final_text = review_text

        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            """
            INSERT INTO user_reviews(user_name, work_id, progress, rating, review_text, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_name, work_id) DO UPDATE SET
                progress = excluded.progress,
                rating = excluded.rating,
                review_text = excluded.review_text,
                updated_at = excluded.updated_at
            """,
            (user_name, work_id, final_progress, final_rating, final_text, now_iso),
        )
        conn.commit()
        return True


    async def delete_review(self, user_name: str, work_id: int) -> bool:
        return await self._run(self._delete_review_sync, user_name, work_id)


    def _delete_review_sync(self, user_name: str, work_id: int) -> bool:
        conn = self._require_conn()
        cur = conn.execute(
            "DELETE FROM user_reviews WHERE user_name = ? AND work_id = ?",
            (user_name, work_id),
        )
        conn.commit()
        return (cur.rowcount or 0) > 0


    async def list_reviewed_works(
        self,
        user_name: str,
        *,
        filter_progress: Optional[str],
        order: str,
        sort: str,
        page: int,
        page_size: int,
        rj_only: Optional[bool] = None,
    ) -> tuple[list[dict[str, Any]], int]:
        return await self._run(
            self._list_reviewed_works_sync,
            user_name,
            filter_progress,
            order,
            sort,
            page,
            page_size,
            rj_only,
        )


    def _list_reviewed_works_sync(
        self,
        user_name: str,
        filter_progress: Optional[str],
        order: str,
        sort: str,
        page: int,
        page_size: int,
        rj_only: Optional[bool] = None,
    ) -> tuple[list[dict[str, Any]], int]:
        conn = self._require_conn()
        where = [
            "ur.user_name = ?",
            "EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))",
        ]
        rj_filter = _rj_clause(rj_only, "w")
        if rj_filter:
            where.append(rj_filter)
        params: list[Any] = [user_name]
        if filter_progress:
            where.append("ur.progress = ?")
            params.append(filter_progress)

        where_sql = " AND ".join(where)
        total = int(
            conn.execute(
                f"SELECT COUNT(*) AS c FROM user_reviews ur JOIN works w ON w.id = ur.work_id WHERE {where_sql}",
                params,
            ).fetchone()["c"]
        )
        if total == 0:
            return [], 0

        offset = (page - 1) * page_size
        order_clause = self._order_sql(order, sort)
        rows = conn.execute(
            f"""
            SELECT w.id FROM user_reviews ur
            JOIN works w ON w.id = ur.work_id
            WHERE {where_sql}
            ORDER BY {order_clause}
            LIMIT ? OFFSET ?
            """,
            [*params, page_size, offset],
        ).fetchall()
        works = [self._hydrate_work_sync(conn, int(r["id"]), user_name) for r in rows]
        return [w for w in works if w is not None], total


    async def list_playlists(
        self, user_name: str, *, work_id: Optional[int] = None
    ) -> list[dict[str, Any]]:
        return await self._run(self._list_playlists_sync, user_name, work_id)


    def _list_playlists_sync(
        self, user_name: str, work_id: Optional[int]
    ) -> list[dict[str, Any]]:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT * FROM playlists WHERE user_name = ? ORDER BY updated_at DESC, created_at DESC",
            (user_name,),
        ).fetchall()
        return [
            self._hydrate_playlist_summary_sync(conn, r, work_id=work_id)
            for r in rows
        ]


    async def create_playlist(
        self,
        user_name: str,
        *,
        name: str,
        description: str = "",
        privacy: int = 0,
        locale: str = "zh-CN",
    ) -> dict[str, Any]:
        return await self._run(
            self._create_playlist_sync, user_name, name, description, privacy, locale
        )


    def _create_playlist_sync(
        self, user_name: str, name: str, description: str, privacy: int, locale: str
    ) -> dict[str, Any]:
        conn = self._require_conn()
        pid = uuid.uuid4().hex[:16]
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            """
            INSERT INTO playlists(id, user_name, name, description, privacy, locale, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (pid, user_name, name, description, privacy, locale, now_iso, now_iso),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM playlists WHERE id = ?", (pid,)).fetchone()
        return self._hydrate_playlist_summary_sync(conn, row)


    async def get_playlist_detail(
        self, user_name: str, playlist_id: str
    ) -> Optional[tuple[dict[str, Any], list[dict[str, Any]]]]:
        return await self._run(self._get_playlist_detail_sync, user_name, playlist_id)


    def _get_playlist_detail_sync(
        self, user_name: str, playlist_id: str
    ) -> Optional[tuple[dict[str, Any], list[dict[str, Any]]]]:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT * FROM playlists WHERE id = ? AND user_name = ?",
            (playlist_id, user_name),
        ).fetchone()
        if not row:
            return None
        work_rows = conn.execute(
            """
            SELECT pw.work_id
            FROM playlist_works pw
            JOIN works w ON w.id = pw.work_id
            WHERE pw.playlist_id = ?
              AND EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))
            ORDER BY pw.position ASC, pw.added_at DESC
            """,
            (playlist_id,),
        ).fetchall()
        works = [self._hydrate_work_sync(conn, int(r["work_id"]), user_name) for r in work_rows]
        summary = self._hydrate_playlist_summary_sync(conn, row)
        return summary, [w for w in works if w is not None]


    async def update_playlist(
        self, user_name: str, playlist_id: str, *, name: str, description: str
    ) -> Optional[dict[str, Any]]:
        return await self._run(self._update_playlist_sync, user_name, playlist_id, name, description)


    def _update_playlist_sync(
        self, user_name: str, playlist_id: str, name: str, description: str
    ) -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = conn.execute(
            "UPDATE playlists SET name = ?, description = ?, updated_at = ? WHERE id = ? AND user_name = ?",
            (name, description, now_iso, playlist_id, user_name),
        )
        conn.commit()
        if (cur.rowcount or 0) == 0:
            return None
        row = conn.execute("SELECT * FROM playlists WHERE id = ?", (playlist_id,)).fetchone()
        return self._hydrate_playlist_summary_sync(conn, row)


    async def delete_playlist(self, user_name: str, playlist_id: str) -> bool:
        return await self._run(self._delete_playlist_sync, user_name, playlist_id)


    def _delete_playlist_sync(self, user_name: str, playlist_id: str) -> bool:
        conn = self._require_conn()
        cur = conn.execute(
            "DELETE FROM playlists WHERE id = ? AND user_name = ?",
            (playlist_id, user_name),
        )
        conn.commit()
        return (cur.rowcount or 0) > 0


    async def add_works_to_playlist(
        self, user_name: str, playlist_id: str, work_ids: list[int]
    ) -> Optional[int]:
        return await self._run(self._add_works_to_playlist_sync, user_name, playlist_id, work_ids)


    def _add_works_to_playlist_sync(
        self, user_name: str, playlist_id: str, work_ids: list[int]
    ) -> Optional[int]:
        conn = self._require_conn()
        owner = conn.execute(
            "SELECT 1 FROM playlists WHERE id = ? AND user_name = ?",
            (playlist_id, user_name),
        ).fetchone()
        if not owner:
            return None

        max_pos_row = conn.execute(
            "SELECT COALESCE(MAX(position), -1) AS mp FROM playlist_works WHERE playlist_id = ?",
            (playlist_id,),
        ).fetchone()
        next_pos = int(max_pos_row["mp"]) + 1
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        added = 0

        conn.execute("BEGIN")
        try:
            for wid in work_ids:
                valid = conn.execute("SELECT 1 FROM works WHERE id = ?", (wid,)).fetchone()
                if not valid:
                    continue
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO playlist_works(playlist_id, work_id, position, added_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (playlist_id, wid, next_pos, now_iso),
                )
                if (cur.rowcount or 0) > 0:
                    next_pos += 1
                    added += 1
            conn.execute(
                "UPDATE playlists SET updated_at = ? WHERE id = ?",
                (now_iso, playlist_id),
            )
            conn.commit()
            return added
        except Exception:
            conn.rollback()
            raise


    async def remove_work_from_playlist(
        self, user_name: str, playlist_id: str, work_id: int
    ) -> Optional[bool]:
        return await self._run(
            self._remove_work_from_playlist_sync, user_name, playlist_id, work_id
        )


    def _remove_work_from_playlist_sync(
        self, user_name: str, playlist_id: str, work_id: int
    ) -> Optional[bool]:
        conn = self._require_conn()
        owner = conn.execute(
            "SELECT 1 FROM playlists WHERE id = ? AND user_name = ?",
            (playlist_id, user_name),
        ).fetchone()
        if not owner:
            return None
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        cur = conn.execute(
            "DELETE FROM playlist_works WHERE playlist_id = ? AND work_id = ?",
            (playlist_id, work_id),
        )
        conn.execute(
            "UPDATE playlists SET updated_at = ? WHERE id = ?",
            (now_iso, playlist_id),
        )
        conn.commit()
        return (cur.rowcount or 0) > 0


    @staticmethod
    def _hydrate_playlist_summary_sync(
        conn: sqlite3.Connection, row: sqlite3.Row, *, work_id: Optional[int] = None
    ) -> dict[str, Any]:
        pid = str(row["id"])
        cnt_row = conn.execute(
            """
            SELECT COUNT(*) AS c FROM playlist_works pw
            JOIN works w ON w.id = pw.work_id
            WHERE pw.playlist_id = ?
              AND EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))
            """,
            (pid,),
        ).fetchone()
        works_count = int(cnt_row["c"]) if cnt_row else 0
        latest_row = conn.execute(
            """
            SELECT pw.work_id FROM playlist_works pw
            JOIN works w ON w.id = pw.work_id
            WHERE pw.playlist_id = ?
              AND EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))
            ORDER BY pw.position DESC, pw.added_at DESC
            LIMIT 1
            """,
            (pid,),
        ).fetchone()
        latest_wid = int(latest_row["work_id"]) if latest_row else None
        out: dict[str, Any] = {
            "id": pid,
            "name": str(row["name"]),
            "description": str(row["description"]) if row["description"] else None,
            "privacy": int(row["privacy"]),
            "locale": str(row["locale"]),
            "works_count": works_count,
            "latestWorkID": latest_wid,
            "mainCoverUrl": f"/api/cover/{latest_wid}?type=main" if latest_wid else None,
            "user_name": str(row["user_name"]),
            "playback_count": 0,
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }
        if work_id is not None:
            has_row = conn.execute(
                "SELECT 1 FROM playlist_works WHERE playlist_id = ? AND work_id = ?",
                (pid, work_id),
            ).fetchone()
            out["containsWork"] = has_row is not None
        return out

