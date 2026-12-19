from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Coroutine, Iterable, Optional

from koerelay.config import ParserConfig
from koerelay.db.repository import DatabaseRepository, StoredMessage
from koerelay.parser.models import MediaDescriptor, ParsedChannelMessage
from koerelay.parser.text_cleaner import (
    clean_media_filename,
    clean_message_text,
    extract_archive_va_from_filename,
    extract_hashtags,
    extract_rj_code,
    extract_va_and_circle,
    infer_non_rj_va_candidates,
    is_meaningful_text,
    is_seal_message,
    is_skip_message,
    is_standalone_archive_media,
)


def parse_message_record(
    *,
    chat_id: int,
    msg_id: int,
    grouped_id: Optional[int],
    date_ts: int,
    edit_date_ts: Optional[int],
    text: str,
    media: Optional[MediaDescriptor],
    parser_cfg: ParserConfig,
    had_raw_media: bool = False,
) -> ParsedChannelMessage:
    rj_code = extract_rj_code(text)
    if media is not None:
        if is_skip_message(text, parser_cfg.skip_markers):
            return ParsedChannelMessage(
                chat_id=chat_id,
                msg_id=msg_id,
                grouped_id=grouped_id,
                date_ts=date_ts,
                edit_date_ts=edit_date_ts,
                text="",
                msg_kind="ignored",
                media=None,
                rj_code=None,
            )
        msg_kind = "photo" if media.media_kind == "image" else "media"
        return ParsedChannelMessage(
            chat_id=chat_id,
            msg_id=msg_id,
            grouped_id=grouped_id,
            date_ts=date_ts,
            edit_date_ts=edit_date_ts,
            text=text,
            msg_kind=msg_kind,
            media=media,
            rj_code=rj_code,
        )

    if had_raw_media:
        # Unsupported media attachment (e.g. .zip/.mkv/.ogg) -> ignore entire post including its caption.
        return ParsedChannelMessage(
            chat_id=chat_id,
            msg_id=msg_id,
            grouped_id=grouped_id,
            date_ts=date_ts,
            edit_date_ts=edit_date_ts,
            text="",
            msg_kind="ignored",
            media=None,
            rj_code=None,
        )

    if is_skip_message(text, parser_cfg.skip_markers):
        return ParsedChannelMessage(
            chat_id=chat_id,
            msg_id=msg_id,
            grouped_id=grouped_id,
            date_ts=date_ts,
            edit_date_ts=edit_date_ts,
            text="",
            msg_kind="ignored",
            media=None,
            rj_code=None,
        )

    # Check seal markers before meaningful-text filter so punctuation seals like '---' work.
    if is_seal_message(text, has_media=False, seal_markers=parser_cfg.seal_markers):
        return ParsedChannelMessage(
            chat_id=chat_id,
            msg_id=msg_id,
            grouped_id=grouped_id,
            date_ts=date_ts,
            edit_date_ts=edit_date_ts,
            text=text,
            msg_kind="seal",
            media=None,
            rj_code=rj_code,
        )

    if not is_meaningful_text(text):
        return ParsedChannelMessage(
            chat_id=chat_id,
            msg_id=msg_id,
            grouped_id=grouped_id,
            date_ts=date_ts,
            edit_date_ts=edit_date_ts,
            text="",
            msg_kind="ignored",
            media=None,
            rj_code=None,
        )

    if text.strip():
        return ParsedChannelMessage(
            chat_id=chat_id,
            msg_id=msg_id,
            grouped_id=grouped_id,
            date_ts=date_ts,
            edit_date_ts=edit_date_ts,
            text=text,
            msg_kind="text",
            media=None,
            rj_code=rj_code,
        )

    return ParsedChannelMessage(
        chat_id=chat_id,
        msg_id=msg_id,
        grouped_id=grouped_id,
        date_ts=date_ts,
        edit_date_ts=edit_date_ts,
        text="",
        msg_kind="ignored",
        media=None,
        rj_code=None,
    )


