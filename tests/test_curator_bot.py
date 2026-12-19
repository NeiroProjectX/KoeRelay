import json
from pathlib import Path
import re

import httpx
import pytest

from koerelay.config import CuratorConfig, MetadataConfig, ParserConfig, TelegramConfig
from koerelay.db.repository import DatabaseRepository
from koerelay.metadata.dlsite import DLsiteMetadataClient
from koerelay.parser.grouper import ChannelWorkGrouper, parse_message_record
from koerelay.parser.models import MediaDescriptor
from koerelay.telegram.curator_bot import (
    CURATOR_BOT_COMMANDS,
    ArchiveBatchItem,
    ArchiveBatchQueue,
    CuratorBotService,
    CuratorDraft,
    CuratorMediaItem,
    _build_batch_buttons,
    _build_preview_buttons,
    _build_prompt_buttons,
    _build_start_buttons,
    natural_sort_key,
    render_batch_preview_html,
    render_channel_caption,
    render_preview_text,
    render_prompt_html,
    render_start_html,
)


def _strip_html(raw_html: str) -> str:
    no_tags = re.sub(r"<[^>]+>", "", raw_html)
    return no_tags.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")


def test_style_b_formatting_no_emoji_and_tag_va_editing() -> None:
    names = ["track_10.flac", "track_2.flac", "track_1.flac"]
    assert sorted(names, key=natural_sort_key) == ["track_1.flac", "track_2.flac", "track_10.flac"]

    draft = CuratorDraft(
        user_id=1001,
        raw_title="原始杂乱标题",
        dlsite_title="官方精修标题 & 测试",
        use_dlsite_title=True,
        rj_code="RJ01234567",
        dlsite_release="2024-05-01",
        dlsite_age_label="R18",
        circle_name="Whisp",
        vas=["白沢サヤカ", "奏谷しはる"],
        raw_tags=["Whisp", "耳语", "治愈"],
        dlsite_tags=["舔耳", "治愈"],
        tracks=[
            CuratorMediaItem(
                msg_id=2, doc_id=2, media_kind="audio", title="02.flac", ext="flac", size=100, raw_media="M2"
            ),
            CuratorMediaItem(
                msg_id=1, doc_id=1, media_kind="audio", title="01.flac", ext="flac", size=100, raw_media="M1"
            ),
            CuratorMediaItem(
                msg_id=3, doc_id=3, media_kind="audio", title="10.flac", ext="flac", size=100, raw_media="M10"
            ),
        ],
    )

    # Remove a DLsite tag and add a custom tag & VA
    CuratorBotService._remove_tags(draft, "舔耳")
    CuratorBotService._add_tags(draft, "双耳录音")
    CuratorBotService._remove_vas(draft, "奏谷しはる")
    CuratorBotService._add_vas(draft, "花泽香菜")

    caption = render_channel_caption(draft)
    assert "<b>官方精修标题 &amp; 测试</b>" in caption
    assert "编号：#RJ01234567" in caption
    assert "社团：#Whisp" in caption
    assert "声优：#白沢サヤカ #花泽香菜" in caption
    assert "[#耳语 #治愈 #双耳录音]" in caption
    assert "作品档案" not in caption
    assert "<blockquote>" not in caption
    assert "DLsite</a>" not in caption
    assert "#舔耳" not in caption

    # Ensure Telegram HTML parser accepts our output cleanly with bold title + pure clickable #hashtags
    from telethon.extensions import html as tg_html
    from telethon.tl.types import MessageEntityBlockquote, MessageEntityBold

    parsed_text, entities = tg_html.parse(caption)
    blockquotes = [e for e in entities if isinstance(e, MessageEntityBlockquote)]
    bolds = [e for e in entities if isinstance(e, MessageEntityBold)]
    assert len(blockquotes) == 0
    assert len(bolds) == 1
    assert "编号：#RJ01234567" in parsed_text
    assert "社团：#Whisp" in parsed_text
    assert "声优：#白沢サヤカ #花泽香菜" in parsed_text
    assert "[#耳语 #治愈 #双耳录音]" in parsed_text

    # Ensure compound slash tags, spaced VAs, RG circle prefixes, inner parens, and DLsite emojis render cleanly
    compound_draft = CuratorDraft(
        user_id=1002,
        raw_title="✅5周年大特价【示例测试】",
        rj_code="RJ01146584",
        circle_name="RG01012045 - 風橙實驗室(HR Lab)",
        vas=["伊橙", "Kurihara Risako"],
        dlsite_tags=["氛围", "主题A/主题B", "主题C/主题D", "space tag"],
    )
    compound_caption = render_channel_caption(compound_draft)
    assert "✅" not in compound_caption
    assert "5周年大特价【示例测试】" in compound_caption
    assert "社团：#風橙實驗室_HR_Lab" in compound_caption
    assert "声优：#伊橙 #Kurihara_Risako" in compound_caption
    assert "[#氛围 #主题A #主题B #主题C #主题D #space_tag]" in compound_caption
    assert "编号：#RJ01146584" in compound_caption

    # Ensure zero emoji characters in preview, /start, manager views, prompt cards, and buttons
    preview = render_preview_text(draft)
    assert "[草稿状态]" in preview
    assert "音频 3 · 视频 0 · 字幕 0" in preview
    assert tg_html.parse(preview)[0]

    for subview in ("vas", "tags"):
        draft.subview = subview
        sub_html = render_preview_text(draft)
        assert tg_html.parse(sub_html)[0]
    draft.subview = "main"

    start_html = render_start_html(has_draft=True)
    assert "KoeRelay 投稿排版助手" in start_html
    assert "<code>/set_rj</code>" in start_html
    assert len(_build_start_buttons(True) or []) == 1
    assert tg_html.parse(start_html)[0]

    for fname in ("title", "rj", "circle", "va_add", "tag_add"):
        p_html = render_prompt_html(draft, fname)
        assert tg_html.parse(p_html)[0]
        assert any(btn.text.startswith("取消输入") for row in _build_prompt_buttons(draft, fname) for btn in row)

    for ch in ("📋", "🖼️", "🎵", "✅", "🔄", "🗑️", "⚠️", "✏️", "🔀", "↕️", "🏷️", "🎙️"):
        assert ch not in preview
        assert ch not in caption
        assert ch not in start_html

    # Validate Telegram BotCommand schema naming rules
    assert len(CURATOR_BOT_COMMANDS) >= 12
    for cname, cdesc in CURATOR_BOT_COMMANDS:
        assert re.fullmatch(r"[a-z0-9_]{1,32}", cname), f"Invalid command name: {cname}"
        assert 3 <= len(cdesc) <= 256

    styled_buttons = _build_preview_buttons(draft, styled=True)
    plain_buttons = _build_preview_buttons(draft, styled=False)
    assert styled_buttons[0][0].style.bg_success is True
    assert not any(
        (plain_buttons[0][0].style.bg_success, plain_buttons[0][0].style.bg_primary, plain_buttons[0][0].style.bg_danger)
    )
    for row in styled_buttons:
        for btn in row:
            for ch in ("📋", "🖼️", "🎵", "✅", "🔄", "🗑️", "⚠️", "✏️", "🔀", "↕️", "🏷️", "🎙️", "❌"):
                assert ch not in btn.text


