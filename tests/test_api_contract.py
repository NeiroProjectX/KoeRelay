import base64
import json
from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from koerelay.api.app import create_app
from koerelay.api.auth import hash_password, validate_security_config
from koerelay.config import (
    AppConfig,
    ChannelConfig,
    MetadataConfig,
    ParserConfig,
    ServerConfig,
    StorageConfig,
    TelegramConfig,
    UserAccountConfig,
)
from telethon.tl.types import InputPhotoFileLocation
from koerelay.parser.grouper import parse_message_record
from koerelay.parser.models import MediaDescriptor

CHAT_ID = -100999888777


def _make_config(tmp_path: Path) -> AppConfig:
    return AppConfig(
        server=ServerConfig(
            host="127.0.0.1",
            port=8888,
            public_base_url="https://media.example.com",
            auth_required=True,
            jwt_secret="test-secret-key-for-contract-suite",
            jwt_expire_days=7,
        ),
        users=[
            UserAccountConfig(
                username="demo_admin",
                password=hash_password("secret-pass"),
                group="administrator",
            ),
            UserAccountConfig(
                username="guest",
                password="plain-guest-password",
                group="user",
            ),
        ],
        telegram=TelegramConfig(
            channel=ChannelConfig(chat_id=CHAT_ID, alias_tag="TG精选"),
        ),
        storage=StorageConfig(
            db_path=str(tmp_path / "koerelay.db"),
            cover_cache_dir=str(tmp_path / "covers"),
            cover_disk_max_mb=10,
            cover_mem_max_mb=4,
            stream_chunk_cache_mb=8,
            stream_chunk_size_kb=128,
        ),
        parser=ParserConfig(),
        metadata=MetadataConfig(dlsite_enabled=False),
    )


def _seed_channel_sync_works(client: TestClient) -> int:
    app = client.app
    container = app.state.container
    cfg = container.config.parser

    import asyncio

    async def _seed() -> int:
        # Work 1: cover + RJ01122334 + flac + lrc + mp4
        await container.grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=1,
                grouped_id=None,
                date_ts=1700001000,
                edit_date_ts=None,
                text="【中文】星夜海浪耳语 #治愈 #海浪\nCV: 花泽香菜\n社团: 海风社",
                media=MediaDescriptor(
                    media_kind="image",
                    title="cover.jpg",
                    ext="jpg",
                    mime_type="image/jpeg",
                    size=2048,
                    duration=0.0,
                    tg_type="photo",
                    doc_id=1001,
                    access_hash=111,
                    dc_id=2,
                    file_reference_b64=base64.b64encode(b"img-ref").decode("ascii"),
                ),
                parser_cfg=cfg,
            )
        )
        await container.grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=2,
                grouped_id=None,
                date_ts=1700001010,
                edit_date_ts=None,
                text="",
                media=MediaDescriptor(
                    media_kind="audio",
                    title="01 海浪轻语.flac",
                    ext="flac",
                    mime_type="audio/flac",
                    size=1024,
                    duration=95.0,
                    tg_type="document",
                    doc_id=1002,
                    access_hash=222,
                    dc_id=4,
                    file_reference_b64=base64.b64encode(b"flac-ref").decode("ascii"),
                ),
                parser_cfg=cfg,
            )
        )
        await container.grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=3,
                grouped_id=None,
                date_ts=1700001020,
                edit_date_ts=None,
                text="",
                media=MediaDescriptor(
                    media_kind="subtitle",
                    title="01 海浪轻语.lrc",
                    ext="lrc",
                    mime_type="text/plain; charset=utf-8",
                    size=128,
                    duration=0.0,
                    tg_type="document",
                    doc_id=1003,
                    access_hash=333,
                    dc_id=4,
                    file_reference_b64=base64.b64encode(b"lrc-ref").decode("ascii"),
                ),
                parser_cfg=cfg,
            )
        )
        await container.grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=4,
                grouped_id=None,
                date_ts=1700001030,
                edit_date_ts=None,
                text="#RJ01122334",
                media=None,
                parser_cfg=cfg,
            )
        )
        await container.cover_cache.put(1, b"\xff\xd8\xff\xe0FAKEJPEG")
        return 1

    # Mock chunk_fetcher so media stream works without real MTProto socket
    fake_flac = bytes((i % 251) for i in range(1024))
    fake_photo = b"\xff\xd8\xff\xe0PHOTO_STREAM_PAYLOAD" + b"0" * 2020

    async def fake_fetcher(dc_id, loc, offset: int, limit: int, prefer_user: bool) -> bytes:
        if isinstance(loc, InputPhotoFileLocation):
            return fake_photo[offset : offset + limit]
        return fake_flac[offset : offset + limit]

    container.chunk_engine._chunk_fetcher = fake_fetcher

    return client.portal.call(_seed)


