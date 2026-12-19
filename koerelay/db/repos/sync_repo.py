"""频道消息同步、作品打包入库、DLsite 补全状态与投稿草稿持久化仓库方法。"""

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

class SyncRepoMixin:
    async def get_channel_last_msg_id(self, chat_id: int) -> int:
        return await self._run(self._get_channel_last_msg_id_sync, chat_id)


    def _get_channel_last_msg_id_sync(self, chat_id: int) -> int:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT last_msg_id FROM channel_state WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return int(row["last_msg_id"]) if row else 0


    async def upsert_channel_state(
        self, chat_id: int, title: str, username: str, alias_tag: str, last_msg_id: int
    ) -> None:
        await self._run(
            self._upsert_channel_state_sync, chat_id, title, username, alias_tag, last_msg_id
        )


    def _upsert_channel_state_sync(
        self, chat_id: int, title: str, username: str, alias_tag: str, last_msg_id: int
    ) -> None:
        conn = self._require_conn()
        now = int(time.time())
        conn.execute(
            """
            INSERT INTO channel_state(chat_id, title, username, alias_tag, last_msg_id, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                title = excluded.title,
                username = excluded.username,
                alias_tag = excluded.alias_tag,
                last_msg_id = MAX(channel_state.last_msg_id, excluded.last_msg_id),
                updated_at = excluded.updated_at
            """,
            (chat_id, title, username, alias_tag, last_msg_id, now),
        )


    async def upsert_channel_message(
        self,
        *,
        chat_id: int,
        msg_id: int,
        grouped_id: Optional[int],
        date_ts: int,
        edit_date_ts: Optional[int],
        text: str,
        msg_kind: str,
        media_json: Optional[dict[str, Any]],
        work_id: Optional[int],
        is_deleted: bool = False,
    ) -> None:
        await self._run(
            self._upsert_channel_message_sync,
            chat_id,
            msg_id,
            grouped_id,
            date_ts,
            edit_date_ts,
            text,
            msg_kind,
            media_json,
            work_id,
            is_deleted,
        )


    def _upsert_channel_message_sync(
        self,
        chat_id: int,
        msg_id: int,
        grouped_id: Optional[int],
        date_ts: int,
        edit_date_ts: Optional[int],
        text: str,
        msg_kind: str,
        media_json: Optional[dict[str, Any]],
        work_id: Optional[int],
        is_deleted: bool,
    ) -> None:
        conn = self._require_conn()
        encoded_media = json.dumps(media_json, ensure_ascii=False) if media_json is not None else None
        conn.execute(
            """
            INSERT INTO channel_messages(
                chat_id, msg_id, grouped_id, date_ts, edit_date_ts, text,
                msg_kind, media_json, work_id, is_deleted
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                grouped_id = excluded.grouped_id,
                date_ts = excluded.date_ts,
                edit_date_ts = excluded.edit_date_ts,
                text = excluded.text,
                msg_kind = excluded.msg_kind,
                media_json = excluded.media_json,
                work_id = COALESCE(excluded.work_id, channel_messages.work_id),
                is_deleted = excluded.is_deleted
            """,
            (
                chat_id,
                msg_id,
                grouped_id,
                date_ts,
                edit_date_ts,
                text,
                msg_kind,
                encoded_media,
                work_id,
                1 if is_deleted else 0,
            ),
        )


    async def get_message(self, chat_id: int, msg_id: int) -> Optional[StoredMessage]:
        return await self._run(self._get_message_sync, chat_id, msg_id)


    def _get_message_sync(self, chat_id: int, msg_id: int) -> Optional[StoredMessage]:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT * FROM channel_messages WHERE chat_id = ? AND msg_id = ?",
            (chat_id, msg_id),
        ).fetchone()
        return self._row_to_stored_msg(row) if row else None


    async def get_messages_for_work(self, work_id: int) -> list[StoredMessage]:
        return await self._run(self._get_messages_for_work_sync, work_id)


    def _get_messages_for_work_sync(self, work_id: int) -> list[StoredMessage]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT * FROM channel_messages
            WHERE work_id = ? AND is_deleted = 0
            ORDER BY msg_id ASC
            """,
            (work_id,),
        ).fetchall()
        return [self._row_to_stored_msg(r) for r in rows]


    async def get_all_active_messages(self, chat_id: int) -> list[StoredMessage]:
        return await self._run(self._get_all_active_messages_sync, chat_id)


    def _get_all_active_messages_sync(self, chat_id: int) -> list[StoredMessage]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT * FROM channel_messages
            WHERE chat_id = ? AND is_deleted = 0
            ORDER BY msg_id DESC
            """,
            (chat_id,),
        ).fetchall()
        return [self._row_to_stored_msg(r) for r in rows]


    async def get_recent_messages(self, chat_id: int, limit: int) -> list[StoredMessage]:
        return await self._run(self._get_recent_messages_sync, chat_id, limit)


    def _get_recent_messages_sync(self, chat_id: int, limit: int) -> list[StoredMessage]:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT * FROM channel_messages
            WHERE chat_id = ? AND is_deleted = 0
            ORDER BY msg_id DESC
            LIMIT ?
            """,
            (chat_id, limit),
        ).fetchall()
        return [self._row_to_stored_msg(r) for r in rows]


    async def mark_messages_deleted(self, chat_id: int, msg_ids: Iterable[int]) -> list[int]:
        return await self._run(self._mark_messages_deleted_sync, chat_id, list(msg_ids))


    def _mark_messages_deleted_sync(self, chat_id: int, msg_ids: list[int]) -> list[int]:
        if not msg_ids:
            return []
        conn = self._require_conn()
        placeholders = ",".join("?" for _ in msg_ids)
        rows = conn.execute(
            f"""
            SELECT DISTINCT work_id FROM channel_messages
            WHERE chat_id = ? AND msg_id IN ({placeholders}) AND work_id IS NOT NULL
            """,
            [chat_id, *msg_ids],
        ).fetchall()
        affected_works = [int(r["work_id"]) for r in rows]
        conn.execute(
            f"""
            UPDATE channel_messages
            SET is_deleted = 1, work_id = NULL
            WHERE chat_id = ? AND msg_id IN ({placeholders})
            """,
            [chat_id, *msg_ids],
        )
        return affected_works


    async def get_open_work_id(self, chat_id: int) -> Optional[int]:
        return await self._run(self._get_open_work_id_sync, chat_id)


    def _get_open_work_id_sync(self, chat_id: int) -> Optional[int]:
        conn = self._require_conn()
        row = conn.execute(
            """
            SELECT id FROM works
            WHERE chat_id = ? AND state = 'open'
            ORDER BY anchor_msg_id DESC
            LIMIT 1
            """,
            (chat_id,),
        ).fetchone()
        return int(row["id"]) if row else None


    async def find_adjacent_sealed_work(
        self, chat_id: int, msg_id: int, date_ts: int, *, max_msg_gap: int = 5, max_sec_gap: int = 180
    ) -> Optional[int]:
        return await self._run(
            self._find_adjacent_sealed_work_sync, chat_id, msg_id, date_ts, max_msg_gap, max_sec_gap
        )


    def _find_adjacent_sealed_work_sync(
        self, chat_id: int, msg_id: int, date_ts: int, max_msg_gap: int, max_sec_gap: int
    ) -> Optional[int]:
        conn = self._require_conn()
        row = conn.execute(
            """
            SELECT cm.work_id, cm.msg_id, cm.date_ts
            FROM channel_messages cm
            JOIN works w ON w.id = cm.work_id
            WHERE cm.chat_id = ?
              AND cm.is_deleted = 0
              AND cm.work_id IS NOT NULL
              AND cm.msg_id < ?
              AND EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = w.id AND t.media_kind IN ('audio', 'video'))
            ORDER BY cm.msg_id DESC
            LIMIT 1
            """,
            (chat_id, msg_id),
        ).fetchone()
        if not row:
            return None
        msg_gap = msg_id - int(row["msg_id"])
        sec_gap = date_ts - int(row["date_ts"])
        if 1 <= msg_gap <= max_msg_gap and 0 <= sec_gap <= max_sec_gap:
            return int(row["work_id"])
        return None


    async def has_newer_work(self, chat_id: int, anchor_msg_id: int) -> bool:
        return await self._run(self._has_newer_work_sync, chat_id, anchor_msg_id)


    def _has_newer_work_sync(self, chat_id: int, anchor_msg_id: int) -> bool:
        conn = self._require_conn()
        row = conn.execute(
            "SELECT 1 FROM works WHERE chat_id = ? AND anchor_msg_id > ? LIMIT 1",
            (chat_id, anchor_msg_id),
        ).fetchone()
        return row is not None


    async def get_work_id_by_grouped_id(self, chat_id: int, grouped_id: int) -> Optional[int]:
        return await self._run(self._get_work_id_by_grouped_id_sync, chat_id, grouped_id)


    def _get_work_id_by_grouped_id_sync(self, chat_id: int, grouped_id: int) -> Optional[int]:
        conn = self._require_conn()
        row = conn.execute(
            """
            SELECT work_id FROM channel_messages
            WHERE chat_id = ? AND grouped_id = ? AND work_id IS NOT NULL AND is_deleted = 0
            ORDER BY msg_id ASC
            LIMIT 1
            """,
            (chat_id, grouped_id),
        ).fetchone()
        return int(row["work_id"]) if row else None


    async def seal_work(self, work_id: int) -> None:
        await self._run(self._seal_work_sync, work_id)


    def _seal_work_sync(self, work_id: int) -> None:
        conn = self._require_conn()
        conn.execute(
            "UPDATE works SET state = 'sealed', updated_at = ? WHERE id = ?",
            (int(time.time()), work_id),
        )


    async def save_work_bundle(
        self,
        *,
        existing_work_id: Optional[int],
        chat_id: int,
        anchor_msg_id: int,
        state: str,
        rj_code: Optional[str],
        source_id: str,
        title: str,
        raw_text: str,
        circle_name: str,
        age: str,
        nsfw: int,
        release_date: str,
        has_subtitle: bool,
        duration: int,
        cover_msg_id: Optional[int],
        cover_kind: Optional[str],
        created_at: int,
        tag_names: list[str],
        va_names: list[str],
        tracks: list[dict[str, Any]],
        attached_msg_ids: list[int],
        mark_manual_edited: bool = False,
    ) -> int:
        return await self._run(
            self._save_work_bundle_sync,
            existing_work_id,
            chat_id,
            anchor_msg_id,
            state,
            rj_code,
            source_id,
            title,
            raw_text,
            circle_name,
            age,
            nsfw,
            release_date,
            has_subtitle,
            duration,
            cover_msg_id,
            cover_kind,
            created_at,
            tag_names,
            va_names,
            tracks,
            attached_msg_ids,
            mark_manual_edited,
        )


    @staticmethod
    def _normalize_dir_mode(raw: Optional[str]) -> str:
        val = str(raw or "").strip().lower()
        return val if val in ("auto", "flat", "subfolder") else "auto"


    async def save_dir_hints(
        self,
        chat_id: int,
        msg_ids: list[int],
        *,
        dir_mode: str,
        dir_folder_name: str = "",
    ) -> None:
        await self._run(
            self._save_dir_hints_sync, chat_id, list(msg_ids), dir_mode, dir_folder_name
        )


    def _save_dir_hints_sync(
        self,
        chat_id: int,
        msg_ids: list[int],
        dir_mode: str,
        dir_folder_name: str,
    ) -> None:
        clean_ids = sorted({int(mid) for mid in msg_ids if int(mid) > 0})
        if not clean_ids:
            return
        mode = self._normalize_dir_mode(dir_mode)
        folder = str(dir_folder_name or "").strip() if mode == "subfolder" else ""
        now = int(time.time())
        conn = self._require_conn()
        conn.execute("BEGIN")
        try:
            for mid in clean_ids:
                conn.execute(
                    """
                    INSERT INTO channel_dir_hints(chat_id, msg_id, dir_mode, dir_folder_name, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(chat_id, msg_id) DO UPDATE SET
                        dir_mode = excluded.dir_mode,
                        dir_folder_name = excluded.dir_folder_name,
                        created_at = excluded.created_at
                    """,
                    (chat_id, mid, mode, folder, now),
                )
            placeholders = ",".join("?" for _ in clean_ids)
            w_rows = conn.execute(
                f"""
                SELECT DISTINCT work_id FROM channel_messages
                WHERE chat_id = ? AND msg_id IN ({placeholders}) AND work_id IS NOT NULL
                """,
                [chat_id, *clean_ids],
            ).fetchall()
            for wr in w_rows:
                conn.execute(
                    "UPDATE works SET dir_mode = ?, dir_folder_name = ?, updated_at = ? WHERE id = ?",
                    (mode, folder, now, int(wr["work_id"])),
                )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


    def _resolve_dir_hint_conn(
        self, conn: sqlite3.Connection, chat_id: int, msg_ids: list[int]
    ) -> Optional[tuple[str, str]]:
        clean_ids = sorted({int(mid) for mid in msg_ids if int(mid) > 0})
        if not clean_ids:
            return None
        placeholders = ",".join("?" for _ in clean_ids)
        row = conn.execute(
            f"""
            SELECT dir_mode, dir_folder_name FROM channel_dir_hints
            WHERE chat_id = ? AND msg_id IN ({placeholders})
            ORDER BY created_at DESC, msg_id ASC
            LIMIT 1
            """,
            [chat_id, *clean_ids],
        ).fetchone()
        if not row:
            return None
        return self._normalize_dir_mode(row["dir_mode"]), str(row["dir_folder_name"] or "").strip()


    def _save_work_bundle_sync(
        self,
        existing_work_id: Optional[int],
        chat_id: int,
        anchor_msg_id: int,
        state: str,
        rj_code: Optional[str],
        source_id: str,
        title: str,
        raw_text: str,
        circle_name: str,
        age: str,
        nsfw: int,
        release_date: str,
        has_subtitle: bool,
        duration: int,
        cover_msg_id: Optional[int],
        cover_kind: Optional[str],
        created_at: int,
        tag_names: list[str],
        va_names: list[str],
        tracks: list[dict[str, Any]],
        attached_msg_ids: list[int],
        mark_manual_edited: bool,
    ) -> int:
        conn = self._require_conn()
        conn.execute("BEGIN")
        try:
            work_id = self._save_work_bundle_conn(
                conn,
                existing_work_id,
                chat_id,
                anchor_msg_id,
                state,
                rj_code,
                source_id,
                title,
                raw_text,
                circle_name,
                age,
                nsfw,
                release_date,
                has_subtitle,
                duration,
                cover_msg_id,
                cover_kind,
                created_at,
                tag_names,
                va_names,
                tracks,
                attached_msg_ids,
                mark_manual_edited,
            )
            conn.commit()
            return work_id
        except Exception:
            conn.rollback()
            raise


    def _save_work_bundle_conn(
        self,
        conn: sqlite3.Connection,
        existing_work_id: Optional[int],
        chat_id: int,
        anchor_msg_id: int,
        state: str,
        rj_code: Optional[str],
        source_id: str,
        title: str,
        raw_text: str,
        circle_name: str,
        age: str,
        nsfw: int,
        release_date: str,
        has_subtitle: bool,
        duration: int,
        cover_msg_id: Optional[int],
        cover_kind: Optional[str],
        created_at: int,
        tag_names: list[str],
        va_names: list[str],
        tracks: list[dict[str, Any]],
        attached_msg_ids: list[int],
        mark_manual_edited: bool,
    ) -> int:
        now = int(time.time())
        circle_id = self._ensure_circle_sync(conn, circle_name)
        hint_pair = self._resolve_dir_hint_conn(
            conn, chat_id, [anchor_msg_id, *attached_msg_ids]
        )

        if existing_work_id is None:
            row = conn.execute(
                "SELECT id FROM works WHERE chat_id = ? AND anchor_msg_id = ?",
                (chat_id, anchor_msg_id),
            ).fetchone()
            if row:
                existing_work_id = int(row["id"])

        if existing_work_id is not None:
            prev_row = conn.execute(
                "SELECT rj_code, dir_mode, dir_folder_name FROM works WHERE id = ?",
                (existing_work_id,),
            ).fetchone()
            rj_changed = bool(prev_row and prev_row["rj_code"] != rj_code)
            if hint_pair is not None:
                eff_dir_mode, eff_dir_folder = hint_pair
            elif prev_row is not None:
                eff_dir_mode = self._normalize_dir_mode(prev_row["dir_mode"])
                eff_dir_folder = str(prev_row["dir_folder_name"] or "")
            else:
                eff_dir_mode, eff_dir_folder = "auto", ""
            conn.execute(
                """
                UPDATE works SET
                    anchor_msg_id = ?,
                    state = ?,
                    rj_code = ?,
                    source_id = ?,
                    title = ?,
                    raw_text = ?,
                    circle_id = ?,
                    circle_name = ?,
                    age = ?,
                    nsfw = ?,
                    release_date = ?,
                    has_subtitle = ?,
                    duration = ?,
                    cover_msg_id = ?,
                    cover_kind = ?,
                    dir_mode = ?,
                    dir_folder_name = ?,
                    manual_edited = CASE WHEN ? THEN 0 WHEN ? THEN 1 ELSE manual_edited END,
                    dlsite_status = CASE WHEN ? THEN 'pending' ELSE dlsite_status END,
                    dlsite_fetched_at = CASE WHEN ? THEN 0 ELSE dlsite_fetched_at END,
                    dlsite_cover_url = CASE WHEN ? THEN '' ELSE dlsite_cover_url END,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    anchor_msg_id,
                    state,
                    rj_code,
                    source_id,
                    title,
                    raw_text,
                    circle_id,
                    circle_name,
                    age,
                    nsfw,
                    release_date,
                    1 if has_subtitle else 0,
                    duration,
                    cover_msg_id,
                    cover_kind,
                    eff_dir_mode,
                    eff_dir_folder,
                    1 if rj_changed else 0,
                    1 if mark_manual_edited else 0,
                    1 if rj_changed else 0,
                    1 if rj_changed else 0,
                    1 if rj_changed else 0,
                    now,
                    existing_work_id,
                ),
            )
            work_id = existing_work_id
        else:
            eff_dir_mode, eff_dir_folder = hint_pair if hint_pair is not None else ("auto", "")
            cur = conn.execute(
                """
                INSERT INTO works(
                    chat_id, anchor_msg_id, state, rj_code, source_id, source_type,
                    title, raw_text, circle_id, circle_name, age, nsfw, release_date,
                    has_subtitle, duration, cover_msg_id, cover_kind, dir_mode, dir_folder_name,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, 'telegram', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_id,
                    anchor_msg_id,
                    state,
                    rj_code,
                    source_id,
                    title,
                    raw_text,
                    circle_id,
                    circle_name,
                    age,
                    nsfw,
                    release_date,
                    1 if has_subtitle else 0,
                    duration,
                    cover_msg_id,
                    cover_kind,
                    eff_dir_mode,
                    eff_dir_folder,
                    created_at,
                    now,
                ),
            )
            work_id = int(cur.lastrowid)

        # Attach messages atomically.
        if attached_msg_ids:
            placeholders = ",".join("?" for _ in attached_msg_ids)
            conn.execute(
                f"""
                UPDATE channel_messages SET work_id = ?
                WHERE chat_id = ? AND msg_id IN ({placeholders})
                """,
                [work_id, chat_id, *attached_msg_ids],
            )

        # Replace tracks cleanly using stable channel msg_id as file_index so edits/deletes never shift track URLs.
        conn.execute("DELETE FROM tracks WHERE work_id = ?", (work_id,))
        for tr in tracks:
            conn.execute(
                """
                INSERT INTO tracks(
                    work_id, file_index, chat_id, msg_id, media_kind, title,
                    folder_path, ext, mime_type, size, duration, tg_type,
                    doc_id, access_hash, dc_id, file_reference, file_ref_updated_at, thumb_size_type
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    work_id,
                    int(tr["msg_id"]),
                    tr["chat_id"],
                    tr["msg_id"],
                    tr["media_kind"],
                    tr["title"],
                    tr.get("folder_path", ""),
                    tr["ext"],
                    tr["mime_type"],
                    int(tr.get("size", 0)),
                    float(tr.get("duration", 0.0)),
                    tr.get("tg_type", "document"),
                    int(tr["doc_id"]),
                    int(tr["access_hash"]),
                    int(tr["dc_id"]),
                    tr["file_reference"],
                    int(tr.get("file_ref_updated_at", now)),
                    tr.get("thumb_size_type", ""),
                ),
            )

        # Replace tags.
        conn.execute("DELETE FROM work_tags WHERE work_id = ?", (work_id,))
        clean_tags: list[str] = []
        for name in tag_names:
            tname = name.strip()
            if not tname or tname in clean_tags:
                continue
            clean_tags.append(tname)
            tag_id = self._ensure_tag_sync(conn, tname)
            conn.execute(
                "INSERT OR IGNORE INTO work_tags(work_id, tag_id) VALUES (?, ?)",
                (work_id, tag_id),
            )

        # Replace VAs (applying remembered va_aliases automatically).
        conn.execute("DELETE FROM work_vas WHERE work_id = ?", (work_id,))
        clean_vas = self._resolve_va_names_conn(conn, va_names)
        for vname in clean_vas:
            va_id = self._ensure_va_sync(conn, vname)
            conn.execute(
                "INSERT OR IGNORE INTO work_vas(work_id, va_id) VALUES (?, ?)",
                (work_id, va_id),
            )

        self._refresh_work_fts_conn_payload(
            conn,
            work_id=work_id,
            title=title,
            source_id=source_id,
            circle_name=circle_name,
            tag_names=clean_tags,
            va_names=clean_vas,
            raw_text=raw_text,
        )
        return work_id


    def _delete_work_conn(self, conn: sqlite3.Connection, work_id: int) -> None:
        conn.execute("UPDATE channel_messages SET work_id = NULL WHERE work_id = ?", (work_id,))
        conn.execute("DELETE FROM works_fts WHERE work_id = ?", (work_id,))
        conn.execute("DELETE FROM works WHERE id = ?", (work_id,))
        conn.execute("DELETE FROM tags WHERE id NOT IN (SELECT DISTINCT tag_id FROM work_tags)")
        conn.execute("DELETE FROM vas WHERE id NOT IN (SELECT DISTINCT va_id FROM work_vas)")


    async def delete_work(self, work_id: int) -> None:
        await self._run(self._delete_work_sync, work_id)


    def _delete_work_sync(self, work_id: int) -> None:
        conn = self._require_conn()
        conn.execute("BEGIN")
        try:
            self._delete_work_conn(conn, work_id)
            conn.commit()
        except Exception:
            conn.rollback()
            raise


    async def apply_channel_delete(
        self,
        chat_id: int,
        msg_ids: list[int],
        build_payload_fn: Callable[[list[StoredMessage], str], dict[str, Any]],
        resolve_state_fn: Optional[Callable[[list[StoredMessage], str, bool], str]] = None,
    ) -> list[int]:
        return await self._run(
            self._apply_channel_delete_sync, chat_id, msg_ids, build_payload_fn, resolve_state_fn
        )


    def _apply_channel_delete_sync(
        self,
        chat_id: int,
        msg_ids: list[int],
        build_payload_fn: Callable[[list[StoredMessage], str], dict[str, Any]],
        resolve_state_fn: Optional[Callable[[list[StoredMessage], str, bool], str]] = None,
    ) -> list[int]:
        if not msg_ids:
            return []
        conn = self._require_conn()
        placeholders = ",".join("?" for _ in msg_ids)
        conn.execute("BEGIN")
        try:
            rows = conn.execute(
                f"""
                SELECT DISTINCT work_id FROM channel_messages
                WHERE chat_id = ? AND msg_id IN ({placeholders}) AND work_id IS NOT NULL
                """,
                [chat_id, *msg_ids],
            ).fetchall()
            affected_works = [int(r["work_id"]) for r in rows]
            conn.execute(
                f"""
                UPDATE channel_messages
                SET is_deleted = 1, work_id = NULL
                WHERE chat_id = ? AND msg_id IN ({placeholders})
                """,
                [chat_id, *msg_ids],
            )
            for wid in affected_works:
                msg_rows = conn.execute(
                    """
                    SELECT * FROM channel_messages
                    WHERE work_id = ? AND is_deleted = 0
                    ORDER BY msg_id ASC
                    """,
                    (wid,),
                ).fetchall()
                msgs = [self._row_to_stored_msg(r) for r in msg_rows]
                if not msgs:
                    self._delete_work_conn(conn, wid)
                    continue
                work_row = conn.execute("SELECT state, anchor_msg_id FROM works WHERE id = ?", (wid,)).fetchone()
                prev_state = "sealed" if (work_row and work_row["state"] == "sealed") else "open"
                if resolve_state_fn is not None and work_row is not None:
                    newer_exists = (
                        conn.execute(
                            "SELECT 1 FROM works WHERE chat_id = ? AND anchor_msg_id > ? LIMIT 1",
                            (chat_id, int(work_row["anchor_msg_id"])),
                        ).fetchone()
                        is not None
                    )
                    current_state = resolve_state_fn(msgs, prev_state, newer_exists)
                else:
                    current_state = prev_state
                has_playable = any(
                    m.media_json and m.media_json.get("media_kind") in ("audio", "video")
                    for m in msgs
                )
                if not has_playable and current_state == "sealed":
                    self._delete_work_conn(conn, wid)
                    continue
                if not has_playable and work_row is not None and not any(m.msg_kind in ("photo", "text") for m in msgs):
                    self._delete_work_conn(conn, wid)
                    continue
                built = build_payload_fn(msgs, current_state)
                self._save_work_bundle_conn(
                    conn,
                    wid,
                    built["chat_id"],
                    built["anchor_msg_id"],
                    built["state"],
                    built["rj_code"],
                    built["source_id"],
                    built["title"],
                    built["raw_text"],
                    built["circle_name"],
                    built["age"],
                    built["nsfw"],
                    built["release_date"],
                    built["has_subtitle"],
                    built["duration"],
                    built["cover_msg_id"],
                    built["cover_kind"],
                    built["created_at"],
                    built["tag_names"],
                    built["va_names"],
                    built["tracks"],
                    built["attached_msg_ids"],
                    False,
                )
            conn.commit()
            return affected_works
        except Exception:
            conn.rollback()
            raise


    async def cleanup_orphan_works(self) -> int:
        return await self._run(self._cleanup_orphan_works_sync)


    def _cleanup_orphan_works_sync(self) -> int:
        conn = self._require_conn()
        rows = conn.execute(
            """
            SELECT id FROM works w
            WHERE NOT EXISTS (
                SELECT 1 FROM channel_messages cm
                WHERE cm.work_id = w.id AND cm.is_deleted = 0
            )
            """
        ).fetchall()
        ids = [int(r["id"]) for r in rows]
        if not ids:
            return 0
        conn.execute("BEGIN")
        try:
            for wid in ids:
                self._delete_work_conn(conn, wid)
            conn.commit()
            return len(ids)
        except Exception:
            conn.rollback()
            raise


    async def update_file_reference(
        self, chat_id: int, msg_id: int, file_reference: bytes, dc_id: Optional[int] = None
    ) -> None:
        await self._run(self._update_file_reference_sync, chat_id, msg_id, file_reference, dc_id)


    def _update_file_reference_sync(
        self, chat_id: int, msg_id: int, file_reference: bytes, dc_id: Optional[int]
    ) -> None:
        conn = self._require_conn()
        now = int(time.time())
        if dc_id is not None:
            conn.execute(
                """
                UPDATE tracks SET file_reference = ?, dc_id = ?, file_ref_updated_at = ?
                WHERE chat_id = ? AND msg_id = ?
                """,
                (file_reference, dc_id, now, chat_id, msg_id),
            )
        else:
            conn.execute(
                """
                UPDATE tracks SET file_reference = ?, file_ref_updated_at = ?
                WHERE chat_id = ? AND msg_id = ?
                """,
                (file_reference, now, chat_id, msg_id),
            )


    async def find_work_by_rj(self, rj_code: str) -> Optional[dict[str, Any]]:
        return await self._run(self._find_work_by_rj_sync, rj_code)


    def _find_work_by_rj_sync(self, rj_code: str) -> Optional[dict[str, Any]]:
        code = (rj_code or "").strip().upper()
        if not code:
            return None
        conn = self._require_conn()
        row = conn.execute(
            """
            SELECT id, chat_id, title, rj_code, duration FROM works
            WHERE UPPER(rj_code) = ?
              AND EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = works.id AND t.media_kind IN ('audio', 'video'))
            ORDER BY id DESC
            LIMIT 1
            """,
            (code,),
        ).fetchone()
        if not row:
            return None
        wid = int(row["id"])
        track_count = int(
            conn.execute(
                "SELECT COUNT(*) AS c FROM tracks WHERE work_id = ? AND media_kind IN ('audio', 'video')",
                (wid,),
            ).fetchone()["c"]
        )
        msg_rows = conn.execute(
            "SELECT msg_id FROM channel_messages WHERE work_id = ? AND is_deleted = 0 ORDER BY msg_id ASC",
            (wid,),
        ).fetchall()
        return {
            "id": wid,
            "chat_id": int(row["chat_id"]),
            "title": str(row["title"]),
            "rj_code": str(row["rj_code"]),
            "duration": int(row["duration"] or 0),
            "track_count": track_count,
            "msg_ids": [int(r["msg_id"]) for r in msg_rows],
        }


    async def find_duplicate_archive_candidates(
        self, candidates: list[dict[str, Any]]
    ) -> dict[int, dict[str, Any]]:
        return await self._run(self._find_duplicate_archive_candidates_sync, candidates)


    def _find_duplicate_archive_candidates_sync(
        self, candidates: list[dict[str, Any]]
    ) -> dict[int, dict[str, Any]]:
        if not candidates:
            return {}
        conn = self._require_conn()
        doc_ids = [int(c.get("doc_id") or 0) for c in candidates if int(c.get("doc_id") or 0) > 0]
        by_doc: dict[int, dict[str, Any]] = {}
        if doc_ids:
            placeholders = ",".join("?" for _ in doc_ids)
            rows = conn.execute(
                f"""
                SELECT tk.doc_id, w.id AS work_id, w.title, tk.title AS track_title
                FROM tracks tk
                JOIN works w ON w.id = tk.work_id
                WHERE tk.doc_id IN ({placeholders})
                  AND tk.media_kind IN ('audio', 'video')
                ORDER BY w.id DESC
                """,
                doc_ids,
            ).fetchall()
            for r in rows:
                did = int(r["doc_id"])
                if did not in by_doc:
                    by_doc[did] = {
                        "work_id": int(r["work_id"]),
                        "title": str(r["title"]),
                        "reason": "同一 Telegram 文件",
                    }

        by_title: dict[str, list[dict[str, Any]]] = {}
        all_rows = conn.execute(
            """
            SELECT
                w.id AS work_id,
                w.title AS work_title,
                tk.title AS track_title,
                tk.size AS size,
                tk.duration AS duration,
                (
                    SELECT GROUP_CONCAT(LOWER(v.name), '\x1f')
                    FROM work_vas wv
                    JOIN vas v ON v.id = wv.va_id
                    WHERE wv.work_id = w.id
                ) AS vas_joined
            FROM tracks tk
            JOIN works w ON w.id = tk.work_id
            WHERE tk.media_kind IN ('audio', 'video')
            ORDER BY w.id DESC
            """
        ).fetchall()
        for r in all_rows:
            vas_set = {x for x in str(r["vas_joined"] or "").split("\x1f") if x}
            entry = {
                "work_id": int(r["work_id"]),
                "title": str(r["work_title"]),
                "size": int(r["size"] or 0),
                "duration": float(r["duration"] or 0.0),
                "vas": vas_set,
            }
            for raw_name in (str(r["track_title"] or ""), str(r["work_title"] or "")):
                key = _normalize_dup_title(raw_name)
                if len(key) >= 2:
                    by_title.setdefault(key, []).append(entry)

        matches: dict[int, dict[str, Any]] = {}
        for idx, cand in enumerate(candidates):
            did = int(cand.get("doc_id") or 0)
            if did > 0 and did in by_doc:
                matches[idx] = by_doc[did]
                continue

            va_low = _normalize_entity_token(str(cand.get("va_name") or "")).lower()
            cand_size = int(cand.get("size") or 0)
            cand_dur = float(cand.get("duration") or 0.0)
            keys: list[str] = []
            for t in (str(cand.get("display_title") or ""), str(cand.get("file_title") or "")):
                k = _normalize_dup_title(t)
                if len(k) >= 2 and k not in keys:
                    keys.append(k)

            found: Optional[dict[str, Any]] = None
            for k in keys:
                for db_item in by_title.get(k, ()):
                    va_match = bool(va_low and va_low != UNGROUPED_VOICE_NAME and va_low in db_item["vas"])
                    size_tol = max(4096, int(cand_size * 0.02))
                    size_match = bool(cand_size > 0 and db_item["size"] > 0 and abs(cand_size - db_item["size"]) <= size_tol)
                    dur_match = bool(cand_dur > 0 and db_item["duration"] > 0 and abs(cand_dur - db_item["duration"]) <= 3.0)
                    spec_compatible = (
                        cand_size <= 0
                        or db_item["size"] <= 0
                        or size_match
                        or dur_match
                    )
                    va_dup = va_match and (
                        (len(k) >= 4 and spec_compatible)
                        or size_match
                        or dur_match
                    )
                    if va_dup or (size_match and (dur_match or cand_dur <= 0 or db_item["duration"] <= 0)):
                        found = {
                            "work_id": db_item["work_id"],
                            "title": db_item["title"],
                            "reason": "同声优同名作品" if va_match else "同名且文件规格一致",
                        }
                        break
                if found is not None:
                    break
            if found is not None:
                matches[idx] = found
        return matches


    async def create_hot_backup(self, dest_db_path: Path) -> Path:
        return await self._run(self._create_hot_backup_sync, dest_db_path)


    def _create_hot_backup_sync(self, dest_db_path: Path) -> Path:
        conn = self._require_conn()
        dest_db_path.parent.mkdir(parents=True, exist_ok=True)
        if dest_db_path.exists():
            dest_db_path.unlink()
        dest_conn = sqlite3.connect(str(dest_db_path))
        try:
            conn.backup(dest_conn)
            dest_conn.commit()
        finally:
            dest_conn.close()
        return dest_db_path


    async def list_pending_dlsite_works(
        self,
        limit: int = 20,
        *,
        retry_failed_after_sec: int = 21600,
        max_retries: int = 3,
    ) -> list[dict[str, Any]]:
        return await self._run(
            self._list_pending_dlsite_works_sync,
            limit,
            retry_failed_after_sec,
            max_retries,
        )


    def _list_pending_dlsite_works_sync(
        self,
        limit: int,
        retry_failed_after_sec: int = 21600,
        max_retries: int = 3,
    ) -> list[dict[str, Any]]:
        conn = self._require_conn()
        retry_cutoff = int(time.time()) - max(0, int(retry_failed_after_sec))
        rows = conn.execute(
            """
            SELECT id, rj_code, title, circle_name, age, cover_msg_id
            FROM works
            WHERE rj_code IS NOT NULL AND rj_code != ''
              AND (
                    dlsite_status = 'pending'
                    OR (
                        dlsite_status = 'failed'
                        AND dlsite_retry_count < ?
                        AND dlsite_fetched_at <= ?
                    )
                  )
              AND EXISTS (SELECT 1 FROM tracks t WHERE t.work_id = works.id AND t.media_kind IN ('audio', 'video'))
            ORDER BY CASE WHEN dlsite_status = 'pending' THEN 0 ELSE 1 END ASC, created_at DESC, id DESC
            LIMIT ?
            """,
            (max(0, int(max_retries)), retry_cutoff, limit),
        ).fetchall()
        return [dict(r) for r in rows]


    async def reset_failed_dlsite_works(self) -> int:
        return await self._run(self._reset_failed_dlsite_works_sync)


    def _reset_failed_dlsite_works_sync(self) -> int:
        conn = self._require_conn()
        cur = conn.execute(
            "UPDATE works SET dlsite_status = 'pending', dlsite_retry_count = 0, dlsite_fetched_at = 0 WHERE rj_code IS NOT NULL AND rj_code != '' AND dlsite_status IN ('failed', 'not_found')"
        )
        conn.commit()
        return int(cur.rowcount or 0)


    async def apply_dlsite_metadata(
        self,
        work_id: int,
        *,
        status: str,
        title: Optional[str] = None,
        circle_name: Optional[str] = None,
        age: Optional[str] = None,
        nsfw: Optional[int] = None,
        release_date: Optional[str] = None,
        rate_average_2dp: Optional[float] = None,
        dl_count: Optional[int] = None,
        price: Optional[int] = None,
        review_count: Optional[int] = None,
        rate_count: Optional[int] = None,
        extra_tags: Optional[list[str]] = None,
        extra_vas: Optional[list[str]] = None,
        dlsite_cover_url: str = "",
        overwrite_title: bool = False,
        fallback_circle_names: tuple[str, ...] = ("TG精选", "TG Archive"),
    ) -> None:
        await self._run(
            self._apply_dlsite_metadata_sync,
            work_id,
            status,
            title,
            circle_name,
            age,
            nsfw,
            release_date,
            rate_average_2dp,
            dl_count,
            price,
            review_count,
            rate_count,
            extra_tags or [],
            extra_vas or [],
            dlsite_cover_url,
            overwrite_title,
            fallback_circle_names,
        )


    def _apply_dlsite_metadata_sync(
        self,
        work_id: int,
        status: str,
        title: Optional[str],
        circle_name: Optional[str],
        age: Optional[str],
        nsfw: Optional[int],
        release_date: Optional[str],
        rate_average_2dp: Optional[float],
        dl_count: Optional[int],
        price: Optional[int],
        review_count: Optional[int],
        rate_count: Optional[int],
        extra_tags: list[str],
        extra_vas: list[str],
        dlsite_cover_url: str,
        overwrite_title: bool,
        fallback_circle_names: tuple[str, ...],
    ) -> None:
        conn = self._require_conn()
        now = int(time.time())
        conn.execute("BEGIN")
        try:
            row = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
            if not row:
                conn.rollback()
                return

            if status != "done":
                if status == "failed":
                    conn.execute(
                        "UPDATE works SET dlsite_status = ?, dlsite_fetched_at = ?, dlsite_retry_count = dlsite_retry_count + 1 WHERE id = ?",
                        (status, now, work_id),
                    )
                else:
                    conn.execute(
                        "UPDATE works SET dlsite_status = ?, dlsite_fetched_at = ? WHERE id = ?",
                        (status, now, work_id),
                    )
                conn.commit()
                return

            new_title = str(row["title"])
            first_track_row = conn.execute(
                "SELECT title FROM tracks WHERE work_id = ? AND media_kind IN ('audio', 'video') ORDER BY file_index ASC LIMIT 1",
                (work_id,),
            ).fetchone()
            first_track_stem = (
                Path(str(first_track_row["title"])).stem if first_track_row else ""
            )
            is_manual = bool(int(row["manual_edited"] or 0))
            looks_placeholder = (
                not str(row["raw_text"] or "").strip()
                or new_title.upper() == str(row["rj_code"] or "").upper()
                or new_title.startswith("TG-")
                or (first_track_stem and new_title == first_track_stem)
            )
            if title and ((overwrite_title and not is_manual) or looks_placeholder):
                new_title = title.strip()

            new_circle_id = row["circle_id"]
            new_circle_name = str(row["circle_name"] or "")
            from koerelay.parser.text_cleaner import format_telegram_hashtag

            fallback_set = {f.lower() for f in fallback_circle_names} | {"tg精选", "tg archive"}
            if circle_name and (
                not new_circle_name
                or new_circle_name.lower() in fallback_set
                or (
                    format_telegram_hashtag(circle_name)
                    and format_telegram_hashtag(circle_name).lower()
                    == format_telegram_hashtag(new_circle_name).lower()
                )
            ):
                new_circle_name = circle_name.strip()
                new_circle_id = self._ensure_circle_sync(conn, new_circle_name)

            new_age = age if age else str(row["age"])
            new_nsfw = int(nsfw) if nsfw is not None else int(row["nsfw"])
            new_release = release_date if release_date else str(row["release_date"])

            conn.execute(
                """
                UPDATE works SET
                    title = ?,
                    circle_id = ?,
                    circle_name = ?,
                    age = ?,
                    nsfw = ?,
                    release_date = ?,
                    rate_average_2dp = COALESCE(?, rate_average_2dp),
                    dl_count = CASE WHEN ? IS NOT NULL THEN ? ELSE dl_count END,
                    price = CASE WHEN ? IS NOT NULL THEN ? ELSE price END,
                    review_count = CASE WHEN ? IS NOT NULL THEN ? ELSE review_count END,
                    rate_count = CASE WHEN ? IS NOT NULL THEN ? ELSE rate_count END,
                    dlsite_cover_url = CASE WHEN ? != '' THEN ? ELSE dlsite_cover_url END,
                    dlsite_status = 'done',
                    dlsite_fetched_at = ?,
                    dlsite_retry_count = 0,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    new_title,
                    new_circle_id,
                    new_circle_name,
                    new_age,
                    new_nsfw,
                    new_release,
                    rate_average_2dp,
                    dl_count,
                    dl_count,
                    price,
                    price,
                    review_count,
                    review_count,
                    rate_count,
                    rate_count,
                    dlsite_cover_url,
                    dlsite_cover_url,
                    now,
                    now,
                    work_id,
                ),
            )

            # Merge official tags unless user manually edited existing channel tags.
            has_existing_tags = (
                conn.execute("SELECT 1 FROM work_tags WHERE work_id = ? LIMIT 1", (work_id,)).fetchone()
                is not None
            )
            if not (is_manual and has_existing_tags):
                for raw_tag in extra_tags:
                    tname = raw_tag.strip()
                    if not tname:
                        continue
                    tag_id = self._ensure_tag_sync(conn, tname)
                    conn.execute(
                        "INSERT OR IGNORE INTO work_tags(work_id, tag_id) VALUES (?, ?)",
                        (work_id, tag_id),
                    )

            # Merge official VAs unless user manually edited existing channel VAs.
            has_existing_vas = (
                conn.execute("SELECT 1 FROM work_vas WHERE work_id = ? LIMIT 1", (work_id,)).fetchone()
                is not None
            )
            if not (is_manual and has_existing_vas):
                for vname in self._resolve_va_names_conn(conn, extra_vas):
                    va_id = self._ensure_va_sync(conn, vname)
                    conn.execute(
                        "INSERT OR IGNORE INTO work_vas(work_id, va_id) VALUES (?, ?)",
                        (work_id, va_id),
                    )

            # Refresh FTS5 entry using updated tags/VAs/title/circle.
            tag_rows = conn.execute(
                "SELECT t.name FROM tags t JOIN work_tags wt ON wt.tag_id = t.id WHERE wt.work_id = ?",
                (work_id,),
            ).fetchall()
            va_rows = conn.execute(
                "SELECT v.name FROM vas v JOIN work_vas wv ON wv.va_id = v.id WHERE wv.work_id = ?",
                (work_id,),
            ).fetchall()
            conn.execute("DELETE FROM works_fts WHERE work_id = ?", (work_id,))
            conn.execute(
                """
                INSERT INTO works_fts(work_id, title, source_id, circle_name, tag_names, va_names, raw_text)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    work_id,
                    new_title,
                    str(row["source_id"]),
                    new_circle_name,
                    " ".join(str(r["name"]) for r in tag_rows),
                    " ".join(str(r["name"]) for r in va_rows),
                    str(row["raw_text"]),
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise


    async def save_curator_state(self, user_id: int, mode: str, payload_json: str) -> None:
        await self._run(self._save_curator_state_sync, int(user_id), str(mode), str(payload_json))


    def _save_curator_state_sync(self, user_id: int, mode: str, payload_json: str) -> None:
        conn = self._require_conn()
        now = int(time.time())
        conn.execute(
            """
            INSERT INTO curator_state(user_id, mode, payload_json, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                mode = excluded.mode,
                payload_json = excluded.payload_json,
                updated_at = excluded.updated_at
            """,
            (user_id, mode, payload_json, now),
        )
        conn.commit()


    async def delete_curator_state(self, user_id: int) -> None:
        await self._run(self._delete_curator_state_sync, int(user_id))


    def _delete_curator_state_sync(self, user_id: int) -> None:
        conn = self._require_conn()
        conn.execute("DELETE FROM curator_state WHERE user_id = ?", (user_id,))
        conn.commit()


    async def load_all_curator_states(self) -> list[dict[str, Any]]:
        return await self._run(self._load_all_curator_states_sync)


    def _load_all_curator_states_sync(self) -> list[dict[str, Any]]:
        conn = self._require_conn()
        rows = conn.execute(
            "SELECT user_id, mode, payload_json, updated_at FROM curator_state ORDER BY updated_at DESC"
        ).fetchall()
        return [
            {
                "user_id": int(r["user_id"]),
                "mode": str(r["mode"]),
                "payload_json": str(r["payload_json"]),
                "updated_at": int(r["updated_at"]),
            }
            for r in rows
        ]

