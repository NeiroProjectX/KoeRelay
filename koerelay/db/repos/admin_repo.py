"""控制台编辑、声优/社团重命名别名、合集归并与运维核对仓库方法。"""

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

class AdminRepoMixin:
    async def get_admin_counts(self) -> dict[str, int]:
        return await self._run(self._get_admin_counts_sync)


    def _get_admin_counts_sync(self) -> dict[str, int]:
        conn = self._require_conn()
        playable = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM works w WHERE EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))"
            ).fetchone()["c"]
        )
        total = int(conn.execute("SELECT COUNT(*) AS c FROM works").fetchone()["c"])
        tracks = int(conn.execute("SELECT COUNT(*) AS c FROM tracks").fetchone()["c"])
        dlsite_pending = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM works WHERE rj_code IS NOT NULL AND rj_code != '' AND dlsite_status = 'pending'"
            ).fetchone()["c"]
        )
        dlsite_failed = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM works WHERE rj_code IS NOT NULL AND rj_code != '' AND dlsite_status = 'failed'"
            ).fetchone()["c"]
        )
        media_stats = conn.execute(
            "SELECT COALESCE(SUM(size), 0) AS total_bytes, COALESCE(SUM(duration), 0) AS total_dur FROM tracks WHERE media_kind IN ('audio', 'video')"
        ).fetchone()
        entity_stats = conn.execute(
            """
            SELECT
                (SELECT COUNT(DISTINCT va_id) FROM work_vas) AS vas_count,
                (SELECT COUNT(DISTINCT circle_name) FROM works WHERE circle_name IS NOT NULL AND circle_name != '') AS circles_count,
                (SELECT COUNT(DISTINCT tag_id) FROM work_tags) AS tags_count
            """
        ).fetchone()
        ch_state = conn.execute(
            "SELECT COALESCE(MAX(last_msg_id), 0) AS mid, COALESCE(MAX(updated_at), 0) AS upd FROM channel_state"
        ).fetchone()
        return {
            "works_count": playable,
            "draft_works_count": max(0, total - playable),
            "tracks_count": tracks,
            "dlsite_pending": dlsite_pending,
            "dlsite_failed": dlsite_failed,
            "total_media_bytes": int(media_stats["total_bytes"] or 0) if media_stats else 0,
            "total_duration_sec": int(media_stats["total_dur"] or 0) if media_stats else 0,
            "vas_count": int(entity_stats["vas_count"] or 0) if entity_stats else 0,
            "circles_count": int(entity_stats["circles_count"] or 0) if entity_stats else 0,
            "tags_count": int(entity_stats["tags_count"] or 0) if entity_stats else 0,
            "channel_last_msg_id": int(ch_state["mid"] or 0) if ch_state else 0,
            "channel_updated_at": int(ch_state["upd"] or 0) if ch_state else 0,
        }


    async def list_va_aliases(self) -> list[dict[str, Any]]:
        return await self._run(self._list_va_aliases_sync)


    def _list_va_aliases_sync(self) -> list[dict[str, Any]]:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT alias_key, alias_name, canonical_name, created_at FROM va_aliases ORDER BY created_at DESC, alias_name ASC"
        ).fetchall()
        return [
            {
                "alias_key": str(r["alias_key"]),
                "alias_name": str(r["alias_name"]),
                "canonical_name": str(r["canonical_name"]),
                "created_at": int(r["created_at"]),
            }
            for r in rows
        ]


    async def upsert_va_alias(self, alias_name: str, canonical_name: str) -> Optional[dict[str, Any]]:
        return await self._run(self._upsert_va_alias_sync, alias_name, canonical_name)


    @staticmethod
    def _upsert_va_alias_conn(
        conn: sqlite3.Connection, alias_name: str, canonical_name: str
    ) -> Optional[dict[str, Any]]:
        clean_alias = _normalize_entity_token(alias_name)
        clean_target = _normalize_entity_token(canonical_name)
        alias_key = normalize_va_alias_key(clean_alias)
        target_key = normalize_va_alias_key(clean_target)
        if not alias_key or not target_key or alias_key == target_key:
            return None
        # Flatten chained aliases if clean_target itself has an existing canonical target.
        chain = conn.execute(
            "SELECT canonical_name FROM va_aliases WHERE alias_key = ?", (target_key,)
        ).fetchone()
        if chain and str(chain["canonical_name"]).strip():
            clean_target = str(chain["canonical_name"]).strip()
            target_key = normalize_va_alias_key(clean_target)
        now = int(time.time())
        conn.execute(
            """
            INSERT INTO va_aliases(alias_key, alias_name, canonical_name, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(alias_key) DO UPDATE SET
                alias_name = excluded.alias_name,
                canonical_name = excluded.canonical_name,
                created_at = excluded.created_at
            """,
            (alias_key, clean_alias, clean_target, now),
        )
        # Cascade any existing aliases whose canonical target was clean_alias -> clean_target
        old_target_rows = conn.execute(
            "SELECT alias_key, canonical_name FROM va_aliases WHERE alias_key != ?", (alias_key,)
        ).fetchall()
        for row in old_target_rows:
            if normalize_va_alias_key(str(row["canonical_name"])) == alias_key:
                conn.execute(
                    "UPDATE va_aliases SET canonical_name = ? WHERE alias_key = ?",
                    (clean_target, str(row["alias_key"])),
                )
        return {
            "alias_key": alias_key,
            "alias_name": clean_alias,
            "canonical_name": clean_target,
            "created_at": now,
        }


    def _upsert_va_alias_sync(self, alias_name: str, canonical_name: str) -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        res = self._upsert_va_alias_conn(conn, alias_name, canonical_name)
        conn.commit()
        return res


    async def delete_va_alias(self, alias_key: str) -> bool:
        return await self._run(self._delete_va_alias_sync, alias_key)


    def _delete_va_alias_sync(self, alias_key: str) -> bool:
        conn = self._require_conn()
        cur = conn.execute("DELETE FROM va_aliases WHERE alias_key = ?", (alias_key.strip(),))
        conn.commit()
        return cur.rowcount > 0


    async def resolve_va_names(self, names: Iterable[str]) -> list[str]:
        return await self._run(self._resolve_va_names_sync, list(names))


    def _resolve_va_names_sync(self, names: list[str]) -> list[str]:
        conn = self._require_conn()
        return self._resolve_va_names_conn(conn, names)


    @staticmethod
    def _resolve_va_names_conn(conn: sqlite3.Connection, names: Iterable[str]) -> list[str]:
        rows = conn.execute("SELECT alias_key, canonical_name FROM va_aliases").fetchall()
        alias_map = {str(r["alias_key"]): str(r["canonical_name"]) for r in rows}
        resolved: list[str] = []
        seen: set[str] = set()
        for raw in names:
            clean = _normalize_entity_token(str(raw or ""))
            if not clean:
                continue
            key = normalize_va_alias_key(clean)
            mapped = alias_map.get(key, clean) if key else clean
            low = mapped.lower()
            if low not in seen:
                seen.add(low)
                resolved.append(mapped)
        return resolved


    async def get_work_caption_target(self, work_id: int) -> Optional[dict[str, Any]]:
        return await self._run(self._get_work_caption_target_sync, work_id)


    def _get_work_caption_target_sync(self, work_id: int) -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        w = conn.execute(
            "SELECT id, chat_id, anchor_msg_id FROM works WHERE id = ?", (work_id,)
        ).fetchone()
        if not w:
            return None
        msgs = conn.execute(
            """
            SELECT msg_id, text, media_json
            FROM channel_messages
            WHERE work_id = ? AND is_deleted = 0
            ORDER BY msg_id ASC
            """,
            (work_id,),
        ).fetchall()
        chosen: Optional[sqlite3.Row] = None
        for r in msgs:
            txt = str(r["text"] or "").strip()
            if not txt:
                continue
            # Prefer a non-seal descriptive caption message over trailing bare #RJ... seals
            if _RJ_SEAL_ONLY_RE.fullmatch(txt):
                continue
            chosen = r
            break
        if chosen is None and msgs:
            chosen = msgs[0]
        target_msg_id = int(chosen["msg_id"]) if chosen else int(w["anchor_msg_id"])
        has_media = bool(chosen and chosen["media_json"])
        return {
            "work_id": int(w["id"]),
            "chat_id": int(w["chat_id"]),
            "msg_id": target_msg_id,
            "has_media": has_media,
        }


    async def update_channel_message_text(self, chat_id: int, msg_id: int, new_text: str) -> None:
        await self._run(self._update_channel_message_text_sync, chat_id, msg_id, new_text)


    def _update_channel_message_text_sync(self, chat_id: int, msg_id: int, new_text: str) -> None:
        conn = self._require_conn()
        conn.execute(
            "UPDATE channel_messages SET text = ? WHERE chat_id = ? AND msg_id = ?",
            (new_text, chat_id, msg_id),
        )
        conn.commit()


    async def admin_list_works(
        self,
        *,
        q: str = "",
        scope: str = "all",
        sort: str = "created_at",
        issue: str = "all",
        circle: str = "",
        va: str = "",
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[dict[str, Any]], int]:
        return await self._run(
            self._admin_list_works_sync, q, scope, sort, issue, circle, va, page, page_size
        )


    def _admin_list_works_sync(
        self,
        q: str,
        scope: str,
        sort: str,
        issue: str,
        circle: str,
        va: str,
        page: int,
        page_size: int,
    ) -> tuple[list[dict[str, Any]], int]:
        conn = self._require_conn()
        playable = "EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))"
        where = [playable]
        params: list[Any] = []
        if scope == "rj":
            where.append("(w.rj_code IS NOT NULL AND w.rj_code != '')")
        elif scope == "non_rj":
            where.append("(w.rj_code IS NULL OR w.rj_code = '')")

        if circle.strip():
            where.append("w.circle_name = ?")
            params.append(circle.strip())
        if va.strip():
            if va.strip() == UNGROUPED_VOICE_NAME:
                where.append("NOT EXISTS (SELECT 1 FROM work_vas wv WHERE wv.work_id = w.id)")
            else:
                where.append(
                    "EXISTS (SELECT 1 FROM work_vas wv JOIN vas v ON v.id = wv.va_id WHERE wv.work_id = w.id AND v.name = ?)"
                )
                params.append(va.strip())

        if issue == "default_with_own":
            base_where = list(where)
            base_where.append(
                "("
                "w.cover_override = 'default' "
                "OR ((w.dlsite_cover_url IS NULL OR w.dlsite_cover_url = '') "
                "AND (w.cover_msg_id IS NULL OR (w.cover_kind != 'photo' AND (w.rj_code IS NULL OR w.rj_code = '') AND w.cover_override != 'own')))"
                ")"
            )
            order_map = {
                "created_at": "w.created_at DESC, w.id DESC",
                "duration": "w.duration DESC, w.id DESC",
                "release": "w.release_date DESC, w.created_at DESC, w.id DESC",
                "title": "LOWER(w.title) ASC, w.id DESC",
                "rj": "COALESCE(UPPER(w.rj_code), '') ASC, w.id DESC",
            }
            order_sql = order_map.get(sort, "w.created_at DESC, w.id DESC")
            cand_rows = conn.execute(
                f"SELECT w.* FROM works w WHERE {' AND '.join(base_where)} ORDER BY {order_sql}",
                params,
            ).fetchall()
            matched = [
                h
                for h in (self._hydrate_admin_work_sync(conn, r, include_tracks=False) for r in cand_rows)
                if h["cover_mode"] == "default" and h["has_own_cover"]
            ]
            offset = (max(1, page) - 1) * page_size
            return matched[offset : offset + page_size], len(matched)

        if issue == "duplicate_rj":
            where.append(
                f"""
                w.rj_code IS NOT NULL AND w.rj_code != '' AND UPPER(w.rj_code) IN (
                    SELECT UPPER(w2.rj_code) FROM works w2
                    WHERE w2.rj_code IS NOT NULL AND w2.rj_code != ''
                      AND EXISTS (SELECT 1 FROM tracks t2 WHERE t2.work_id = w2.id AND t2.media_kind IN ('audio', 'video'))
                    GROUP BY UPPER(w2.rj_code) HAVING COUNT(*) >= 2
                )
                """
            )
        elif issue == "dlsite_missing":
            where.append("(w.rj_code IS NOT NULL AND w.rj_code != '' AND w.dlsite_status != 'done')")
        elif issue == "ungrouped":
            where.append("NOT EXISTS (SELECT 1 FROM work_vas wv WHERE wv.work_id = w.id)")
        elif issue == "no_cover":
            where.append(
                "("
                "w.cover_override = 'default' "
                "OR ((w.dlsite_cover_url IS NULL OR w.dlsite_cover_url = '') "
                "AND (w.cover_msg_id IS NULL OR (w.cover_kind != 'photo' AND (w.rj_code IS NULL OR w.rj_code = '') AND w.cover_override != 'own')))"
                ")"
            )

        keyword = (q or "").strip()
        if keyword:
            like_pat = f"%{keyword}%"
            where.append(
                "("
                "w.title LIKE ? OR w.source_id LIKE ? OR COALESCE(w.rj_code, '') LIKE ? "
                "OR w.circle_name LIKE ? "
                "OR EXISTS (SELECT 1 FROM work_vas wv JOIN vas v ON v.id = wv.va_id WHERE wv.work_id = w.id AND v.name LIKE ?) "
                "OR EXISTS (SELECT 1 FROM work_tags wt JOIN tags tg ON tg.id = wt.tag_id WHERE wt.work_id = w.id AND tg.name LIKE ?)"
                ")"
            )
            params.extend([like_pat] * 6)

        where_sql = " AND ".join(where)
        total = int(
            conn.execute(f"SELECT COUNT(*) AS c FROM works w WHERE {where_sql}", params).fetchone()["c"]
        )
        if total == 0:
            return [], 0

        order_map = {
            "created_at": "w.created_at DESC, w.id DESC",
            "duration": "w.duration DESC, w.id DESC",
            "release": "w.release_date DESC, w.created_at DESC, w.id DESC",
            "title": "LOWER(w.title) ASC, w.id DESC",
            "rj": "COALESCE(UPPER(w.rj_code), '') ASC, w.id DESC",
        }
        order_sql = order_map.get(sort, "w.created_at DESC, w.id DESC")
        offset = (max(1, page) - 1) * page_size
        rows = conn.execute(
            f"""
            SELECT w.* FROM works w
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """,
            [*params, page_size, offset],
        ).fetchall()
        items = [self._hydrate_admin_work_sync(conn, r, include_tracks=False) for r in rows]
        return items, total


    async def admin_get_work(self, work_id: int) -> Optional[dict[str, Any]]:
        return await self._run(self._admin_get_work_sync, work_id)


    def _admin_get_work_sync(self, work_id: int) -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        row = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
        return self._hydrate_admin_work_sync(conn, row, include_tracks=True) if row else None


    @classmethod
    def _hydrate_admin_work_sync(
        cls, conn: sqlite3.Connection, row: sqlite3.Row, *, include_tracks: bool = False
    ) -> dict[str, Any]:
        wid = int(row["id"])
        tags_rows = conn.execute(
            "SELECT t.name FROM tags t JOIN work_tags wt ON wt.tag_id = t.id WHERE wt.work_id = ? ORDER BY t.id ASC",
            (wid,),
        ).fetchall()
        vas_rows = conn.execute(
            "SELECT v.name FROM vas v JOIN work_vas wv ON wv.va_id = v.id WHERE wv.work_id = ? ORDER BY v.name ASC",
            (wid,),
        ).fetchall()
        track_stats = conn.execute(
            """
            SELECT
                SUM(CASE WHEN media_kind = 'audio' THEN 1 ELSE 0 END) AS audio_cnt,
                SUM(CASE WHEN media_kind = 'video' THEN 1 ELSE 0 END) AS video_cnt,
                SUM(CASE WHEN media_kind = 'image' THEN 1 ELSE 0 END) AS image_cnt,
                SUM(CASE WHEN media_kind = 'subtitle' THEN 1 ELSE 0 END) AS sub_cnt
            FROM tracks WHERE work_id = ?
            """,
            (wid,),
        ).fetchone()
        msg_rows = conn.execute(
            "SELECT msg_id FROM channel_messages WHERE work_id = ? AND is_deleted = 0 ORDER BY msg_id ASC",
            (wid,),
        ).fetchall()
        rj = row["rj_code"] or None
        cov_kind = str(row["cover_kind"] or "")
        cov_override = str(row["cover_override"] or "")
        own_fb = cls._find_own_cover_fallback_sync(conn, wid) if row["cover_msg_id"] is None else None
        has_own_cover = bool(row["cover_msg_id"] is not None or own_fb is not None)
        own_cover_kind = cov_kind or (own_fb[1] if own_fb else "")
        if cov_override == "default":
            has_channel_cover = False
        elif cov_override == "own":
            has_channel_cover = has_own_cover
        else:
            has_channel_cover = bool(row["cover_msg_id"] is not None and (cov_kind == "photo" or rj))
        has_dlsite_cover = bool(row["dlsite_cover_url"]) and cov_override != "default"
        if cov_override == "default":
            cover_mode = "default"
        elif has_channel_cover:
            cover_mode = cov_kind or own_cover_kind or "channel"
        elif has_dlsite_cover:
            cover_mode = "dlsite"
        else:
            cover_mode = "default"
        payload: dict[str, Any] = {
            "id": wid,
            "chat_id": int(row["chat_id"]),
            "title": str(row["title"]),
            "rj_code": rj,
            "source_id": str(row["source_id"]),
            "circle_name": str(row["circle_name"] or ""),
            "vas": [str(r["name"]) for r in vas_rows],
            "tags": [str(r["name"]) for r in tags_rows],
            "age": str(row["age"] or "adult"),
            "nsfw": bool(int(row["nsfw"] or 0)),
            "release_date": str(row["release_date"] or ""),
            "has_subtitle": bool(int(row["has_subtitle"] or 0)),
            "duration": max(0, int(row["duration"] or 0)),
            "audio_count": int(track_stats["audio_cnt"] or 0) if track_stats else 0,
            "video_count": int(track_stats["video_cnt"] or 0) if track_stats else 0,
            "image_count": int(track_stats["image_cnt"] or 0) if track_stats else 0,
            "subtitle_count": int(track_stats["sub_cnt"] or 0) if track_stats else 0,
            "cover_mode": cover_mode,
            "cover_override": cov_override,
            "has_own_cover": has_own_cover,
            "own_cover_kind": own_cover_kind,
            "has_channel_cover": has_channel_cover,
            "has_dlsite_cover": has_dlsite_cover,
            "dlsite_status": str(row["dlsite_status"] or ""),
            "dir_mode": str(row["dir_mode"] or "auto") if "dir_mode" in row.keys() else "auto",
            "dir_folder_name": str(row["dir_folder_name"] or "") if "dir_folder_name" in row.keys() else "",
            "manual_edited": bool(int(row["manual_edited"] or 0)),
            "created_at": int(row["created_at"] or 0),
            "msg_ids": [int(r["msg_id"]) for r in msg_rows],
        }
        if include_tracks:
            track_rows = conn.execute(
                """
                SELECT file_index, msg_id, media_kind, title, folder_path, ext, size, duration
                FROM tracks WHERE work_id = ?
                ORDER BY file_index ASC
                """,
                (wid,),
            ).fetchall()
            payload["tracks"] = [
                {
                    "file_index": int(tr["file_index"]),
                    "msg_id": int(tr["msg_id"]),
                    "media_kind": str(tr["media_kind"]),
                    "title": str(tr["title"]),
                    "folder_path": str(tr["folder_path"] or ""),
                    "ext": str(tr["ext"] or ""),
                    "size": int(tr["size"] or 0),
                    "duration": float(tr["duration"] or 0.0),
                }
                for tr in track_rows
            ]
            payload["raw_text"] = str(row["raw_text"] or "")
        return payload


    async def admin_facets(self) -> dict[str, Any]:
        return await self._run(self._admin_facets_sync)


    def _admin_facets_sync(self) -> dict[str, Any]:
        conn = self._require_conn()
        playable = "EXISTS (SELECT 1 FROM tracks tk WHERE tk.work_id = w.id AND tk.media_kind IN ('audio', 'video'))"
        rj_cnt = int(
            conn.execute(
                f"SELECT COUNT(*) AS c FROM works w WHERE {playable} AND w.rj_code IS NOT NULL AND w.rj_code != ''"
            ).fetchone()["c"]
        )
        non_rj_cnt = int(
            conn.execute(
                f"SELECT COUNT(*) AS c FROM works w WHERE {playable} AND (w.rj_code IS NULL OR w.rj_code = '')"
            ).fetchone()["c"]
        )
        dlsite_missing_cnt = int(
            conn.execute(
                f"SELECT COUNT(*) AS c FROM works w WHERE {playable} AND w.rj_code IS NOT NULL AND w.rj_code != '' AND w.dlsite_status != 'done'"
            ).fetchone()["c"]
        )
        ungrouped_cnt = int(
            conn.execute(
                f"SELECT COUNT(*) AS c FROM works w WHERE {playable} AND NOT EXISTS (SELECT 1 FROM work_vas wv WHERE wv.work_id = w.id)"
            ).fetchone()["c"]
        )
        no_cover_rows = conn.execute(
            f"""
            SELECT w.* FROM works w
            WHERE {playable}
              AND (
                w.cover_override = 'default'
                OR (
                    (w.dlsite_cover_url IS NULL OR w.dlsite_cover_url = '')
                    AND (w.cover_msg_id IS NULL OR (w.cover_kind != 'photo' AND (w.rj_code IS NULL OR w.rj_code = '') AND w.cover_override != 'own'))
                )
              )
            """
        ).fetchall()
        no_cover_cnt = len(no_cover_rows)
        default_with_own_cnt = sum(
            1
            for r in no_cover_rows
            if (lambda h: h["cover_mode"] == "default" and h["has_own_cover"])(
                self._hydrate_admin_work_sync(conn, r, include_tracks=False)
            )
        )
        va_count_rows = conn.execute(
            f"""
            SELECT v.name, COUNT(DISTINCT wv.work_id) AS c
            FROM vas v
            JOIN work_vas wv ON wv.va_id = v.id
            JOIN works w ON w.id = wv.work_id
            WHERE {playable}
            GROUP BY v.id, v.name
            ORDER BY c DESC, v.name ASC
            LIMIT 120
            """
        ).fetchall()
        vas = [str(r["name"]) for r in va_count_rows[:60]]
        all_va_counts = [
            {"va_name": str(r["name"]), "work_count": int(r["c"])}
            for r in va_count_rows
        ]
        tags = [
            str(r["name"])
            for r in conn.execute(
                f"""
                SELECT t.name, COUNT(DISTINCT wt.work_id) AS c
                FROM tags t
                JOIN work_tags wt ON wt.tag_id = t.id
                JOIN works w ON w.id = wt.work_id
                WHERE {playable}
                GROUP BY t.id, t.name
                ORDER BY c DESC, t.id ASC
                LIMIT 60
                """
            ).fetchall()
        ]
        circle_rows = conn.execute(
            f"""
            SELECT w.circle_name, COUNT(*) AS work_count, SUM(CASE WHEN w.rj_code IS NOT NULL AND w.rj_code != '' THEN 1 ELSE 0 END) AS rj_count
            FROM works w
            WHERE {playable} AND w.circle_name IS NOT NULL AND w.circle_name != ''
            GROUP BY w.circle_name
            ORDER BY work_count DESC, w.circle_name ASC
            """
        ).fetchall()
        circle_buckets = [
            {
                "circle_name": str(r["circle_name"]),
                "work_count": int(r["work_count"]),
                "rj_count": int(r["rj_count"] or 0),
            }
            for r in circle_rows
        ]
        dup_codes = [
            str(r["code"])
            for r in conn.execute(
                f"""
                SELECT UPPER(w.rj_code) AS code, COUNT(*) AS c
                FROM works w
                WHERE {playable} AND w.rj_code IS NOT NULL AND w.rj_code != ''
                GROUP BY UPPER(w.rj_code)
                HAVING c >= 2
                ORDER BY c DESC, code ASC
                """
            ).fetchall()
        ]
        duplicate_rjs: list[dict[str, Any]] = []
        for code in dup_codes:
            d_rows = conn.execute(
                f"""
                SELECT w.id, w.title, w.circle_name, w.created_at,
                       (SELECT COUNT(*) FROM tracks tk WHERE tk.work_id = w.id AND tk.media_kind IN ('audio', 'video')) AS track_count
                FROM works w
                WHERE {playable} AND UPPER(w.rj_code) = ?
                ORDER BY w.id ASC
                """,
                (code,),
            ).fetchall()
            duplicate_rjs.append(
                {
                    "rj_code": code,
                    "works": [
                        {
                            "id": int(dr["id"]),
                            "title": str(dr["title"]),
                            "circle_name": str(dr["circle_name"] or ""),
                            "track_count": int(dr["track_count"] or 0),
                            "created_at": int(dr["created_at"] or 0),
                        }
                        for dr in d_rows
                    ],
                }
            )

        buckets = self._collect_voice_buckets_sync(conn)
        va_buckets = []
        for b in buckets:
            b_works = b["works"]
            va_name = str(b["va_name"])
            folded_cnt = 0
            track_cnt = 0
            audio_cnt = 0
            video_cnt = 0
            total_dur = 0
            latest_created_at = 0
            latest_title = ""
            for w in b_works:
                created_ts = int(w["created_at"] or 0)
                if created_ts >= latest_created_at:
                    latest_created_at = created_ts
                    latest_title = str(w["title"] or "")
                total_dur += max(0, int(w["duration"] or 0))
                m_rows, i_rows = self._work_media_and_image_rows_sync(conn, int(w["id"]))
                track_cnt += len(m_rows)
                for mr in m_rows:
                    if str(mr["media_kind"]) == "video":
                        video_cnt += 1
                    else:
                        audio_cnt += 1
                if self._should_fold_directory_work(w, va_name, m_rows, i_rows):
                    folded_cnt += 1
            va_buckets.append(
                {
                    "va_name": va_name,
                    "work_count": len(b_works),
                    "track_count": track_cnt,
                    "audio_count": audio_cnt,
                    "video_count": video_cnt,
                    "total_duration": total_dur,
                    "folded_count": folded_cnt,
                    "latest_created_at": latest_created_at,
                    "latest_title": latest_title,
                    "sample_work_ids": [int(w["id"]) for w in b_works[:10]],
                }
            )
        va_buckets.sort(key=lambda x: (-int(x["latest_created_at"]), -int(x["track_count"]), str(x["va_name"])))
        return {
            "rj_works_count": rj_cnt,
            "non_rj_works_count": non_rj_cnt,
            "dlsite_missing_count": dlsite_missing_cnt,
            "ungrouped_count": ungrouped_cnt,
            "no_cover_count": no_cover_cnt,
            "default_with_own_count": default_with_own_cnt,
            "known_vas": vas,
            "all_va_counts": all_va_counts,
            "known_tags": tags,
            "known_circles": [c["circle_name"] for c in circle_buckets[:30]],
            "circle_buckets": circle_buckets,
            "duplicate_rjs": duplicate_rjs,
            "va_buckets": va_buckets,
        }


    async def admin_update_work(
        self,
        work_id: int,
        *,
        title: Optional[str] = None,
        rj_code: Optional[str] = None,
        circle_name: Optional[str] = None,
        va_names: Optional[list[str]] = None,
        tag_names: Optional[list[str]] = None,
        nsfw: Optional[bool] = None,
        release_date: Optional[str] = None,
        manual_edited: Optional[bool] = None,
        cover_action: Optional[str] = None,
        reset_cover: bool = False,
        dir_mode: Optional[str] = None,
        dir_folder_name: Optional[str] = None,
        dlsite_status: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        return await self._run(
            self._admin_update_work_sync,
            work_id,
            title,
            rj_code,
            circle_name,
            va_names,
            tag_names,
            nsfw,
            release_date,
            manual_edited,
            cover_action,
            reset_cover,
            dir_mode,
            dir_folder_name,
            dlsite_status,
        )


    def _admin_update_work_sync(
        self,
        work_id: int,
        title: Optional[str],
        rj_code: Optional[str],
        circle_name: Optional[str],
        va_names: Optional[list[str]],
        tag_names: Optional[list[str]],
        nsfw: Optional[bool],
        release_date: Optional[str],
        manual_edited: Optional[bool],
        cover_action: Optional[str],
        reset_cover: bool,
        dir_mode: Optional[str] = None,
        dir_folder_name: Optional[str] = None,
        dlsite_status_override: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        now = int(time.time())
        conn.execute("BEGIN")
        try:
            row = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
            if not row:
                conn.rollback()
                return None

            new_title = title.strip() if (title is not None and title.strip()) else str(row["title"])
            if rj_code is not None:
                cleaned_rj = rj_code.strip().upper()
                new_rj: Optional[str] = cleaned_rj if cleaned_rj else None
                new_source_id = new_rj if new_rj else f"TG-{int(row['anchor_msg_id'])}"
                rj_changed = new_rj != (row["rj_code"] or None)
            else:
                new_rj = row["rj_code"] or None
                new_source_id = str(row["source_id"])
                rj_changed = False

            if circle_name is not None:
                new_circle_name = circle_name.strip() or str(row["circle_name"] or "")
                new_circle_id = self._ensure_circle_sync(conn, new_circle_name)
            else:
                new_circle_name = str(row["circle_name"] or "")
                new_circle_id = row["circle_id"]

            new_nsfw = int(row["nsfw"] or 0) if nsfw is None else (1 if nsfw else 0)
            new_age = ("adult" if new_nsfw else "general") if nsfw is not None else str(row["age"] or "adult")
            new_release = release_date.strip() if release_date is not None else str(row["release_date"] or "")
            new_manual = 1 if manual_edited is None else (1 if manual_edited else 0)

            action = cover_action or ("default" if reset_cover else "keep")
            new_cover_override = str(row["cover_override"] or "")
            if action == "default":
                cover_msg_id = None
                cover_kind = None
                dlsite_cover_url = ""
                new_cover_override = "default"
            elif action == "dlsite":
                cover_msg_id = None
                cover_kind = None
                dlsite_cover_url = "" if rj_changed else str(row["dlsite_cover_url"] or "")
                new_cover_override = "dlsite"
            elif action == "own":
                fb = self._find_own_cover_fallback_sync(conn, work_id)
                if row["cover_msg_id"] is not None:
                    cover_msg_id = row["cover_msg_id"]
                    cover_kind = row["cover_kind"]
                elif fb is not None:
                    cover_msg_id, cover_kind, _ = fb
                else:
                    cover_msg_id = None
                    cover_kind = None
                dlsite_cover_url = "" if rj_changed else str(row["dlsite_cover_url"] or "")
                new_cover_override = "own"
            else:
                cover_msg_id = row["cover_msg_id"]
                cover_kind = row["cover_kind"]
                dlsite_cover_url = "" if rj_changed else str(row["dlsite_cover_url"] or "")

            if dlsite_status_override in ("done", "pending", "not_found", "failed"):
                dlsite_status = dlsite_status_override
            elif rj_changed and new_rj:
                dlsite_status = "pending"
            else:
                dlsite_status = str(row["dlsite_status"] or "pending")
            dlsite_fetched_at = 0 if (rj_changed and new_rj) else int(row["dlsite_fetched_at"] or 0)
            new_dir_mode = (
                self._normalize_dir_mode(dir_mode)
                if dir_mode is not None
                else self._normalize_dir_mode(row["dir_mode"])
            )
            if dir_folder_name is not None:
                new_dir_folder = dir_folder_name.strip()
            else:
                new_dir_folder = str(row["dir_folder_name"] or "")
            if new_dir_mode != "subfolder" and dir_mode is not None:
                new_dir_folder = ""

            conn.execute(
                """
                UPDATE works SET
                    title = ?,
                    rj_code = ?,
                    source_id = ?,
                    circle_id = ?,
                    circle_name = ?,
                    age = ?,
                    nsfw = ?,
                    release_date = ?,
                    cover_msg_id = ?,
                    cover_kind = ?,
                    cover_override = ?,
                    dlsite_cover_url = ?,
                    dlsite_status = ?,
                    dlsite_fetched_at = ?,
                    dir_mode = ?,
                    dir_folder_name = ?,
                    manual_edited = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_rj,
                    new_source_id,
                    new_circle_id,
                    new_circle_name,
                    new_age,
                    new_nsfw,
                    new_release,
                    cover_msg_id,
                    cover_kind,
                    new_cover_override,
                    dlsite_cover_url,
                    dlsite_status,
                    dlsite_fetched_at,
                    new_dir_mode,
                    new_dir_folder,
                    new_manual,
                    now,
                    work_id,
                ),
            )
            if dir_mode is not None or dir_folder_name is not None:
                msg_rows = conn.execute(
                    "SELECT chat_id, msg_id FROM channel_messages WHERE work_id = ? AND is_deleted = 0",
                    (work_id,),
                ).fetchall()
                for mr in msg_rows:
                    conn.execute(
                        """
                        INSERT INTO channel_dir_hints(chat_id, msg_id, dir_mode, dir_folder_name, created_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                            dir_mode = excluded.dir_mode,
                            dir_folder_name = excluded.dir_folder_name,
                            created_at = excluded.created_at
                        """,
                        (int(mr["chat_id"]), int(mr["msg_id"]), new_dir_mode, new_dir_folder, now),
                    )

            if tag_names is not None:
                conn.execute("DELETE FROM work_tags WHERE work_id = ?", (work_id,))
                seen_tags: set[str] = set()
                for raw_t in tag_names:
                    tname = raw_t.strip()
                    if not tname or tname.lower() in seen_tags:
                        continue
                    seen_tags.add(tname.lower())
                    tid = self._ensure_tag_sync(conn, tname)
                    conn.execute(
                        "INSERT OR IGNORE INTO work_tags(work_id, tag_id) VALUES (?, ?)",
                        (work_id, tid),
                    )
                conn.execute("DELETE FROM tags WHERE id NOT IN (SELECT DISTINCT tag_id FROM work_tags)")

            if va_names is not None:
                conn.execute("DELETE FROM work_vas WHERE work_id = ?", (work_id,))
                seen_vas: set[str] = set()
                for raw_v in va_names:
                    vname = raw_v.strip()
                    if not vname or vname.lower() in seen_vas:
                        continue
                    seen_vas.add(vname.lower())
                    vid = self._ensure_va_sync(conn, vname)
                    conn.execute(
                        "INSERT OR IGNORE INTO work_vas(work_id, va_id) VALUES (?, ?)",
                        (work_id, vid),
                    )
                conn.execute("DELETE FROM vas WHERE id NOT IN (SELECT DISTINCT va_id FROM work_vas)")

            self._refresh_work_fts_sync(conn, work_id)
            conn.commit()
            updated = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
            return self._hydrate_admin_work_sync(conn, updated, include_tracks=True) if updated else None
        except Exception:
            conn.rollback()
            raise


    async def admin_rename_entity(
        self, *, kind: str, old_name: str, new_name: str, remember_alias: bool = True
    ) -> int:
        return await self._run(self._admin_rename_entity_sync, kind, old_name, new_name, remember_alias)


    def _admin_rename_entity_sync(
        self, kind: str, old_name: str, new_name: str, remember_alias: bool = True
    ) -> int:
        old_clean = old_name.strip()
        new_clean = new_name.strip()
        if not old_clean or not new_clean or old_clean == new_clean:
            return 0
        conn = self._require_conn()
        conn.execute("BEGIN")
        try:
            affected_ids: list[int] = []
            if kind == "va":
                old_row = conn.execute("SELECT id FROM vas WHERE name = ?", (old_clean,)).fetchone()
                if not old_row:
                    if remember_alias:
                        self._upsert_va_alias_conn(conn, old_clean, new_clean)
                        conn.commit()
                        return 0
                    conn.rollback()
                    return 0
                old_id = str(old_row["id"])
                w_rows = conn.execute("SELECT work_id FROM work_vas WHERE va_id = ?", (old_id,)).fetchall()
                affected_ids = [int(r["work_id"]) for r in w_rows]
                new_id = self._ensure_va_sync(conn, new_clean)
                if new_id != old_id:
                    conn.execute(
                        "INSERT OR IGNORE INTO work_vas(work_id, va_id) SELECT work_id, ? FROM work_vas WHERE va_id = ?",
                        (new_id, old_id),
                    )
                    conn.execute("DELETE FROM work_vas WHERE va_id = ?", (old_id,))
                    conn.execute("DELETE FROM vas WHERE id = ?", (old_id,))
                if remember_alias:
                    self._upsert_va_alias_conn(conn, old_clean, new_clean)
            elif kind == "circle":
                w_rows = conn.execute("SELECT id FROM works WHERE circle_name = ?", (old_clean,)).fetchall()
                affected_ids = [int(r["id"]) for r in w_rows]
                new_cid = self._ensure_circle_sync(conn, new_clean)
                old_crow = conn.execute("SELECT id FROM circles WHERE name = ?", (old_clean,)).fetchone()
                conn.execute(
                    "UPDATE works SET circle_id = ?, circle_name = ? WHERE circle_name = ?",
                    (new_cid, new_clean, old_clean),
                )
                if old_crow and int(old_crow["id"]) != new_cid:
                    conn.execute("DELETE FROM circles WHERE id = ?", (int(old_crow["id"]),))
            else:
                conn.rollback()
                return 0

            for wid in affected_ids:
                self._refresh_work_fts_sync(conn, wid)
            conn.commit()
            return len(affected_ids)
        except Exception:
            conn.rollback()
            raise


    async def admin_rename_track(self, work_id: int, file_index: int, new_title: str) -> Optional[dict[str, Any]]:
        return await self._run(self._admin_rename_track_sync, work_id, file_index, new_title)


    def _admin_rename_track_sync(self, work_id: int, file_index: int, new_title: str) -> Optional[dict[str, Any]]:
        clean = new_title.strip()
        if not clean:
            return None
        conn = self._require_conn()
        cur = conn.execute(
            "UPDATE tracks SET title = ? WHERE work_id = ? AND file_index = ?",
            (clean, work_id, file_index),
        )
        if not cur.rowcount:
            return None
        conn.commit()
        return self._admin_get_work_sync(work_id)


    async def admin_delete_track(self, work_id: int, file_index: int) -> Optional[dict[str, Any]]:
        return await self._run(self._admin_delete_track_sync, work_id, file_index)


    def _admin_delete_track_sync(self, work_id: int, file_index: int) -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        tr = conn.execute(
            "SELECT chat_id, msg_id FROM tracks WHERE work_id = ? AND file_index = ?",
            (work_id, file_index),
        ).fetchone()
        if not tr:
            return None
        chat_id = int(tr["chat_id"])
        msg_id = int(tr["msg_id"])
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM tracks WHERE work_id = ? AND file_index = ?", (work_id, file_index))
            conn.execute(
                "UPDATE channel_messages SET work_id = NULL, is_deleted = 1 WHERE chat_id = ? AND msg_id = ?",
                (chat_id, msg_id),
            )
            remain = conn.execute(
                "SELECT SUM(CASE WHEN media_kind IN ('audio', 'video') THEN duration ELSE 0 END) AS dur, "
                "SUM(CASE WHEN media_kind IN ('audio', 'video') THEN 1 ELSE 0 END) AS playable, "
                "SUM(CASE WHEN media_kind = 'subtitle' THEN 1 ELSE 0 END) AS subs "
                "FROM tracks WHERE work_id = ?",
                (work_id,),
            ).fetchone()
            playable_cnt = int(remain["playable"] or 0) if remain else 0
            if playable_cnt == 0:
                conn.execute("DELETE FROM works_fts WHERE work_id = ?", (work_id,))
                conn.execute("DELETE FROM works WHERE id = ?", (work_id,))
                conn.execute("DELETE FROM tags WHERE id NOT IN (SELECT DISTINCT tag_id FROM work_tags)")
                conn.execute("DELETE FROM vas WHERE id NOT IN (SELECT DISTINCT va_id FROM work_vas)")
            else:
                work_cov = conn.execute(
                    "SELECT cover_msg_id FROM works WHERE id = ?", (work_id,)
                ).fetchone()
                if work_cov and work_cov["cover_msg_id"] == msg_id:
                    fb = self._find_own_cover_fallback_sync(conn, work_id)
                    new_cov_id = fb[0] if fb is not None else None
                    new_cov_kind = fb[1] if fb is not None else None
                    conn.execute(
                        "UPDATE works SET duration = ?, has_subtitle = ?, cover_msg_id = ?, cover_kind = ?, updated_at = ? WHERE id = ?",
                        (
                            int(round(float(remain["dur"] or 0.0))),
                            1 if int(remain["subs"] or 0) > 0 else 0,
                            new_cov_id,
                            new_cov_kind,
                            int(time.time()),
                            work_id,
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE works SET duration = ?, has_subtitle = ?, updated_at = ? WHERE id = ?",
                        (
                            int(round(float(remain["dur"] or 0.0))),
                            1 if int(remain["subs"] or 0) > 0 else 0,
                            int(time.time()),
                            work_id,
                        ),
                    )
                self._refresh_work_fts_sync(conn, work_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return {
            "chat_id": chat_id,
            "msg_id": msg_id,
            "work_deleted": playable_cnt == 0,
            "item": None if playable_cnt == 0 else self._admin_get_work_sync(work_id),
        }


    async def admin_cleanup_drafts(self) -> int:
        return await self._run(self._admin_cleanup_drafts_sync)


    def _admin_cleanup_drafts_sync(self) -> int:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT id FROM works w WHERE NOT EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))"
        ).fetchall()
        ids = [int(r["id"]) for r in rows]
        if not ids:
            return 0
        conn.execute("BEGIN")
        try:
            for wid in ids:
                conn.execute("UPDATE channel_messages SET work_id = NULL WHERE work_id = ?", (wid,))
                conn.execute("DELETE FROM works_fts WHERE work_id = ?", (wid,))
                conn.execute("DELETE FROM works WHERE id = ?", (wid,))
            conn.execute("DELETE FROM tags WHERE id NOT IN (SELECT DISTINCT tag_id FROM work_tags)")
            conn.execute("DELETE FROM vas WHERE id NOT IN (SELECT DISTINCT va_id FROM work_vas)")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return len(ids)


    async def admin_rebuild_fts(self) -> int:
        return await self._run(self._admin_rebuild_fts_sync)


    def _admin_rebuild_fts_sync(self) -> int:
        conn = self._require_conn()
        rows = conn.execute("SELECT id FROM works").fetchall()
        conn.execute("BEGIN")
        try:
            conn.execute("DELETE FROM works_fts")
            for r in rows:
                self._refresh_work_fts_sync(conn, int(r["id"]))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return len(rows)


    async def admin_delete_work(self, work_id: int) -> Optional[dict[str, Any]]:
        return await self._run(self._admin_delete_work_sync, work_id)


    def _admin_delete_work_sync(self, work_id: int) -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        row = conn.execute("SELECT chat_id FROM works WHERE id = ?", (work_id,)).fetchone()
        if not row:
            return None
        chat_id = int(row["chat_id"])
        msg_rows = conn.execute(
            "SELECT msg_id FROM channel_messages WHERE work_id = ? AND is_deleted = 0 ORDER BY msg_id ASC",
            (work_id,),
        ).fetchall()
        msg_ids = [int(r["msg_id"]) for r in msg_rows]
        conn.execute("BEGIN")
        try:
            if msg_ids:
                placeholders = ",".join("?" for _ in msg_ids)
                conn.execute(
                    f"UPDATE channel_messages SET work_id = NULL, is_deleted = 1 WHERE chat_id = ? AND msg_id IN ({placeholders})",
                    [chat_id, *msg_ids],
                )
            conn.execute("DELETE FROM works_fts WHERE work_id = ?", (work_id,))
            conn.execute("DELETE FROM works WHERE id = ?", (work_id,))
            conn.execute("DELETE FROM tags WHERE id NOT IN (SELECT DISTINCT tag_id FROM work_tags)")
            conn.execute("DELETE FROM vas WHERE id NOT IN (SELECT DISTINCT va_id FROM work_vas)")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        return {"chat_id": chat_id, "msg_ids": msg_ids}


    async def admin_get_voice_directory(self, va_name: str) -> Optional[dict[str, Any]]:
        return await self._run(self._admin_get_voice_directory_sync, va_name)


    def _admin_get_voice_directory_sync(self, va_name: str) -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        target = (va_name or "").strip()
        if not target:
            return None
        buckets = self._collect_voice_buckets_sync(conn)
        bucket = next((b for b in buckets if str(b["va_name"]) == target), None)
        if bucket is None:
            return None

        b_works = bucket["works"]
        items: list[dict[str, Any]] = []
        works_payload: list[dict[str, Any]] = []
        audio_cnt = 0
        video_cnt = 0
        folded_cnt = 0
        total_dur = 0
        latest_created_at = 0

        for w in b_works:
            wid = int(w["id"])
            created_ts = int(w["created_at"] or 0)
            latest_created_at = max(latest_created_at, created_ts)
            total_dur += max(0, int(w["duration"] or 0))
            m_rows, i_rows = self._work_media_and_image_rows_sync(conn, wid)
            folded = self._should_fold_directory_work(w, target, m_rows, i_rows)
            if folded:
                folded_cnt += 1
            cov_kind = str(w.get("cover_kind") or "")
            has_channel_cover = bool(w.get("cover_msg_id") is not None and cov_kind == "photo")
            works_payload.append(self._hydrate_admin_work_sync(conn, conn.execute("SELECT * FROM works WHERE id = ?", (wid,)).fetchone(), include_tracks=False))

            for mr in m_rows:
                kind = str(mr["media_kind"])
                if kind == "video":
                    video_cnt += 1
                else:
                    audio_cnt += 1
                items.append(
                    {
                        "work_id": wid,
                        "work_title": str(w["title"]),
                        "file_index": int(mr["file_index"]),
                        "msg_id": int(mr["msg_id"]),
                        "media_kind": kind,
                        "title": str(mr["title"]),
                        "folder_path": str(mr["folder_path"] or ""),
                        "ext": str(mr["ext"] or ""),
                        "size": int(mr["size"] or 0),
                        "duration": float(mr["duration"] or 0.0),
                        "created_at": created_ts,
                        "has_channel_cover": has_channel_cover,
                        "folded": folded,
                    }
                )

        return {
            "va_name": target,
            "work_count": len(b_works),
            "track_count": len(items),
            "audio_count": audio_cnt,
            "video_count": video_cnt,
            "total_duration": total_dur,
            "folded_count": folded_cnt,
            "mergeable_audio_works": sum(
                1
                for wp in works_payload
                if wp["video_count"] == 0
                and wp["audio_count"] >= 1
                and wp["image_count"] == 0
                and not wp["has_channel_cover"]
                and wp["vas"] == [target]
            ),
            "latest_created_at": latest_created_at,
            "items": items,
            "works": works_payload,
        }


    async def admin_merge_voice_works(self, va_name: str) -> Optional[dict[str, Any]]:
        return await self._run(self._admin_merge_voice_works_sync, va_name)


    def _admin_merge_voice_works_sync(self, va_name: str) -> Optional[dict[str, Any]]:
        conn = self._require_conn()
        target = (va_name or "").strip()
        if not target or target == UNGROUPED_VOICE_NAME:
            return None
        detail = self._admin_get_voice_directory_sync(target)
        if detail is None:
            return None

        candidates = [
            wp
            for wp in detail["works"]
            if wp["video_count"] == 0
            and wp["audio_count"] >= 1
            and wp["image_count"] == 0
            and not wp["has_channel_cover"]
            and wp["vas"] == [target]
        ]
        if len(candidates) < 2:
            return {
                "merged": False,
                "merged_works": 0,
                "primary_work_id": candidates[0]["id"] if candidates else None,
                "detail": detail,
            }

        candidates.sort(key=lambda w: (0 if str(w["title"]).strip() == target else 1, -int(w["audio_count"]), int(w["id"])))
        primary = candidates[0]
        primary_id = int(primary["id"])
        secondaries = [int(w["id"]) for w in candidates[1:]]
        now = int(time.time())

        conn.execute("BEGIN")
        try:
            used_indices = {
                int(r["file_index"])
                for r in conn.execute("SELECT file_index FROM tracks WHERE work_id = ?", (primary_id,)).fetchall()
            }
            next_idx = (max(used_indices) + 1) if used_indices else 0

            for sec_id in secondaries:
                sec_tracks = conn.execute(
                    "SELECT id, file_index FROM tracks WHERE work_id = ? ORDER BY file_index ASC, id ASC",
                    (sec_id,),
                ).fetchall()
                for tr in sec_tracks:
                    desired_idx = int(tr["file_index"])
                    if desired_idx in used_indices:
                        while next_idx in used_indices:
                            next_idx += 1
                        desired_idx = next_idx
                        next_idx += 1
                    used_indices.add(desired_idx)
                    conn.execute(
                        "UPDATE tracks SET work_id = ?, file_index = ? WHERE id = ?",
                        (primary_id, desired_idx, int(tr["id"])),
                    )
                conn.execute("UPDATE channel_messages SET work_id = ? WHERE work_id = ?", (primary_id, sec_id))
                conn.execute(
                    "INSERT OR IGNORE INTO work_tags(work_id, tag_id) SELECT ?, tag_id FROM work_tags WHERE work_id = ?",
                    (primary_id, sec_id),
                )
                sec_reviews = conn.execute(
                    "SELECT user_name, progress, rating, review_text, updated_at FROM user_reviews WHERE work_id = ?",
                    (sec_id,),
                ).fetchall()
                for rv in sec_reviews:
                    uname = str(rv["user_name"])
                    pri_rv = conn.execute(
                        "SELECT progress, rating, review_text, updated_at FROM user_reviews WHERE user_name = ? AND work_id = ?",
                        (uname, primary_id),
                    ).fetchone()
                    if pri_rv is None:
                        conn.execute(
                            "INSERT INTO user_reviews(user_name, work_id, progress, rating, review_text, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                            (uname, primary_id, rv["progress"], rv["rating"], rv["review_text"], rv["updated_at"]),
                        )
                    else:
                        pri_ts = str(pri_rv["updated_at"] or "")
                        sec_ts = str(rv["updated_at"] or "")
                        if sec_ts > pri_ts:
                            conn.execute(
                                """
                                UPDATE user_reviews
                                SET progress = COALESCE(?, progress),
                                    rating = COALESCE(?, rating),
                                    review_text = COALESCE(NULLIF(?, ''), review_text),
                                    updated_at = ?
                                WHERE user_name = ? AND work_id = ?
                                """,
                                (
                                    rv["progress"],
                                    rv["rating"],
                                    rv["review_text"],
                                    sec_ts,
                                    uname,
                                    primary_id,
                                ),
                            )
                        else:
                            conn.execute(
                                """
                                UPDATE user_reviews
                                SET progress = COALESCE(progress, ?),
                                    rating = COALESCE(rating, ?),
                                    review_text = COALESCE(NULLIF(review_text, ''), ?)
                                WHERE user_name = ? AND work_id = ?
                                """,
                                (
                                    rv["progress"],
                                    rv["rating"],
                                    rv["review_text"],
                                    uname,
                                    primary_id,
                                ),
                            )
                conn.execute(
                    "INSERT OR IGNORE INTO playlist_works(playlist_id, work_id, position, added_at) SELECT playlist_id, ?, position, added_at FROM playlist_works WHERE work_id = ?",
                    (primary_id, sec_id),
                )
                conn.execute("DELETE FROM works_fts WHERE work_id = ?", (sec_id,))
                conn.execute("DELETE FROM works WHERE id = ?", (sec_id,))

            stats = conn.execute(
                """
                SELECT
                    SUM(CASE WHEN media_kind IN ('audio', 'video') THEN duration ELSE 0 END) AS dur,
                    SUM(CASE WHEN media_kind = 'subtitle' THEN 1 ELSE 0 END) AS subs
                FROM tracks WHERE work_id = ?
                """,
                (primary_id,),
            ).fetchone()
            max_created = max(int(w.get("created_at") or 0) for w in candidates)
            total_dur = int(round(float(stats["dur"] or 0.0))) if stats else 0
            has_sub = 1 if (stats and int(stats["subs"] or 0) > 0) else 0
            conn.execute(
                """
                UPDATE works
                SET title = ?, manual_edited = 1, state = 'sealed',
                    duration = ?, has_subtitle = ?, created_at = MAX(created_at, ?), updated_at = ?
                WHERE id = ?
                """,
                (target, total_dur, has_sub, max_created, now, primary_id),
            )
            self._refresh_work_fts_sync(conn, primary_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise

        refreshed = self._admin_get_voice_directory_sync(target)
        return {
            "merged": True,
            "merged_works": len(candidates),
            "primary_work_id": primary_id,
            "detail": refreshed,
        }

    async def admin_mark_all_dlsite_done(self) -> int:
        return await self._run(self._admin_mark_all_dlsite_done_sync)

    def _admin_mark_all_dlsite_done_sync(self) -> int:
        conn = self._require_conn()
        now = int(time.time())
        cur = conn.execute(
            """
            UPDATE works
            SET dlsite_status = 'done', manual_edited = 1, updated_at = ?
            WHERE rj_code IS NOT NULL AND rj_code != '' AND dlsite_status != 'done'
            """,
            (now,),
        )
        conn.commit()
        return int(cur.rowcount or 0)