def test_neiro_kikoeru_api_contract(tmp_path: Path) -> None:
    app = create_app(_make_config(tmp_path), enable_telegram=False)

    with TestClient(app) as client:
        work_id = _seed_channel_sync_works(client)

        # 1. Health & unauthenticated guard
        assert client.get("/api/health").json() == {"status": "ok"}
        assert client.get("/api/auth/me").status_code == 401
        assert client.get("/api/works").status_code == 401

        # 2. Login via POST /api/auth/me
        login_res = client.post(
            "/api/auth/me",
            json={"name": "demo_admin", "password": "secret-pass"},
        )
        assert login_res.status_code == 200
        login_json = login_res.json()
        token = login_json["token"]
        assert login_json["user"]["loggedIn"] is True
        assert login_json["user"]["name"] == "demo_admin"
        headers = {"Authorization": f"Bearer {token}", "User-Agent": "Neiro"}

        me_res = client.get("/api/auth/me", headers=headers)
        assert me_res.status_code == 200
        assert me_res.json()["auth"] is True

        # 3. Works list + strict Pagination bounds + Work schema
        works_res = client.get(
            "/api/works?order=created_at&sort=desc&page=1&pageSize=20&subtitle=0&nsfw=2",
            headers=headers,
        )
        assert works_res.status_code == 200
        works_data = works_res.json()
        assert works_data["pagination"] == {"currentPage": 1, "pageSize": 20, "totalCount": 1}
        w = works_data["works"][0]
        assert w["id"] == work_id
        assert w["source_id"] == "RJ01122334"
        assert w["has_subtitle"] is True
        assert w["has_cover"] is True
        assert w["circle"]["name"] == "海风社"
        assert len(w["tags"]) >= 2
        assert w["vas"][0]["name"] == "花泽香菜"

        # 4. Work detail & Track tree (including formatHint & relative mediaStreamUrl)
        assert client.get(f"/api/work/{work_id}", headers=headers).status_code == 200
        tracks_res = client.get(f"/api/tracks/{work_id}", headers=headers)
        assert tracks_res.status_code == 200
        tree = tracks_res.json()
        assert len(tree) == 3  # audio + subtitle + 图片 folder
        audio_node = next(n for n in tree if n["type"] == "audio")
        assert audio_node["hash"] == f"{work_id}/2"
        stream_url = audio_node["mediaStreamUrl"]
        assert stream_url == f"/api/media/stream/{work_id}/2"
        assert audio_node["mediaDownloadUrl"] == f"/api/media/download/{work_id}/2"
        assert audio_node["formatHint"] == "flac"
        img_folder = next(n for n in tree if n["type"] == "folder" and n["title"] == "图片")
        assert tree[0]["type"] == "folder" and tree[0]["title"] == "图片"
        assert img_folder["children"][0]["type"] == "image"
        photo_stream_url = img_folder["children"][0]["mediaStreamUrl"]
        photo_res = client.get(photo_stream_url, headers=headers)
        assert photo_res.status_code == 200
        assert photo_res.content.startswith(b"\xff\xd8\xff\xe0PHOTO_STREAM_PAYLOAD")

        # 5. Tags / VAs / Circles + filtered /works
        tags = client.get("/api/tags/", headers=headers).json()
        assert any(t["name"] == "治愈" for t in tags)
        tag_id = next(t["id"] for t in tags if t["name"] == "治愈")
        assert client.get(f"/api/tags/{tag_id}/works", headers=headers).json()["pagination"]["totalCount"] == 1

        vas = client.get("/api/vas/", headers=headers).json()
        va_id = vas[0]["id"]
        assert client.get(f"/api/vas/{va_id}/works", headers=headers).json()["pagination"]["totalCount"] == 1

        circles = client.get("/api/circles/", headers=headers).json()
        circle_id = circles[0]["id"]
        assert client.get(f"/api/circles/{circle_id}/works", headers=headers).json()["pagination"]["totalCount"] == 1

        # 6. Search: path expression & isAdvance=1 JSON
        path_search = client.get("/api/search/海浪", headers=headers)
        assert path_search.status_code == 200
        assert path_search.json()["pagination"]["totalCount"] == 1

        adv_payload = json.dumps([{"t": 3, "d": tag_id}, {"t": 1, "d": "星夜"}])
        adv_search = client.get("/api/search", params={"keyword": adv_payload, "isAdvance": 1}, headers=headers)
        assert adv_search.status_code == 200
        assert adv_search.json()["pagination"]["totalCount"] == 1

        # 7. Cover fetch
        cover_res = client.get(f"/api/cover/{work_id}?type=main", headers=headers)
        assert cover_res.status_code == 200
        assert cover_res.content.startswith(b"\xff\xd8\xff\xe0")

        # 8. Media HEAD & Range 0-1 & 206 partial & 416 invalid range
        head_res = client.head(stream_url, headers=headers)
        assert head_res.status_code == 200
        assert head_res.headers["Accept-Ranges"] == "bytes"
        assert head_res.headers["Content-Length"] == "1024"

        probe_res = client.get(
            stream_url,
            headers={**headers, "Range": "bytes=0-1"},
        )
        assert probe_res.status_code == 206
        assert probe_res.headers["Content-Range"] == "bytes 0-1/1024"
        assert probe_res.content == bytes([0, 1])

        full_res = client.get(stream_url, headers=headers)
        assert full_res.status_code == 200
        assert full_res.content == bytes((i % 251) for i in range(1024))

        oob_res = client.get(
            stream_url,
            headers={**headers, "Range": "bytes=5000-6000"},
        )
        assert oob_res.status_code == 416

        # 9. Admin stats (administrator passes, standard user gets 403)
        stats_res = client.get("/api/admin/stats", headers=headers)
        assert stats_res.status_code == 200
        stats_json = stats_res.json()
        assert stats_json["works_count"] == 1
        assert stats_json["tracks_count"] >= 2
        assert stats_json["tg_slots"] == 0
        assert stats_json["sync_running"] is False

        # Security check: placeholder password / jwt_secret flagged by validate_security_config & refused at login
        insecure_cfg = _make_config(tmp_path)
        insecure_cfg.server.jwt_secret = "CHANGE_ME_TO_A_LONG_RANDOM_SECRET"
        insecure_cfg.users[0].password = "CHANGE_ME_PASSWORD"
        assert len(validate_security_config(insecure_cfg)) == 2
        client.app.state.container.config.users[1].password = "CHANGE_ME_PASSWORD"
        assert (
            client.post("/api/auth/me", json={"name": "guest", "password": "CHANGE_ME_PASSWORD"}).status_code
            == 403
        )
        client.app.state.container.config.users[1].password = "plain-guest-password"

        guest_login = client.post(
            "/api/auth/me",
            json={"name": "guest", "password": "plain-guest-password"},
        ).json()
        guest_headers = {"Authorization": f"Bearer {guest_login['token']}"}
        assert client.get("/api/admin/stats", headers=guest_headers).status_code == 403

        # 10. User reviews (/api/review PUT/GET/DELETE)
        put_prog = client.put(
            "/api/review?starOnly=false&progressOnly=true",
            json={"work_id": work_id, "progress": "listening"},
            headers=headers,
        )
        assert put_prog.status_code == 200

        put_full = client.put(
            "/api/review?starOnly=false",
            json={"work_id": work_id, "rating": 5, "review_text": "声线太温柔了", "progress": "listened"},
            headers=headers,
        )
        assert put_full.status_code == 200

        rev_list = client.get(
            "/api/review?filter=listened&order=updated_at&sort=desc&page=1&pageSize=20",
            headers=headers,
        )
        assert rev_list.status_code == 200
        assert rev_list.json()["pagination"]["totalCount"] == 1
        assert rev_list.json()["works"][0]["userRating"] == 5
        assert rev_list.json()["works"][0]["progress"] == "listened"
        assert rev_list.json()["works"][0]["review_text"] == "声线太温柔了"

        # Guest cannot see demo_admin's review
        assert (
            client.get("/api/review?page=1&pageSize=20", headers=guest_headers).json()["pagination"]["totalCount"]
            == 0
        )

        assert client.delete(f"/api/review?work_id={work_id}", headers=headers).status_code == 200
        assert (
            client.get("/api/review?page=1&pageSize=20", headers=headers).json()["pagination"]["totalCount"] == 0
        )

        # 11. Playlists (/api/playlists* CRUD & work membership)
        pl_create = client.post(
            "/api/playlists",
            json={"name": "睡前必听", "description": "高音质助眠收藏"},
            headers=headers,
        )
        assert pl_create.status_code == 200
        pid = pl_create.json()["id"]

        add_res = client.post(
            f"/api/playlists/{pid}/works",
            json={"workIds": [work_id]},
            headers=headers,
        )
        assert add_res.status_code == 200
        assert add_res.json()["added"] == 1

        pl_list = client.get(f"/api/playlists?workId={work_id}", headers=headers).json()
        assert len(pl_list["playlists"]) == 1
        assert pl_list["playlists"][0]["containsWork"] is True
        assert pl_list["playlists"][0]["works_count"] == 1
        assert pl_list["playlists"][0]["mainCoverUrl"] == f"/api/cover/{work_id}?type=main"

        pl_detail = client.get(f"/api/playlists/{pid}", headers=headers).json()
        assert pl_detail["totalCount"] == 1
        assert pl_detail["works"][0]["id"] == work_id

        pl_edit = client.put(
            f"/api/playlists/{pid}",
            json={"name": "睡前必听（更新）", "description": ""},
            headers=headers,
        )
        assert pl_edit.status_code == 200
        assert pl_edit.json()["playlist"]["name"] == "睡前必听（更新）"

        assert client.delete(f"/api/playlists/{pid}/works/{work_id}", headers=headers).json()["removed"] is True
        assert client.delete(f"/api/playlists/{pid}", headers=headers).json()["id"] == pid
        assert client.get("/api/playlists", headers=headers).json()["playlists"] == []

        # 12. DLsite fallback cover & /api/admin/enrich for a work without TG cover
        import httpx

        def _dlsite_handler(request: httpx.Request) -> httpx.Response:
            if "product.json" in str(request.url):
                return httpx.Response(
                    200,
                    text=json.dumps(
                        [
                            {
                                "work_name": "DLsite补全标题",
                                "maker_name": "测试社团",
                                "age_category": 1,
                                "image_main": {"url": "//img.dlsite.jp/mock/RJ02233445.jpg"},
                            }
                        ]
                    ),
                )
            if "RJ02233445.jpg" in str(request.url):
                return httpx.Response(200, content=b"\xff\xd8\xff\xe0DLSITE_FALLBACK_JPG")
            return httpx.Response(404)

        async def _seed_no_cover_work() -> int:
            c = client.app.state.container
            c.config.metadata.dlsite_enabled = True
            c.dlsite_client._client = httpx.AsyncClient(transport=httpx.MockTransport(_dlsite_handler))
            wid = await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=CHAT_ID,
                    msg_id=50,
                    grouped_id=None,
                    date_ts=1700002000,
                    edit_date_ts=None,
                    text="RJ02233445",
                    media=MediaDescriptor(
                        media_kind="audio",
                        title="01.mp3",
                        ext="mp3",
                        mime_type="audio/mpeg",
                        size=512,
                        duration=30.0,
                        tg_type="document",
                        doc_id=2001,
                        access_hash=444,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"mp3-ref").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            assert wid is not None
            return wid

        work2_id = client.portal.call(_seed_no_cover_work)
        enrich_res = client.post("/api/admin/enrich", headers=headers)
        assert enrich_res.status_code == 200
        assert enrich_res.json()["done"] == 2

        cover2_res = client.get(f"/api/cover/{work2_id}?type=main", headers=headers)
        assert cover2_res.status_code == 200
        assert cover2_res.content == b"\xff\xd8\xff\xe0DLSITE_FALLBACK_JPG"

        work2_detail = client.get(f"/api/work/{work2_id}", headers=headers).json()
        assert work2_detail["title"] == "DLsite补全标题"

        # 8. Ingest non-RJ VTuber & ungrouped works: main /api/works MUST still only return RJ works,
        # while /voices/api/* (and /archive/api/* alias) aggregates non-RJ works by VA with per-work folders.
        async def _seed_voice_works() -> None:
            c = client.app.state.container
            for mid, doc_id, title, fname in (
                (61, 3001, "掏耳深夜回第一夜", "ear_01.mp3"),
                (62, 3002, "双耳微震动安眠", "ear_02.mp3"),
            ):
                await c.grouper.ingest_message(
                    parse_message_record(
                        chat_id=CHAT_ID,
                        msg_id=mid,
                        grouped_id=None,
                        date_ts=1700003000 + mid,
                        edit_date_ts=None,
                        text=f"#羊娘めめ[#掏耳 #睡眠]{title}",
                        media=MediaDescriptor(
                            media_kind="audio",
                            title=fname,
                            ext="mp3",
                            mime_type="audio/mpeg",
                            size=1024,
                            duration=600.0,
                            tg_type="document",
                            doc_id=doc_id,
                            access_hash=doc_id * 10,
                            dc_id=4,
                            file_reference_b64=base64.b64encode(f"vref-{doc_id}".encode()).decode("ascii"),
                        ),
                        parser_cfg=c.config.parser,
                    )
                )
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=CHAT_ID,
                    msg_id=63,
                    grouped_id=None,
                    date_ts=1700003099,
                    edit_date_ts=None,
                    text="无声优标记的深夜收录\n#白噪音",
                    media=MediaDescriptor(
                        media_kind="audio",
                        title="rain_ambient.mp3",
                        ext="mp3",
                        mime_type="audio/mpeg",
                        size=1024,
                        duration=300.0,
                        tg_type="document",
                        doc_id=3003,
                        access_hash=30030,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"vref-3003").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )

        client.portal.call(_seed_voice_works)

        # Main /api/works remains strictly RJ-only (2 RJ works)
        main_works = client.get("/api/works?page=1&pageSize=20", headers=headers).json()
        assert main_works["pagination"]["totalCount"] == 2
        assert all(w["rj_code"] for w in main_works["works"])

        # /voices/api/health and /voices/api/works expose aggregated VA cards
        assert client.get("/voices/api/health").json() == {"status": "ok"}
        voices_res = client.get("/voices/api/works?order=created_at&sort=desc", headers=headers)
        assert voices_res.status_code == 200
        voices_data = voices_res.json()
        assert voices_data["pagination"]["totalCount"] == 2
        titles = [w["title"] for w in voices_data["works"]]
        assert "羊娘めめ" in titles
        assert "未分组" in titles

        meme_card = next(w for w in voices_data["works"] if w["title"] == "羊娘めめ")
        assert meme_card["circle"]["name"] == "Voices"
        assert meme_card["duration"] == 1200

        # Track tree under VA card wraps EVERY work in its own folder
        meme_tree_res = client.get(f"/voices/api/tracks/{meme_card['id']}", headers=headers)
        assert meme_tree_res.status_code == 200
        meme_tree = meme_tree_res.json()
        assert len(meme_tree) == 2
        assert all(node["type"] == "folder" for node in meme_tree)
        first_folder = meme_tree[0]
        assert len(first_folder["children"]) == 1
        leaf = first_folder["children"][0]
        assert leaf["mediaStreamUrl"].startswith(f"/voices/api/media/stream/{meme_card['id']}/")

        # Streaming from /voices/api/media/stream works with Range 206 and X-Accel-Buffering: no
        v_stream = client.get(
            leaf["mediaStreamUrl"],
            headers={**headers, "Range": "bytes=0-127"},
        )
        assert v_stream.status_code == 206
        assert v_stream.headers["x-accel-buffering"] == "no"
        assert v_stream.content == bytes((i % 251) for i in range(128))

        # Search and /archive alias work cleanly
        v_search = client.get("/voices/api/search/羊娘めめ", headers=headers).json()
        assert v_search["pagination"]["totalCount"] == 1
        assert client.get("/archive/api/works", headers=headers).json()["pagination"]["totalCount"] == 2

        # Generic 2-layer /api/directories + capability discovery + default cover
        me_caps = client.get("/api/auth/me", headers=headers).json()
        assert me_caps["capabilities"] == {"directories": True, "directoryLabel": "声优"}

        dir_root = client.get("/api/directories", headers=headers)
        assert dir_root.status_code == 200
        dir_root_json = dir_root.json()
        assert dir_root_json["label"] == "声优"
        assert [it["name"] for it in dir_root_json["items"]] == ["羊娘めめ", "未分组"]
        assert all(it["type"] == "folder" for it in dir_root_json["items"])

        meme_dir = client.get("/api/directories", params={"path": "羊娘めめ"}, headers=headers)
        assert meme_dir.status_code == 200
        meme_items = meme_dir.json()["items"]
        assert len(meme_items) == 2
        assert all(it["type"] == "audio" for it in meme_items)
        assert all(it["name"].endswith(".mp3") for it in meme_items)
        assert all(it["mediaStreamUrl"].startswith("/api/media/stream/") for it in meme_items)
        assert all(it["artworkUrl"] is None for it in meme_items)

        dir_search = client.get("/api/directories/search", params={"keyword": "羊娘めめ"}, headers=headers).json()
        assert any(it["type"] == "folder" and it["name"] == "羊娘めめ" for it in dir_search["items"])
        assert any(it["type"] == "audio" for it in dir_search["items"])

        # Configure default cover and verify /api/cover/default + directory artworkUrl
        default_cover_file = tmp_path / "default_cover.jpg"
        default_cover_file.write_bytes(b"\xff\xd8\xff\xe0SAMPLE_DEFAULT_COVER")
        app.state.container.config.storage.default_cover_path = str(default_cover_file)
        assert client.get("/api/cover/default", headers=headers).content == b"\xff\xd8\xff\xe0SAMPLE_DEFAULT_COVER"
        meme_dir_with_cover = client.get("/api/directories", params={"path": "羊娘めめ"}, headers=headers).json()
        assert all(it["artworkUrl"] == "/api/cover/default" for it in meme_dir_with_cover["items"])

        # Seed a photo + 2-part video work under 羊娘めめ -> should fold into subfolder while singles stay flat
        async def _seed_folded_video_work() -> None:
            c = app.state.container
            # Header photo + title/VA
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=CHAT_ID,
                    msg_id=70,
                    grouped_id=None,
                    date_ts=1700004000,
                    edit_date_ts=None,
                    text="温泉录播合集\n声优 #羊娘めめ",
                    media=MediaDescriptor(
                        media_kind="image",
                        title="cover_70.jpg",
                        ext="jpg",
                        mime_type="image/jpeg",
                        size=256,
                        duration=0.0,
                        tg_type="photo",
                        doc_id=4000,
                        access_hash=40000,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"imgref-4000").decode("ascii"),
                        has_thumb=True,
                        thumb_size_type="y",
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            for idx, (mid, did, vtitle) in enumerate(
                [(71, 4001, "温泉录播_Part1.mp4"), (72, 4002, "温泉录播_Part2.mp4")], start=1
            ):
                await c.grouper.ingest_message(
                    parse_message_record(
                        chat_id=CHAT_ID,
                        msg_id=mid,
                        grouped_id=777,
                        date_ts=1700004000 + idx,
                        edit_date_ts=None,
                        text="",
                        media=MediaDescriptor(
                            media_kind="video",
                            title=vtitle,
                            ext="mp4",
                            mime_type="video/mp4",
                            size=2048,
                            duration=900.0,
                            tg_type="document",
                            doc_id=did,
                            access_hash=did * 10,
                            dc_id=4,
                            file_reference_b64=base64.b64encode(f"vref-{did}".encode()).decode("ascii"),
                        ),
                        parser_cfg=c.config.parser,
                    )
                )
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=CHAT_ID,
                    msg_id=73,
                    grouped_id=None,
                    date_ts=1700004005,
                    edit_date_ts=None,
                    text="#结束",
                    media=None,
                    parser_cfg=c.config.parser,
                )
            )

        client.portal.call(_seed_folded_video_work)

        mixed_dir = client.get("/api/directories", params={"path": "羊娘めめ"}, headers=headers).json()
        folders_l2 = [it for it in mixed_dir["items"] if it["type"] == "folder"]
        files_l2 = [it for it in mixed_dir["items"] if it["type"] != "folder"]
        assert len(folders_l2) == 1
        assert folders_l2[0]["name"] == "温泉录播合集"
        assert folders_l2[0]["itemCount"] == 3  # 1 photo + 2 segmented videos
        assert len(files_l2) == 2  # single works remain flat directly under VA folder

        sub_dir = client.get("/api/directories", params={"path": folders_l2[0]["path"]}, headers=headers)
        assert sub_dir.status_code == 200
        sub_items = sub_dir.json()["items"]
        assert [it["type"] for it in sub_items] == ["image", "video", "video"]
        assert sub_items[0]["mediaStreamUrl"].startswith("/api/media/stream/")
        assert [it["name"] for it in sub_items[1:]] == ["温泉录播_Part1.mp4", "温泉录播_Part2.mp4"]

        sub_search = client.get("/api/directories/search", params={"keyword": "温泉录播合集"}, headers=headers).json()
        assert any(it["type"] == "folder" and it["path"] == folders_l2[0]["path"] for it in sub_search["items"])

        # Seed a single photo + 1 video work under 羊娘めめ -> must stay flat (NOT fold into subfolder),
        # while still preserving its photo cover via /api/cover/{work_id}!
        async def _seed_single_photo_video_work() -> int:
            c = app.state.container
            wid = await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=CHAT_ID,
                    msg_id=74,
                    grouped_id=778,
                    date_ts=1700004100,
                    edit_date_ts=None,
                    text="单条图视频录播\n声优 #羊娘めめ",
                    media=MediaDescriptor(
                        media_kind="image",
                        title="cover_74.jpg",
                        ext="jpg",
                        mime_type="image/jpeg",
                        size=256,
                        duration=0.0,
                        tg_type="photo",
                        doc_id=4010,
                        access_hash=40100,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"imgref-4010").decode("ascii"),
                        has_thumb=True,
                        thumb_size_type="y",
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=CHAT_ID,
                    msg_id=75,
                    grouped_id=778,
                    date_ts=1700004101,
                    edit_date_ts=None,
                    text="",
                    media=MediaDescriptor(
                        media_kind="video",
                        title="solo_clip.mp4",
                        ext="mp4",
                        mime_type="video/mp4",
                        size=2048,
                        duration=500.0,
                        tg_type="document",
                        doc_id=4011,
                        access_hash=40110,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"vref-4011").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            return int(wid)

        solo_wid = client.portal.call(_seed_single_photo_video_work)
        mixed_after = client.get("/api/directories", params={"path": "羊娘めめ"}, headers=headers).json()
        folders_after = [it for it in mixed_after["items"] if it["type"] == "folder"]
        assert len(folders_after) == 1  # Still only 温泉录播合集!
        solo_item = next(it for it in mixed_after["items"] if it.get("workId") == solo_wid)
        assert solo_item["type"] == "video"
        assert solo_item["artworkUrl"] == f"/api/cover/{solo_wid}"

        # Legacy non-RJ row with cover_kind='thumb' still resolves /api/directories artworkUrl + /api/cover/{id} to default_cover
        async def _seed_legacy_thumb_non_rj() -> int:
            c = app.state.container
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=CHAT_ID,
                    msg_id=80,
                    grouped_id=None,
                    date_ts=1700005000,
                    edit_date_ts=None,
                    text="旧库缩略图声优单曲\n声优 #声优甲",
                    media=MediaDescriptor(
                        media_kind="audio",
                        title="声优甲 单曲示例.mp3",
                        ext="mp3",
                        mime_type="audio/mpeg",
                        size=2048,
                        duration=120.0,
                        tg_type="document",
                        doc_id=5001,
                        access_hash=50010,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"aref-5001").decode("ascii"),
                        has_thumb=True,
                        thumb_size_type="m",
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            row = await c.repo.get_cover_source(
                (await c.repo.get_message(CHAT_ID, 80)).work_id  # type: ignore[union-attr]
            )
            assert row is not None
            wid = int(row["id"])
            await c.repo._run(
                lambda: c.repo._require_conn().execute(
                    "UPDATE works SET cover_msg_id = 80, cover_kind = 'thumb' WHERE id = ?",
                    (wid,),
                )
            )
            return wid

        legacy_wid = client.portal.call(_seed_legacy_thumb_non_rj)
        shimizu_dir = client.get("/api/directories", params={"path": "声优甲"}, headers=headers).json()
        assert shimizu_dir["items"][0]["artworkUrl"] == "/api/cover/default"
        legacy_cover_res = client.get(f"/api/cover/{legacy_wid}", headers=headers)
        assert legacy_cover_res.status_code == 200
        assert legacy_cover_res.content == b"\xff\xd8\xff\xe0SAMPLE_DEFAULT_COVER"

        # Legacy multi-audio work titled with the VA's own name unfolds flat under VA instead of VA/VA nesting
        async def _seed_legacy_va_named_multitrack() -> None:
            c = app.state.container
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=CHAT_ID,
                    msg_id=81,
                    grouped_id=None,
                    date_ts=1700005100,
                    edit_date_ts=None,
                    text="声优甲\n声优：#声优甲",
                    media=None,
                    parser_cfg=c.config.parser,
                )
            )
            for idx, (mid, did, mname) in enumerate(
                [(82, 5002, "声优甲 音轨甲.mp3"), (83, 5003, "声优甲 音轨乙.mp3")], start=1
            ):
                await c.grouper.ingest_message(
                    parse_message_record(
                        chat_id=CHAT_ID,
                        msg_id=mid,
                        grouped_id=888,
                        date_ts=1700005100 + idx,
                        edit_date_ts=None,
                        text="",
                        media=MediaDescriptor(
                            media_kind="audio",
                            title=mname,
                            ext="mp3",
                            mime_type="audio/mpeg",
                            size=2048,
                            duration=300.0,
                            tg_type="document",
                            doc_id=did,
                            access_hash=did * 10,
                            dc_id=4,
                            file_reference_b64=base64.b64encode(f"aref-{did}".encode()).decode("ascii"),
                        ),
                        parser_cfg=c.config.parser,
                    )
                )
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=CHAT_ID,
                    msg_id=84,
                    grouped_id=None,
                    date_ts=1700005105,
                    edit_date_ts=None,
                    text="#结束",
                    media=None,
                    parser_cfg=c.config.parser,
                )
            )

        client.portal.call(_seed_legacy_va_named_multitrack)
        shimizu_flat = client.get("/api/directories", params={"path": "声优甲"}, headers=headers).json()
        assert len(shimizu_flat["items"]) == 3
        assert all(it["type"] == "audio" for it in shimizu_flat["items"])
        assert {it["name"] for it in shimizu_flat["items"]} == {
            "旧库缩略图声优单曲.mp3",
            "声优甲 音轨甲.mp3",
            "声优甲 音轨乙.mp3",
        }