class ChannelWorkGrouper:
    """Groups sequential/album channel messages into Works and handles edits & deletions cleanly."""

    def __init__(
        self,
        repo: DatabaseRepository,
        parser_cfg: ParserConfig,
        channel_alias_tag: str = "TG精选",
        on_cover_invalidated: Optional[Callable[[int], Coroutine[Any, Any, None]]] = None,
    ) -> None:
        self.repo = repo
        self.parser_cfg = parser_cfg
        self.channel_alias_tag = channel_alias_tag.strip() or "TG精选"
        self.on_cover_invalidated = on_cover_invalidated

    async def ingest_message(self, parsed: ParsedChannelMessage) -> Optional[int]:
        """Insert a message chronologically and assign/update its target Work."""
        existing = await self.repo.get_message(parsed.chat_id, parsed.msg_id)
        if existing and existing.work_id is not None and not existing.is_deleted:
            # Already assigned; delegate to edit flow so re-scans remain idempotent.
            return await self.handle_edit(parsed)

        if parsed.msg_kind == "ignored":
            await self._save_raw_msg(parsed, work_id=None)
            return None

        return await self._assign_unlinked_message(parsed)

    async def handle_edit(self, parsed: ParsedChannelMessage) -> Optional[int]:
        """Apply a message edit in place while preserving Work.id."""
        existing = await self.repo.get_message(parsed.chat_id, parsed.msg_id)
        if existing is None or existing.is_deleted:
            return await self.ingest_message(parsed)

        work_id = existing.work_id
        if work_id is None:
            if existing.msg_kind in ("ignored", "seal") and parsed.msg_kind in ("photo", "text", "media"):
                return await self._assign_unlinked_message(parsed)
            await self._save_raw_msg(parsed, work_id=None)
            return None

        await self._save_raw_msg(parsed, work_id=work_id)

        if parsed.msg_kind == "ignored":
            # Message was edited to remove media/text or became skipped; detach and recompute work.
            await self.repo.mark_messages_deleted(parsed.chat_id, [parsed.msg_id])
            await self.repo.upsert_channel_message(
                chat_id=parsed.chat_id,
                msg_id=parsed.msg_id,
                grouped_id=parsed.grouped_id,
                date_ts=parsed.date_ts,
                edit_date_ts=parsed.edit_date_ts,
                text=parsed.text,
                msg_kind="ignored",
                media_json=None,
                work_id=None,
                is_deleted=False,
            )

        force_state = "sealed" if parsed.msg_kind == "seal" else None
        is_manual_edit = (existing.text != parsed.text) or (
            parsed.edit_date_ts is not None and parsed.edit_date_ts != existing.edit_date_ts
        )
        await self.rebuild_work(work_id, force_state=force_state, mark_manual_edited=is_manual_edit)
        return work_id

    async def _assign_unlinked_message(self, parsed: ParsedChannelMessage) -> Optional[int]:
        """Assign a new or previously detached message to a target Work."""
        target_work_id: Optional[int] = None
        should_seal = False
        standalone_archive = parsed.msg_kind == "media" and is_standalone_archive_media(parsed.text)

        # 1. Album grouping always takes priority; bottom-captioned albums (tracks 1..N-1 empty, track N captioned)
        #    also reattach cleanly while distinct multi-captioned albums still split.
        if parsed.grouped_id is not None:
            grp_wid = await self.repo.get_work_id_by_grouped_id(parsed.chat_id, parsed.grouped_id)
            if not standalone_archive:
                target_work_id = grp_wid
            elif grp_wid is not None:
                grp_msgs = await self.repo.get_messages_for_work(grp_wid)
                same_grp_msgs = [m for m in grp_msgs if m.grouped_id == parsed.grouped_id]
                prior_msgs = [m for m in grp_msgs if m.grouped_id != parsed.grouped_id]
                if same_grp_msgs and all(not m.text.strip() for m in same_grp_msgs):
                    if not prior_msgs:
                        target_work_id = grp_wid
                        should_seal = True
                    else:
                        await self._save_raw_msg(parsed, work_id=None)
                        stored_parsed = StoredMessage(
                            chat_id=parsed.chat_id,
                            msg_id=parsed.msg_id,
                            grouped_id=parsed.grouped_id,
                            date_ts=parsed.date_ts,
                            edit_date_ts=parsed.edit_date_ts,
                            text=parsed.text,
                            msg_kind=parsed.msg_kind,
                            media_json=parsed.media.to_dict() if parsed.media else None,
                            work_id=None,
                            is_deleted=False,
                        )
                        built = self._build_work_payload(
                            [*same_grp_msgs, stored_parsed], state="sealed"
                        )
                        new_wid = await self.repo.save_work_bundle(existing_work_id=None, **built)
                        await self.rebuild_work(grp_wid, force_state="sealed")
                        await self._invalidate_cover(new_wid)
                        return new_wid

        open_work_id = await self.repo.get_open_work_id(parsed.chat_id)
        if target_work_id is None and open_work_id is not None and parsed.grouped_id is None:
            open_msgs_guard = await self.repo.get_messages_for_work(open_work_id)
            if open_msgs_guard:
                min_open_id = min(m.msg_id for m in open_msgs_guard)
                max_open_ts = max(m.date_ts for m in open_msgs_guard)
                open_rjs = {
                    rc
                    for m in open_msgs_guard
                    if (rc := extract_rj_code(m.text)) is not None
                }
                if parsed.msg_id < min_open_id:
                    # Out-of-order / lookback historical message must not attach to a newer open work.
                    open_work_id = None
                elif (
                    parsed.msg_kind != "seal"
                    and (parsed.date_ts - max_open_ts) > 21600
                    and not (parsed.rj_code and parsed.rj_code in open_rjs)
                ):
                    if self._has_playable_tracks(open_msgs_guard):
                        await self.repo.seal_work(open_work_id)
                    open_work_id = None

        if target_work_id is None:
            if parsed.msg_kind == "seal":
                if open_work_id is not None:
                    target_work_id = open_work_id
                    should_seal = True
                else:
                    await self._save_raw_msg(parsed, work_id=None)
                    return None
            elif parsed.msg_kind in ("photo", "text"):
                if open_work_id is not None:
                    open_msgs = await self.repo.get_messages_for_work(open_work_id)
                    has_photos = any(
                        m.media_json and m.media_json.get("media_kind") == "image"
                        for m in open_msgs
                    )
                    has_rj = any(extract_rj_code(m.text) for m in open_msgs)
                    if self._has_playable_tracks(open_msgs):
                        # Auto-split: previous open work already has tracks, so close it and open a new one.
                        await self.repo.seal_work(open_work_id)
                        target_work_id = None
                    elif parsed.msg_kind == "photo" and parsed.rj_code and not has_photos and not has_rj:
                        # Unattached text-only intro/bio before a self-contained photo+RJ post -> drop orphan draft.
                        await self.repo.delete_work(open_work_id)
                        target_work_id = None
                    else:
                        # Combine consecutive cover photo + intro text before tracks arrive.
                        target_work_id = open_work_id
            elif parsed.msg_kind == "media":
                if standalone_archive and open_work_id is not None:
                    open_msgs = await self.repo.get_messages_for_work(open_work_id)
                    if self._has_playable_tracks(open_msgs):
                        await self.repo.seal_work(open_work_id)
                        target_work_id = None
                    else:
                        target_work_id = open_work_id
                elif target_work_id is None:
                    target_work_id = open_work_id
                if (
                    target_work_id is None
                    and open_work_id is None
                    and parsed.grouped_id is None
                    and parsed.media is not None
                    and parsed.media.media_kind in ("subtitle", "text")
                    and not parsed.text.strip()
                ):
                    adj_wid = await self.repo.find_adjacent_sealed_work(
                        parsed.chat_id, parsed.msg_id, parsed.date_ts
                    )
                    if adj_wid is not None:
                        target_work_id = adj_wid
                        should_seal = True
                if (
                    target_work_id is not None
                    and parsed.rj_code
                    and is_seal_message(
                        parsed.text,
                        has_media=False,
                        seal_markers=self.parser_cfg.seal_markers,
                    )
                ):
                    target_msgs = await self.repo.get_messages_for_work(target_work_id)
                    if any(extract_rj_code(m.text) == parsed.rj_code for m in target_msgs):
                        should_seal = True

        await self._save_raw_msg(parsed, work_id=target_work_id)

        if target_work_id is None:
            new_state = "sealed" if standalone_archive else "open"
            return await self._create_work_from_single_message(parsed, state=new_state)

        await self.rebuild_work(
            target_work_id,
            force_state="sealed" if should_seal else None,
        )
        return target_work_id

    def _resolve_work_state(
        self,
        msgs: list[StoredMessage],
        prev_state: str,
        newer_exists: bool,
        force_state: Optional[str] = None,
    ) -> str:
        if force_state is not None:
            return force_state
        if prev_state != "sealed":
            return "open"
        has_explicit_seal = any(
            m.msg_kind == "seal"
            or is_seal_message(
                m.text,
                has_media=(m.media_json is not None),
                seal_markers=self.parser_cfg.seal_markers,
            )
            or (
                m.msg_kind == "media"
                and extract_rj_code(m.text) is not None
                and is_seal_message(
                    m.text,
                    has_media=False,
                    seal_markers=self.parser_cfg.seal_markers,
                )
            )
            or (m.media_json is not None and is_standalone_archive_media(m.text))
            for m in msgs
        )
        return "sealed" if (has_explicit_seal or newer_exists) else "open"

    async def handle_delete(self, chat_id: int, msg_ids: Iterable[int]) -> list[int]:
        """Atomically mark messages deleted and rebuild/prune all affected works."""
        ids = [int(mid) for mid in msg_ids]
        affected_works = await self.repo.apply_channel_delete(
            chat_id,
            ids,
            self._build_work_payload,
            resolve_state_fn=self._resolve_work_state,
        )
        for wid in affected_works:
            await self._invalidate_cover(wid)
        return affected_works

    async def rebuild_work(
        self,
        work_id: int,
        force_state: Optional[str] = None,
        *,
        mark_manual_edited: bool = False,
    ) -> Optional[int]:
        msgs = await self.repo.get_messages_for_work(work_id)
        if not msgs:
            await self.repo.delete_work(work_id)
            await self._invalidate_cover(work_id)
            return None

        # If all media were deleted (only text/seal left), delete empty work unless it's currently open & fresh.
        work_row = await self.repo.get_work(work_id)
        prev_state = "sealed" if (work_row and work_row.get("state") == "sealed") else "open"
        newer_exists = False
        if force_state is None and prev_state == "sealed" and work_row is not None:
            newer_exists = await self.repo.has_newer_work(
                int(work_row["chat_id"]), int(work_row["anchor_msg_id"])
            )
        current_state = self._resolve_work_state(
            msgs, prev_state, newer_exists, force_state=force_state
        )
        has_playable = self._has_playable_tracks(msgs)
        if not has_playable and force_state == "sealed":
            await self.repo.delete_work(work_id)
            await self._invalidate_cover(work_id)
            return None
        if not has_playable and work_row is not None and not any(m.msg_kind in ("photo", "text") for m in msgs):
            await self.repo.delete_work(work_id)
            await self._invalidate_cover(work_id)
            return None

        built = self._build_work_payload(msgs, state=current_state)
        saved_id = await self.repo.save_work_bundle(
            existing_work_id=work_id,
            mark_manual_edited=mark_manual_edited,
            **built,
        )
        await self._invalidate_cover(saved_id)
        return saved_id

    async def _create_work_from_single_message(
        self, parsed: ParsedChannelMessage, state: str
    ) -> int:
        stored = StoredMessage(
            chat_id=parsed.chat_id,
            msg_id=parsed.msg_id,
            grouped_id=parsed.grouped_id,
            date_ts=parsed.date_ts,
            edit_date_ts=parsed.edit_date_ts,
            text=parsed.text,
            msg_kind=parsed.msg_kind,
            media_json=parsed.media.to_dict() if parsed.media else None,
            work_id=None,
            is_deleted=False,
        )
        built = self._build_work_payload([stored], state=state)
        return await self.repo.save_work_bundle(existing_work_id=None, **built)

    def _build_work_payload(self, msgs: list[StoredMessage], state: str) -> dict[str, Any]:
        msgs_sorted = sorted(msgs, key=lambda m: m.msg_id)
        first = msgs_sorted[0]
        anchor_msg_id = first.msg_id
        chat_id = first.chat_id
        created_at = first.date_ts

        # Aggregate text across all messages in the work (opening caption + trailing seal/RJ).
        combined_raw = "\n".join(m.text for m in msgs_sorted if m.text.strip())
        rj_code = None
        for m in reversed(msgs_sorted):
            rj_code = extract_rj_code(m.text)
            if rj_code:
                break

        cleaned_text, candidate_title = clean_message_text(
            combined_raw,
            cleanup_regexes=self.parser_cfg.cleanup_regexes,
            seal_markers=self.parser_cfg.seal_markers,
        )

        vas, circle_name = extract_va_and_circle(cleaned_text)
        raw_tags: list[str] = []
        for m in msgs_sorted:
            for t in extract_hashtags(m.text, self.parser_cfg.seal_markers):
                if t not in raw_tags:
                    raw_tags.append(t)

        if not rj_code and not vas:
            vas = infer_non_rj_va_candidates(combined_raw, candidate_title, raw_tags)

        if not circle_name:
            circle_name = self.channel_alias_tag or "TG Archive"

        entity_names_low = {circle_name.lower(), *(v.lower() for v in vas)}
        tags: list[str] = []
        if self.channel_alias_tag:
            tags.append(self.channel_alias_tag)
        for t in raw_tags:
            if t.lower() in entity_names_low:
                continue
            if t not in tags:
                tags.append(t)

        tracks: list[dict[str, Any]] = []
        total_duration = 0.0
        has_subtitle = False
        cover_msg_id: Optional[int] = None
        cover_kind: Optional[str] = None
        first_audio_title = ""

        for m in msgs_sorted:
            if not m.media_json:
                continue
            md = MediaDescriptor.from_dict(m.media_json)
            if md.media_kind != "image":
                md.title = clean_media_filename(
                    md.title,
                    cleanup_regexes=self.parser_cfg.cleanup_regexes,
                    preserve_ext=True,
                    fallback_stem=f"track_{m.msg_id}",
                )
            if md.media_kind == "image":
                if cover_msg_id is None or cover_kind != "photo":
                    cover_msg_id = m.msg_id
                    cover_kind = "photo"
                # Also allow extra photos to be browsable in Tracks tree if desired, or keep cover as primary.
                tracks.append(self._media_to_track_row(m, md, folder_path="图片"))
                continue

            if md.media_kind == "audio":
                total_duration += md.duration
                if not first_audio_title:
                    first_audio_title = Path(md.title).stem
                if cover_msg_id is None and md.has_thumb:
                    cover_msg_id = m.msg_id
                    cover_kind = "thumb"
                tracks.append(self._media_to_track_row(m, md, folder_path=""))
            elif md.media_kind == "video":
                total_duration += md.duration
                if not first_audio_title:
                    first_audio_title = Path(md.title).stem
                if cover_msg_id is None and md.has_thumb:
                    cover_msg_id = m.msg_id
                    cover_kind = "thumb"
                tracks.append(self._media_to_track_row(m, md, folder_path="视频"))
            elif md.media_kind == "subtitle":
                has_subtitle = True
                tracks.append(self._media_to_track_row(m, md, folder_path=""))
            elif md.media_kind == "text":
                tracks.append(self._media_to_track_row(m, md, folder_path=""))

        # Infer VA from piped archive filename (e.g. 'ASMR_title｜羊娘めめ.mp3') when non-RJ has no explicit VA.
        if not rj_code and not vas:
            for tr in tracks:
                if tr["media_kind"] in ("audio", "video"):
                    fn_va = extract_archive_va_from_filename(tr["title"])
                    if fn_va:
                        vas.append(fn_va)
                        break

        title = candidate_title or first_audio_title or rj_code or f"TG-{anchor_msg_id}"
        source_id = rj_code if rj_code else f"TG-{anchor_msg_id}"
        release_date = datetime.fromtimestamp(created_at, tz=timezone.utc).strftime("%Y-%m-%d")

        # Age heuristic: default adult unless explicitly tagged 全年龄 / general.
        lower_tags = {t.lower() for t in tags}
        if any(k in lower_tags for k in ("全年龄", "全年齡", "general", "r15")):
            age = "general"
            nsfw = 0
        else:
            age = "adult"
            nsfw = 1

        if any(m.msg_kind == "seal" for m in msgs_sorted):
            state = "sealed"

        return {
            "chat_id": chat_id,
            "anchor_msg_id": anchor_msg_id,
            "state": state,
            "rj_code": rj_code,
            "source_id": source_id,
            "title": title,
            "raw_text": cleaned_text,
            "circle_name": circle_name,
            "age": age,
            "nsfw": nsfw,
            "release_date": release_date,
            "has_subtitle": has_subtitle,
            "duration": int(round(total_duration)),
            "cover_msg_id": cover_msg_id,
            "cover_kind": cover_kind,
            "created_at": created_at,
            "tag_names": tags,
            "va_names": vas,
            "tracks": tracks,
            "attached_msg_ids": [m.msg_id for m in msgs_sorted],
        }

    @staticmethod
    def _media_to_track_row(
        m: StoredMessage, md: MediaDescriptor, folder_path: str
    ) -> dict[str, Any]:
        return {
            "chat_id": m.chat_id,
            "msg_id": m.msg_id,
            "media_kind": md.media_kind,
            "title": md.title,
            "folder_path": folder_path,
            "ext": md.ext,
            "mime_type": md.mime_type,
            "size": md.size,
            "duration": md.duration,
            "tg_type": md.tg_type,
            "doc_id": md.doc_id,
            "access_hash": md.access_hash,
            "dc_id": md.dc_id,
            "file_reference": md.file_reference_bytes,
            "file_ref_updated_at": m.edit_date_ts or m.date_ts,
            "thumb_size_type": md.thumb_size_type,
        }

    @staticmethod
    def _has_playable_tracks(msgs: list[StoredMessage]) -> bool:
        for m in msgs:
            if m.media_json and m.media_json.get("media_kind") in ("audio", "video"):
                return True
        return False

    async def _save_raw_msg(
        self, parsed: ParsedChannelMessage, work_id: Optional[int]
    ) -> None:
        await self.repo.upsert_channel_message(
            chat_id=parsed.chat_id,
            msg_id=parsed.msg_id,
            grouped_id=parsed.grouped_id,
            date_ts=parsed.date_ts,
            edit_date_ts=parsed.edit_date_ts,
            text=parsed.text,
            msg_kind=parsed.msg_kind,
            media_json=parsed.media.to_dict() if parsed.media else None,
            work_id=work_id,
            is_deleted=False,
        )

    async def _invalidate_cover(self, work_id: int) -> None:
        if self.on_cover_invalidated is not None:
            await self.on_cover_invalidated(work_id)
