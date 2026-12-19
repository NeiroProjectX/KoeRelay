import base64
import json
from pathlib import Path

import httpx
import pytest

from koerelay.config import MetadataConfig, ParserConfig
from koerelay.db.repository import DatabaseRepository
from koerelay.metadata.dlsite import (
    DLsiteEnricher,
    DLsiteMetadataClient,
    parse_dlsite_product_payload,
)
from koerelay.parser.grouper import ChannelWorkGrouper, parse_message_record
from koerelay.parser.models import MediaDescriptor

CHAT_ID = -100777666555


def _audio_media(doc_id: int, title: str) -> MediaDescriptor:
    return MediaDescriptor(
        media_kind="audio",
        title=title,
        ext="mp3",
        mime_type="audio/mpeg",
        size=4096,
        duration=120.0,
        tg_type="document",
        doc_id=doc_id,
        access_hash=doc_id * 10,
        dc_id=4,
        file_reference_b64=base64.b64encode(b"ref-mp3").decode("ascii"),
    )


@pytest.mark.asyncio
async def test_dlsite_enrich_merges_metadata_preserves_custom_title_and_fts(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "dlsite.db")
    await repo.init()
    cfg_parser = ParserConfig()
    grouper = ChannelWorkGrouper(repo, cfg_parser, channel_alias_tag="TG精选")

    await grouper.ingest_message(
        parse_message_record(
            chat_id=CHAT_ID,
            msg_id=10,
            grouped_id=None,
            date_ts=1700000000,
            edit_date_ts=None,
            text="自定中文译名：深夜书店耳语 #频道自标",
            media=None,
            parser_cfg=cfg_parser,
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
            media=_audio_media(501, "01.mp3"),
            parser_cfg=cfg_parser,
        )
    )
    await grouper.ingest_message(
        parse_message_record(
            chat_id=CHAT_ID,
            msg_id=12,
            grouped_id=None,
            date_ts=1700000020,
            edit_date_ts=None,
            text="#RJ01234567",
            media=None,
            parser_cfg=cfg_parser,
        )
    )

    payload = [
        {
            "work_name": "公式タイトル",
            "maker_name": "官方社团名",
            "age_category": 3,
            "age_category_string": "R18",
            "regist_date": "2024-05-18 00:00:00",
            "rate_average_2dp": 4.87,
            "dl_count": 3210,
            "price": 1320,
            "review_count": 42,
            "rate_count": 210,
            "genres": [{"name": "掏耳"}, {"name": "治愈"}],
            "creaters": {"voice_by": [{"name": "官方声优"}]},
            "image_main": {"url": "//img.dlsite.jp/modpub/RJ01234567_img_main.jpg"},
        }
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if "product.json" in str(request.url):
            return httpx.Response(200, text=json.dumps(payload))
        if "RJ01234567_img_main.jpg" in str(request.url):
            return httpx.Response(200, content=b"\xff\xd8\xff\xe0DLSITE_COVER")
        return httpx.Response(404)

    # Default MetadataConfig().dlsite_overwrite_title is True (official DLsite title as main title, channel text kept in description)
    default_cfg = MetadataConfig()
    assert default_cfg.dlsite_overwrite_title is True

    meta_cfg = MetadataConfig(dlsite_enabled=True, dlsite_overwrite_title=False)
    client = DLsiteMetadataClient(meta_cfg, transport=httpx.MockTransport(handler))
    enricher = DLsiteEnricher(cfg=meta_cfg, repo=repo, client=client)

    try:
        res = await enricher.enrich_pending_once(limit=10)
        assert res == {"processed": 1, "done": 1, "not_found": 0, "failed": 0}

        works, total = await repo.list_works(
            page=1, page_size=20, order="created_at", sort="desc", subtitle=0, nsfw=None
        )
        assert total == 1
        w = works[0]
        assert w["title"] == "自定中文译名：深夜书店耳语"  # preserved custom title
        assert w["circle"]["name"] == "官方社团名"  # upgraded fallback TG精选
        assert w["release"] == "2024-05-18"
        assert w["rate_average_2dp"] == 4.87
        assert w["dl_count"] == 3210
        assert w["price"] == 1320
        tag_names = {t["name"] for t in w["tags"]}
        assert {"TG精选", "频道自标", "掏耳", "治愈"}.issubset(tag_names)
        assert [v["name"] for v in w["vas"]] == ["官方声优"]
        assert w["has_cover"] is True

        # FTS5 search matches newly enriched official tag & VA
        hits, hit_total = await repo.search_works(
            keyword=None,
            text_terms=["官方声优"],
            exclude_terms=[],
            tag_ids=[],
            tag_names=[],
            va_ids=[],
            va_names=[],
            circle_ids=[],
            circle_names=[],
            age_filter=None,
            page=1,
            page_size=20,
            order="created_at",
            sort="desc",
            subtitle=0,
            seed=21,
            user_name=None,
        )
        assert hit_total == 1 and hits[0]["id"] == w["id"]

        cover_bytes = await client.download_cover("https://img.dlsite.jp/modpub/RJ01234567_img_main.jpg")
        assert cover_bytes == b"\xff\xd8\xff\xe0DLSITE_COVER"
    finally:
        await enricher.stop()
        await repo.close()


@pytest.mark.asyncio
async def test_dlsite_retry_failed_status(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "dlsite_retry.db")
    await repo.init()
    cfg_parser = ParserConfig()
    grouper = ChannelWorkGrouper(repo, cfg_parser, channel_alias_tag="TG精选")

    await grouper.ingest_message(
        parse_message_record(
            chat_id=CHAT_ID,
            msg_id=1,
            grouped_id=None,
            date_ts=1700000000,
            edit_date_ts=None,
            text="RJ01999999",
            media=_audio_media(1, "01.mp3"),
            parser_cfg=cfg_parser,
        )
    )

    fail_mode = True

    def handler(request: httpx.Request) -> httpx.Response:
        if fail_mode:
            return httpx.Response(503)
        return httpx.Response(200, text=json.dumps([{"work_name": "恢复成功标题", "age_category": 1}]))

    # Default MetadataConfig().dlsite_overwrite_title is True (official DLsite title as main title, channel text kept in description)
    default_cfg = MetadataConfig()
    assert default_cfg.dlsite_overwrite_title is True

    meta_cfg = MetadataConfig(dlsite_enabled=True, dlsite_overwrite_title=False)
    client = DLsiteMetadataClient(meta_cfg, transport=httpx.MockTransport(handler))
    enricher = DLsiteEnricher(cfg=meta_cfg, repo=repo, client=client)

    try:
        r1 = await enricher.enrich_pending_once(limit=10)
        assert r1["failed"] == 1

        fail_mode = False
        r2 = await enricher.enrich_pending_once(limit=10, include_failed=True)
        assert r2["done"] == 1

        w = await repo.get_work(1)
        assert w is not None
        assert w["title"] == "恢复成功标题"
        assert w["age"] == "general"
        assert w["nsfw"] is False
    finally:
        await enricher.stop()
        await repo.close()


def test_parse_dlsite_payload_splits_compound_vas_genres_and_circle_id() -> None:
    meta = parse_dlsite_product_payload(
        "RJ01146584",
        {
            "work_name": "【亂倫顏射】嫖妓嫖到示例!?",
            "circle_id": "RG01012045",
            "maker_name": "RG01012045 - 風橙實驗室 HR Lab.",
            "age_category": 3,
            "regist_date": "2024-01-26 00:00:00",
            "genres": [
                {"name": "氛围"},
                {"name": "主题A/主题B"},
                {"name": "主题C/主题D"},
                {"name": "氛围"},
            ],
            "creaters": {
                "voice_by": [
                    {"name": "伊橙/Kurihara Risako"},
                    {"name": "伊橙"},
                ]
            },
            "image_main": {"url": "//img.dlsite.jp/modpub/RJ01146584_img_main.jpg"},
        },
    )
    assert meta is not None
    assert meta.circle_name == "風橙實驗室 HR Lab"
    assert meta.vas == ["伊橙", "Kurihara Risako"]
    assert meta.tags == ["氛围", "主题A", "主题B", "主题C", "主题D"]


@pytest.mark.asyncio
async def test_dlsite_restores_canonical_circle_from_hashtag_variant(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "dlsite_circle_upgrade.db")
    await repo.init()
    cfg_parser = ParserConfig()
    grouper = ChannelWorkGrouper(repo, cfg_parser, channel_alias_tag="示例社团")

    try:
        wid = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=1,
                grouped_id=None,
                date_ts=1700000000,
                edit_date_ts=None,
                text="作品标题\n编号：#RJ01225916\n社团：#风铃社_WindBell\n声优：#星野A",
                media=_audio_media(1, "01.mp3"),
                parser_cfg=cfg_parser,
            )
        )
        assert wid is not None
        w_before = await repo.get_work(wid)
        assert w_before is not None and w_before["circle"]["name"] == "风铃社 WindBell"

        await repo.apply_dlsite_metadata(
            wid,
            status="done",
            title="作品标题",
            circle_name="风铃社(WindBell)",
            age="adult",
            nsfw=1,
            release_date="2024-06-01",
            extra_tags=["甜蜜"],
            extra_vas=["星野A"],
            dlsite_cover_url="https://example.com/c.jpg",
            fallback_circle_names=("示例社团",),
        )
        w_after = await repo.get_work(wid)
        assert w_after is not None and w_after["circle"]["name"] == "风铃社(WindBell)"
    finally:
        await repo.close()
