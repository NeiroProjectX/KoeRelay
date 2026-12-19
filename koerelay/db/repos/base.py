"""SQLite 连接管理、实体标准化辅助函数与通用作品水合逻辑。"""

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
from koerelay.db.schema import init_schema

T = TypeVar("T")


ARCHIVE_VA_OFFSET = 10_000_000
UNGROUPED_VOICE_ID = ARCHIVE_VA_OFFSET
UNGROUPED_VOICE_NAME = "未分组"


def _rj_clause(rj_only: Optional[bool], alias: str = "w") -> Optional[str]:
    if rj_only is True:
        return f"({alias}.rj_code IS NOT NULL AND {alias}.rj_code != '')"
    if rj_only is False:
        return f"({alias}.rj_code IS NULL OR {alias}.rj_code = '')"
    return None


_RJ_SEAL_ONLY_RE = re.compile(r"^#?(?:rj|bj|vj)\d{6,8}$", re.IGNORECASE)


def _normalize_entity_token(name: str) -> str:
    return re.sub(r"[\s\u3000]+", " ", (name or "").strip().lstrip("#@").strip())


def normalize_va_alias_key(name: str) -> str:
    """Return case-folded whitespace/underscore-insensitive lookup key for VA aliases."""
    clean = _normalize_entity_token(name)
    if not clean or clean == UNGROUPED_VOICE_NAME:
        return ""
    return re.sub(r"[\s_]+", "", clean).lower()


_DUP_TITLE_NOISE_RE = re.compile(r"[\s_\-–—·.,，。!！?？\[\]【】()（）'\"]+")


def _normalize_dup_title(title: str) -> str:
    raw = (title or "").strip()
    if "." in raw:
        stem = Path(raw).stem.strip()
        if len(stem) >= 2:
            raw = stem
    raw = re.sub(r"#\S+", "", raw)
    return _DUP_TITLE_NOISE_RE.sub("", raw).lower()


@dataclass(slots=True)
class StoredMessage:
    chat_id: int
    msg_id: int
    grouped_id: Optional[int]
    date_ts: int
    edit_date_ts: Optional[int]
    text: str
    msg_kind: str
    media_json: Optional[dict[str, Any]]
    work_id: Optional[int]
    is_deleted: bool


@dataclass(slots=True)
class TrackLocation:
    work_id: int
    file_index: int
    chat_id: int
    msg_id: int
    media_kind: str
    title: str
    ext: str
    mime_type: str
    size: int
    duration: float
    tg_type: str
    doc_id: int
    access_hash: int
    dc_id: int
    file_reference: bytes
    file_ref_updated_at: int
    thumb_size_type: str



