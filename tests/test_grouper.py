import base64
from pathlib import Path

import pytest

from koerelay.config import ParserConfig
from koerelay.db.repository import DatabaseRepository
from koerelay.parser.grouper import ChannelWorkGrouper, parse_message_record
from koerelay.parser.media_classifier import is_binary_raw_media
from koerelay.parser.models import MediaDescriptor

CHAT_ID = -1001234567890


def _photo_media(doc_id: int) -> MediaDescriptor:
    return MediaDescriptor(
        media_kind="image",
        title="cover.jpg",
        ext="jpg",
        mime_type="image/jpeg",
        size=1024,
        duration=0.0,
        tg_type="photo",
        doc_id=doc_id,
        access_hash=doc_id * 10,
        dc_id=2,
        file_reference_b64=base64.b64encode(b"ref-photo").decode("ascii"),
        has_thumb=False,
        thumb_size_type="y",
    )


def _audio_media(doc_id: int, title: str, ext: str = "flac", size: int = 2_000_000, duration: float = 120.0) -> MediaDescriptor:
    return MediaDescriptor(
        media_kind="audio",
        title=title,
        ext=ext,
        mime_type="audio/flac" if ext == "flac" else "audio/mpeg",
        size=size,
        duration=duration,
        tg_type="document",
        doc_id=doc_id,
        access_hash=doc_id * 10,
        dc_id=4,
        file_reference_b64=base64.b64encode(f"ref-{doc_id}".encode("ascii")).decode("ascii"),
        has_thumb=True,
        thumb_size_type="m",
    )


def _subtitle_media(doc_id: int, title: str) -> MediaDescriptor:
    return MediaDescriptor(
        media_kind="subtitle",
        title=title,
        ext="lrc",
        mime_type="text/plain; charset=utf-8",
        size=512,
        duration=0.0,
        tg_type="document",
        doc_id=doc_id,
        access_hash=doc_id * 10,
        dc_id=4,
        file_reference_b64=base64.b64encode(b"ref-lrc").decode("ascii"),
    )