@pytest.mark.asyncio
async def test_curator_multi_admin_dedup_replace_and_publish(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "curator_v2.db")
    await repo.init()

    # Pre-seed existing work with RJ556677 to verify duplicate detection & replace workflow
    grouper = ChannelWorkGrouper(repo, ParserConfig(), channel_alias_tag="TG精选")
    existing_id = await grouper.ingest_message(
        parse_message_record(
            chat_id=-100123456,
            msg_id=10,
            grouped_id=None,
            date_ts=1700000000,
            edit_date_ts=None,
            text="旧版标题 #RJ556677",
            media=MediaDescriptor(
                media_kind="audio",
                title="old.mp3",
                ext="mp3",
                mime_type="audio/mpeg",
                size=512,
                duration=30.0,
                tg_type="document",
                doc_id=900,
                access_hash=111,
                dc_id=4,
                file_reference_b64="",
            ),
            parser_cfg=ParserConfig(),
        )
    )
    assert existing_id is not None

    def handler(request: httpx.Request) -> httpx.Response:
        if "product.json" in str(request.url):
            return httpx.Response(
                200,
                text=json.dumps(
                    [
                        {
                            "work_name": "DLsite新版标题",
                            "maker_name": "官方社团",
                            "age_category": 3,
                            "regist_date": "2024-06-01 00:00:00",
                            "genres": [{"name": "掏耳"}],
                            "creaters": {"voice_by": [{"name": "声优甲"}]},
                            "image_main": {"url": "//img.dlsite.jp/mock/RJ556677.jpg"},
                        }
                    ]
                ),
            )
        if "RJ556677.jpg" in str(request.url):
            return httpx.Response(200, content=b"\xff\xd8\xff\xe0FAKE_COVER")
        return httpx.Response(404)

    dlsite_client = DLsiteMetadataClient(MetadataConfig(), transport=httpx.MockTransport(handler))
    published_calls: list[tuple[str, dict]] = []
    deleted_calls: list[tuple[int, list[int]]] = []

    class FakeClient:
        async def send_file(self, entity, *, file, caption="", **kwargs):
            published_calls.append(("file", {"entity": entity, "file": file, "caption": caption}))

        async def send_message(self, entity, text, **kwargs):
            published_calls.append(("msg", {"entity": entity, "text": text}))

    async def fake_delete(chat_id: int, msg_ids: list[int]) -> None:
        deleted_calls.append((chat_id, msg_ids))
        await grouper.handle_delete(chat_id, msg_ids)

    service = CuratorBotService(
        curator_cfg=CuratorConfig(
            enabled=True,
            bot_token="tok",
            admin_user_ids=[42, 99],
            send_delay_sec=0.1,
        ),
        tg_cfg=TelegramConfig(),
        parser_cfg=ParserConfig(),
        repo=repo,
        dlsite_client=dlsite_client,
        delete_work_messages=fake_delete,
    )
    service._client = FakeClient()  # type: ignore[assignment]
    service._channel_entity = -100123456

    try:
        # Multi-admin isolated drafts
        draft_42 = service._get_or_create_draft(42)
        draft_99 = service._get_or_create_draft(99)
        assert draft_42 is not draft_99

        await service._ingest_text_into_draft(draft_42, "原频道标题\nRJ556677 #中字")
        assert draft_42.duplicate_work is not None
        assert draft_42.duplicate_work["id"] == existing_id
        assert draft_42.duplicate_work["msg_ids"] == [10]

        draft_42.tracks.append(
            CuratorMediaItem(
                msg_id=101, doc_id=101, media_kind="audio", title="10_end.mp3", ext="mp3", size=500, raw_media="REF_10"
            )
        )
        draft_42.tracks.append(
            CuratorMediaItem(
                msg_id=102, doc_id=102, media_kind="audio", title="02_intro.mp3", ext="mp3", size=500, raw_media="REF_02"
            )
        )

        # Replace duplicate deletes old channel messages [10], removes old DB work, and publishes Style-B post
        await service._delete_duplicate_from_channel(draft_42.duplicate_work)
        assert deleted_calls == [(-100123456, [10])]
        assert await repo.get_work(existing_id) is None

        await service._publish_draft_to_channel(draft_42)
        assert len(published_calls) == 2
        plain_caption = _strip_html(published_calls[0][1]["caption"])
        assert "DLsite新版标题" in plain_caption
        assert published_calls[1][1]["file"] == ["REF_02", "REF_10"]
        assert published_calls[1][1]["caption"] == ["", "#RJ556677"]

        # Roundtrip Style-B plain text back through ChannelWorkGrouper parser
        wid = await grouper.ingest_message(
            parse_message_record(
                chat_id=-100123456,
                msg_id=200,
                grouped_id=None,
                date_ts=1700000100,
                edit_date_ts=None,
                text=plain_caption,
                media=None,
                parser_cfg=ParserConfig(),
            )
        )
        assert wid is not None
        work = await repo.get_work(wid)
        assert work is not None
        assert work["title"] == "DLsite新版标题"
        assert work["circle"]["name"] == "官方社团"
        assert [v["name"] for v in work["vas"]] == ["声优甲"]
        assert "┄" not in work["description"]
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_curator_rj_switch_cancel_audio_repost_and_ignored_media(tmp_path: Path) -> None:
    from types import SimpleNamespace

    repo = DatabaseRepository(tmp_path / "curator_switch.db")
    await repo.init()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "RJ01146584" in url:
            return httpx.Response(
                200,
                text=json.dumps([
                    {
                        "work_name": "示例作品",
                        "maker_name": "RG01012045 - 風橙實驗室 HR Lab.",
                        "age_category": 3,
                        "regist_date": "2024-01-26 00:00:00",
                        "genres": [{"name": "主题A/主题B"}],
                        "creaters": {"voice_by": [{"name": "伊橙/Kurihara Risako"}]},
                    }
                ]),
            )
        if "RJ01739418" in url:
            return httpx.Response(
                200,
                text=json.dumps([
                    {
                        "work_name": "✅5周年大特价作品",
                        "maker_name": "RG59891 - 某新社团",
                        "age_category": 3,
                        "regist_date": "2026-11-09 00:00:00",
                        "genres": [{"name": "机器人"}],
                        "creaters": {"voice_by": [{"name": "秋野かえで"}]},
                    }
                ]),
            )
        return httpx.Response(404)

    dlsite_client = DLsiteMetadataClient(MetadataConfig(), transport=httpx.MockTransport(handler))
    sent_log: list[tuple[str, int]] = []
    deleted_ids: list[int] = []
    next_msg_id = 500

    class MockMsg(SimpleNamespace):
        pass

    class FakeClient:
        async def send_message(self, entity, text, **kwargs):
            nonlocal next_msg_id
            next_msg_id += 1
            sent_log.append(("send", next_msg_id))
            return SimpleNamespace(id=next_msg_id)

        async def send_file(self, entity, *, file, caption="", **kwargs):
            nonlocal next_msg_id
            next_msg_id += 1
            sent_log.append(("send_file", next_msg_id))
            return SimpleNamespace(id=next_msg_id)

        async def edit_message(self, entity, msg_id, **kwargs):
            sent_log.append(("edit", msg_id))
            return SimpleNamespace(id=msg_id)

        async def delete_messages(self, entity, ids):
            deleted_ids.extend(ids)

    service = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, bot_token="tok", admin_user_ids=[42]),
        tg_cfg=TelegramConfig(),
        parser_cfg=ParserConfig(),
        repo=repo,
        dlsite_client=dlsite_client,
    )
    service._client = FakeClient()  # type: ignore[assignment]

    replies: list[str] = []

    class FakeEvent(SimpleNamespace):
        async def reply(self, text, **kwargs):
            nonlocal next_msg_id
            next_msg_id += 1
            replies.append(text)
            return SimpleNamespace(id=next_msg_id)

    try:
        # 1. Start with RJ01146584
        d = service._get_or_create_draft(42)
        await service._ingest_text_into_draft(d, "RJ01146584")
        await service._refresh_preview_message(42, d)
        assert d.circle_name == "風橙實驗室 HR Lab"
        assert d.vas == ["伊橙", "Kurihara Risako"]
        assert d.preview_msg_id is not None

        # 2. Parameter-less /set_circle enters awaiting_input, then /cancel cancels WITHOUT deleting draft
        await service._handle_command(FakeEvent(message=None), 42, "/set_circle")
        assert d.awaiting_input == "circle"
        await service._handle_command(FakeEvent(message=None), 42, "/cancel")
        assert d.awaiting_input is None
        assert 42 in service._drafts
        assert service._drafts[42].rj_code == "RJ01146584"

        # 3. Switching RJ via /set_rj RJ01739418 wipes old DLsite VAs/tags/circle cleanly and strips emoji from title
        await service._handle_command(FakeEvent(message=None), 42, "/set_rj RJ01739418")
        d = service._drafts[42]
        assert d.effective_title() == "5周年大特价作品"
        assert d.effective_circle() == "某新社团"
        assert d.vas == ["秋野かえで"]
        assert d.merged_tags() == ["机器人"]

        # 4. Receiving audio via _handle_private_message after photo preview reposts preview at bottom below audio
        from datetime import datetime, timezone
        from telethon.tl.types import (
            Document,
            DocumentAttributeAudio,
            DocumentAttributeFilename,
            MessageMediaDocument,
            MessageMediaPhoto,
            Photo,
            PhotoEmpty,
        )

        # Simulate forwarding a new photo post for RJ01146584 when current RJ01739418 draft has 0 tracks -> auto fresh draft
        photo_obj = Photo(
            id=111,
            access_hash=222,
            file_reference=b"p1",
            date=datetime.now(timezone.utc),
            sizes=[],
            dc_id=4,
        )
        photo_msg = SimpleNamespace(
            id=601,
            raw_text="RJ01146584 新转发图",
            media=MessageMediaPhoto(photo=photo_obj),
            fwd_from=object(),
        )
        await service._handle_private_message(FakeEvent(message=photo_msg), 42)
        await service._refresh_tasks[42]
        d = service._drafts[42]
        assert d.rj_code == "RJ01146584"
        assert len(d.photos) == 1
        assert d.vas == ["伊橙", "Kurihara Risako"]

        # Now send an MP3 audio file after the photo -> debounced refresh moves preview below audio
        audio_doc = Document(
            id=888,
            access_hash=999,
            file_reference=b"ref",
            date=datetime.now(timezone.utc),
            mime_type="audio/mpeg",
            size=2048,
            dc_id=4,
            attributes=[
                DocumentAttributeFilename(file_name="01.mp3"),
                DocumentAttributeAudio(duration=120, voice=False),
            ],
        )
        audio_msg = SimpleNamespace(
            id=602,
            raw_text="",
            media=MessageMediaDocument(document=audio_doc),
            fwd_from=None,
        )
        old_preview_id = d.preview_msg_id
        await service._handle_private_message(FakeEvent(message=audio_msg), 42)
        assert d.force_repost_preview is True
        await service._refresh_tasks[42]
        assert len(d.tracks) == 1
        assert d.tracks[0].title == "01.mp3"
        assert old_preview_id in deleted_ids
        assert d.preview_msg_id != old_preview_id
        assert d.force_repost_preview is False

        # 5. Unsupported .ogg file records ignored_notes with clear filename reason
        ogg_doc = Document(
            id=777,
            access_hash=778,
            file_reference=b"ogg",
            date=datetime.now(timezone.utc),
            mime_type="audio/ogg",
            size=1024,
            dc_id=4,
            attributes=[DocumentAttributeFilename(file_name="voice_sample.ogg")],
        )
        ogg_msg = SimpleNamespace(
            id=603,
            raw_text="",
            media=MessageMediaDocument(document=ogg_doc),
            fwd_from=None,
        )
        await service._handle_private_message(FakeEvent(message=ogg_msg), 42)
        await service._refresh_tasks[42]
        assert d.ignored_count == 1
        assert any("voice_sample.ogg" in note and ".ogg" in note for note in d.ignored_notes)

        # 6. /clear_draft removes entire draft cleanly
        await service._handle_command(FakeEvent(message=None), 42, "/clear_draft")
        assert 42 not in service._drafts
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_curator_album_batching_10_and_rpc_fallback(tmp_path: Path) -> None:
    from telethon import errors

    repo = DatabaseRepository(tmp_path / "curator_album.db")
    await repo.init()
    dlsite_client = DLsiteMetadataClient(MetadataConfig(), transport=httpx.MockTransport(lambda r: httpx.Response(404)))

    sent_calls: list[tuple[str, object]] = []
    fail_list_send = False

    class FakeClient:
        async def send_file(self, entity, *, file, caption="", **kwargs):
            if fail_list_send and isinstance(file, list):
                raise errors.MediaGroupedInvalidError(request=None)
            sent_calls.append(("file", file))

        async def send_message(self, entity, text, **kwargs):
            sent_calls.append(("msg", text))

    service = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, bot_token="tok", admin_user_ids=[42], send_delay_sec=0.1),
        tg_cfg=TelegramConfig(),
        parser_cfg=ParserConfig(),
        repo=repo,
        dlsite_client=dlsite_client,
    )
    service._client = FakeClient()  # type: ignore[assignment]
    service._channel_entity = -100123456

    try:
        # 12 audios + 2 interleaved subtitles -> audio batches of 10 + 2, subtitle batch of 2
        tracks = [
            CuratorMediaItem(
                msg_id=i, doc_id=i, media_kind="audio", title=f"{i:02d}.mp3", ext="mp3", size=100, raw_media=f"A{i:02d}"
            )
            for i in range(1, 13)
        ] + [
            CuratorMediaItem(
                msg_id=101, doc_id=101, media_kind="subtitle", title="01.lrc", ext="lrc", size=50, raw_media="L01"
            ),
            CuratorMediaItem(
                msg_id=102, doc_id=102, media_kind="subtitle", title="02.lrc", ext="lrc", size=50, raw_media="L02"
            ),
        ]
        draft = CuratorDraft(user_id=42, raw_title="多轨相册测试", rj_code="RJ01999888", tracks=tracks)
        await service._publish_draft_to_channel(draft)

        # Call 0: text caption; 1: 10 audios; 2: 2 audios (with #RJ01999888 on last track); 3: 2 lrcs
        assert len(sent_calls) == 4
        assert sent_calls[1] == ("file", [f"A{i:02d}" for i in range(1, 11)])
        assert sent_calls[2] == ("file", ["A11", "A12"])
        assert sent_calls[3] == ("file", ["L01", "L02"])

        # Verify automatic sequential fallback when Telegram rejects a mixed album
        sent_calls.clear()
        fail_list_send = True
        small_draft = CuratorDraft(
            user_id=42,
            raw_title="降级测试",
            tracks=[
                CuratorMediaItem(msg_id=1, doc_id=1, media_kind="audio", title="01.mp3", ext="mp3", size=100, raw_media="F1"),
                CuratorMediaItem(msg_id=2, doc_id=2, media_kind="audio", title="02.wav", ext="wav", size=100, raw_media="F2"),
            ],
        )
        await service._publish_draft_to_channel(small_draft)
        assert sent_calls[1:] == [("file", "F1"), ("file", "F2")]
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_curator_multi_va_batch_forwarding_and_sync_command(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from telethon.tl.types import Document, DocumentAttributeAudio, DocumentAttributeFilename, MessageMediaDocument

    repo = DatabaseRepository(tmp_path / "curator_batch.db")
    await repo.init()
    dlsite_client = DLsiteMetadataClient(MetadataConfig(), transport=httpx.MockTransport(lambda r: httpx.Response(404)))

    sent_albums: list[tuple[Any, Any]] = []
    sent_texts: list[str] = []
    replies: list[str] = []
    next_id = 800
    sync_calls: list[bool] = []

    class FakeClient:
        async def send_message(self, entity, text, **kwargs):
            nonlocal next_id
            next_id += 1
            sent_texts.append(text)
            return SimpleNamespace(id=next_id)

        async def send_file(self, entity, *, file, caption="", **kwargs):
            nonlocal next_id
            next_id += 1
            sent_albums.append((file, caption))
            return SimpleNamespace(id=next_id)

        async def edit_message(self, entity, msg_id, **kwargs):
            return SimpleNamespace(id=msg_id)

        async def delete_messages(self, entity, ids):
            pass

    async def fake_sync_now(full: bool = False) -> dict[str, int]:
        sync_calls.append(full)
        return {"added": 2, "edited": 1, "deleted": 0}

    service = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, bot_token="tok", admin_user_ids=[42], send_delay_sec=0.1),
        tg_cfg=TelegramConfig(),
        parser_cfg=ParserConfig(),
        repo=repo,
        dlsite_client=dlsite_client,
        on_sync_now=fake_sync_now,
    )
    service._client = FakeClient()  # type: ignore[assignment]
    service._channel_entity = -100123456

    class FakeEvent(SimpleNamespace):
        async def reply(self, text, **kwargs):
            nonlocal next_id
            next_id += 1
            replies.append(text)
            return SimpleNamespace(id=next_id, edit=self._edit)

        async def _edit(self, text, **kwargs):
            replies.append(text)

        async def answer(self, *args, **kwargs):
            pass

    def _make_audio_event(msg_id: int, doc_id: int, fname: str, text: str) -> FakeEvent:
        doc = Document(
            id=doc_id,
            access_hash=doc_id * 10,
            file_reference=b"ref",
            date=datetime.now(timezone.utc),
            mime_type="audio/mpeg",
            size=1024,
            dc_id=4,
            thumbs=[],
            attributes=[
                DocumentAttributeFilename(file_name=fname),
                DocumentAttributeAudio(duration=600, voice=False),
            ],
        )
        msg = SimpleNamespace(
            id=msg_id,
            raw_text=text,
            message=text,
            fwd_from=object(),
            media=MessageMediaDocument(document=doc),
        )
        return FakeEvent(message=msg)

    try:
        # 1. Mixed VTuber forwards + filename fallback + ungrouped track auto-enter multi-VA batch queue
        await service._handle_private_message(
            _make_audio_event(1, 1001, "ear_cleaning.mp3", "#羊娘めめ[#掏耳]深夜掏耳回"),
            42,
        )
        await service._handle_private_message(
            _make_audio_event(2, 1002, "sleep_talk｜鬼花まりす.mp3", "睡眠导入配信"),
            42,
        )
        await service._handle_private_message(
            _make_audio_event(3, 1003, "ambient_rain.mp3", "深夜白噪音收录"),
            42,
        )
        assert 42 in service._archive_batches
        batch_q = service._archive_batches[42]
        grouped = dict(batch_q.grouped_by_va())
        assert list(grouped.keys()) == ["羊娘めめ", "鬼花まりす", "未分组"]
        assert grouped["羊娘めめ"][0].display_title == "深夜掏耳回"
        assert grouped["鬼花まりす"][0].display_title == "睡眠导入配信"
        assert grouped["未分组"][0].display_title == "深夜白噪音收录"

        await service._run_batch_publish_flow(FakeEvent(), 42, batch_q, from_callback=False)
        assert 42 not in service._archive_batches
        assert len(sent_albums) == 3
        captions = [cap for _, cap in sent_albums]
        assert all(not isinstance(f, list) for f, _ in sent_albums)
        assert "声优：#羊娘めめ" in captions[0]
        assert "声优：#鬼花まりす" in captions[1]
        assert "声优" not in captions[2]

        # 2. Multipart series auto-merge (only first video has VA) + publish header+album+#结束
        sent_albums.clear()
        sent_texts.clear()
        await service._handle_private_message(
            _make_audio_event(10, 2001, "hot_spring_Part1.mp4", "声优 鬼花まりす\n温泉回 Part1"),
            42,
        )
        await service._handle_private_message(
            _make_audio_event(11, 2002, "hot_spring_Part2.mp4", "温泉回 Part2"),
            42,
        )
        assert 42 in service._archive_batches
        merged_q = service._archive_batches[42]
        assert merged_q.merge_as_single_work is True
        assert merged_q.resolved_merged_va() == "鬼花まりす"
        assert merged_q.resolved_merged_title() == "温泉回"

        await service._run_batch_publish_flow(FakeEvent(), 42, merged_q, from_callback=False)
        assert len(sent_texts) == 0
        assert len(sent_albums) == 1
        assert isinstance(sent_albums[0][0], list) and len(sent_albums[0][0]) == 2
        assert isinstance(sent_albums[0][1], list) and len(sent_albums[0][1]) == 2
        assert "<b>温泉回</b>" in sent_albums[0][1][0]
        assert "声优：#鬼花まりす" in sent_albums[0][1][0]
        assert sent_albums[0][1][1] == ""

        # 3. Manual merge toggle + multi-work draft guard + per-item title edit & removal
        sent_albums.clear()
        await service._handle_private_message(
            _make_audio_event(20, 3001, "intro_segment.mp4", "声优 #猫羽かりん\n前半开场"),
            42,
        )
        await service._handle_private_message(
            _make_audio_event(21, 3002, "ending_segment.mp4", "后半尾声"),
            42,
        )
        manual_q = service._archive_batches[42]
        assert manual_q.merge_as_single_work is False
        await service._handle_callback(FakeEvent(data=b"curator:batch_merge"), 42)
        assert manual_q.merge_as_single_work is True
        assert manual_q.resolved_merged_va() == "猫羽かりん"
        await service._handle_callback(FakeEvent(data=b"curator:batch_split"), 42)
        assert manual_q.merge_as_single_work is False
        # Multi-item batch must refuse batch_to_draft to prevent cross-work merging
        await service._handle_callback(FakeEvent(data=b"curator:batch_to_draft"), 42)
        assert 42 in service._archive_batches
        assert 42 not in service._drafts
        # Per-item edit via 条目微调
        await service._handle_callback(FakeEvent(data=b"curator:batch_view:items"), 42)
        await service._handle_callback(FakeEvent(data=b"curator:batch_item:0"), 42)
        await service._handle_callback(FakeEvent(data=b"curator:batch_ask:item_title"), 42)
        await service._handle_private_message(
            FakeEvent(message=SimpleNamespace(id=22, grouped_id=None, raw_text="改后前半标题", message="改后前半标题", fwd_from=None, media=None)),
            42,
        )
        assert manual_q.items[0].display_title == "改后前半标题"
        assert manual_q.items[1].display_title == "后半尾声"
        await service._handle_callback(FakeEvent(data=b"curator:batch_item_rm:1"), 42)
        assert len(manual_q.items) == 1

        # 4. Verify /sync_channel command triggers sync callback and reports counts
        await service._handle_command(FakeEvent(), 42, "/sync_channel")
        assert sync_calls == [False]
        assert any("新增消息: 2" in r and "更新编辑: 1" in r for r in replies)
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_curator_multi_photo_video_albums_split_by_group(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from telethon.tl.types import (
        Document,
        DocumentAttributeFilename,
        DocumentAttributeVideo,
        MessageMediaDocument,
        MessageMediaPhoto,
        Photo,
        PhotoSize,
    )

    repo = DatabaseRepository(tmp_path / "curator_multi_pv.db")
    await repo.init()
    dlsite_client = DLsiteMetadataClient(
        MetadataConfig(), transport=httpx.MockTransport(lambda r: httpx.Response(404))
    )

    sent_files: list[tuple[Any, Any]] = []
    sent_texts: list[str] = []
    next_id = 1200

    class FakeClient:
        async def send_message(self, entity, text, **kwargs):
            nonlocal next_id
            next_id += 1
            sent_texts.append(text)
            return SimpleNamespace(id=next_id)

        async def send_file(self, entity, *, file, caption="", **kwargs):
            nonlocal next_id
            next_id += 1
            sent_files.append((file, caption))
            return SimpleNamespace(id=next_id)

        async def edit_message(self, entity, msg_id, **kwargs):
            return SimpleNamespace(id=msg_id)

        async def delete_messages(self, entity, ids):
            pass

    service = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, bot_token="tok", admin_user_ids=[42], send_delay_sec=0.1),
        tg_cfg=TelegramConfig(),
        parser_cfg=ParserConfig(),
        repo=repo,
        dlsite_client=dlsite_client,
    )
    service._client = FakeClient()  # type: ignore[assignment]
    service._channel_entity = -100123456

    class FakeEvent(SimpleNamespace):
        async def reply(self, text, **kwargs):
            return SimpleNamespace(id=999, edit=self._edit)

        async def _edit(self, text, **kwargs):
            pass

        async def answer(self, *args, **kwargs):
            pass

    def _make_photo_event(msg_id: int, pid: int, text: str, grouped_id: int | None) -> FakeEvent:
        photo = Photo(
            id=pid,
            access_hash=pid * 10,
            file_reference=b"pref",
            date=datetime.now(timezone.utc),
            sizes=[PhotoSize(type="y", w=800, h=600, size=1024)],
            dc_id=4,
        )
        msg = SimpleNamespace(
            id=msg_id,
            grouped_id=grouped_id,
            raw_text=text,
            message=text,
            fwd_from=object(),
            media=MessageMediaPhoto(photo=photo),
        )
        return FakeEvent(message=msg)

    def _make_video_event(
        msg_id: int, did: int, fname: str, text: str, grouped_id: int | None
    ) -> FakeEvent:
        doc = Document(
            id=did,
            access_hash=did * 10,
            file_reference=b"vref",
            date=datetime.now(timezone.utc),
            mime_type="video/mp4",
            size=4096,
            dc_id=4,
            thumbs=[],
            attributes=[
                DocumentAttributeFilename(file_name=fname),
                DocumentAttributeVideo(duration=900, w=1280, h=720),
            ],
        )
        msg = SimpleNamespace(
            id=msg_id,
            grouped_id=grouped_id,
            raw_text=text,
            message=text,
            fwd_from=object(),
            media=MessageMediaDocument(document=doc),
        )
        return FakeEvent(message=msg)

    try:
        # 1. Forward two [Photo + Video] albums at once -> must auto-split into 2 works, NOT merge!
        await service._handle_private_message(
            _make_photo_event(
                101,
                501,
                "[2026.07.18] 実写耳かき作品\n声优 #鬼花まりす\n#掏耳 #有人声",
                grouped_id=9001,
            ),
            42,
        )
        await service._handle_private_message(
            _make_video_event(102, 601, "2026_07_18_耳かき.mp4", "", grouped_id=9001),
            42,
        )
        # Second album arrives (with Video first, Photo second to verify out-of-order group pairing)
        await service._handle_private_message(
            _make_video_event(103, 602, "2026_08_09_睡眠.mp4", "", grouped_id=9002),
            42,
        )
        await service._handle_private_message(
            _make_photo_event(
                104,
                502,
                "[2026.08.09] 実写睡眠作品\n声优 #鬼花まりす\n#睡眠",
                grouped_id=9002,
            ),
            42,
        )

        assert 42 not in service._drafts
        assert 42 in service._archive_batches
        q = service._archive_batches[42]
        assert q.merge_as_single_work is False
        assert len(q.items) == 2
        assert len(q.items[0].photos) == 1 and q.items[0].media_items_count() == 1
        assert len(q.items[1].photos) == 1 and q.items[1].media_items_count() == 1
        assert q.items[0].display_title == "[2026.07.18] 実写耳かき作品"
        assert q.items[1].display_title == "[2026.08.09] 実写睡眠作品"

        # Preview shows distinct bundle counts and VA grouping
        preview = render_batch_preview_html(q)
        assert "2 部独立作品" in preview
        assert "1图 · 1视频" in preview

        await service._run_batch_publish_flow(FakeEvent(), 42, q, from_callback=False)
        assert len(sent_files) == 2
        assert isinstance(sent_files[0][0], list) and len(sent_files[0][0]) == 2
        assert isinstance(sent_files[1][0], list) and len(sent_files[1][0]) == 2
        assert "<b>[2026.07.18] 実写耳かき作品</b>" in sent_files[0][1][0]
        assert "声优：#鬼花まりす" in sent_files[0][1][0]
        assert "#掏耳" not in sent_files[0][1][0]
        assert "#有人声" not in sent_files[0][1][0]
        assert "<b>[2026.08.09] 実写睡眠作品</b>" in sent_files[1][1][0]
        assert sent_texts == []

        # 2. Sequential ungrouped forwarding (no grouped_id) + single [#VA] rescue (Scheme A omits extra tags)
        sent_files.clear()
        sent_texts.clear()
        await service._handle_private_message(
            _make_photo_event(201, 701, "2026/12/15 08:00\n[#ポメ子]", grouped_id=None),
            42,
        )
        await service._handle_private_message(
            _make_video_event(202, 801, "partA.mp4", "", grouped_id=None),
            42,
        )
        await service._handle_private_message(
            _make_photo_event(203, 702, "作品乙\n声优 #利香\n#杂谈", grouped_id=None),
            42,
        )
        await service._handle_private_message(
            _make_video_event(204, 802, "partB.mp4", "", grouped_id=None),
            42,
        )
        assert 42 in service._archive_batches
        seq_q = service._archive_batches[42]
        assert len(seq_q.items) == 2
        assert seq_q.items[0].display_title == "2026/12/15 08:00"
        assert seq_q.items[0].va_name == "ポメ子"
        assert seq_q.items[1].display_title == "作品乙"
        assert seq_q.items[1].va_name == "利香"
        assert seq_q.items[0].media_items_count() == 1
        assert seq_q.items[1].media_items_count() == 1
        await service._run_batch_publish_flow(FakeEvent(), 42, seq_q, from_callback=False)
        assert "声优：#ポメ子" in sent_files[0][1][0]
        assert "[#ポメ子]" not in sent_files[0][1][0]
        assert "#杂谈" not in sent_files[1][1][0]
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_unassigned_non_rj_quick_va_shortcut_buttons(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "va_shortcut.db")
    await repo.init()
    dlsite_client = DLsiteMetadataClient(MetadataConfig())
    service = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, admin_user_ids=[42]),
        tg_cfg=TelegramConfig(api_id=1, api_hash="x", channel_id=-100123),
        parser_cfg=ParserConfig(),
        repo=repo,
        dlsite_client=dlsite_client,
    )

    class FakeCb:
        def __init__(self, data: bytes) -> None:
            self.data = data
            self.answers: list[str] = []

        async def answer(self, msg: str = "", *, alert: bool = False) -> None:
            self.answers.append(msg)

    # 1. Single unassigned non-RJ draft shows quick [设为声优: ...] buttons
    draft = CuratorDraft(
        user_id=42,
        raw_title="新人实写录播",
        raw_tags=["新声优A", "掏耳", "舔耳"],
    )
    service._drafts[42] = draft
    rows = _build_preview_buttons(draft, styled=False)
    flat = [btn for row in rows for btn in row]
    va_btns = [b for b in flat if getattr(b, "text", "").startswith("设为声优:")]
    assert len(va_btns) == 3

    cb1 = FakeCb(b"curator:set_va_tag:0")
    await service._handle_callback(cb1, 42)  # type: ignore[arg-type]
    assert draft.vas == ["新声优A"]
    assert "已设为声优: #新声优A" in cb1.answers
    rows_after = _build_preview_buttons(draft, styled=False)
    assert not any(getattr(b, "text", "").startswith("设为声优:") for row in rows_after for b in row)

    # 2. Batch queue with unassigned ('未分组') multi-tag items shows quick [设为声优: ...] buttons
    q = ArchiveBatchQueue(
        user_id=42,
        items=[
            ArchiveBatchItem(
                msg_id=1,
                doc_id=10,
                media_kind="audio",
                file_title="track1.mp3",
                display_title="未分组录播1",
                va_name="未分组",
                tags=["新声优B", "杂谈"],
                raw_media=None,
            ),
            ArchiveBatchItem(
                msg_id=2,
                doc_id=11,
                media_kind="audio",
                file_title="track2.mp3",
                display_title="未分组录播2",
                va_name="未分组",
                tags=["新声优B", "掏耳"],
                raw_media=None,
            ),
        ],
    )
    service._archive_batches[42] = q
    batch_rows = _build_batch_buttons(q, styled=False)
    batch_va_btns = [b for row in batch_rows for b in row if getattr(b, "text", "").startswith("设为声优:")]
    assert len(batch_va_btns) == 3
    cb2 = FakeCb(b"curator:batch_va:0:0")
    await service._handle_callback(cb2, 42)  # type: ignore[arg-type]
    assert all(it.va_name == "新声优B" for it in q.items)
    assert "已设为声优: #新声优B" in cb2.answers
    batch_rows_after = _build_batch_buttons(q, styled=False)
    assert not any(getattr(b, "text", "").startswith("设为声优:") for row in batch_rows_after for b in row)

    await dlsite_client.close()
    await repo.close()