class BaseRepository:
    """提供单线程 SQLite 执行器、连接生命周期与公共 SQL 水合基类。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="koerelay-db")
        self._conn: Optional[sqlite3.Connection] = None


    async def init(self) -> None:
        await self._run(self._init_sync)


    def _init_sync(self) -> None:
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        init_schema(self._conn)


    async def close(self) -> None:
        if self._conn is not None:
            await self._run(self._close_sync)
        self._executor.shutdown(wait=True)


    def _close_sync(self) -> None:
        if self._conn is not None:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._conn.close()
            self._conn = None


    async def _run(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, lambda: fn(*args, **kwargs))


    def _require_conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("DatabaseRepository is not initialized")
        return self._conn


    @staticmethod
    def _refresh_work_fts_conn_payload(
        conn: sqlite3.Connection,
        *,
        work_id: int,
        title: str,
        source_id: str,
        circle_name: str,
        tag_names: list[str],
        va_names: list[str],
        raw_text: str,
    ) -> None:
        conn.execute("DELETE FROM works_fts WHERE work_id = ?", (work_id,))
        conn.execute(
            """
            INSERT INTO works_fts(work_id, title, source_id, circle_name, tag_names, va_names, raw_text)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                work_id,
                title,
                source_id,
                circle_name,
                " ".join(tag_names),
                " ".join(va_names),
                raw_text,
            ),
        )


    @staticmethod
    def _refresh_work_fts_sync(conn: sqlite3.Connection, work_id: int) -> None:
        w = conn.execute("SELECT title, source_id, circle_name, raw_text FROM works WHERE id = ?", (work_id,)).fetchone()
        if not w:
            return
        t_rows = conn.execute(
            "SELECT t.name FROM tags t JOIN work_tags wt ON wt.tag_id = t.id WHERE wt.work_id = ?",
            (work_id,),
        ).fetchall()
        v_rows = conn.execute(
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
                str(w["title"]),
                str(w["source_id"]),
                str(w["circle_name"] or ""),
                " ".join(str(r["name"]) for r in t_rows),
                " ".join(str(r["name"]) for r in v_rows),
                str(w["raw_text"] or ""),
            ),
        )


    @staticmethod
    def _row_to_track_location(row: sqlite3.Row) -> TrackLocation:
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


    @staticmethod
    def _row_to_stored_msg(row: sqlite3.Row) -> StoredMessage:
        media_raw = row["media_json"]
        return StoredMessage(
            chat_id=int(row["chat_id"]),
            msg_id=int(row["msg_id"]),
            grouped_id=int(row["grouped_id"]) if row["grouped_id"] is not None else None,
            date_ts=int(row["date_ts"]),
            edit_date_ts=int(row["edit_date_ts"]) if row["edit_date_ts"] is not None else None,
            text=str(row["text"] or ""),
            msg_kind=str(row["msg_kind"]),
            media_json=json.loads(media_raw) if media_raw else None,
            work_id=int(row["work_id"]) if row["work_id"] is not None else None,
            is_deleted=bool(row["is_deleted"]),
        )


    @staticmethod
    def _order_sql(order: str, sort: str) -> str:
        direction = "ASC" if str(sort).lower() == "asc" else "DESC"
        mapping = {
            "created_at": f"w.created_at {direction}, w.id {direction}",
            "create_date": f"w.created_at {direction}, w.id {direction}",
            "release": f"w.release_date {direction}, w.id {direction}",
            "id": f"w.id {direction}",
            "nsfw": f"w.nsfw {direction}, w.created_at DESC, w.id DESC",
            "rating": f"COALESCE(ur.rating, 0) {direction}, w.created_at DESC",
            "userRating": f"COALESCE(ur.rating, 0) {direction}, w.created_at DESC",
            "updated_at": f"COALESCE(ur.updated_at, '') {direction}, w.created_at DESC",
            "rate_average_2dp": f"COALESCE(w.rate_average_2dp, 0) {direction}, w.created_at DESC",
            "dl_count": f"w.dl_count {direction}, w.id DESC",
            "price": f"w.price {direction}, w.id DESC",
            "review_count": f"w.review_count {direction}, w.id DESC",
            "total_duration": f"w.duration {direction}, w.id {direction}",
        }
        return mapping.get(order, f"w.created_at {direction}, w.id {direction}")


    async def reconcile_alias_tag(self, canonical_tag: str) -> int:
        """Unify whitespace/simplified-variant duplicates of channel alias_tag into canonical_tag."""
        return await self._run(self._reconcile_alias_tag_sync, canonical_tag)


    @staticmethod
    def _compact_alias_key(text: str) -> str:
        return re.sub(r"\s+", "", text or "").replace("圧", "压").lower()


    def _reconcile_alias_tag_sync(self, canonical_tag: str) -> int:
        canon = canonical_tag.strip()
        canon_key = self._compact_alias_key(canon)
        if not canon or not canon_key:
            return 0
        conn = self._require_conn()
        all_tags = conn.execute("SELECT id, name FROM tags").fetchall()
        variant_ids = [
            int(r["id"])
            for r in all_tags
            if str(r["name"]) != canon and self._compact_alias_key(str(r["name"])) == canon_key
        ]
        if not variant_ids:
            return 0

        conn.execute("BEGIN")
        try:
            canon_id = self._ensure_tag_sync(conn, canon)
            affected_wids: set[int] = set()
            for vid in variant_ids:
                wrows = conn.execute(
                    "SELECT work_id FROM work_tags WHERE tag_id = ?", (vid,)
                ).fetchall()
                for wr in wrows:
                    affected_wids.add(int(wr["work_id"]))
                conn.execute(
                    "INSERT OR IGNORE INTO work_tags(work_id, tag_id) SELECT work_id, ? FROM work_tags WHERE tag_id = ?",
                    (canon_id, vid),
                )
                conn.execute("DELETE FROM work_tags WHERE tag_id = ?", (vid,))
                conn.execute("DELETE FROM tags WHERE id = ?", (vid,))

            for wid in affected_wids:
                wrow = conn.execute(
                    "SELECT title, source_id, circle_name, raw_text FROM works WHERE id = ?",
                    (wid,),
                ).fetchone()
                if not wrow:
                    continue
                tag_rows = conn.execute(
                    "SELECT t.name FROM tags t JOIN work_tags wt ON wt.tag_id = t.id WHERE wt.work_id = ?",
                    (wid,),
                ).fetchall()
                va_rows = conn.execute(
                    "SELECT v.name FROM vas v JOIN work_vas wv ON wv.va_id = v.id WHERE wv.work_id = ?",
                    (wid,),
                ).fetchall()
                conn.execute("DELETE FROM works_fts WHERE work_id = ?", (wid,))
                conn.execute(
                    """
                    INSERT INTO works_fts(work_id, title, source_id, circle_name, tag_names, va_names, raw_text)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        wid,
                        str(wrow["title"]),
                        str(wrow["source_id"]),
                        str(wrow["circle_name"]),
                        " ".join(str(r["name"]) for r in tag_rows),
                        " ".join(str(r["name"]) for r in va_rows),
                        str(wrow["raw_text"]),
                    ),
                )
            conn.commit()
            return len(affected_wids)
        except Exception:
            conn.rollback()
            raise


    @staticmethod
    def _ensure_circle_sync(conn: sqlite3.Connection, name: str) -> int:
        clean = name.strip() or "TG Archive"
        row = conn.execute("SELECT id FROM circles WHERE name = ?", (clean,)).fetchone()
        if row:
            return int(row["id"])
        cur = conn.execute("INSERT INTO circles(name) VALUES (?)", (clean,))
        return int(cur.lastrowid)


    @staticmethod
    def _ensure_tag_sync(conn: sqlite3.Connection, name: str) -> int:
        row = conn.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()
        if row:
            return int(row["id"])
        cur = conn.execute("INSERT INTO tags(name) VALUES (?)", (name,))
        return int(cur.lastrowid)


    @staticmethod
    def _ensure_va_sync(conn: sqlite3.Connection, name: str) -> str:
        row = conn.execute("SELECT id FROM vas WHERE name = ?", (name,)).fetchone()
        if row:
            return str(row["id"])
        va_id = "va-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:12]
        conn.execute("INSERT INTO vas(id, name) VALUES (?, ?)", (va_id, name))
        return va_id


    @staticmethod
    def _hydrate_work_sync(
        conn: sqlite3.Connection, work_id: int, user_name: Optional[str]
    ) -> Optional[dict[str, Any]]:
        w = conn.execute("SELECT * FROM works WHERE id = ?", (work_id,)).fetchone()
        if not w:
            return None

        tags_rows = conn.execute(
            """
            SELECT t.id, t.name FROM tags t
            JOIN work_tags wt ON wt.tag_id = t.id
            WHERE wt.work_id = ?
            ORDER BY t.id ASC
            """,
            (work_id,),
        ).fetchall()
        vas_rows = conn.execute(
            """
            SELECT v.id, v.name FROM vas v
            JOIN work_vas wv ON wv.va_id = v.id
            WHERE wv.work_id = ?
            ORDER BY v.name ASC
            """,
            (work_id,),
        ).fetchall()

        review_row = None
        if user_name:
            review_row = conn.execute(
                "SELECT progress, rating, review_text, updated_at FROM user_reviews WHERE user_name = ? AND work_id = ?",
                (user_name, work_id),
            ).fetchone()

        return {
            "id": int(w["id"]),
            "title": w["title"],
            "circle_id": int(w["circle_id"]) if w["circle_id"] is not None else None,
            "name": w["circle_name"],
            "circle": (
                {"id": int(w["circle_id"]), "name": w["circle_name"]}
                if w["circle_id"] is not None
                else None
            ),
            "vas": [{"id": str(r["id"]), "name": r["name"]} for r in vas_rows],
            "tags": [
                {"id": int(r["id"]), "name": r["name"], "voteStatus": 1}
                for r in tags_rows
            ],
            "age": w["age"],
            "nsfw": bool(w["nsfw"]),
            "release": w["release_date"],
            "dl_count": int(w["dl_count"]),
            "price": int(w["price"]),
            "review_count": int(w["review_count"]),
            "rate_count": int(w["rate_count"]),
            "rate_average_2dp": w["rate_average_2dp"],
            "has_subtitle": bool(w["has_subtitle"]),
            "duration": max(0, int(w["duration"])),
            "progress": review_row["progress"] if review_row else None,
            "userRating": review_row["rating"] if review_row else None,
            "review_text": review_row["review_text"] if review_row else None,
            "updated_at": review_row["updated_at"] if review_row else None,
            "source_id": w["source_id"],
            "source_type": w["source_type"],
            "description": w["raw_text"],
            "rj_code": w["rj_code"],
            "has_cover": bool(
                str(w["cover_override"] or "") != "default"
                and (
                    w["dlsite_cover_url"]
                    or w["rj_code"]
                    or (
                        w["cover_msg_id"] is not None
                        and (str(w["cover_kind"] or "") == "photo" or str(w["cover_override"] or "") == "own")
                    )
                )
            ),
        }