@pytest.mark.asyncio
async def test_grouper_auto_split_seal_edit_and_delete(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    repo = DatabaseRepository(db_path)
    await repo.init()
    invalidated_covers: list[int] = []

    async def on_cover_inv(work_id: int) -> None:
        invalidated_covers.append(work_id)

    cfg = ParserConfig()
    grouper = ChannelWorkGrouper(
        repo,
        cfg,
        channel_alias_tag="TG精选",
        on_cover_invalidated=on_cover_inv,
    )

    try:
        # Work 1: photo + caption -> audio 1 -> lrc 1 -> seal "#RJ01234567"
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=10,
                grouped_id=None,
                date_ts=1700000000,
                edit_date_ts=None,
                text="【中文】森林木屋细雨助眠 #助眠 #自然音\nCV: 某声优\n社团: 夜莺社",
                media=_photo_media(100),
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=11,
                grouped_id=None,
                date_ts=1700000010,
                edit_date_ts=None,
                text="",
                media=_audio_media(101, "01 雨声序曲.flac", duration=180.5),
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=12,
                grouped_id=None,
                date_ts=1700000020,
                edit_date_ts=None,
                text="",
                media=_subtitle_media(102, "01 雨声序曲.lrc"),
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=13,
                grouped_id=None,
                date_ts=1700000030,
                edit_date_ts=None,
                text="#RJ01234567",
                media=None,
                parser_cfg=cfg,
            )
        )

        # Skip markers (#跳过 / #公告) and unsupported media WITH captions (.zip/.mkv) must be completely ignored
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=14,
                grouped_id=None,
                date_ts=1700000040,
                edit_date_ts=None,
                text="某压缩包.zip\n解压密码: 1234",
                media=None,
                parser_cfg=cfg,
                had_raw_media=True,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=15,
                grouped_id=None,
                date_ts=1700000050,
                edit_date_ts=None,
                text="#公告 今晚停更一天",
                media=None,
                parser_cfg=cfg,
                had_raw_media=False,
            )
        )

        # Verify is_binary_raw_media ignores MessageMediaWebPage link previews
        class _FakeMsg:
            def __init__(self, media):
                self.media = media

        class MessageMediaWebPage:
            pass

        class MessageMediaDocument:
            pass

        assert is_binary_raw_media(_FakeMsg(MessageMediaWebPage())) is False
        assert is_binary_raw_media(_FakeMsg(MessageMediaDocument())) is True

        # Work 2: no RJ code, starts with text then track 1 + track 2
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=20,
                grouped_id=None,
                date_ts=1700000100,
                edit_date_ts=None,
                text="纯自制无番号耳语作品 #耳语",
                media=None,
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=21,
                grouped_id=None,
                date_ts=1700000110,
                edit_date_ts=None,
                text="",
                media=_audio_media(201, "track1.mp3", ext="mp3", duration=60.0),
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=22,
                grouped_id=None,
                date_ts=1700000120,
                edit_date_ts=None,
                text="",
                media=_audio_media(202, "track2.mp3", ext="mp3", duration=90.0),
                parser_cfg=cfg,
            )
        )

        works, total = await repo.list_works(
            page=1,
            page_size=20,
            order="created_at",
            sort="desc",
            subtitle=0,
            nsfw=None,
        )
        assert total == 2
        w2, w1 = works[0], works[1]  # default order created_at desc
        assert w1["source_id"] == "RJ01234567"
        assert w1["has_subtitle"] is True
        assert w1["duration"] == 180
        assert w1["circle"]["name"] == "夜莺社"
        assert [v["name"] for v in w1["vas"]] == ["某声优"]
        assert w2["source_id"] == "TG-20"
        assert w2["duration"] == 150

        # Edit message 10 -> updates Work 1 metadata & preserves Work ID + triggers cover invalidation
        old_w1_id = w1["id"]
        await grouper.handle_edit(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=10,
                grouped_id=None,
                date_ts=1700000000,
                edit_date_ts=1700000200,
                text="【中文】森林木屋细雨助眠（修订版） #助眠 #自然音\nCV: 某声优\n社团: 夜莺社",
                media=_photo_media(100),
                parser_cfg=cfg,
            )
        )
        w1_edited = await repo.get_work(old_w1_id)
        assert w1_edited is not None
        assert "修订版" in w1_edited["title"]
        assert old_w1_id in invalidated_covers

        # Delete partial track msg 21 from Work 2 -> Work 2 keeps track 22 WITH immutable file_index == 22
        await grouper.handle_delete(CHAT_ID, [21])
        w2_after_partial = await repo.get_work(w2["id"])
        assert w2_after_partial is not None
        assert w2_after_partial["duration"] == 90
        tracks_w2 = await repo.get_tracks(w2["id"])
        assert tracks_w2 is not None and len(tracks_w2) == 1
        assert tracks_w2[0]["title"] == "track2.mp3"
        assert tracks_w2[0]["file_index"] == 22

        # Orphan ignored message edited into valid text creates a playable draft / merges cleanly
        await grouper.handle_edit(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=15,
                grouped_id=None,
                date_ts=1700000050,
                edit_date_ts=1700000300,
                text="误标公告改回正式作品标题 #新增",
                media=None,
                parser_cfg=cfg,
            )
        )
        msg15 = await repo.get_message(CHAT_ID, 15)
        assert msg15 is not None and msg15.work_id is not None

        # Channel intro text + decorative symbol '✿' followed by self-contained photo+RJ does NOT merge bio tags
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=30,
                grouped_id=None,
                date_ts=1700000400,
                edit_date_ts=None,
                text="个人向频道说明\n已收藏标签：#杂项1 #杂项2",
                media=None,
                parser_cfg=cfg,
            )
        )
        p_sym = parse_message_record(
            chat_id=CHAT_ID,
            msg_id=31,
            grouped_id=None,
            date_ts=1700000405,
            edit_date_ts=None,
            text="✿",
            media=None,
            parser_cfg=cfg,
        )
        assert p_sym.msg_kind == "ignored"
        await grouper.ingest_message(p_sym)

        w3_id = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=32,
                grouped_id=None,
                date_ts=1700000410,
                edit_date_ts=None,
                text="正式作品名\n编号：#RJ998877\n社团：#测试社团\n声优：#声优A #声优B\n[#耳语]",
                media=_photo_media(320),
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=33,
                grouped_id=None,
                date_ts=1700000420,
                edit_date_ts=None,
                text="",
                media=_audio_media(321, "01.mp3", ext="mp3", duration=60.0),
                parser_cfg=cfg,
            )
        )
        assert w3_id is not None
        w3 = await repo.get_work(w3_id)
        assert w3 is not None
        assert w3["circle"]["name"] == "测试社团"
        assert [v["name"] for v in w3["vas"]] == ["声优A", "声优B"]
        w3_tags = {t["name"] for t in w3["tags"]}
        assert "杂项1" not in w3_tags
        assert "测试社团" not in w3_tags
        assert "声优A" not in w3_tags
        assert "耳语" in w3_tags

        # Delete remaining messages of Work 2 -> Work 2 cleanly deleted from DB
        await grouper.handle_delete(CHAT_ID, [20, 22])
        assert await repo.get_work(w2["id"]) is None
        _, total_after = await repo.list_works(
            page=1,
            page_size=20,
            order="created_at",
            sort="desc",
            subtitle=0,
            nsfw=None,
        )
        assert total_after == 2
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_reconcile_alias_tag_unifies_whitespace_variants(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "alias_reconcile.db")
    await repo.init()
    cfg = ParserConfig()
    g_no_space = ChannelWorkGrouper(repo, cfg, channel_alias_tag="示例社团")
    g_spaced = ChannelWorkGrouper(repo, cfg, channel_alias_tag="示 例 社 团")

    try:
        wid1 = await g_spaced.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=1,
                grouped_id=None,
                date_ts=1700000000,
                edit_date_ts=None,
                text="作品1 #耳语",
                media=_audio_media(1, "01.mp3", ext="mp3", duration=30.0),
                parser_cfg=cfg,
            )
        )
        await g_spaced.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=2,
                grouped_id=None,
                date_ts=1700000010,
                edit_date_ts=None,
                text="#结束",
                media=None,
                parser_cfg=cfg,
            )
        )
        wid2 = await g_no_space.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=3,
                grouped_id=None,
                date_ts=1700000100,
                edit_date_ts=None,
                text="作品2 #示例社团",
                media=_audio_media(2, "02.mp3", ext="mp3", duration=30.0),
                parser_cfg=cfg,
            )
        )
        assert wid1 is not None and wid2 is not None and wid1 != wid2

        merged = await repo.reconcile_alias_tag("示 例 社 团")
        assert merged == 1
        w2 = await repo.get_work(wid2)
        assert w2 is not None
        assert [t["name"] for t in w2["tags"]] == ["示 例 社 团"]
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_mixed_va_album_auto_split_and_manual_edit_protection(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "split_and_edit.db")
    await repo.init()
    cfg = ParserConfig()
    grouper = ChannelWorkGrouper(repo, cfg, channel_alias_tag="TG精选")

    try:
        # Two distinct non-RJ VTuber tracks posted in one Telegram album (same grouped_id)
        wid_a = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=101,
                grouped_id=777,
                date_ts=1700000000,
                edit_date_ts=None,
                text="深夜耳かき回\n声优 羊娘めめ\n#掏耳",
                media=_audio_media(501, "01.mp3", ext="mp3", duration=600.0),
                parser_cfg=cfg,
            )
        )
        wid_c = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=103,
                grouped_id=777,
                date_ts=1700000002,
                edit_date_ts=None,
                text="安眠舔耳配信",
                media=_audio_media(503, "睡眠配信｜鬼花まりす.mp3", ext="mp3", duration=1200.0),
                parser_cfg=cfg,
            )
        )
        assert wid_a is not None
        assert wid_c is not None and wid_c != wid_a
        w_a = await repo.get_work(wid_a)
        w_c = await repo.get_work(wid_c)
        assert w_a is not None and [v["name"] for v in w_a["vas"]] == ["羊娘めめ"]
        assert w_c is not None and [v["name"] for v in w_c["vas"]] == ["鬼花まりす"]

        # Channel manual edit on RJ work must survive subsequent DLsite enrich overwrite_title=True
        wid_rj = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=200,
                grouped_id=None,
                date_ts=1700000100,
                edit_date_ts=None,
                text="初始频道标题\nRJ01555666\n#纯爱",
                media=_audio_media(601, "01.flac", ext="flac", duration=120.0),
                parser_cfg=cfg,
            )
        )
        assert wid_rj is not None
        await grouper.handle_edit(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=200,
                grouped_id=None,
                date_ts=1700000100,
                edit_date_ts=1700000150,
                text="频道手工精修标题\nRJ01555666\n#手工标签",
                media=_audio_media(601, "01.flac", ext="flac", duration=120.0),
                parser_cfg=cfg,
            )
        )
        await repo.apply_dlsite_metadata(
            wid_rj,
            status="done",
            title="DLsite原始冗长标题",
            circle_name="官方社团",
            age="adult",
            nsfw=1,
            release_date="2025-01-01",
            rate_average_2dp=4.8,
            dl_count=100,
            price=1100,
            review_count=10,
            rate_count=20,
            extra_tags=["不想被塞回来的标签"],
            extra_vas=["声优Z"],
            dlsite_cover_url="https://example.com/c.jpg",
            overwrite_title=True,
            fallback_circle_names=("TG精选",),
        )
        rj_work = await repo.get_work(wid_rj)
        assert rj_work is not None
        assert rj_work["title"] == "频道手工精修标题"
        assert [t["name"] for t in rj_work["tags"]] == ["TG精选", "手工标签"]

        # Audio embedded ID3 thumb IS recorded as own cover candidate, while default cover remains active until overridden.
        wid_non_rj_thumb = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=210,
                grouped_id=None,
                date_ts=1700000200,
                edit_date_ts=None,
                text="声优甲 单曲示例\n声优：#声优甲",
                media=_audio_media(602, "声优甲 单曲示例.mp3", ext="mp3", duration=800.0),
                parser_cfg=cfg,
            )
        )
        assert wid_non_rj_thumb is not None
        cov_src = await repo.get_cover_source(wid_non_rj_thumb)
        assert cov_src is not None
        assert cov_src["cover_msg_id"] == 210
        assert cov_src["cover_kind"] == "thumb"
        assert cov_src["cover_override"] == ""
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_bottom_captioned_pure_audio_album_and_rj_subtitle_seal(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "bottom_caption_album.db")
    await repo.init()
    cfg = ParserConfig()
    grouper = ChannelWorkGrouper(repo, cfg, channel_alias_tag="TG精选")

    try:
        # Prior non-RJ open work (e.g. [photo + video] without #结束)
        wid_prev = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=10,
                grouped_id=111,
                date_ts=1700000000,
                edit_date_ts=None,
                text="先前的实写视频\n声优：#CreatorBeta",
                media=_photo_media(901),
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=11,
                grouped_id=111,
                date_ts=1700000001,
                edit_date_ts=None,
                text="",
                media=_audio_media(902, "prev_vid.mp4", ext="mp4", duration=300.0),
                parser_cfg=cfg,
            )
        )
        assert wid_prev is not None
        assert await repo.get_open_work_id(CHAT_ID) == wid_prev

        # 10-track pure audio album (grouped_id=999): tracks 1..9 uncaptioned, track 10 carries bottom caption!
        for i in range(1, 10):
            await grouper.ingest_message(
                parse_message_record(
                    chat_id=CHAT_ID,
                    msg_id=20 + i,
                    grouped_id=999,
                    date_ts=1700000010 + i,
                    edit_date_ts=None,
                    text="",
                    media=_audio_media(1000 + i, f"声优A 音轨{i:02d}.mp3", ext="mp3", duration=600.0),
                    parser_cfg=cfg,
                )
            )
        wid_album = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=30,
                grouped_id=999,
                date_ts=1700000020,
                edit_date_ts=None,
                text="声优A\n\n声优：#声优A",
                media=_audio_media(1010, "声优A 音轨10.mp3", ext="mp3", duration=600.0),
                parser_cfg=cfg,
            )
        )
        assert wid_album is not None and wid_album != wid_prev

        assert await repo.get_open_work_id(CHAT_ID) is None
        prev_tracks = await repo.get_tracks(wid_prev)
        assert prev_tracks is not None and len(prev_tracks) == 2

        album_row = await repo.get_work(wid_album)
        album_tracks = await repo.get_tracks(wid_album)
        assert album_row is not None
        assert album_row["title"] == "声优A"
        assert [v["name"] for v in album_row["vas"]] == ["声优A"]
        assert album_tracks is not None and len(album_tracks) == 10

        # RJ work with audio + video + trailing .lrc carrying #RJ... seal stays ONE sealed work
        wid_rj = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=40,
                grouped_id=None,
                date_ts=1700000030,
                edit_date_ts=None,
                text="RJ混排测试\n编号：#RJ01225916",
                media=_photo_media(1100),
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=41,
                grouped_id=None,
                date_ts=1700000031,
                edit_date_ts=None,
                text="",
                media=_audio_media(1101, "01.mp3", ext="mp3", duration=300.0),
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=42,
                grouped_id=None,
                date_ts=1700000032,
                edit_date_ts=None,
                text="",
                media=_subtitle_media(1102, "01.lrc"),
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=43,
                grouped_id=None,
                date_ts=1700000033,
                edit_date_ts=None,
                text="#RJ01225916",
                media=_subtitle_media(1103, "02.lrc"),
                parser_cfg=cfg,
            )
        )
        assert wid_rj is not None
        assert await repo.get_open_work_id(CHAT_ID) is None
        rj_row = await repo.get_work(wid_rj)
        rj_tracks = await repo.get_tracks(wid_rj)
        assert rj_row is not None
        assert rj_row["has_subtitle"] == 1
        assert rj_tracks is not None and len(rj_tracks) == 4

        # Remembered VA alias automatically resolves during channel ingest & DLsite enrich
        await repo.upsert_va_alias("みずいろ", "水色")
        wid_alias = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=50,
                grouped_id=None,
                date_ts=1700000040,
                edit_date_ts=None,
                text="别名映射测试\n编号：#RJ01777888\n声优：#みずいろ",
                media=_audio_media(1200, "01.mp3", ext="mp3", duration=180.0),
                parser_cfg=cfg,
            )
        )
        assert wid_alias is not None
        w_al = await repo.get_work(wid_alias)
        assert w_al is not None and [v["name"] for v in w_al["vas"]] == ["水色"]
        await repo.apply_dlsite_metadata(
            wid_alias,
            status="done",
            extra_vas=["みずいろ"],
            overwrite_title=False,
        )
        w_al2 = await repo.get_work(wid_alias)
        assert w_al2 is not None and [v["name"] for v in w_al2["vas"]] == ["水色"]
    finally:
        await repo.close()