@pytest.mark.asyncio
async def test_pure_audio_album_option_a_flat_and_subfolder_toggles(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from telethon.tl.types import (
        Document,
        DocumentAttributeAudio,
        DocumentAttributeFilename,
        DocumentAttributeVideo,
        MessageMediaDocument,
        MessageMediaPhoto,
        Photo,
    )

    repo = DatabaseRepository(tmp_path / "option_a_flat.db")
    await repo.init()
    dlsite_client = DLsiteMetadataClient(MetadataConfig())
    service = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, admin_user_ids=[42], send_delay_sec=0.1),
        tg_cfg=TelegramConfig(api_id=1, api_hash="x", channel_id=-100123),
        parser_cfg=ParserConfig(),
        repo=repo,
        dlsite_client=dlsite_client,
    )

    class FakeClient:
        async def send_message(self, entity, text, **kwargs):
            return SimpleNamespace(id=999)

        async def edit_message(self, entity, msg_id, **kwargs):
            return SimpleNamespace(id=msg_id)

        async def delete_messages(self, entity, ids):
            pass

    service._client = FakeClient()  # type: ignore[assignment]

    class FakeEvent(SimpleNamespace):
        async def reply(self, *args, **kwargs):
            return SimpleNamespace(id=998)

        async def answer(self, msg: str = "", *, alert: bool = False):
            pass

    def _audio_evt(msg_id: int, doc_id: int, fname: str, text: str = "", grouped_id: int | None = None, fwd: bool = True):
        doc = Document(
            id=doc_id,
            access_hash=doc_id * 10,
            file_reference=b"ref",
            date=datetime.now(timezone.utc),
            mime_type="audio/mpeg",
            size=1024,
            dc_id=4,
            thumbs=[],
            attributes=[
                DocumentAttributeFilename(file_name=fname),
                DocumentAttributeAudio(duration=300, voice=False),
            ],
        )
        return FakeEvent(
            message=SimpleNamespace(
                id=msg_id,
                grouped_id=grouped_id,
                raw_text=text,
                message=text,
                fwd_from=object() if fwd else None,
                media=MessageMediaDocument(document=doc),
            )
        )

    def _photo_evt(msg_id: int, pid: int, text: str, grouped_id: int):
        p = Photo(id=pid, access_hash=pid * 2, file_reference=b"ph", date=datetime.now(timezone.utc), sizes=[], dc_id=4)
        return FakeEvent(
            message=SimpleNamespace(
                id=msg_id,
                grouped_id=grouped_id,
                raw_text=text,
                message=text,
                fwd_from=object(),
                media=MessageMediaPhoto(photo=p),
            )
        )

    def _video_evt(msg_id: int, doc_id: int, fname: str, grouped_id: int):
        doc = Document(
            id=doc_id,
            access_hash=doc_id * 10,
            file_reference=b"vid",
            date=datetime.now(timezone.utc),
            mime_type="video/mp4",
            size=2048,
            dc_id=4,
            thumbs=[],
            attributes=[
                DocumentAttributeFilename(file_name=fname),
                DocumentAttributeVideo(duration=120, w=1280, h=720),
            ],
        )
        return FakeEvent(
            message=SimpleNamespace(
                id=msg_id,
                grouped_id=grouped_id,
                raw_text="",
                message="",
                fwd_from=object(),
                media=MessageMediaDocument(document=doc),
            )
        )

    try:
        # 1. Pure multi-audio album (same grouped_id, no caption on track 1, VA caption on track 3)
        #    -> Option A must split flat into 3 independent items, share VA across all 3, and NOT auto-fold!
        await service._handle_private_message(_audio_evt(1, 101, "杂谈_01.mp3", "", grouped_id=777), 42)
        await service._handle_private_message(_audio_evt(2, 102, "杂谈_02.mp3", "", grouped_id=777), 42)
        await service._handle_private_message(_audio_evt(3, 103, "杂谈_03.mp3", "声优 #利香\n#杂谈", grouped_id=777), 42)
        assert 42 in service._archive_batches
        q = service._archive_batches[42]
        assert len(q.items) == 3
        assert q.merge_as_single_work is False
        assert q.has_bundled_items() is False
        assert all(it.va_name == "利香" for it in q.items)
        assert "同声优纯音频（无图）将按每 10 首打包为 1 组相册发往频道" in render_batch_preview_html(q)

        # Toggle to merged subfolder + rename subfolder + split back flat
        await service._handle_callback(FakeEvent(data=b"curator:batch_merge"), 42)
        assert q.merge_as_single_work is True
        await service._handle_callback(FakeEvent(data=b"curator:batch_rename"), 42)
        assert q.awaiting_title is True
        await service._handle_private_message(
            FakeEvent(message=SimpleNamespace(id=4, grouped_id=None, raw_text="利香杂谈合集", message="利香杂谈合集", fwd_from=None, media=None)),
            42,
        )
        assert q.awaiting_title is False
        assert q.resolved_merged_title() == "利香杂谈合集"
        assert "合并发往频道" in render_batch_preview_html(q)
        await service._handle_callback(FakeEvent(data=b"curator:batch_split"), 42)
        assert q.merge_as_single_work is False

        # 2. [1 Photo + 2 Videos] stays grouped in non-RJ draft with streamlined buttons (no DLsite/split clutter)
        service._archive_batches.pop(42, None)
        service._drafts.pop(42, None)
        await service._handle_private_message(_photo_evt(10, 201, "实写企划\n声优 #猫羽かりん", grouped_id=888), 42)
        await service._handle_private_message(_video_evt(11, 202, "seg1.mp4", grouped_id=888), 42)
        await service._handle_private_message(_video_evt(12, 203, "seg2.mp4", grouped_id=888), 42)
        assert 42 in service._drafts
        d = service._drafts[42]
        assert len(d.tracks) == 2
        draft_btns = [getattr(b, "text", "") for row in _build_preview_buttons(d, styled=False) for b in row]
        assert "重查 DLsite" not in draft_btns
        assert "拆为平铺单曲(不建文件夹)" not in draft_btns

        # 3. [1 Photo + 2 Pure Audios] non-RJ draft still offers "拆为平铺单曲(不建文件夹)" -> splits cleanly
        service._drafts.pop(42, None)
        await service._handle_private_message(_photo_evt(20, 202, "杂谈双轨\n声优 #猫羽かりん", grouped_id=889), 42)
        await service._handle_private_message(_audio_evt(21, 301, "track1.mp3", grouped_id=889), 42)
        await service._handle_private_message(_audio_evt(22, 302, "track2.mp3", grouped_id=889), 42)
        d_aud = service._drafts[42]
        aud_btns = [getattr(b, "text", "") for row in _build_preview_buttons(d_aud, styled=False) for b in row]
        assert "拆为平铺单曲(不建文件夹)" in aud_btns

        await service._handle_callback(FakeEvent(data=b"curator:draft_unpack"), 42)
        assert 42 not in service._drafts
        assert 42 in service._archive_batches
        vq = service._archive_batches[42]
        assert len(vq.items) == 2
        assert vq.has_bundled_items() is False
        assert all(len(it.photos) == 1 and it.media_items_count() == 1 for it in vq.items)
        assert all(it.va_name == "猫羽かりん" for it in vq.items)
        batch_btns = [getattr(b, "text", "") for row in _build_batch_buttons(vq, styled=False) for b in row]
        assert "条目微调 (2)" in batch_btns
        assert "转完整草稿" not in batch_btns
        assert "置底刷新" not in batch_btns
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_archive_batch_manual_and_auto_controls(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from telethon.tl.types import (
        Document,
        DocumentAttributeAudio,
        DocumentAttributeFilename,
        MessageMediaDocument,
    )
    from koerelay.db.repository import DatabaseRepository
    from koerelay.metadata.dlsite import DLsiteMetadataClient
    from koerelay.telegram.curator_bot import CuratorBotService

    repo = DatabaseRepository(tmp_path / "curator_controls.db")
    await repo.init()
    dlsite_client = DLsiteMetadataClient(MetadataConfig(dlsite_enabled=False))

    async def _no_net_fetch(rj_code: str):
        return "not_found", None

    dlsite_client.fetch_work = _no_net_fetch  # type: ignore[method-assign]
    sent_files: list[str] = []

    class FakeEvent:
        def __init__(self, *, message=None, data: bytes = b"") -> None:
            self.message = message
            self.data = data
            self.answers: list[str] = []
            self.replies: list[str] = []

        async def answer(self, msg: str = "", *, alert: bool = False) -> None:
            self.answers.append(msg)

        async def reply(self, text: str, **kwargs) -> SimpleNamespace:
            self.replies.append(text)
            return SimpleNamespace(id=900)

        async def edit(self, text: str = "", **kwargs) -> None:
            return None

    class FakeClient:
        async def send_file(self, entity, file=None, caption="", **kwargs):
            sent_files.append(caption)
            return SimpleNamespace(id=701)

        async def send_message(self, entity, text, **kwargs):
            return SimpleNamespace(id=702)

        async def delete_messages(self, entity, ids):
            return None

    service = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, admin_user_ids=[42]),
        tg_cfg=TelegramConfig(api_id=1, api_hash="x", channel_id=-100123),
        parser_cfg=ParserConfig(),
        repo=repo,
        dlsite_client=dlsite_client,
    )
    service._client = FakeClient()  # type: ignore[assignment]
    service._channel_entity = -100123

    def _music_evt(msg_id: int, doc_id: int, fname: str, text: str, performer: str = ""):
        doc = Document(
            id=doc_id,
            access_hash=doc_id * 10,
            file_reference=b"aud",
            date=datetime.now(timezone.utc),
            mime_type="audio/flac",
            size=4096,
            dc_id=4,
            thumbs=[],
            attributes=[
                DocumentAttributeFilename(file_name=fname),
                DocumentAttributeAudio(duration=210, voice=False, performer=performer),
            ],
        )
        return FakeEvent(
            message=SimpleNamespace(
                id=msg_id,
                grouped_id=None,
                raw_text=text,
                message=text,
                fwd_from=object(),
                media=MessageMediaDocument(document=doc),
            )
        )

    try:
        # 1. Track with 'Title - Artist' & #网易云音乐 #flac omits platform/format noise and suggests Artist + manual controls.
        await service._handle_private_message(
            _music_evt(1, 1001, "うめき - ヨルシカ.flac", "歌曲：うめき - ヨルシカ\n#网易云音乐 #flac"),
            42,
        )
        assert 42 in service._archive_batches
        q = service._archive_batches[42]
        assert q.items[0].va_name == "未分组"
        assert "ヨルシカ" in q.items[0].suggested_vas

        btns = [getattr(b, "text", "") for row in _build_batch_buttons(q, styled=False) for b in row]
        assert "设为声优: ヨルシカ" in btns
        assert "设为声优: flac" not in btns
        assert "设为声优: 网易云音乐" not in btns
        assert {"改标题", "设社团", "声优管理", "标签管理"}.issubset(set(btns))
        assert "设番号" not in btns
        assert "转完整草稿" not in btns

        # Select suggested VA, set circle, add manual tags, rename title via commands/prompts
        await service._handle_callback(FakeEvent(data=b"curator:batch_pick_va:0:0"), 42)
        assert q.items[0].va_name == "ヨルシカ"
        await service._handle_command(FakeEvent(), 42, "/set_circle 独立音乐社")
        await service._handle_command(FakeEvent(), 42, "/add_tags 流行 日系")
        await service._handle_callback(FakeEvent(data=b"curator:batch_ask:title"), 42)
        assert q.awaiting_input == "title"
        await service._handle_private_message(
            FakeEvent(message=SimpleNamespace(id=2, grouped_id=None, raw_text="うめき（精选）", message="うめき（精选）", fwd_from=None, media=None)),
            42,
        )
        assert q.items[0].display_title == "うめき（精选）"

        # Verify VA/Tag subviews render & build clean buttons
        await service._handle_callback(FakeEvent(data=b"curator:batch_view:tags"), 42)
        assert "归档标签管理" in render_batch_preview_html(q)
        await service._handle_callback(FakeEvent(data=b"curator:batch_view:vas"), 42)
        assert "归档声优管理" in render_batch_preview_html(q)

        await service._run_batch_publish_flow(FakeEvent(), 42, q, from_callback=False)
        assert len(sent_files) == 1
        cap = sent_files[0]
        assert "<b>うめき（精选）</b>" in cap
        assert "社团：#独立音乐社" in cap
        assert "声优：#ヨルシカ" in cap
        assert "[#流行 #日系]" in cap
        assert "flac" not in cap and "网易云音乐" not in cap

        # 2. Audio with DocumentAttributeAudio.performer auto-assigns VA and supports /set_rj conversion to Draft
        await service._handle_private_message(
            _music_evt(10, 1002, "haru.flac", "歌曲：春泥棒", performer="ヨルシカ"),
            42,
        )
        assert 42 in service._archive_batches
        q2 = service._archive_batches[42]
        assert q2.items[0].va_name == "ヨルシカ"

        await service._handle_command(FakeEvent(), 42, "/set_rj RJ01225916")
        assert 42 not in service._archive_batches
        assert 42 in service._drafts
        assert service._drafts[42].rj_code == "RJ01225916"
        assert service._drafts[42].vas == ["ヨルシカ"]
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_single_photo_video_merge_rj_media_seal_and_exact_va_cross_removal(tmp_path: Path) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from telethon.tl.types import (
        Document,
        DocumentAttributeFilename,
        DocumentAttributeVideo,
        MessageMediaDocument,
        MessageMediaPhoto,
        Photo,
        PhotoSize,
    )

    repo = DatabaseRepository(tmp_path / "curator_ux_v2.db")
    await repo.init()
    grouper = ChannelWorkGrouper(repo, ParserConfig(), channel_alias_tag="TG精选")
    dlsite_client = DLsiteMetadataClient(MetadataConfig(), transport=httpx.MockTransport(lambda r: httpx.Response(404)))

    sent_files: list[tuple[object, object]] = []
    sent_texts: list[str] = []

    class FakeEvent:
        def __init__(self, message=None, data: bytes = b""):
            self.message = message
            self.data = data

        async def reply(self, text: str = "", **kwargs):
            return SimpleNamespace(id=901)

        async def answer(self, text: str = "", **kwargs):
            return None

        async def edit(self, text: str = "", **kwargs):
            return None

    class FakeClient:
        async def send_file(self, entity, file=None, caption="", **kwargs):
            sent_files.append((file, caption))
            return SimpleNamespace(id=902)

        async def send_message(self, entity, text, **kwargs):
            sent_texts.append(text)
            return SimpleNamespace(id=903)

        async def delete_messages(self, entity, ids):
            return None

    service = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, admin_user_ids=[42], send_delay_sec=0.1),
        tg_cfg=TelegramConfig(api_id=1, api_hash="x", channel_id=-100123),
        parser_cfg=ParserConfig(),
        repo=repo,
        dlsite_client=dlsite_client,
    )
    service._client = FakeClient()  # type: ignore[assignment]
    service._channel_entity = -100123

    def _photo_evt(msg_id: int, pid: int, text: str, grouped_id: int | None = None):
        photo = Photo(
            id=pid,
            access_hash=pid * 10,
            file_reference=b"p",
            date=datetime.now(timezone.utc),
            sizes=[PhotoSize(type="y", w=640, h=480, size=1024)],
            dc_id=4,
        )
        return FakeEvent(
            message=SimpleNamespace(
                id=msg_id, grouped_id=grouped_id, raw_text=text, message=text, fwd_from=object(), media=MessageMediaPhoto(photo=photo)
            )
        )

    def _video_evt(msg_id: int, did: int, fname: str, text: str = "", grouped_id: int | None = None):
        doc = Document(
            id=did,
            access_hash=did * 10,
            file_reference=b"v",
            date=datetime.now(timezone.utc),
            mime_type="video/mp4",
            size=4096,
            dc_id=4,
            thumbs=[],
            attributes=[DocumentAttributeFilename(file_name=fname), DocumentAttributeVideo(duration=600, w=1280, h=720)],
        )
        return FakeEvent(
            message=SimpleNamespace(
                id=msg_id, grouped_id=grouped_id, raw_text=text, message=text, fwd_from=object(), media=MessageMediaDocument(document=doc)
            )
        )

    try:
        # 1. Single non-RJ photo+video draft publishes as ONE combined MediaGroup with NO trailing #结束
        await service._handle_private_message(_photo_evt(1, 501, "单部视频标题\n声优：#CreatorBeta", grouped_id=8801), 42)
        await service._handle_private_message(_video_evt(2, 601, "261106.mp4", "", grouped_id=8801), 42)
        assert 42 in service._drafts
        await service._execute_publish_from_command(FakeEvent(), 42, service._drafts[42])
        assert len(sent_files) == 1
        assert isinstance(sent_files[0][0], list) and len(sent_files[0][0]) == 2
        assert "<b>单部视频标题</b>" in sent_files[0][1][0]
        assert "声优：#CreatorBeta" in sent_files[0][1][0]
        assert sent_texts == []

        # 2. Clicking '×' on VA names containing spaces removes exact VA without regex-split failure,
        #    and va_set replaces all messy VAs across batch items at once.
        await service._handle_private_message(_photo_evt(10, 502, "作品一\n声优：#Flora_圆圆", grouped_id=8802), 42)
        await service._handle_private_message(_video_evt(11, 602, "v1.mp4", "", grouped_id=8802), 42)
        await service._handle_private_message(_photo_evt(12, 503, "作品二\n声优：#M.I.K #KU100", grouped_id=8803), 42)
        await service._handle_private_message(_video_evt(13, 603, "v2.mp4", "", grouped_id=8803), 42)
        assert 42 in service._archive_batches
        bq = service._archive_batches[42]
        await service._handle_callback(FakeEvent(data=b"curator:batch_view:vas"), 42)
        assert "Flora 圆圆" in bq.resolved_merged_vas()
        # Click × on first VA ("Flora 圆圆" has a space!)
        await service._handle_callback(FakeEvent(data=b"curator:batch_rm_va:0"), 42)
        assert "Flora 圆圆" not in bq.resolved_merged_vas()
        assert "flora 圆圆" in bq.excluded_vas

        # Set single VA via va_set replaces remaining noisy VAs across the whole batch
        await service._handle_callback(FakeEvent(data=b"curator:batch_ask:va_set"), 42)
        await service._handle_private_message(
            FakeEvent(message=SimpleNamespace(id=14, grouped_id=None, raw_text="CreatorBeta", message="CreatorBeta", fwd_from=None, media=None)),
            42,
        )
        assert bq.resolved_merged_vas() == ["CreatorBeta"]

        # 3. Grouper auto-seals RJ work when final audio track carries #RJ... seal caption directly
        from koerelay.parser.grouper import parse_message_record
        from koerelay.parser.models import MediaDescriptor

        w_rj = await grouper.ingest_message(
            parse_message_record(
                chat_id=-100123,
                msg_id=300,
                grouped_id=None,
                date_ts=1700001000,
                edit_date_ts=None,
                text="作品标题\n编号：#RJ01888999",
                media=MediaDescriptor(
                    media_kind="image", title="cover.jpg", ext="jpg", mime_type="image/jpeg", size=100, duration=0.0,
                    tg_type="photo", doc_id=700, access_hash=7000, dc_id=4, file_reference_b64="cA==",
                ),
                parser_cfg=ParserConfig(),
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=-100123,
                msg_id=301,
                grouped_id=None,
                date_ts=1700001001,
                edit_date_ts=None,
                text="#RJ01888999",
                media=MediaDescriptor(
                    media_kind="audio", title="01_main.mp3", ext="mp3", mime_type="audio/mpeg", size=200, duration=60.0,
                    tg_type="document", doc_id=701, access_hash=7010, dc_id=4, file_reference_b64="YQ==",
                ),
                parser_cfg=ParserConfig(),
            )
        )
        assert w_rj is not None
        row_rj = await repo.get_work(w_rj)
        assert row_rj is not None
        assert await repo.get_open_work_id(-100123) is None
        tracks_rj = await repo.get_tracks(w_rj)
        assert len(tracks_rj) == 2
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_scheme_a_pure_audio_album_and_known_va_suggestions(tmp_path) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import httpx
    from telethon.tl.types import (
        Document,
        DocumentAttributeAudio,
        DocumentAttributeFilename,
        DocumentAttributeVideo,
        MessageMediaDocument,
        MessageMediaPhoto,
        Photo,
        PhotoSize,
    )

    repo = DatabaseRepository(tmp_path / "scheme_a.db")
    await repo.init()
    # Seed non-RJ work ("声优A") and RJ work ("一之瀬りと") so _get_known_vas prioritizes non-RJ VA first
    await repo.save_work_bundle(
        existing_work_id=None,
        chat_id=-100123,
        anchor_msg_id=10,
        state="sealed",
        rj_code=None,
        source_id="TG-10",
        title="旧非RJ归档",
        raw_text="旧非RJ归档\n声优：#声优A",
        circle_name="",
        age="ALL",
        nsfw=0,
        release_date="",
        has_subtitle=False,
        duration=120,
        cover_msg_id=None,
        cover_kind=None,
        created_at=1700000010,
        tag_names=[],
        va_names=["声优A"],
        tracks=[
            {
                "chat_id": -100123,
                "msg_id": 11,
                "media_kind": "audio",
                "title": "seed_nonrj.mp3",
                "ext": "mp3",
                "mime_type": "audio/mpeg",
                "size": 100,
                "duration": 120.0,
                "doc_id": 9101,
                "access_hash": 9101,
                "dc_id": 4,
                "file_reference": b"r",
            }
        ],
        attached_msg_ids=[],
    )
    await repo.save_work_bundle(
        existing_work_id=None,
        chat_id=-100123,
        anchor_msg_id=20,
        state="sealed",
        rj_code="RJ01999111",
        source_id="RJ01999111",
        title="旧RJ作品",
        raw_text="旧RJ作品\n编号：#RJ01999111\n声优：#一之瀬りと",
        circle_name="テスト社",
        age="R18",
        nsfw=1,
        release_date="",
        has_subtitle=False,
        duration=120,
        cover_msg_id=None,
        cover_kind=None,
        created_at=1700000011,
        tag_names=["治愈"],
        va_names=["一之瀬りと"],
        tracks=[
            {
                "chat_id": -100123,
                "msg_id": 21,
                "media_kind": "audio",
                "title": "seed_rj.mp3",
                "ext": "mp3",
                "mime_type": "audio/mpeg",
                "size": 100,
                "duration": 120.0,
                "doc_id": 9201,
                "access_hash": 9201,
                "dc_id": 4,
                "file_reference": b"r",
            }
        ],
        attached_msg_ids=[],
    )

    dlsite_client = DLsiteMetadataClient(MetadataConfig(), transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    sent_files: list[tuple[object, object]] = []
    sent_texts: list[str] = []

    class FakeEvent:
        def __init__(self, message=None, data: bytes = b""):
            self.message = message
            self.data = data

        async def reply(self, text: str = "", **kwargs):
            return SimpleNamespace(id=901)

        async def answer(self, text: str = "", **kwargs):
            return None

        async def edit(self, text: str = "", **kwargs):
            return None

    class FakeClient:
        async def send_file(self, entity, file=None, caption="", **kwargs):
            sent_files.append((file, caption))
            return SimpleNamespace(id=len(sent_files) + 1000)

        async def send_message(self, entity, text, **kwargs):
            sent_texts.append(text)
            return SimpleNamespace(id=len(sent_texts) + 2000)

        async def delete_messages(self, entity, ids):
            return None

    service = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, admin_user_ids=[42], send_delay_sec=0.1),
        tg_cfg=TelegramConfig(api_id=1, api_hash="x", channel_id=-100123),
        parser_cfg=ParserConfig(cleanup_regexes=[r"^示例频道\s*[-–—]\s*"]),
        repo=repo,
        dlsite_client=dlsite_client,
    )
    service._client = FakeClient()  # type: ignore[assignment]
    service._channel_entity = -100123

    def _audio_evt(msg_id: int, did: int, fname: str, text: str = "", grouped_id: int | None = None):
        doc = Document(
            id=did,
            access_hash=did * 10,
            file_reference=b"a",
            date=datetime.now(timezone.utc),
            mime_type="audio/mpeg",
            size=2048,
            dc_id=4,
            thumbs=[],
            attributes=[DocumentAttributeFilename(file_name=fname), DocumentAttributeAudio(duration=600, title=fname)],
        )
        return FakeEvent(
            message=SimpleNamespace(
                id=msg_id, grouped_id=grouped_id, raw_text=text, message=text, fwd_from=object(), media=MessageMediaDocument(document=doc)
            )
        )

    def _photo_evt(msg_id: int, pid: int, text: str, grouped_id: int | None = None):
        photo = Photo(
            id=pid,
            access_hash=pid * 10,
            file_reference=b"p",
            date=datetime.now(timezone.utc),
            sizes=[PhotoSize(type="y", w=640, h=480, size=1024)],
            dc_id=4,
        )
        return FakeEvent(
            message=SimpleNamespace(
                id=msg_id, grouped_id=grouped_id, raw_text=text, message=text, fwd_from=object(), media=MessageMediaPhoto(photo=photo)
            )
        )

    def _video_evt(msg_id: int, did: int, fname: str, text: str = "", grouped_id: int | None = None):
        doc = Document(
            id=did,
            access_hash=did * 10,
            file_reference=b"v",
            date=datetime.now(timezone.utc),
            mime_type="video/mp4",
            size=4096,
            dc_id=4,
            thumbs=[],
            attributes=[DocumentAttributeFilename(file_name=fname), DocumentAttributeVideo(duration=600, w=1280, h=720)],
        )
        return FakeEvent(
            message=SimpleNamespace(
                id=msg_id, grouped_id=grouped_id, raw_text=text, message=text, fwd_from=object(), media=MessageMediaDocument(document=doc)
            )
        )

    try:
        # 1. Known VAs prioritize non-RJ archive VAs first
        known = await service._get_known_vas()
        assert known[0] == "声优A"
        assert "一之瀬りと" in known

        # 2. Scheme A: 9 pure audios in one album with trailing summary "#声优A 136 结束 感谢分享"
        for i in range(1, 9):
            await service._handle_private_message(
                _audio_evt(100 + i, 500 + i, f"示例频道 - 声优A 音轨{i:02d}.mp3", "", grouped_id=9901),
                42,
            )
        await service._handle_private_message(
            _audio_evt(109, 509, "示例频道 - 声优A 夜间音轨45.mp3", "#声优A 136 结束 感谢分享", grouped_id=9901),
            42,
        )
        bq = service._archive_batches[42]
        assert len(bq.items) == 9
        assert all(it.va_name == "声优A" for it in bq.items)
        # Track 9 keeps real filename title instead of "136 结束 感谢分享"
        assert bq.items[8].display_title == "声优A 夜间音轨45"
        await service._run_batch_publish_flow(FakeEvent(), 42, bq, from_callback=False)
        # Packed into ONE 9-item MediaGroup with caption <b>声优A</b> + 声优：#声优A at the VERY BOTTOM
        assert len(sent_files) == 1
        files_batch, cap_batch = sent_files[0]
        assert isinstance(files_batch, list) and len(files_batch) == 9
        assert all(c == "" for c in cap_batch[:-1])
        assert cap_batch[-1] == "<b>声优A</b>\n\n声优：#声优A"
        assert sent_texts == []

        # 3. Toggle pack_same_va_audios OFF -> sends 2 pure audios individually
        sent_files.clear()
        await service._handle_private_message(_audio_evt(201, 601, "示例频道 - 声优A 第一首.mp3", "#声优A", grouped_id=9902), 42)
        await service._handle_private_message(_audio_evt(202, 602, "示例频道 - 声优A 第二首.mp3", "#声优A", grouped_id=9902), 42)
        await service._handle_callback(FakeEvent(data=b"curator:batch_toggle_audio_pack"), 42)
        assert service._archive_batches[42].pack_same_va_audios is False
        await service._run_batch_publish_flow(FakeEvent(), 42, service._archive_batches[42], from_callback=False)
        assert len(sent_files) == 2
        assert "<b>声优A 第一首</b>" in str(sent_files[0][1])
        assert "<b>声优A 第二首</b>" in str(sent_files[1][1])

        # 4. Known VA quick buttons in ArchiveBatchQueue main & item_edit
        await service._handle_private_message(_audio_evt(301, 701, "未知曲目A.mp3", "", grouped_id=None), 42)
        await service._handle_private_message(_audio_evt(302, 702, "未知曲目B.mp3", "", grouped_id=None), 42)
        bq2 = service._archive_batches[42]
        await service._refresh_batch_preview_message(42, bq2)
        assert "声优A" in bq2._quick_va_cache
        q_idx = bq2._quick_va_cache.index("声优A")
        await service._handle_callback(FakeEvent(data=f"curator:batch_quick_va:{q_idx}".encode("ascii")), 42)
        assert all(it.va_name == "声优A" for it in bq2.items)
        # item_edit quick VA pick can switch item 0 to "一之瀬りと"
        await service._handle_callback(FakeEvent(data=b"curator:batch_item:0"), 42)
        assert "一之瀬りと" in bq2._item_va_choice_cache
        ic_idx = bq2._item_va_choice_cache.index("一之瀬りと")
        await service._handle_callback(FakeEvent(data=f"curator:batch_item_pick_va:0:{ic_idx}".encode("ascii")), 42)
        assert bq2.items[0].va_name == "一之瀬りと"
        await service._handle_callback(FakeEvent(data=b"curator:batch_clear"), 42)

        # 5. CuratorDraft non-RJ: known VA button + [1 photo + 1 audio + 1 video] safe split
        sent_files.clear()
        await service._handle_private_message(_photo_evt(401, 801, "非RJ混排作品"), 42)
        await service._handle_private_message(_audio_evt(402, 802, "01_audio.mp3", ""), 42)
        await service._handle_private_message(_video_evt(403, 803, "02_video.mp4", ""), 42)
        draft = service._drafts[42]
        await service._refresh_preview_message(42, draft)
        assert "声优A" in draft.va_choice_cache
        d_idx = draft.va_choice_cache.index("声优A")
        await service._handle_callback(FakeEvent(data=f"curator:draft_pick_va:{d_idx}".encode("ascii")), 42)
        assert "声优A" in draft.vas
        sent_files.clear()
        await service._execute_publish_from_command(FakeEvent(), 42, draft)
        # Telegram disallows mixing audio+video inside photo album -> cover first, then audio, then video
        assert len(sent_files) == 3
        assert "<b>非RJ混排作品</b>" in str(sent_files[0][1])
        assert "声优：#声优A" in str(sent_files[0][1])
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_batch_dedup_va_aliases_and_backup(tmp_path) -> None:
    from datetime import datetime, timezone
    import json
    import sqlite3
    from types import SimpleNamespace
    import zipfile
    import httpx
    from telethon.tl.types import (
        Document,
        DocumentAttributeAudio,
        DocumentAttributeFilename,
        MessageMediaDocument,
    )
    from koerelay.config import AppConfig, ServerConfig, UserAccountConfig

    repo = DatabaseRepository(tmp_path / "batch_dedup.db")
    await repo.init()
    await repo.upsert_va_alias("别名A", "声优A")
    await repo.save_work_bundle(
        existing_work_id=None,
        chat_id=-100123,
        anchor_msg_id=10,
        state="sealed",
        rj_code=None,
        source_id="TG-10",
        title="声优A 音轨01",
        raw_text="声优A 音轨01\n声优：#声优A",
        circle_name="",
        age="adult",
        nsfw=1,
        release_date="2026-12-17",
        has_subtitle=False,
        duration=300,
        cover_msg_id=None,
        cover_kind=None,
        created_at=1700000010,
        tag_names=[],
        va_names=["声优A"],
        tracks=[
            {
                "chat_id": -100123,
                "msg_id": 11,
                "media_kind": "audio",
                "title": "声优A 音轨01.mp3",
                "ext": "mp3",
                "mime_type": "audio/mpeg",
                "size": 2048,
                "duration": 300.0,
                "doc_id": 5001,
                "access_hash": 5001,
                "dc_id": 4,
                "file_reference": b"r",
            }
        ],
        attached_msg_ids=[],
    )

    dlsite_client = DLsiteMetadataClient(MetadataConfig(), transport=httpx.MockTransport(lambda r: httpx.Response(404)))
    sent_zip_blobs: list[tuple[str, bytes]] = []

    class FakeEvent:
        def __init__(self, message=None, data: bytes = b""):
            self.message = message
            self.data = data

        async def reply(self, text: str = "", **kwargs):
            return SimpleNamespace(id=901, delete=lambda: None, edit=lambda t: None)

        async def answer(self, text: str = "", **kwargs):
            return None

        async def edit(self, text: str = "", **kwargs):
            return None

    class FakeClient:
        async def send_file(self, entity, file=None, caption="", **kwargs):
            if isinstance(file, str) and file.endswith(".zip"):
                from pathlib import Path
                sent_zip_blobs.append((caption, Path(file).read_bytes()))
            return SimpleNamespace(id=999)

        async def send_message(self, entity, text, **kwargs):
            return SimpleNamespace(id=998)

        async def delete_messages(self, entity, ids):
            return None

    app_cfg = AppConfig(
        server=ServerConfig(jwt_secret="super_secret_jwt_val"),
        users=[UserAccountConfig(username="demo_admin", password="plain_password", group="administrator")],
        telegram=TelegramConfig(api_id=1, api_hash="secret_hash", bot_tokens=["111:TOKEN_ONE"], channel_id=-100123),
        curator=CuratorConfig(enabled=True, bot_token="222:CURATOR_TOKEN", admin_user_ids=[42], send_delay_sec=0.1),
    )
    service = CuratorBotService(
        curator_cfg=app_cfg.curator,
        tg_cfg=app_cfg.telegram,
        parser_cfg=ParserConfig(cleanup_regexes=[r"^示例频道\s*[-–—]\s*"]),
        repo=repo,
        dlsite_client=dlsite_client,
        app_config=app_cfg,
    )
    service._client = FakeClient()  # type: ignore[assignment]
    service._channel_entity = -100123

    def _audio_evt(msg_id: int, did: int, fname: str, text: str = "", grouped_id: int | None = None):
        doc = Document(
            id=did,
            access_hash=did * 10,
            file_reference=b"a",
            date=datetime.now(timezone.utc),
            mime_type="audio/mpeg",
            size=2048,
            dc_id=4,
            thumbs=[],
            attributes=[DocumentAttributeFilename(file_name=fname), DocumentAttributeAudio(duration=300, title=fname)],
        )
        return FakeEvent(
            message=SimpleNamespace(
                id=msg_id, grouped_id=grouped_id, raw_text=text, message=text, fwd_from=object(), media=MessageMediaDocument(document=doc)
            )
        )

    try:
        # 1. Alias mapping + Batch dedup flags exact doc_id=5001 as duplicate and keeps doc_id=5002
        await service._handle_private_message(
            _audio_evt(101, 5001, "示例频道 - 别名A 音轨01.mp3", "#别名A", grouped_id=8801),
            42,
        )
        await service._handle_private_message(
            _audio_evt(102, 5002, "示例频道 - 别名A 全新音轨02.mp3", "#别名A", grouped_id=8801),
            42,
        )
        bq = service._archive_batches[42]
        await service._refresh_batch_preview_message(42, bq)
        assert all(it.va_name == "声优A" for it in bq.items)
        assert bq.duplicate_items_count() == 1
        assert bq.items[0].duplicate_work_id is not None
        assert bq.items[1].duplicate_work_id is None
        assert "疑似重复 1" in render_batch_preview_html(bq)

        # 2. Click batch_drop_dups removes the duplicate item and keeps only the new one
        await service._handle_callback(FakeEvent(data=b"curator:batch_drop_dups"), 42)
        assert len(bq.items) == 1
        assert bq.items[0].doc_id == 5002
        assert bq.duplicate_items_count() == 0

        # 3. /backup produces valid hot-backup sqlite DB + redacted config zip
        await service._handle_command(FakeEvent(message=SimpleNamespace(id=200)), 42, "/backup")
        assert len(sent_zip_blobs) == 1
        cap, zip_bytes = sent_zip_blobs[0]
        assert "KoeRelay 数据库热备份" in cap
        import io as _io
        with zipfile.ZipFile(_io.BytesIO(zip_bytes), "r") as zf:
            names = set(zf.namelist())
            assert {"koerelay.db", "config.redacted.json"} <= names
            cfg_obj = json.loads(zf.read("config.redacted.json").decode("utf-8"))
            assert cfg_obj["server"]["jwt_secret"] == "***REDACTED***"
            assert cfg_obj["users"][0]["password"] == "***REDACTED***"
            assert cfg_obj["curator"]["bot_token"] == "***REDACTED***"
            assert cfg_obj["telegram"]["bot_tokens"] == ["***REDACTED_BOT_1***"]
            out_db = tmp_path / "restored.db"
            out_db.write_bytes(zf.read("koerelay.db"))
            conn = sqlite3.connect(str(out_db))
            cnt = conn.execute("SELECT COUNT(*) FROM works").fetchone()[0]
            alias_cnt = conn.execute("SELECT COUNT(*) FROM va_aliases").fetchone()[0]
            conn.close()
            assert cnt == 1 and alias_cnt == 1
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_non_rj_pure_video_album_attaches_caption_without_splitting(tmp_path) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import httpx
    from telethon.tl.types import (
        Document,
        DocumentAttributeFilename,
        DocumentAttributeVideo,
        MessageMediaDocument,
    )

    repo = DatabaseRepository(tmp_path / "pure_video_album.db")
    await repo.init()
    dlsite_client = DLsiteMetadataClient(MetadataConfig(), transport=httpx.MockTransport(lambda r: httpx.Response(404)))

    sent_albums: list[tuple[list, list[str]]] = []
    sent_texts: list[str] = []

    class FakeClient:
        async def send_file(self, entity, file=None, caption=None, **kwargs):
            files = list(file) if isinstance(file, list) else [file]
            caps = list(caption) if isinstance(caption, list) else [str(caption or "")]
            sent_albums.append((files, caps))
            return SimpleNamespace(id=700 + len(sent_albums))

        async def send_message(self, entity, text, **kwargs):
            sent_texts.append(text)
            return SimpleNamespace(id=800 + len(sent_texts))

        async def delete_messages(self, entity, ids):
            return None

    service = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, bot_token="222:CURATOR", admin_user_ids=[42], send_delay_sec=0.1),
        tg_cfg=TelegramConfig(api_id=1, api_hash="h", bot_tokens=["111:B"], channel_id=-100123),
        parser_cfg=ParserConfig(),
        repo=repo,
        dlsite_client=dlsite_client,
    )
    service._client = FakeClient()  # type: ignore[assignment]
    service._channel_entity = -100123

    def _video_draft(count: int) -> CuratorDraft:
        items = []
        for idx in range(1, count + 1):
            doc = Document(
                id=8000 + idx,
                access_hash=80000 + idx,
                file_reference=b"v",
                date=datetime.now(timezone.utc),
                mime_type="video/mp4",
                size=4096,
                dc_id=4,
                thumbs=[],
                attributes=[
                    DocumentAttributeFilename(file_name=f"clip_{idx}.mp4"),
                    DocumentAttributeVideo(duration=30, w=1280, h=720),
                ],
            )
            items.append(
                CuratorMediaItem(
                    msg_id=100 + idx,
                    doc_id=8000 + idx,
                    media_kind="video",
                    title=f"clip_{idx}.mp4",
                    ext="mp4",
                    size=4096,
                    raw_media=MessageMediaDocument(document=doc),
                )
            )
        return CuratorDraft(user_id=42, raw_title="CreatorAlpha", vas=["CreatorAlpha"], tracks=items)

    try:
        # 1. Draft with 10 pure videos & no photos sends ONE merged album with caption on item 0
        await service._publish_draft_to_channel(_video_draft(10))
        assert sent_texts == []
        assert len(sent_albums) == 1
        files, caps = sent_albums[0]
        assert len(files) == 10 and len(caps) == 10
        assert "<b>CreatorAlpha</b>" in caps[0] and "声优：#CreatorAlpha" in caps[0]
        assert all(c == "" for c in caps[1:])

        # 2. ArchiveBatchQueue with merge_as_single_work=True & 10 pure videos behaves identically
        sent_albums.clear()
        sent_texts.clear()
        draft = _video_draft(10)
        batch_items = [
            ArchiveBatchItem(
                msg_id=it.msg_id,
                doc_id=it.doc_id,
                media_kind="video",
                file_title=it.title,
                display_title=it.title,
                va_name="CreatorAlpha",
                tags=[],
                raw_media=it.raw_media,
            )
            for it in draft.tracks
        ]
        bq = ArchiveBatchQueue(user_id=42, items=batch_items, merge_as_single_work=True, custom_title="CreatorAlpha")
        await service._publish_archive_batch_to_channel(bq)
        assert sent_texts == []
        assert len(sent_albums) == 1
        assert len(sent_albums[0][0]) == 10
        assert "<b>CreatorAlpha</b>" in sent_albums[0][1][0]
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_explicit_dir_mode_flat_and_forced_subfolder_with_custom_name(tmp_path) -> None:
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import httpx
    from telethon.tl.types import (
        Document,
        DocumentAttributeFilename,
        DocumentAttributeVideo,
        MessageMediaDocument,
    )
    from koerelay.parser.grouper import ChannelWorkGrouper, parse_message_record
    from koerelay.parser.models import MediaDescriptor

    repo = DatabaseRepository(tmp_path / "dir_modes.db")
    await repo.init()
    dlsite_client = DLsiteMetadataClient(MetadataConfig(), transport=httpx.MockTransport(lambda r: httpx.Response(404)))

    next_msg_id = 500
    sent_albums: list[tuple[list[int], list[str]]] = []

    class FakeClient:
        async def send_file(self, entity, file=None, caption=None, **kwargs):
            nonlocal next_msg_id
            files = list(file) if isinstance(file, list) else [file]
            caps = list(caption) if isinstance(caption, list) else [str(caption or "")]
            msg_objs = []
            for _ in files:
                next_msg_id += 1
                msg_objs.append(SimpleNamespace(id=next_msg_id))
            sent_albums.append(([m.id for m in msg_objs], caps))
            return msg_objs if isinstance(file, list) else msg_objs[0]

        async def send_message(self, entity, text, **kwargs):
            nonlocal next_msg_id
            next_msg_id += 1
            return SimpleNamespace(id=next_msg_id)

        async def delete_messages(self, entity, ids):
            return None

    class FakeEvent(SimpleNamespace):
        async def reply(self, text="", **kwargs):
            return SimpleNamespace(id=990)

        async def edit(self, text="", **kwargs):
            return None

        async def answer(self, *args, **kwargs):
            return None

    service = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, bot_token="222:CURATOR", admin_user_ids=[42], send_delay_sec=0.1),
        tg_cfg=TelegramConfig(api_id=1, api_hash="h", bot_tokens=["111:B"], channel_id=-100123),
        parser_cfg=ParserConfig(),
        repo=repo,
        dlsite_client=dlsite_client,
    )
    service._client = FakeClient()  # type: ignore[assignment]
    service._channel_entity = -100123
    grouper = ChannelWorkGrouper(repo=repo, parser_cfg=ParserConfig())

    def _make_draft(title: str, n: int) -> CuratorDraft:
        items = []
        for idx in range(1, n + 1):
            doc = Document(
                id=9000 + idx,
                access_hash=90000 + idx,
                file_reference=b"v",
                date=datetime.now(timezone.utc),
                mime_type="video/mp4",
                size=4096,
                dc_id=4,
                thumbs=[],
                attributes=[
                    DocumentAttributeFilename(file_name=f"vid_{idx}.mp4"),
                    DocumentAttributeVideo(duration=25, w=1280, h=720),
                ],
            )
            items.append(
                CuratorMediaItem(
                    msg_id=idx,
                    doc_id=9000 + idx,
                    media_kind="video",
                    title=f"vid_{idx}.mp4",
                    ext="mp4",
                    size=4096,
                    raw_media=MessageMediaDocument(document=doc),
                )
            )
        return CuratorDraft(user_id=42, raw_title=title, vas=["CreatorAlpha"], tracks=items)

    try:
        # 1. Click "放入子文件夹" -> immediately enters dir_folder prompt; naming it same as VA ("CreatorAlpha") forces nested folder!
        d1 = _make_draft("任意原题", 3)
        assert d1.dir_mode == "auto"
        service._drafts[42] = d1
        await service._handle_callback(FakeEvent(data=b"curator:dir_subfolder"), 42)
        assert d1.dir_mode == "subfolder"
        assert d1.awaiting_input == "dir_folder"
        await service._apply_awaited_input(FakeEvent(), 42, d1, "CreatorAlpha")
        assert d1.dir_folder_name == "CreatorAlpha"
        assert d1.awaiting_input is None
        await service._publish_draft_to_channel(d1)

        msg_ids_1, caps_1 = sent_albums[-1]
        for idx, mid in enumerate(msg_ids_1):
            await grouper.ingest_message(
                parse_message_record(
                    chat_id=-100123,
                    msg_id=mid,
                    grouped_id=7001,
                    date_ts=1700000100 + idx,
                    edit_date_ts=None,
                    text=caps_1[idx],
                    media=MediaDescriptor(
                        media_kind="video",
                        title=f"vid_{idx + 1}.mp4",
                        ext="mp4",
                        mime_type="video/mp4",
                        size=4096,
                        duration=25.0,
                        tg_type="document",
                        doc_id=9100 + idx,
                        access_hash=1,
                        dc_id=4,
                        file_reference_b64="dg==",
                    ),
                    parser_cfg=ParserConfig(),
                )
            )

        va_entries, total_1 = await repo.list_directories(path="CreatorAlpha")
        assert total_1 == 1
        assert va_entries[0]["type"] == "folder" and va_entries[0]["name"] == "CreatorAlpha"

        # 2. Race-safety + forced "flat" mode: even if grouper ingests BEFORE save_dir_hints runs,
        #    a multi-video work with distinct title flattens cleanly into the VA directory!
        d2 = _make_draft("独立标题但要平铺", 2)
        service._drafts[42] = d2
        await service._handle_callback(FakeEvent(data=b"curator:dir_flat"), 42)
        assert d2.dir_mode == "flat"
        for idx in range(2):
            await grouper.ingest_message(
                parse_message_record(
                    chat_id=-100123,
                    msg_id=801 + idx,
                    grouped_id=7002,
                    date_ts=1700000200 + idx,
                    edit_date_ts=None,
                    text="独立标题但要平铺\n声优：#flatva" if idx == 0 else "",
                    media=MediaDescriptor(
                        media_kind="video",
                        title=f"flat_{idx + 1}.mp4",
                        ext="mp4",
                        mime_type="video/mp4",
                        size=4096,
                        duration=25.0,
                        tg_type="document",
                        doc_id=9200 + idx,
                        access_hash=1,
                        dc_id=4,
                        file_reference_b64="dg==",
                    ),
                    parser_cfg=ParserConfig(),
                )
            )
        await repo.save_dir_hints(-100123, [801, 802], dir_mode="flat", dir_folder_name="")
        flat_entries, total_flat = await repo.list_directories(path="flatva")
        assert total_flat == 2
        assert all(item["type"] == "video" for item in flat_entries)
    finally:
        await service.stop()
        await dlsite_client.close()
        await repo.close()
