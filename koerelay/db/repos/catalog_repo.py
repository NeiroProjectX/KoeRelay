"""Kikoeru 接口目录浏览、全文检索、声优合集与虚拟目录查询仓库方法。"""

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

class CatalogRepoMixin:
    async def list_works(
        self,
        *,
        page: int,
        page_size: int,
        order: str,
        sort: str,
        subtitle: int,
        nsfw: Optional[int],
        user_name: Optional[str] = None,
        tag_id: Optional[int] = None,
        va_id: Optional[str] = None,
        circle_id: Optional[int] = None,
        seed: int = 21,
        rj_only: Optional[bool] = None,
    ) -> tuple[list[dict[str, Any]], int]:
        return await self._run(
            self._list_works_sync,
            page,
            page_size,
            order,
            sort,
            subtitle,
            nsfw,
            user_name,
            tag_id,
            va_id,
            circle_id,
            seed,
            rj_only,
        )


    def _list_works_sync(
        self,
        page: int,
        page_size: int,
        order: str,
        sort: str,
        subtitle: int,
        nsfw: Optional[int],
        user_name: Optional[str],
        tag_id: Optional[int],
        va_id: Optional[str],
        circle_id: Optional[int],
        seed: int,
        rj_only: Optional[bool],
    ) -> tuple[list[dict[str, Any]], int]:
        conn = self._require_conn()
        where: list[str] = ["EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))"]
        params: list[Any] = []
        rj_filter = _rj_clause(rj_only, "w")
        if rj_filter:
            where.append(rj_filter)

        if subtitle == 1:
            where.append("w.has_subtitle = 1")
        if nsfw == 1:
            where.append("w.nsfw = 0")
        elif nsfw == 2:
            where.append("w.nsfw = 1")
        if tag_id is not None:
            where.append("EXISTS (SELECT 1 FROM work_tags wt WHERE wt.work_id = w.id AND wt.tag_id = ?)")
            params.append(tag_id)
        if va_id is not None:
            where.append("EXISTS (SELECT 1 FROM work_vas wv WHERE wv.work_id = w.id AND wv.va_id = ?)")
            params.append(va_id)
        if circle_id is not None:
            where.append("w.circle_id = ?")
            params.append(circle_id)

        where_sql = " AND ".join(where)
        total = int(conn.execute(f"SELECT COUNT(*) AS c FROM works w WHERE {where_sql}", params).fetchone()["c"])
        if total == 0:
            return [], 0

        offset = (page - 1) * page_size
        if order == "betterRandom":
            if page > 1:
                return [], total
            row = conn.execute(
                f"SELECT w.id FROM works w WHERE {where_sql} ORDER BY RANDOM() LIMIT 1",
                params,
            ).fetchone()
            if row is None:
                return [], total
            w = self._hydrate_work_sync(conn, int(row["id"]), user_name)
            return ([w] if w is not None else []), total
        if order == "random":
            id_rows = conn.execute(f"SELECT w.id FROM works w WHERE {where_sql}", params).fetchall()
            ids = [int(r["id"]) for r in id_rows]
            ids.sort(key=lambda wid: hashlib.blake2b(f"{seed}:{wid}".encode(), digest_size=8).digest())
            page_ids = ids[offset : offset + page_size]
            works = [self._hydrate_work_sync(conn, wid, user_name) for wid in page_ids]
            return [w for w in works if w is not None], total

        order_clause = self._order_sql(order, sort)
        rows = conn.execute(
            f"""
            SELECT w.id FROM works w
            LEFT JOIN user_reviews ur ON ur.work_id = w.id AND ur.user_name = ?
            WHERE {where_sql}
            ORDER BY {order_clause}
            LIMIT ? OFFSET ?
            """,
            [user_name or "", *params, page_size, offset],
        ).fetchall()
        works = [self._hydrate_work_sync(conn, int(r["id"]), user_name) for r in rows]
        return [w for w in works if w is not None], total


    async def search_works(
        self,
        *,
        keyword: Optional[str],
        text_terms: list[str],
        exclude_terms: list[str],
        tag_ids: list[int],
        tag_names: list[str],
        va_ids: list[str],
        va_names: list[str],
        circle_ids: list[int],
        circle_names: list[str],
        age_filter: Optional[str],
        page: int,
        page_size: int,
        order: str,
        sort: str,
        subtitle: int,
        seed: int,
        user_name: Optional[str],
        rj_only: Optional[bool] = None,
    ) -> tuple[list[dict[str, Any]], int]:
        return await self._run(
            self._search_works_sync,
            keyword,
            text_terms,
            exclude_terms,
            tag_ids,
            tag_names,
            va_ids,
            va_names,
            circle_ids,
            circle_names,
            age_filter,
            page,
            page_size,
            order,
            sort,
            subtitle,
            seed,
            user_name,
            rj_only,
        )


    def _search_works_sync(
        self,
        keyword: Optional[str],
        text_terms: list[str],
        exclude_terms: list[str],
        tag_ids: list[int],
        tag_names: list[str],
        va_ids: list[str],
        va_names: list[str],
        circle_ids: list[int],
        circle_names: list[str],
        age_filter: Optional[str],
        page: int,
        page_size: int,
        order: str,
        sort: str,
        subtitle: int,
        seed: int,
        user_name: Optional[str],
        rj_only: Optional[bool],
    ) -> tuple[list[dict[str, Any]], int]:
        conn = self._require_conn()
        where: list[str] = ["EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))"]
        params: list[Any] = []
        rj_filter = _rj_clause(rj_only, "w")
        if rj_filter:
            where.append(rj_filter)

        if subtitle == 1:
            where.append("w.has_subtitle = 1")
        if age_filter == "general":
            where.append("w.nsfw = 0")
        elif age_filter == "adult":
            where.append("w.nsfw = 1")

        for tid in tag_ids:
            where.append("EXISTS (SELECT 1 FROM work_tags wt WHERE wt.work_id = w.id AND wt.tag_id = ?)")
            params.append(tid)
        for tname in tag_names:
            where.append(
                "EXISTS (SELECT 1 FROM work_tags wt JOIN tags tg ON tg.id = wt.tag_id WHERE wt.work_id = w.id AND LOWER(tg.name) = LOWER(?))"
            )
            params.append(tname)
        for vid in va_ids:
            where.append("EXISTS (SELECT 1 FROM work_vas wv WHERE wv.work_id = w.id AND wv.va_id = ?)")
            params.append(vid)
        for vname in va_names:
            where.append(
                "EXISTS (SELECT 1 FROM work_vas wv JOIN vas v ON v.id = wv.va_id WHERE wv.work_id = w.id AND LOWER(v.name) = LOWER(?))"
            )
            params.append(vname)
        for cid in circle_ids:
            where.append("w.circle_id = ?")
            params.append(cid)
        for cname in circle_names:
            where.append("LOWER(w.circle_name) = LOWER(?)")
            params.append(cname)

        terms = [t for t in text_terms if t]
        if keyword and not terms:
            terms = [keyword]
        for term in terms:
            like = f"%{term}%"
            where.append(
                "(w.title LIKE ? OR w.source_id LIKE ? OR w.circle_name LIKE ? OR w.raw_text LIKE ? "
                "OR EXISTS (SELECT 1 FROM work_tags wt JOIN tags tg ON tg.id = wt.tag_id WHERE wt.work_id = w.id AND tg.name LIKE ?) "
                "OR EXISTS (SELECT 1 FROM work_vas wv JOIN vas v ON v.id = wv.va_id WHERE wv.work_id = w.id AND v.name LIKE ?))"
            )
            params.extend([like, like, like, like, like, like])
        for ex in exclude_terms:
            if not ex:
                continue
            like = f"%{ex}%"
            where.append("NOT (w.title LIKE ? OR w.raw_text LIKE ?)")
            params.extend([like, like])

        where_sql = " AND ".join(where)
        total = int(conn.execute(f"SELECT COUNT(*) AS c FROM works w WHERE {where_sql}", params).fetchone()["c"])
        if total == 0:
            return [], 0

        offset = (page - 1) * page_size
        if order == "betterRandom":
            if page > 1:
                return [], total
            row = conn.execute(
                f"SELECT w.id FROM works w WHERE {where_sql} ORDER BY RANDOM() LIMIT 1",
                params,
            ).fetchone()
            if row is None:
                return [], total
            w = self._hydrate_work_sync(conn, int(row["id"]), user_name)
            return ([w] if w is not None else []), total
        if order == "random":
            id_rows = conn.execute(f"SELECT w.id FROM works w WHERE {where_sql}", params).fetchall()
            ids = [int(r["id"]) for r in id_rows]
            ids.sort(key=lambda wid: hashlib.blake2b(f"{seed}:{wid}".encode(), digest_size=8).digest())
            page_ids = ids[offset : offset + page_size]
            works = [self._hydrate_work_sync(conn, wid, user_name) for wid in page_ids]
            return [w for w in works if w is not None], total

        order_clause = self._order_sql(order, sort)
        rows = conn.execute(
            f"""
            SELECT w.id FROM works w
            LEFT JOIN user_reviews ur ON ur.work_id = w.id AND ur.user_name = ?
            WHERE {where_sql}
            ORDER BY {order_clause}
            LIMIT ? OFFSET ?
            """,
            [user_name or "", *params, page_size, offset],
        ).fetchall()
        works = [self._hydrate_work_sync(conn, int(r["id"]), user_name) for r in rows]
        return [w for w in works if w is not None], total


    async def get_work(self, work_id: int, user_name: Optional[str] = None) -> Optional[dict[str, Any]]:
        return await self._run(self._get_work_sync, work_id, user_name)


    def _get_work_sync(self, work_id: int, user_name: Optional[str]) -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        return self._hydrate_work_sync(conn, work_id, user_name)


    async def get_tracks(self, work_id: int) -> Optional[list[dict[str, Any]]]:
        return await self._run(self._get_tracks_sync, work_id)


    def _get_tracks_sync(self, work_id: int) -> Optional[list[dict[str, Any]]]:
        conn = self._require_conn()
        exists = conn.execute("SELECT 1 FROM works WHERE id = ?", (work_id,)).fetchone()
        if not exists:
            return None
        rows = conn.execute(
            "SELECT * FROM tracks WHERE work_id = ? ORDER BY file_index ASC", (work_id,)
        ).fetchall()
        return [dict(r) for r in rows]


    async def get_track_location(self, work_id: int, file_index: int) -> Optional[TrackLocation]:
        return await self._run(self._get_track_location_sync, work_id, file_index)


    def _get_track_location_sync(self, work_id: int, file_index: int) -> Optional[TrackLocation]:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT * FROM tracks WHERE work_id = ? AND file_index = ?",
            (work_id, file_index),
        ).fetchone()
        if not row:
            return None
        return self._row_to_track_location(row)


    async def get_dc_warmup_samples(self) -> list[TrackLocation]:
        return await self._run(self._get_dc_warmup_samples_sync)


    def _get_dc_warmup_samples_sync(self) -> list[TrackLocation]:
        conn = self._require_conn()
        # Pick one newest active track per distinct Telegram DC so bots can pre-open DC senders at startup.
        rows = conn.execute(
            """
            SELECT t.* FROM tracks t
            INNER JOIN (
                SELECT dc_id, MAX(id) AS max_id
                FROM tracks
                WHERE dc_id > 0 AND size > 0 AND tg_type = 'document'
                GROUP BY dc_id
            ) g ON t.id = g.max_id
            ORDER BY t.dc_id ASC
            """
        ).fetchall()
        return [self._row_to_track_location(row) for row in rows]


    async def get_work_media_msg_ids(self, work_id: int) -> tuple[int, list[int]]:
        return await self._run(self._get_work_media_msg_ids_sync, work_id)


    def _get_work_media_msg_ids_sync(self, work_id: int) -> tuple[int, list[int]]:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT DISTINCT chat_id, msg_id FROM tracks WHERE work_id = ? AND msg_id > 0 ORDER BY msg_id ASC",
            (work_id,),
        ).fetchall()
        if not rows:
            return 0, []
        return int(rows[0]["chat_id"]), [int(r["msg_id"]) for r in rows]


    @staticmethod
    def _find_own_cover_fallback_sync(
        conn: sqlite3.Connection, work_id: int
    ) -> Optional[tuple[int, str, dict[str, Any]]]:
        rows = conn.execute(
            """
            SELECT msg_id, msg_kind, media_json FROM channel_messages
            WHERE work_id = ? AND is_deleted = 0 AND media_json IS NOT NULL
            ORDER BY CASE WHEN msg_kind = 'image' OR msg_kind = 'photo' THEN 0 ELSE 1 END, msg_id ASC
            """,
            (work_id,),
        ).fetchall()
        for r in rows:
            try:
                mj = json.loads(r["media_json"])
            except Exception:
                continue
            if not isinstance(mj, dict):
                continue
            if str(r["msg_kind"] or "") in ("image", "photo") or mj.get("media_kind") == "image":
                return int(r["msg_id"]), "photo", mj
            if mj.get("has_thumb"):
                return int(r["msg_id"]), "thumb", mj
        return None


    async def get_cover_source(self, work_id: int, override: str = "") -> Optional[dict[str, Any]]:
        return await self._run(self._get_cover_source_sync, work_id, override)


    def _get_cover_source_sync(self, work_id: int, override: str = "") -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT id, chat_id, cover_msg_id, cover_kind, rj_code, dlsite_cover_url, cover_override FROM works WHERE id = ?",
            (work_id,),
        ).fetchone()
        if not row:
            return None
        result = dict(row)
        cov_override = str(row["cover_override"] or "")
        eff_override = (override or cov_override).strip().lower()
        if row["cover_msg_id"]:
            msg_row = conn.execute(
                "SELECT media_json FROM channel_messages WHERE chat_id = ? AND msg_id = ? AND is_deleted = 0",
                (row["chat_id"], row["cover_msg_id"]),
            ).fetchone()
            if msg_row and msg_row["media_json"]:
                result["media"] = json.loads(msg_row["media_json"])
        elif eff_override == "own" or bool(str(row["rj_code"] or "").strip()):
            fb = self._find_own_cover_fallback_sync(conn, work_id)
            if fb is not None:
                result["cover_msg_id"], result["cover_kind"], result["media"] = fb
        return result


    async def list_tags(self, *, rj_only: Optional[bool] = None) -> list[dict[str, Any]]:
        return await self._run(self._list_tags_sync, rj_only)


    def _list_tags_sync(self, rj_only: Optional[bool] = None) -> list[dict[str, Any]]:
        conn = self._require_conn()
        where = ["EXISTS (SELECT 1 FROM tracks tk WHERE tk.work_id = w.id AND tk.media_kind IN ('audio', 'video'))"]
        rj_filter = _rj_clause(rj_only, "w")
        if rj_filter:
            where.append(rj_filter)
        where_sql = " AND ".join(where)
        rows = conn.execute(
            f"""
            SELECT t.id, t.name, COUNT(DISTINCT wt.work_id) AS count
            FROM tags t
            JOIN work_tags wt ON wt.tag_id = t.id
            JOIN works w ON w.id = wt.work_id
            WHERE {where_sql}
            GROUP BY t.id, t.name
            ORDER BY count DESC, t.id ASC
            """
        ).fetchall()
        return [{"id": int(r["id"]), "name": r["name"], "count": int(r["count"])} for r in rows]


    async def list_vas(self, *, rj_only: Optional[bool] = None) -> list[dict[str, Any]]:
        return await self._run(self._list_vas_sync, rj_only)


    def _list_vas_sync(self, rj_only: Optional[bool] = None) -> list[dict[str, Any]]:
        conn = self._require_conn()
        where = ["EXISTS (SELECT 1 FROM tracks tk WHERE tk.work_id = w.id AND tk.media_kind IN ('audio', 'video'))"]
        rj_filter = _rj_clause(rj_only, "w")
        if rj_filter:
            where.append(rj_filter)
        where_sql = " AND ".join(where)
        rows = conn.execute(
            f"""
            SELECT v.id, v.name, COUNT(DISTINCT wv.work_id) AS count
            FROM vas v
            JOIN work_vas wv ON wv.va_id = v.id
            JOIN works w ON w.id = wv.work_id
            WHERE {where_sql}
            GROUP BY v.id, v.name
            ORDER BY count DESC, v.name ASC
            """
        ).fetchall()
        return [{"id": str(r["id"]), "name": r["name"], "count": int(r["count"])} for r in rows]


    async def list_circles(self, *, rj_only: Optional[bool] = None) -> list[dict[str, Any]]:
        return await self._run(self._list_circles_sync, rj_only)


    def _list_circles_sync(self, rj_only: Optional[bool] = None) -> list[dict[str, Any]]:
        conn = self._require_conn()
        where = ["EXISTS (SELECT 1 FROM tracks tk WHERE tk.work_id = w.id AND tk.media_kind IN ('audio', 'video'))"]
        rj_filter = _rj_clause(rj_only, "w")
        if rj_filter:
            where.append(rj_filter)
        where_sql = " AND ".join(where)
        rows = conn.execute(
            f"""
            SELECT c.id, c.name, COUNT(DISTINCT w.id) AS count
            FROM circles c
            JOIN works w ON w.circle_id = c.id
            WHERE {where_sql}
            GROUP BY c.id, c.name
            ORDER BY count DESC, c.id ASC
            """
        ).fetchall()
        return [{"id": int(r["id"]), "name": r["name"], "count": int(r["count"])} for r in rows]


    async def count_works(self) -> int:
        return await self._run(self._count_works_sync)


    def _count_works_sync(self) -> int:
        conn = self._require_conn()
        return int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM works w WHERE EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))"
            ).fetchone()["c"]
        )


    async def list_voice_collections(
        self,
        *,
        page: int,
        page_size: int,
        order: str,
        sort: str,
        subtitle: int,
        nsfw: Optional[int],
        tag_id: Optional[int] = None,
        va_id: Optional[str] = None,
        seed: int = 21,
    ) -> tuple[list[dict[str, Any]], int]:
        return await self._run(
            self._query_voice_collections_sync,
            page,
            page_size,
            order,
            sort,
            subtitle,
            nsfw,
            None,
            [],
            [],
            [tag_id] if tag_id is not None else [],
            [],
            [va_id] if va_id is not None else [],
            [],
            seed,
        )


    async def search_voice_collections(
        self,
        *,
        keyword: Optional[str],
        text_terms: list[str],
        exclude_terms: list[str],
        tag_ids: list[int],
        tag_names: list[str],
        va_ids: list[str],
        va_names: list[str],
        age_filter: Optional[str],
        page: int,
        page_size: int,
        order: str,
        sort: str,
        subtitle: int,
        seed: int,
    ) -> tuple[list[dict[str, Any]], int]:
        nsfw_flag: Optional[int] = None
        if age_filter == "general":
            nsfw_flag = 1
        elif age_filter == "adult":
            nsfw_flag = 2
        return await self._run(
            self._query_voice_collections_sync,
            page,
            page_size,
            order,
            sort,
            subtitle,
            nsfw_flag,
            keyword,
            text_terms,
            exclude_terms,
            tag_ids,
            tag_names,
            va_ids,
            va_names,
            seed,
        )


    async def get_voice_collection(self, archive_id: int) -> Optional[dict[str, Any]]:
        return await self._run(self._get_voice_collection_sync, archive_id)


    async def get_voice_work_bundles(
        self, archive_id: int
    ) -> Optional[tuple[dict[str, Any], list[tuple[dict[str, Any], list[dict[str, Any]]]]]]:
        return await self._run(self._get_voice_work_bundles_sync, archive_id)


    async def get_voice_cover_work_id(self, archive_id: int) -> Optional[int]:
        return await self._run(self._get_voice_cover_work_id_sync, archive_id)


    async def get_voice_track_location(
        self, archive_id: int, track_id: int
    ) -> Optional[TrackLocation]:
        return await self._run(self._get_voice_track_location_sync, archive_id, track_id)


    def _collect_voice_buckets_sync(self, conn: sqlite3.Connection) -> list[dict[str, Any]]:
        work_rows = conn.execute(
            """
            SELECT w.* FROM works w
            WHERE (w.rj_code IS NULL OR w.rj_code = '')
              AND EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))
            ORDER BY w.release_date DESC, w.created_at DESC, w.id DESC
            """
        ).fetchall()
        if not work_rows:
            return []

        work_ids = [int(r["id"]) for r in work_rows]
        placeholders = ",".join("?" for _ in work_ids)

        va_rows = conn.execute(
            f"""
            SELECT wv.work_id, v.rowid AS va_rowid, v.id AS va_id, v.name AS va_name
            FROM work_vas wv
            JOIN vas v ON v.id = wv.va_id
            WHERE wv.work_id IN ({placeholders})
            ORDER BY v.name ASC
            """,
            work_ids,
        ).fetchall()
        vas_by_work: dict[int, list[tuple[int, str, str]]] = {}
        for vr in va_rows:
            vas_by_work.setdefault(int(vr["work_id"]), []).append(
                (int(vr["va_rowid"]), str(vr["va_id"]), str(vr["va_name"]))
            )

        tag_rows = conn.execute(
            f"""
            SELECT wt.work_id, t.id AS tag_id, t.name AS tag_name
            FROM work_tags wt
            JOIN tags t ON t.id = wt.tag_id
            WHERE wt.work_id IN ({placeholders})
            ORDER BY t.id ASC
            """,
            work_ids,
        ).fetchall()
        tags_by_work: dict[int, list[tuple[int, str]]] = {}
        for tr in tag_rows:
            tags_by_work.setdefault(int(tr["work_id"]), []).append(
                (int(tr["tag_id"]), str(tr["tag_name"]))
            )

        buckets: dict[int, dict[str, Any]] = {}
        for wr in work_rows:
            wid = int(wr["id"])
            va_list = vas_by_work.get(wid) or [(0, "va-ungrouped", UNGROUPED_VOICE_NAME)]
            w_tags = tags_by_work.get(wid, [])
            w_dict = dict(wr)
            w_dict["_tags"] = w_tags
            for va_rowid, va_id, va_name in va_list:
                archive_id = UNGROUPED_VOICE_ID if va_rowid == 0 else ARCHIVE_VA_OFFSET + va_rowid
                bucket = buckets.get(archive_id)
                if bucket is None:
                    bucket = {
                        "archive_id": archive_id,
                        "va_rowid": va_rowid,
                        "va_id": va_id,
                        "va_name": va_name,
                        "works": [],
                    }
                    buckets[archive_id] = bucket
                bucket["works"].append(w_dict)
        return list(buckets.values())


    @staticmethod
    def _build_voice_collection_payload(bucket: dict[str, Any]) -> dict[str, Any]:
        archive_id = int(bucket["archive_id"])
        va_rowid = int(bucket["va_rowid"])
        va_id = str(bucket["va_id"])
        va_name = str(bucket["va_name"])
        works: list[dict[str, Any]] = bucket["works"]

        total_duration = sum(max(0, int(w["duration"] or 0)) for w in works)
        has_subtitle = any(bool(w["has_subtitle"]) for w in works)
        is_nsfw = any(bool(w["nsfw"]) for w in works)
        max_release = max((str(w["release_date"] or "") for w in works), default="")
        max_created = max((int(w["created_at"] or 0) for w in works), default=0)
        has_cover = any(
            w["cover_msg_id"] is not None or bool(w["dlsite_cover_url"]) for w in works
        )

        seen_tag_ids: set[int] = set()
        tags: list[dict[str, Any]] = []
        for w in works:
            for tid, tname in w["_tags"]:
                if tid not in seen_tag_ids:
                    seen_tag_ids.add(tid)
                    tags.append({"id": tid, "name": tname, "voteStatus": 1})

        preview_lines = [str(w["title"]) for w in works[:15]]
        if len(works) > 15:
            preview_lines.append(f"... (+{len(works) - 15})")

        vas_field = [{"id": va_id, "name": va_name}] if va_rowid > 0 else []
        return {
            "id": archive_id,
            "title": va_name,
            "circle_id": archive_id,
            "name": "Voices",
            "circle": {"id": archive_id, "name": "Voices"},
            "vas": vas_field,
            "tags": tags,
            "age": "adult" if is_nsfw else "general",
            "nsfw": is_nsfw,
            "release": max_release,
            "dl_count": 0,
            "price": 0,
            "review_count": 0,
            "rate_count": 0,
            "rate_average_2dp": None,
            "has_subtitle": has_subtitle,
            "duration": max(0, total_duration),
            "progress": None,
            "userRating": None,
            "review_text": None,
            "updated_at": None,
            "source_id": f"VOICE-{va_rowid}",
            "source_type": "telegram",
            "description": "\n".join(preview_lines),
            "rj_code": None,
            "has_cover": has_cover,
            "_created_at": max_created,
        }


    def _query_voice_collections_sync(
        self,
        page: int,
        page_size: int,
        order: str,
        sort: str,
        subtitle: int,
        nsfw: Optional[int],
        keyword: Optional[str],
        text_terms: list[str],
        exclude_terms: list[str],
        tag_ids: list[int],
        tag_names: list[str],
        va_ids: list[str],
        va_names: list[str],
        seed: int,
    ) -> tuple[list[dict[str, Any]], int]:
        conn = self._require_conn()
        buckets = self._collect_voice_buckets_sync(conn)
        if not buckets:
            return [], 0

        terms = [t.lower() for t in text_terms if t]
        if keyword and not terms:
            terms = [keyword.lower()]
        excludes = [e.lower() for e in exclude_terms if e]

        matched: list[dict[str, Any]] = []
        for bucket in buckets:
            works = bucket["works"]
            if subtitle == 1 and not any(bool(w["has_subtitle"]) for w in works):
                continue
            if nsfw == 1 and not any(not bool(w["nsfw"]) for w in works):
                continue
            if nsfw == 2 and not any(bool(w["nsfw"]) for w in works):
                continue

            if va_ids and str(bucket["va_id"]) not in va_ids:
                continue
            if va_names and not any(
                bucket["va_name"].lower() == vn.lower() for vn in va_names
            ):
                continue

            payload = self._build_voice_collection_payload(bucket)
            col_tag_ids = {int(t["id"]) for t in payload["tags"]}
            col_tag_names = {str(t["name"]).lower() for t in payload["tags"]}
            if any(tid not in col_tag_ids for tid in tag_ids):
                continue
            if any(tn.lower() not in col_tag_names for tn in tag_names):
                continue

            search_blob = "\n".join(
                [
                    bucket["va_name"],
                    *(str(w["title"]) for w in works),
                    *(str(w["raw_text"] or "") for w in works),
                    *(str(t["name"]) for t in payload["tags"]),
                ]
            ).lower()
            if terms and not all(term in search_blob for term in terms):
                continue
            if excludes and any(ex in bucket["va_name"].lower() for ex in excludes):
                continue

            matched.append(payload)

        total = len(matched)
        if total == 0:
            return [], 0

        reverse = str(sort).lower() != "asc"
        if order == "random":
            matched.sort(
                key=lambda item: hashlib.blake2b(
                    f"{seed}:{item['id']}".encode(), digest_size=8
                ).digest()
            )
        elif order == "release":
            matched.sort(
                key=lambda item: (
                    str(item.get("release") or ""),
                    int(item.get("_created_at") or 0),
                    int(item["id"]),
                ),
                reverse=reverse,
            )
        elif order == "id":
            matched.sort(key=lambda item: int(item["id"]), reverse=reverse)
        elif order == "title":
            matched.sort(
                key=lambda item: str(item.get("title") or "").lower(),
                reverse=reverse,
            )
        else:
            matched.sort(
                key=lambda item: (int(item.get("_created_at") or 0), int(item["id"])),
                reverse=reverse,
            )

        offset = (page - 1) * page_size
        page_items = matched[offset : offset + page_size]
        for item in page_items:
            item.pop("_created_at", None)
        return page_items, total


    def _get_voice_collection_sync(self, archive_id: int) -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        for bucket in self._collect_voice_buckets_sync(conn):
            if int(bucket["archive_id"]) == archive_id:
                payload = self._build_voice_collection_payload(bucket)
                payload.pop("_created_at", None)
                return payload
        return None


    def _get_voice_work_bundles_sync(
        self, archive_id: int
    ) -> Optional[tuple[dict[str, Any], list[tuple[dict[str, Any], list[dict[str, Any]]]]]]:
        conn = self._require_conn()
        target_bucket = None
        for bucket in self._collect_voice_buckets_sync(conn):
            if int(bucket["archive_id"]) == archive_id:
                target_bucket = bucket
                break
        if target_bucket is None:
            return None

        payload = self._build_voice_collection_payload(target_bucket)
        payload.pop("_created_at", None)

        bundles: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
        for w in target_bucket["works"]:
            wid = int(w["id"])
            track_rows = conn.execute(
                "SELECT * FROM tracks WHERE work_id = ? ORDER BY file_index ASC",
                (wid,),
            ).fetchall()
            bundles.append((w, [dict(tr) for tr in track_rows]))
        return payload, bundles


    def _get_voice_cover_work_id_sync(self, archive_id: int) -> Optional[int]:
        conn = self._require_conn()
        for bucket in self._collect_voice_buckets_sync(conn):
            if int(bucket["archive_id"]) != archive_id:
                continue
            for w in bucket["works"]:
                if str(w.get("cover_override") or "") == "default":
                    continue
                if (
                    bool(w["dlsite_cover_url"])
                    or (
                        w["cover_msg_id"] is not None
                        and (
                            str(w.get("cover_kind") or "") == "photo"
                            or bool(w.get("rj_code"))
                            or str(w.get("cover_override") or "") == "own"
                        )
                    )
                ):
                    return int(w["id"])
            if bucket["works"]:
                return int(bucket["works"][0]["id"])
        return None


    def _get_voice_track_location_sync(
        self, archive_id: int, track_id: int
    ) -> Optional[TrackLocation]:
        conn = self._require_conn()
        row = conn.execute(
            """
            SELECT t.* FROM tracks t
            JOIN works w ON w.id = t.work_id
            WHERE t.id = ?
              AND (w.rj_code IS NULL OR w.rj_code = '')
            """,
            (track_id,),
        ).fetchone()
        if not row:
            return None

        work_id = int(row["work_id"])
        if archive_id == UNGROUPED_VOICE_ID:
            has_va = conn.execute(
                "SELECT 1 FROM work_vas WHERE work_id = ? LIMIT 1", (work_id,)
            ).fetchone()
            if has_va is not None:
                return None
        else:
            va_rowid = archive_id - ARCHIVE_VA_OFFSET
            if va_rowid <= 0:
                return None
            belongs = conn.execute(
                """
                SELECT 1 FROM work_vas wv
                JOIN vas v ON v.id = wv.va_id
                WHERE wv.work_id = ? AND v.rowid = ?
                LIMIT 1
                """,
                (work_id, va_rowid),
            ).fetchone()
            if belongs is None:
                return None

        return TrackLocation(
            work_id=int(row["work_id"]),
            file_index=int(row["file_index"]),
            chat_id=int(row["chat_id"]),
            msg_id=int(row["msg_id"]),
            media_kind=str(row["media_kind"]),
            title=str(row["title"]),
            ext=str(row["ext"]),
            mime_type=str(row["mime_type"]),
            size=int(row["size"]),
            duration=float(row["duration"]),
            tg_type=str(row["tg_type"]),
            doc_id=int(row["doc_id"]),
            access_hash=int(row["access_hash"]),
            dc_id=int(row["dc_id"]),
            file_reference=bytes(row["file_reference"]),
            file_ref_updated_at=int(row["file_ref_updated_at"]),
            thumb_size_type=str(row["thumb_size_type"]),
        )


    async def list_directories(
        self,
        *,
        path: str = "",
        page: int = 1,
        page_size: int = 60,
        default_cover_available: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        return await self._run(
            self._list_directories_sync,
            path,
            page,
            page_size,
            default_cover_available,
        )


    async def search_directories(
        self,
        *,
        keyword: str,
        page: int = 1,
        page_size: int = 60,
        default_cover_available: bool = False,
    ) -> tuple[list[dict[str, Any]], int]:
        return await self._run(
            self._search_directories_sync,
            keyword,
            page,
            page_size,
            default_cover_available,
        )


    @staticmethod
    def _format_iso_utc(ts: int) -> Optional[str]:
        if ts <= 0:
            return None
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


    @classmethod
    def _build_directory_folder_item(
        cls,
        bucket: dict[str, Any],
        conn: sqlite3.Connection,
        *,
        item_count: Optional[int] = None,
    ) -> dict[str, Any]:
        va_name = str(bucket["va_name"])
        works: list[dict[str, Any]] = bucket["works"]
        if item_count is None:
            work_ids = [int(w["id"]) for w in works]
            placeholders = ",".join("?" for _ in work_ids)
            cnt_row = conn.execute(
                f"SELECT COUNT(*) AS c FROM tracks WHERE work_id IN ({placeholders}) AND media_kind IN ('audio', 'video')",
                work_ids,
            ).fetchone()
            item_count = int(cnt_row["c"]) if cnt_row else len(works)
        max_created = max((int(w["created_at"] or 0) for w in works), default=0)
        return {
            "type": "folder",
            "name": va_name,
            "path": va_name,
            "itemCount": item_count,
            "modifiedAt": cls._format_iso_utc(max_created),
        }


    @staticmethod
    def _batch_directory_tracks_sync(
        conn: sqlite3.Connection,
        work_ids: list[int],
    ) -> dict[int, tuple[list[sqlite3.Row], list[sqlite3.Row]]]:
        result: dict[int, tuple[list[sqlite3.Row], list[sqlite3.Row]]] = {}
        unique_ids = list(dict.fromkeys(int(wid) for wid in work_ids))
        for i in range(0, len(unique_ids), 400):
            chunk = unique_ids[i : i + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT work_id, file_index, media_kind, title, ext, size, duration
                FROM tracks
                WHERE work_id IN ({placeholders})
                  AND media_kind IN ('audio', 'video', 'image')
                ORDER BY work_id ASC, file_index ASC
                """,
                chunk,
            ).fetchall()
            for r in rows:
                wid = int(r["work_id"])
                entry = result.setdefault(wid, ([], []))
                if r["media_kind"] == "image":
                    entry[1].append(r)
                else:
                    entry[0].append(r)
        return result


    @staticmethod
    def _batch_directory_media_counts_sync(
        conn: sqlite3.Connection,
        work_ids: list[int],
    ) -> dict[int, int]:
        counts: dict[int, int] = {}
        unique_ids = list(dict.fromkeys(int(wid) for wid in work_ids))
        for i in range(0, len(unique_ids), 400):
            chunk = unique_ids[i : i + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                f"""
                SELECT work_id, COUNT(*) AS c
                FROM tracks
                WHERE work_id IN ({placeholders})
                  AND media_kind IN ('audio', 'video')
                GROUP BY work_id
                """,
                chunk,
            ).fetchall()
            for r in rows:
                counts[int(r["work_id"])] = int(r["c"])
        return counts


    @staticmethod
    def _work_media_and_image_rows_sync(
        conn: sqlite3.Connection, work_id: int
    ) -> tuple[list[sqlite3.Row], list[sqlite3.Row]]:
        media_rows = conn.execute(
            """
            SELECT * FROM tracks
            WHERE work_id = ? AND media_kind IN ('audio', 'video')
            ORDER BY file_index ASC
            """,
            (work_id,),
        ).fetchall()
        image_rows = conn.execute(
            """
            SELECT * FROM tracks
            WHERE work_id = ? AND media_kind = 'image'
            ORDER BY file_index ASC
            """,
            (work_id,),
        ).fetchall()
        return media_rows, image_rows


    @staticmethod
    def _should_fold_directory_work(
        work_row: dict[str, Any],
        va_name: str,
        media_rows: list[sqlite3.Row],
        image_rows: list[sqlite3.Row],
    ) -> bool:
        dir_mode = str(work_row.get("dir_mode") or "auto").strip().lower()
        if dir_mode == "flat":
            return False
        if dir_mode == "subfolder":
            return True
        if len(image_rows) >= 2:
            return True
        if len(media_rows) >= 2:
            clean_title = str(work_row.get("title") or "").strip().lower()
            clean_va = (va_name or "").strip().lower()
            # Never double-nest VA -> VA (e.g. legacy multi-audio archive under VA's own name).
            return bool(clean_title and clean_title != clean_va)
        return False


    @classmethod
    def _build_directory_work_folder_item(
        cls,
        va_name: str,
        work_row: dict[str, Any],
        item_count: int,
    ) -> dict[str, Any]:
        wid = int(work_row["id"])
        custom_folder = str(work_row.get("dir_folder_name") or "").strip()
        clean_work_title = str(work_row.get("title") or "").strip() or f"Work-{wid}"
        folder_display = custom_folder or clean_work_title
        is_ungrouped = va_name == UNGROUPED_VOICE_NAME
        return {
            "type": "folder",
            "name": folder_display,
            "path": f"{va_name}/{wid}",
            "workId": wid,
            "itemCount": item_count,
            "circleName": None if is_ungrouped else va_name,
            "voiceActors": [] if is_ungrouped else [va_name],
            "modifiedAt": cls._format_iso_utc(int(work_row["created_at"] or 0)),
        }


    @classmethod
    def _build_directory_image_item(
        cls,
        va_name: str,
        work_row: dict[str, Any],
        track_row: sqlite3.Row | dict[str, Any],
        *,
        image_ordinal: int,
    ) -> dict[str, Any]:
        work_id = int(work_row["id"])
        file_index = int(track_row["file_index"])
        raw_title = str(track_row["title"] or "").strip()
        ext = str(track_row["ext"] or "").strip().lstrip(".").lower() or Path(raw_title).suffix.lstrip(".").lower() or "jpg"
        if not raw_title or re.fullmatch(r"cover_\d+\.[a-z0-9]+", raw_title, re.IGNORECASE):
            display_name = f"图片_{image_ordinal}.{ext}"
        elif not raw_title.lower().endswith(f".{ext}"):
            display_name = f"{raw_title}.{ext}"
        else:
            display_name = raw_title
        is_ungrouped = va_name == UNGROUPED_VOICE_NAME
        stream_url = f"/api/media/stream/{work_id}/{file_index}"
        return {
            "type": "image",
            "name": display_name,
            "path": f"{va_name}/{work_id}/{file_index}",
            "hash": f"{work_id}/{file_index}",
            "workId": work_id,
            "size": int(track_row["size"] or 0),
            "duration": None,
            "formatHint": ext,
            "mediaStreamUrl": stream_url,
            "mediaDownloadUrl": f"/api/media/download/{work_id}/{file_index}",
            "artworkUrl": stream_url,
            "circleName": None if is_ungrouped else va_name,
            "voiceActors": [] if is_ungrouped else [va_name],
            "modifiedAt": cls._format_iso_utc(int(work_row["created_at"] or 0)),
        }


    @classmethod
    def _build_directory_track_item(
        cls,
        va_name: str,
        work_row: dict[str, Any],
        track_row: sqlite3.Row | dict[str, Any],
        *,
        single_track: bool,
        inside_subfolder: bool = False,
        default_cover_available: bool,
    ) -> dict[str, Any]:
        work_id = int(work_row["id"])
        file_index = int(track_row["file_index"])
        media_kind = str(track_row["media_kind"])
        raw_track_title = str(track_row["title"] or "")
        ext = str(track_row["ext"] or "").strip().lstrip(".").lower()
        if not ext:
            ext = Path(raw_track_title).suffix.lstrip(".").lower()

        clean_work_title = str(work_row["title"] or "").strip()
        if inside_subfolder:
            base_name = Path(raw_track_title).stem.strip() or f"part-{file_index + 1}"
        elif single_track:
            base_name = clean_work_title or Path(raw_track_title).stem.strip() or f"track-{file_index}"
        else:
            track_stem = Path(raw_track_title).stem.strip() or f"part-{file_index + 1}"
            if (
                clean_work_title
                and clean_work_title.lower() != va_name.strip().lower()
                and clean_work_title.lower() not in track_stem.lower()
            ):
                base_name = f"{clean_work_title} - {track_stem}"
            else:
                base_name = track_stem

        if ext and not base_name.lower().endswith(f".{ext}"):
            display_name = f"{base_name}.{ext}"
        else:
            display_name = base_name

        cov_override = str(work_row.get("cover_override") or "")
        has_own_cover = False
        if cov_override != "default":
            has_own_cover = bool(
                work_row["dlsite_cover_url"]
                or (
                    work_row["cover_msg_id"] is not None
                    and (
                        work_row["cover_kind"] == "photo"
                        or work_row["rj_code"]
                        or cov_override == "own"
                    )
                )
            )
        artwork_url: Optional[str]
        if has_own_cover:
            artwork_url = f"/api/cover/{work_id}"
        elif default_cover_available:
            artwork_url = "/api/cover/default"
        else:
            artwork_url = None

        is_ungrouped = va_name == UNGROUPED_VOICE_NAME
        duration_val = float(track_row["duration"] or 0.0)
        return {
            "type": media_kind,
            "name": display_name,
            "path": f"{va_name}/{work_id}/{file_index}",
            "hash": f"{work_id}/{file_index}",
            "workId": work_id,
            "size": int(track_row["size"] or 0),
            "duration": duration_val if duration_val > 0 else None,
            "formatHint": ext or None,
            "mediaStreamUrl": f"/api/media/stream/{work_id}/{file_index}",
            "mediaDownloadUrl": f"/api/media/download/{work_id}/{file_index}",
            "artworkUrl": artwork_url,
            "circleName": None if is_ungrouped else va_name,
            "voiceActors": [] if is_ungrouped else [va_name],
            "modifiedAt": cls._format_iso_utc(int(work_row["created_at"] or 0)),
        }


    def _collect_va_entries_sync(
        self,
        conn: sqlite3.Connection,
        bucket: dict[str, Any],
        *,
        default_cover_available: bool,
        tracks_by_work: Optional[dict[int, tuple[list[sqlite3.Row], list[sqlite3.Row]]]] = None,
    ) -> list[dict[str, Any]]:
        va_name = str(bucket["va_name"])
        folders: list[dict[str, Any]] = []
        files: list[dict[str, Any]] = []
        if tracks_by_work is None:
            tracks_by_work = self._batch_directory_tracks_sync(
                conn, [int(w["id"]) for w in bucket["works"]]
            )
        for w in bucket["works"]:
            wid = int(w["id"])
            media_rows, image_rows = tracks_by_work.get(wid, ([], []))
            if not media_rows:
                continue
            if self._should_fold_directory_work(w, va_name, media_rows, image_rows):
                folders.append(
                    self._build_directory_work_folder_item(
                        va_name, w, len(image_rows) + len(media_rows)
                    )
                )
            else:
                single = len(media_rows) == 1
                for tr in media_rows:
                    files.append(
                        self._build_directory_track_item(
                            va_name,
                            w,
                            tr,
                            single_track=single,
                            inside_subfolder=False,
                            default_cover_available=default_cover_available,
                        )
                    )
        return folders + files


    def _collect_work_subfolder_items_sync(
        self,
        conn: sqlite3.Connection,
        va_name: str,
        work_row: dict[str, Any],
        *,
        default_cover_available: bool,
    ) -> list[dict[str, Any]]:
        wid = int(work_row["id"])
        media_rows, image_rows = self._work_media_and_image_rows_sync(conn, wid)
        items: list[dict[str, Any]] = []
        for idx, img_row in enumerate(image_rows, start=1):
            items.append(
                self._build_directory_image_item(
                    va_name, work_row, img_row, image_ordinal=idx
                )
            )
        single = len(media_rows) == 1
        for tr in media_rows:
            items.append(
                self._build_directory_track_item(
                    va_name,
                    work_row,
                    tr,
                    single_track=single,
                    inside_subfolder=True,
                    default_cover_available=default_cover_available,
                )
            )
        return items


    def _list_directories_sync(
        self,
        path: str,
        page: int,
        page_size: int,
        default_cover_available: bool,
    ) -> tuple[list[dict[str, Any]], int]:
        conn = self._require_conn()
        buckets = self._collect_voice_buckets_sync(conn)
        clean_path = (path or "").strip().strip("/")
        parts = [p.strip() for p in clean_path.split("/") if p.strip()]
        offset = (page - 1) * page_size

        if not parts:
            buckets.sort(
                key=lambda b: (
                    0 if str(b["va_name"]) != UNGROUPED_VOICE_NAME else 1,
                    -max((int(w["created_at"] or 0) for w in b["works"]), default=0),
                    str(b["va_name"]).lower(),
                )
            )
            total = len(buckets)
            page_buckets = buckets[offset : offset + page_size]
            page_work_ids = [
                int(w["id"]) for b in page_buckets for w in b["works"]
            ]
            counts_by_work = self._batch_directory_media_counts_sync(conn, page_work_ids)
            return [
                self._build_directory_folder_item(
                    b,
                    conn,
                    item_count=sum(counts_by_work.get(int(w["id"]), 0) for w in b["works"]),
                )
                for b in page_buckets
            ], total

        va_name = parts[0]
        target_bucket = next((b for b in buckets if str(b["va_name"]) == va_name), None)
        if target_bucket is None:
            return [], 0

        if len(parts) >= 2:
            work_key = parts[1]
            target_work = next(
                (w for w in target_bucket["works"] if str(w["id"]) == work_key),
                None,
            )
            if target_work is None:
                return [], 0
            all_items = self._collect_work_subfolder_items_sync(
                conn, va_name, target_work, default_cover_available=default_cover_available
            )
            return all_items[offset : offset + page_size], len(all_items)

        all_items = self._collect_va_entries_sync(
            conn, target_bucket, default_cover_available=default_cover_available
        )
        return all_items[offset : offset + page_size], len(all_items)


    def _search_directories_sync(
        self,
        keyword: str,
        page: int,
        page_size: int,
        default_cover_available: bool,
    ) -> tuple[list[dict[str, Any]], int]:
        conn = self._require_conn()
        buckets = self._collect_voice_buckets_sync(conn)
        q = (keyword or "").strip().lower()
        offset = (page - 1) * page_size
        if not q:
            return self._list_directories_sync("", page, page_size, default_cover_available)

        folder_matches: list[dict[str, Any]] = []
        track_matches: list[dict[str, Any]] = []
        seen_folders: set[str] = set()
        seen_hashes: set[str] = set()

        buckets.sort(
            key=lambda b: (
                0 if str(b["va_name"]) != UNGROUPED_VOICE_NAME else 1,
                -max((int(w["created_at"] or 0) for w in b["works"]), default=0),
                str(b["va_name"]).lower(),
            )
        )
        all_work_ids = [int(w["id"]) for b in buckets for w in b["works"]]
        tracks_by_work = self._batch_directory_tracks_sync(conn, all_work_ids)
        for bucket in buckets:
            va_name = str(bucket["va_name"])
            va_hit = q in va_name.lower()
            if va_hit and va_name not in seen_folders:
                seen_folders.add(va_name)
                folder_count = sum(
                    len(tracks_by_work.get(int(w["id"]), ([], []))[0])
                    for w in bucket["works"]
                )
                folder_matches.append(
                    self._build_directory_folder_item(bucket, conn, item_count=folder_count)
                )
            for w in bucket["works"]:
                wid = int(w["id"])
                work_title = str(w["title"] or "")
                media_rows, image_rows = tracks_by_work.get(wid, ([], []))
                if not media_rows:
                    continue
                is_folded = self._should_fold_directory_work(w, va_name, media_rows, image_rows)
                work_hit = va_hit or q in work_title.lower()
                if is_folded and work_hit:
                    folder_path = f"{va_name}/{wid}"
                    if folder_path not in seen_folders:
                        seen_folders.add(folder_path)
                        folder_matches.append(
                            self._build_directory_work_folder_item(
                                va_name, w, len(image_rows) + len(media_rows)
                            )
                        )
                single = len(media_rows) == 1
                for tr in media_rows:
                    item = self._build_directory_track_item(
                        va_name,
                        w,
                        tr,
                        single_track=single,
                        inside_subfolder=is_folded,
                        default_cover_available=default_cover_available,
                    )
                    if work_hit or q in str(item["name"]).lower():
                        h = str(item["hash"])
                        if h not in seen_hashes:
                            seen_hashes.add(h)
                            track_matches.append(item)

        combined = folder_matches + track_matches
        return combined[offset : offset + page_size], len(combined)

