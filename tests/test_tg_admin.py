import base64
import hashlib
import hmac
import json
from pathlib import Path
import time
from urllib.parse import urlencode

from fastapi.testclient import TestClient

from koerelay.api.app import create_app
from koerelay.config import AppConfig, CuratorConfig, ServerConfig, StorageConfig, TelegramConfig, UserAccountConfig
from koerelay.parser.grouper import parse_message_record
from koerelay.parser.models import MediaDescriptor
from koerelay.telegram.curator_bot import _build_start_buttons


def _sign_webapp_init_data(bot_token: str, user_obj: dict, auth_date: int) -> str:
    fields = {
        "auth_date": str(auth_date),
        "query_id": "AAEAAAE",
        "user": json.dumps(user_obj, separators=(",", ":"), ensure_ascii=False),
    }
    check_str = "\n".join(f"{k}={fields[k]}" for k in sorted(fields.keys()))
    secret = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    sig = hmac.new(secret, check_str.encode("utf-8"), hashlib.sha256).hexdigest()
    return urlencode({**fields, "hash": sig})


def test_tg_admin_miniapp_auth_crud_and_cache_clear(tmp_path: Path) -> None:
    bot_token = "123456:TEST_BOT_TOKEN"
    default_cover = tmp_path / "default_cover.jpg"
    default_cover.write_bytes(b"\xff\xd8\xff\xe0SAMPLE_DEFAULT_COVER")

    cfg = AppConfig(
        server=ServerConfig(
            auth_required=True,
            jwt_secret="tg_admin_test_secret_32_bytes_min_xx",
            public_base_url="https://media.example.com",
        ),
        users=[UserAccountConfig(username="admin", password="pw", group="administrator")],
        telegram=TelegramConfig(),
        storage=StorageConfig(
            db_path=str(tmp_path / "tg_admin.db"),
            cover_cache_dir=str(tmp_path / "covers"),
            stream_disk_cache_dir=str(tmp_path / "stream_cache"),
            default_cover_path=str(default_cover),
        ),
        curator=CuratorConfig(
            enabled=True,
            bot_token=bot_token,
            admin_user_ids=[999001],
        ),
    )

    app = create_app(cfg, enable_telegram=False)
    with TestClient(app) as client:
        async def _seed() -> int:
            c = app.state.container
            wid = await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=-1001,
                    msg_id=10,
                    grouped_id=None,
                    date_ts=1700000000,
                    edit_date_ts=None,
                    text="原始测试作品\n编号：#RJ01225916\n社团：#测试社团\n声优：#声优A\n[#纯爱]",
                    media=MediaDescriptor(
                        media_kind="image",
                        title="cover_10.jpg",
                        ext="jpg",
                        mime_type="image/jpeg",
                        size=128,
                        duration=0.0,
                        tg_type="photo",
                        doc_id=100,
                        access_hash=1000,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"ref-100").decode("ascii"),
                        has_thumb=True,
                        thumb_size_type="y",
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=-1001,
                    msg_id=11,
                    grouped_id=None,
                    date_ts=1700000010,
                    edit_date_ts=None,
                    text="",
                    media=MediaDescriptor(
                        media_kind="audio",
                        title="track1.mp3",
                        ext="mp3",
                        mime_type="audio/mpeg",
                        size=4096,
                        duration=180.0,
                        tg_type="document",
                        doc_id=101,
                        access_hash=1010,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"ref-101").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            await c.cover_cache.put(int(wid), b"\xff\xd8\xff\xe0OLD_COVER")
            return int(wid)

        work_id = client.portal.call(_seed)

        # 1. HTML shell serves cleanly without secrets
        page = client.get("/tg-admin")
        assert page.status_code == 200
        assert "telegram-web-app.js" in page.text
        assert bot_token not in page.text

        now_ts = int(time.time())
        admin_init = _sign_webapp_init_data(bot_token, {"id": 999001, "username": "demo_admin"}, now_ts)
        stranger_init = _sign_webapp_init_data(bot_token, {"id": 888888, "username": "stranger"}, now_ts)
        expired_init = _sign_webapp_init_data(bot_token, {"id": 999001, "username": "demo_admin"}, now_ts - 90000)

        # 2. Auth enforcement
        assert client.post("/api/tg-admin/bootstrap").status_code == 401
        assert client.post("/api/tg-admin/bootstrap", headers={"X-Telegram-Init-Data": f"{admin_init}tamper"}).status_code == 401
        assert client.post("/api/tg-admin/bootstrap", headers={"X-Telegram-Init-Data": expired_init}).status_code == 401
        assert client.post("/api/tg-admin/bootstrap", headers={"X-Telegram-Init-Data": stranger_init}).status_code == 403

        # 3. Bootstrap succeeds and returns cover token + system stats
        headers = {"X-Telegram-Init-Data": admin_init}
        boot = client.post("/api/tg-admin/bootstrap", headers=headers)
        assert boot.status_code == 200
        boot_json = boot.json()
        assert boot_json["admin"]["id"] == 999001
        cover_token = boot_json["cover_token"]
        assert boot_json["system"]["counts"]["rj_works_count"] == 1

        # 4. Inspect work details, default cover, track list & track rename
        assert client.get("/api/tg-admin/default-cover?token=bad").status_code == 401
        dc = client.get(f"/api/tg-admin/default-cover?token={cover_token}")
        assert dc.status_code == 200
        assert dc.content == b"\xff\xd8\xff\xe0SAMPLE_DEFAULT_COVER"

        detail = client.get(f"/api/tg-admin/works/{work_id}", headers=headers)
        assert detail.status_code == 200
        detail_json = detail.json()
        assert len(detail_json["tracks"]) == 2
        audio_idx = next(t["file_index"] for t in detail_json["tracks"] if t["media_kind"] == "audio")
        img_idx = next(t["file_index"] for t in detail_json["tracks"] if t["media_kind"] == "image")

        bad_track_patch = client.patch(
            f"/api/tg-admin/works/{work_id}/tracks/{audio_idx}",
            headers=headers,
            json={"title": "   "},
        )
        assert bad_track_patch.status_code == 400

        renamed_track = client.patch(
            f"/api/tg-admin/works/{work_id}/tracks/{audio_idx}",
            headers=headers,
            json={"title": "01_重命名音轨.mp3"},
        )
        assert renamed_track.status_code == 200
        renamed_tracks = renamed_track.json()["item"]["tracks"]
        assert next(t for t in renamed_tracks if t["file_index"] == audio_idx)["title"] == "01_重命名音轨.mp3"

        # 5. List & Patch work (including clearing RJ, NSFW/release_date/manual lock, cover_action)
        listed = client.get(
            "/api/tg-admin/works",
            params={"scope": "rj", "q": "原始", "sort": "duration"},
            headers=headers,
        )
        assert listed.status_code == 200
        assert len(listed.json()["items"]) == 1

        patched = client.patch(
            f"/api/tg-admin/works/{work_id}",
            headers=headers,
            json={
                "title": "修改后的作品名",
                "rj_code": "",
                "circle_name": "示例社团",
                "vas": ["声优甲"],
                "tags": ["示例社团", "耳かき"],
                "nsfw": False,
                "release_date": "2026-12-01",
                "manual_edited": True,
                "cover_action": "default",
            },
        )
        assert patched.status_code == 200
        updated = patched.json()["item"]
        assert updated["title"] == "修改后的作品名"
        assert updated["rj_code"] is None
        assert updated["vas"] == ["声优甲"]
        assert updated["nsfw"] is False
        assert updated["age"] == "general"
        assert updated["release_date"] == "2026-12-01"
        assert updated["manual_edited"] is True
        assert updated["cover_mode"] == "default"

        # 6. Entity rename / merge (VA & Circle) + filter queries
        va_rename = client.post(
            "/api/tg-admin/entities/rename",
            headers=headers,
            json={"kind": "va", "old_name": "声优甲", "new_name": "声优甲(合并)"},
        )
        assert va_rename.status_code == 200
        assert va_rename.json()["affected"] >= 1
        assert "声优甲(合并)" in [v["va_name"] for v in va_rename.json()["facets"]["va_buckets"]]

        circle_rename = client.post(
            "/api/tg-admin/entities/rename",
            headers=headers,
            json={"kind": "circle", "old_name": "示例社团", "new_name": "新社团"},
        )
        assert circle_rename.status_code == 200
        assert circle_rename.json()["affected"] >= 1
        assert "新社团" in [c["circle_name"] for c in circle_rename.json()["facets"]["circle_buckets"]]

        filtered = client.get(
            "/api/tg-admin/works",
            params={"circle": "新社团", "va": "声优甲(合并)"},
            headers=headers,
        )
        assert filtered.status_code == 200
        assert len(filtered.json()["items"]) == 1

        # 7. Cover proxy requires valid short token & serves reset default cover
        assert client.get(f"/api/tg-admin/cover/{work_id}?token=bad").status_code == 401
        cov = client.get(f"/api/tg-admin/cover/{work_id}?token={cover_token}")
        assert cov.status_code == 200
        assert cov.content == b"\xff\xd8\xff\xe0SAMPLE_DEFAULT_COVER"

        # 8. Maintenance endpoints: cleanup-drafts, rebuild-fts & cache clear
        cleanup = client.post("/api/tg-admin/cleanup-drafts", headers=headers)
        assert cleanup.status_code == 200 and "removed" in cleanup.json()

        rebuilt = client.post("/api/tg-admin/rebuild-fts", headers=headers)
        assert rebuilt.status_code == 200 and rebuilt.json()["indexed"] == 1

        clr = client.post("/api/tg-admin/cache/clear", params={"target": "all"}, headers=headers)
        assert clr.status_code == 200

        # 9. Delete single track keeps work, deleting last track deletes parent work cleanly
        del_img = client.delete(
            f"/api/tg-admin/works/{work_id}/tracks/{img_idx}",
            params={"delete_channel": "false"},
            headers=headers,
        )
        assert del_img.status_code == 200 and del_img.json()["work_deleted"] is False

        del_audio = client.delete(
            f"/api/tg-admin/works/{work_id}/tracks/{audio_idx}",
            params={"delete_channel": "false"},
            headers=headers,
        )
        assert del_audio.status_code == 200 and del_audio.json()["work_deleted"] is True

        # 10. Seed two works sharing one RJ and verify duplicate_rj filter & work delete
        async def _seed_dups() -> tuple[int, int]:
            c = app.state.container
            w1 = await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=-1001,
                    msg_id=20,
                    grouped_id=None,
                    date_ts=1700000100,
                    edit_date_ts=None,
                    text="重复测试A\n编号：#RJ01108655",
                    media=MediaDescriptor(
                        media_kind="image",
                        title="cover_20.jpg",
                        ext="jpg",
                        mime_type="image/jpeg",
                        size=128,
                        duration=0.0,
                        tg_type="photo",
                        doc_id=200,
                        access_hash=2000,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"ref-200").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=-1001,
                    msg_id=21,
                    grouped_id=None,
                    date_ts=1700000110,
                    edit_date_ts=None,
                    text="",
                    media=MediaDescriptor(
                        media_kind="audio",
                        title="a.mp3",
                        ext="mp3",
                        mime_type="audio/mpeg",
                        size=2048,
                        duration=60.0,
                        tg_type="document",
                        doc_id=201,
                        access_hash=2010,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"ref-201").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            w2 = await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=-1001,
                    msg_id=22,
                    grouped_id=None,
                    date_ts=1700010000,
                    edit_date_ts=None,
                    text="重复测试B\n编号：#RJ01078794",
                    media=MediaDescriptor(
                        media_kind="image",
                        title="cover_22.jpg",
                        ext="jpg",
                        mime_type="image/jpeg",
                        size=128,
                        duration=0.0,
                        tg_type="photo",
                        doc_id=202,
                        access_hash=2020,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"ref-202").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=-1001,
                    msg_id=23,
                    grouped_id=None,
                    date_ts=1700010010,
                    edit_date_ts=None,
                    text="",
                    media=MediaDescriptor(
                        media_kind="audio",
                        title="b.mp3",
                        ext="mp3",
                        mime_type="audio/mpeg",
                        size=2048,
                        duration=60.0,
                        tg_type="document",
                        doc_id=203,
                        access_hash=2030,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"ref-203").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            return int(w1), int(w2)

        dup1, dup2 = client.portal.call(_seed_dups)
        assert dup1 != dup2
        assert client.patch(
            f"/api/tg-admin/works/{dup2}",
            headers=headers,
            json={"rj_code": "RJ01108655"},
        ).status_code == 200
        dups = client.get("/api/tg-admin/works", params={"issue": "duplicate_rj"}, headers=headers)
        assert dups.status_code == 200
        assert len(dups.json()["items"]) == 2

        # 11. Verify non-RJ VA directory aggregation & /api/tg-admin/voices/detail
        assert client.patch(
            f"/api/tg-admin/works/{dup1}",
            headers=headers,
            json={"rj_code": "", "vas": ["雪之下织雪"]},
        ).status_code == 200
        assert client.patch(
            f"/api/tg-admin/works/{dup2}",
            headers=headers,
            json={"rj_code": "", "vas": ["雪之下织雪"]},
        ).status_code == 200

        sys_after = client.get("/api/tg-admin/system", headers=headers)
        assert sys_after.status_code == 200
        va_bucket = next(v for v in sys_after.json()["facets"]["va_buckets"] if v["va_name"] == "雪之下织雪")
        assert va_bucket["work_count"] == 2
        assert va_bucket["track_count"] == 2
        assert va_bucket["audio_count"] == 2
        assert va_bucket["total_duration"] == 120

        va_detail = client.get("/api/tg-admin/voices/detail", params={"name": "雪之下织雪"}, headers=headers)
        assert va_detail.status_code == 200
        vd = va_detail.json()
        assert vd["va_name"] == "雪之下织雪"
        assert vd["work_count"] == 2
        assert vd["track_count"] == 2
        assert len(vd["items"]) == 2
        assert len(vd["works"]) == 2
        assert client.get("/api/tg-admin/voices/detail", params={"name": "不存在"}, headers=headers).status_code == 404

        deleted = client.delete(f"/api/tg-admin/works/{dup1}", params={"delete_channel": "false"}, headers=headers)
        assert deleted.status_code == 200 and deleted.json()["deleted"] is True
        deleted2 = client.delete(f"/api/tg-admin/works/{dup2}", params={"delete_channel": "false"}, headers=headers)
        assert deleted2.status_code == 200 and deleted2.json()["deleted"] is True

        # 12. Merge standalone pure-audio works under the same VA into one unified collection
        async def _seed_pure_audio_va() -> None:
            c = app.state.container
            w3 = await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=-1001,
                    msg_id=30,
                    grouped_id=None,
                    date_ts=1700020000,
                    edit_date_ts=None,
                    text="4月情景剧\n声优：#Flora圆圆",
                    media=MediaDescriptor(
                        media_kind="audio",
                        title="4月情景剧.mp3",
                        ext="mp3",
                        mime_type="audio/mpeg",
                        size=2048,
                        duration=90.0,
                        tg_type="document",
                        doc_id=301,
                        access_hash=3010,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"ref-301").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            if w3:
                await c.repo.seal_work(int(w3))
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=-1001,
                    msg_id=31,
                    grouped_id=None,
                    date_ts=1700030000,
                    edit_date_ts=None,
                    text="5月情景剧\n声优：#Flora圆圆",
                    media=MediaDescriptor(
                        media_kind="audio",
                        title="5月情景剧.mp3",
                        ext="mp3",
                        mime_type="audio/mpeg",
                        size=2048,
                        duration=110.0,
                        tg_type="document",
                        doc_id=302,
                        access_hash=3020,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"ref-302").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )

        client.portal.call(_seed_pure_audio_va)
        before_merge = client.get("/api/tg-admin/voices/detail", params={"name": "Flora圆圆"}, headers=headers).json()
        assert before_merge["work_count"] == 2
        assert before_merge["mergeable_audio_works"] == 2

        merged = client.post("/api/tg-admin/voices/merge", params={"name": "Flora圆圆"}, headers=headers)
        assert merged.status_code == 200
        mj = merged.json()
        assert mj["merged"] is True
        assert mj["merged_works"] == 2
        assert mj["detail"]["work_count"] == 1
        assert mj["detail"]["track_count"] == 2
        assert mj["detail"]["works"][0]["title"] == "Flora圆圆"

        del_merged = client.delete(
            f"/api/tg-admin/works/{mj['primary_work_id']}",
            params={"delete_channel": "false"},
            headers=headers,
        )
        assert del_merged.status_code == 200 and del_merged.json()["deleted"] is True

        after = client.get("/api/tg-admin/works", headers=headers).json()
        assert after["pagination"]["totalCount"] == 0

    # Verify start buttons include WebView with concise label when HTTPS public_base_url is set
    rows = _build_start_buttons(False, mini_app_url="https://media.example.com/tg-admin")
    assert rows is not None and len(rows) == 1
    assert rows[0][0].text == "打开管理"
    assert rows[0][0].type.url == "https://media.example.com/tg-admin"


def test_tg_admin_clear_default_cover_and_use_embedded_thumb(tmp_path: Path) -> None:
    bot_token = "123456:TEST_BOT_TOKEN"
    default_cover = tmp_path / "default_cover.jpg"
    default_cover.write_bytes(b"\xff\xd8\xff\xe0SAMPLE_DEFAULT_COVER")

    cfg = AppConfig(
        server=ServerConfig(
            auth_required=True,
            jwt_secret="tg_admin_test_secret_32_bytes_min_xx",
            public_base_url="https://media.example.com",
        ),
        users=[UserAccountConfig(username="admin", password="pw", group="administrator")],
        telegram=TelegramConfig(),
        storage=StorageConfig(
            db_path=str(tmp_path / "cover_override.db"),
            cover_cache_dir=str(tmp_path / "covers"),
            stream_disk_cache_dir=str(tmp_path / "stream_cache"),
            default_cover_path=str(default_cover),
        ),
        curator=CuratorConfig(
            enabled=True,
            bot_token=bot_token,
            admin_user_ids=[999001],
        ),
    )

    class _FakePool:
        def status_snapshot(self) -> list[dict]:
            return []

        async def download_cover_bytes(
            self, chat_id: int, msg_id: int, *, is_photo: bool = True, thumb_size_type: str = ""
        ) -> bytes:
            assert msg_id == 501
            assert is_photo is False
            assert thumb_size_type == "m"
            return b"\xff\xd8\xff\xe0EMBEDDED_AUDIO_THUMB"

        async def stop(self) -> None:
            return None

    app = create_app(cfg, enable_telegram=False)
    with TestClient(app) as client:
        app.state.container.tg_pool = _FakePool()  # type: ignore[assignment]
        init_data = _sign_webapp_init_data(bot_token, {"id": 999001, "username": "demo_admin"}, int(time.time()))
        boot = client.post("/api/tg-admin/bootstrap", headers={"X-Telegram-Init-Data": init_data}).json()
        headers = {"X-Telegram-Init-Data": init_data}
        cover_token = boot["cover_token"]
        api_login = client.post("/api/auth/me", json={"name": "admin", "password": "pw"}).json()
        api_headers = {"Authorization": f"Bearer {api_login['token']}"}

        async def _seed() -> int:
            c = app.state.container
            wid = await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=-1001,
                    msg_id=501,
                    grouped_id=None,
                    date_ts=1700050000,
                    edit_date_ts=None,
                    text="夜猫录播\n声优：#ヨルシカ",
                    media=MediaDescriptor(
                        media_kind="audio",
                        title="umeki.flac",
                        ext="flac",
                        mime_type="audio/flac",
                        size=4096,
                        duration=200.0,
                        tg_type="document",
                        doc_id=5001,
                        access_hash=50001,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"ref-5001").decode("ascii"),
                        has_thumb=True,
                        thumb_size_type="m",
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            assert wid is not None
            return wid

        wid = client.portal.call(_seed)

        detail = client.get(f"/api/tg-admin/works/{wid}", headers=headers).json()
        assert detail["cover_mode"] == "default"
        assert detail["has_own_cover"] is True
        assert detail["own_cover_kind"] == "thumb"
        assert detail["cover_override"] == ""

        # Audit issue filter default_with_own & facets counts
        sys_before = client.get("/api/tg-admin/system", headers=headers).json()
        assert sys_before["facets"]["default_with_own_count"] == 1
        assert {"va_name": "ヨルシカ", "work_count": 1} in sys_before["facets"]["all_va_counts"]
        issue_list = client.get("/api/tg-admin/works", params={"scope": "all", "issue": "default_with_own"}, headers=headers).json()
        assert [it["id"] for it in issue_list["items"]] == [wid]

        # UI HTML check: streamlined layout without '全部检索'
        ui_html = client.get("/tg-admin").text
        assert "全部检索" not in ui_html
        assert "制作社团" in ui_html and "声优 / 歌手" in ui_html and "内容标签" in ui_html

        # Default behavior uses configured local default cover rather than track thumb.
        assert client.get(f"/api/cover/{wid}", headers=api_headers).content == b"\xff\xd8\xff\xe0SAMPLE_DEFAULT_COVER"
        dir_before = client.get("/api/directories", params={"path": "ヨルシカ"}, headers=api_headers).json()
        assert dir_before["items"][0]["artworkUrl"] == "/api/cover/default"

        # Live preview with override=own shows embedded thumb before saving and sends no-store cache header.
        preview = client.get(f"/api/tg-admin/cover/{wid}?token={cover_token}&override=own")
        assert preview.status_code == 200
        assert preview.headers.get("Cache-Control") == "no-store"
        assert preview.content == b"\xff\xd8\xff\xe0EMBEDDED_AUDIO_THUMB"

        # Save cover_action='own' clears default fallback override.
        patched_own = client.patch(
            f"/api/tg-admin/works/{wid}",
            headers=headers,
            json={"cover_action": "own", "manual_edited": True},
        ).json()["item"]
        assert patched_own["cover_override"] == "own"
        assert patched_own["cover_mode"] == "thumb"
        assert client.get(f"/api/cover/{wid}", headers=api_headers).content == b"\xff\xd8\xff\xe0EMBEDDED_AUDIO_THUMB"
        dir_own = client.get("/api/directories", params={"path": "ヨルシカ"}, headers=api_headers).json()
        assert dir_own["items"][0]["artworkUrl"] == f"/api/cover/{wid}"

        # Switching back to 'default' restores default cover while keeping has_own_cover detectable via fallback.
        patched_def = client.patch(
            f"/api/tg-admin/works/{wid}",
            headers=headers,
            json={"cover_action": "default"},
        ).json()["item"]
        assert patched_def["cover_mode"] == "default"
        assert patched_def["has_own_cover"] is True
        assert client.get(f"/api/cover/{wid}", headers=api_headers).content == b"\xff\xd8\xff\xe0SAMPLE_DEFAULT_COVER"


def test_tg_admin_va_alias_lifecycle_and_channel_caption_sync(tmp_path: Path) -> None:
    bot_token = "123456:TEST_BOT_TOKEN"
    cfg = AppConfig(
        server=ServerConfig(
            auth_required=True,
            jwt_secret="tg_admin_test_secret_32_bytes_min_xx",
            public_base_url="https://media.example.com",
        ),
        users=[UserAccountConfig(username="admin", password="pw", group="administrator")],
        telegram=TelegramConfig(),
        storage=StorageConfig(
            db_path=str(tmp_path / "sync_alias.db"),
            cover_cache_dir=str(tmp_path / "covers"),
            stream_disk_cache_dir=str(tmp_path / "stream_cache"),
        ),
        curator=CuratorConfig(
            enabled=True,
            bot_token=bot_token,
            admin_user_ids=[999001],
        ),
    )

    edited_calls: list[tuple[int, int, str]] = []

    class _FakeUserClient:
        async def get_entity(self, chat_id: int):
            return chat_id

        async def edit_message(self, entity, msg_id: int, text: str, **kwargs):
            edited_calls.append((int(entity), int(msg_id), text))
            return None

    class _FakePool:
        def __init__(self) -> None:
            self.user_client = _FakeUserClient()

        def status_snapshot(self) -> list[dict]:
            return []

        async def stop(self) -> None:
            return None

    app = create_app(cfg, enable_telegram=False)
    with TestClient(app) as client:
        container = app.state.container
        container.tg_pool = _FakePool()  # type: ignore[assignment]
        init_data = _sign_webapp_init_data(bot_token, {"id": 999001, "username": "demo_admin"}, int(time.time()))
        headers = {"X-Telegram-Init-Data": init_data}

        async def _seed() -> int:
            await container.repo.upsert_channel_message(
                chat_id=-100123,
                msg_id=100,
                grouped_id=None,
                date_ts=1700000000,
                edit_date_ts=None,
                text="旧标题\n声优：#别名A",
                msg_kind="photo",
                media_json={"media_kind": "image"},
                work_id=None,
            )
            return await container.repo.save_work_bundle(
                existing_work_id=None,
                chat_id=-100123,
                anchor_msg_id=100,
                state="sealed",
                rj_code="RJ01888111",
                source_id="RJ01888111",
                title="旧标题",
                raw_text="旧标题\n编号：#RJ01888111\n声优：#别名A",
                circle_name="TG精选",
                age="adult",
                nsfw=1,
                release_date="2026-12-18",
                has_subtitle=False,
                duration=120,
                cover_msg_id=100,
                cover_kind="photo",
                created_at=1700000000,
                tag_names=["TG精选", "舔耳"],
                va_names=["别名A"],
                tracks=[
                    {
                        "chat_id": -100123,
                        "msg_id": 101,
                        "media_kind": "audio",
                        "title": "01.mp3",
                        "ext": "mp3",
                        "mime_type": "audio/mpeg",
                        "size": 1024,
                        "duration": 120.0,
                        "doc_id": 7001,
                        "access_hash": 7001,
                        "dc_id": 4,
                        "file_reference": b"r",
                    }
                ],
                attached_msg_ids=[100, 101],
            )

        wid = client.portal.call(_seed)

        # 1. Rename VA "别名A" -> "声优A" remembers alias + cascades cleanly
        ren = client.post(
            "/api/tg-admin/entities/rename",
            headers=headers,
            json={"kind": "va", "old_name": "别名A", "new_name": "声优A", "remember_alias": True},
        )
        assert ren.status_code == 200
        assert ren.json()["affected"] == 1
        aliases = client.get("/api/tg-admin/va-aliases", headers=headers).json()["items"]
        assert len(aliases) == 1
        assert aliases[0]["canonical_name"] == "声优A"
        akey = aliases[0]["alias_key"]

        # 2. PATCH work with sync_channel=True edits original Telegram post caption
        patched = client.patch(
            f"/api/tg-admin/works/{wid}",
            headers=headers,
            json={"title": "精修后标题", "vas": ["声优A"], "tags": ["舔耳", "纯爱"], "sync_channel": True},
        )
        assert patched.status_code == 200
        p_json = patched.json()
        assert p_json["channel_synced"] is True
        assert len(edited_calls) == 1
        chat_id_called, msg_id_called, new_html = edited_calls[0]
        assert chat_id_called == -100123 and msg_id_called == 100
        assert "<b>精修后标题</b>" in new_html
        assert "编号：#RJ01888111" in new_html
        assert "声优：#声优A" in new_html
        assert "#纯爱" in new_html

        # 3. UI HTML + split static CSS/JS serve 3-mode viewport hooks, concise issue text, and controls; alias rule can be deleted
        html_text = client.get("/tg-admin").text
        css_res = client.get("/static/console.css")
        js_res = client.get("/static/console.js")
        assert css_res.status_code == 200 and js_res.status_code == 200
        bundle_text = html_text + "\n" + css_res.text + "\n" + js_res.text
        assert "syncChannelCheck" in bundle_text
        assert "rememberAliasCheck" in bundle_text
        assert "syncTgViewport" in bundle_text
        assert "edgeFadeTop" in bundle_text and "edgeFadeBottom" in bundle_text
        assert "viewportModeBtn" in bundle_text
        assert "tg-fullscreen" in bundle_text and "tg-compact" in bundle_text
        assert "检测到自带图" in bundle_text
        assert "用默认封面但检测到自带图" not in bundle_text
        assert "cleanupDraftsBtn" in bundle_text
        for hook in (
            'data-theme="light"',
            "themeToggleBtn",
            "gateThemeBtn",
            "viewModeSeg",
            "quickFilterRow",
            "nowPlayingBackdrop",
            "grid-card",
            "prefers-color-scheme",
        ):
            assert hook in bundle_text
        assert "rebuildFtsBtn" in bundle_text
        assert "sendBackupBtn" in bundle_text
        assert "editReleaseDate" in bundle_text
        assert "videoPlayer" in bundle_text
        assert "dirModeCard" in bundle_text and "editDirFolderName" in bundle_text

        # 3b. Mini App PATCH toggles directory mode between flat and named subfolder
        patched_sub = client.patch(
            f"/api/tg-admin/works/{wid}",
            headers=headers,
            json={"rj_code": "", "dir_mode": "subfolder", "dir_folder_name": "声优A", "sync_channel": False},
        )
        assert patched_sub.status_code == 200
        assert patched_sub.json()["item"]["dir_mode"] == "subfolder"
        assert patched_sub.json()["item"]["dir_folder_name"] == "声优A"
        sub_entries, _ = client.portal.call(lambda: container.repo.list_directories(path="声优A"))
        assert len(sub_entries) == 1 and sub_entries[0]["type"] == "folder" and sub_entries[0]["name"] == "声优A"

        patched_flat = client.patch(
            f"/api/tg-admin/works/{wid}",
            headers=headers,
            json={"dir_mode": "flat", "dlsite_status": "done", "sync_channel": False},
        )
        assert patched_flat.status_code == 200
        assert patched_flat.json()["item"]["dir_mode"] == "flat"
        assert patched_flat.json()["item"]["dlsite_status"] == "done"

        # Verify batch mark-all-done + SQLite persistence across container restart
        mark_all = client.post("/api/tg-admin/dlsite-mark-all-done", headers=headers, json={})
        assert mark_all.status_code == 200
        assert client.portal.call(lambda: container.repo.admin_facets())["dlsite_missing_count"] == 0
        flat_entries, _ = client.portal.call(lambda: container.repo.list_directories(path="声优A"))
        assert len(flat_entries) == 1 and flat_entries[0]["type"] == "audio"

        # 4. POST /api/tg-admin/backup delegates cleanly to curator_bot.send_hot_backup_to
        class _FakeCurator:
            def __init__(self) -> None:
                self.called_uid = 0

            async def send_hot_backup_to(self, uid: int) -> dict:
                self.called_uid = uid
                return {"sent": True, "size_kb": 42}

            async def stop(self) -> None:
                return None

        fake_cur = _FakeCurator()
        container.curator_bot = fake_cur
        bak_res = client.post("/api/tg-admin/backup", headers=headers)
        assert bak_res.status_code == 200
        assert bak_res.json()["size_kb"] == 42
        assert fake_cur.called_uid == 999001

        del_al = client.delete(f"/api/tg-admin/va-aliases/{akey}", headers=headers)
        assert del_al.status_code == 200
        assert del_al.json()["items"] == []


def test_web_console_dual_auth_lyrics_and_backup_download(tmp_path: Path) -> None:
    import io
    import zipfile

    cfg = AppConfig(
        server=ServerConfig(
            auth_required=True,
            jwt_secret="web_console_secret_32_bytes_min_1234",
            public_base_url="https://media.example.com",
        ),
        users=[
            UserAccountConfig(username="admin", password="admin_pw_strong", group="administrator"),
            UserAccountConfig(username="viewer", password="viewer_pw_strong", group="user"),
        ],
        telegram=TelegramConfig(),
        storage=StorageConfig(
            db_path=str(tmp_path / "web_console.db"),
            cover_cache_dir=str(tmp_path / "covers"),
            stream_disk_cache_dir=str(tmp_path / "stream_cache"),
        ),
        curator=CuratorConfig(enabled=False, bot_token="", admin_user_ids=[]),
    )

    app = create_app(cfg, enable_telegram=False)
    with TestClient(app) as client:
        c = app.state.container

        async def _seed() -> int:
            wid = await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=-1001,
                    msg_id=10,
                    grouped_id=None,
                    date_ts=1700000000,
                    edit_date_ts=None,
                    text="声优：#花泽\n测试音声",
                    media=MediaDescriptor(
                        media_kind="audio",
                        title="01_main.mp3",
                        ext="mp3",
                        mime_type="audio/mpeg",
                        size=4096,
                        duration=120.0,
                        tg_type="document",
                        doc_id=501,
                        access_hash=5001,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"ref-501").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            await c.grouper.ingest_message(
                parse_message_record(
                    chat_id=-1001,
                    msg_id=11,
                    grouped_id=None,
                    date_ts=1700000005,
                    edit_date_ts=None,
                    text="",
                    media=MediaDescriptor(
                        media_kind="subtitle",
                        title="01_main.lrc",
                        ext="lrc",
                        mime_type="text/plain",
                        size=len("[00:01.50]测试第一句\n[00:05.00]测试第二句".encode("gb18030")),
                        duration=0.0,
                        tg_type="document",
                        doc_id=502,
                        access_hash=5002,
                        dc_id=4,
                        file_reference_b64=base64.b64encode(b"ref-502").decode("ascii"),
                    ),
                    parser_cfg=c.config.parser,
                )
            )
            return int(wid)

        wid = client.portal.call(_seed)

        # 1. Root /, /admin, /tg-admin all serve the unified console HTML
        for route in ("/", "/admin", "/tg-admin"):
            r = client.get(route)
            assert r.status_code == 200
            assert "webLoginForm" in r.text
            assert "miniPlayerBar" in r.text
            assert "downloadBackupBtn" in r.text
            assert "KoeRelay · Copyright © 2026 Aizawa" in r.text
            assert "https://github.com/NeiroProjectX/KoeRelay" in r.text
            assert "/static/brand-witch.jpg" in r.text

        # 1b. Brand witch icons & favicon endpoints serve valid images
        for asset_path, mime in (
            ("/favicon.ico", "image/png"),
            ("/static/favicon.png", "image/png"),
            ("/static/apple-touch-icon.png", "image/png"),
            ("/static/brand-witch.jpg", "image/jpeg"),
        ):
            ares = client.get(asset_path)
            assert ares.status_code == 200
            assert ares.headers["content-type"].startswith(mime)
            assert len(ares.content) > 1000

        # 2. Non-admin JWT rejected with 403; admin JWT succeeds on bootstrap & exposes telemetry
        viewer_tok = client.post("/api/auth/me", json={"name": "viewer", "password": "viewer_pw_strong"}).json()["token"]
        assert client.post("/api/tg-admin/bootstrap", headers={"Authorization": f"Bearer {viewer_tok}"}).status_code == 403

        admin_tok = client.post("/api/auth/me", json={"name": "admin", "password": "admin_pw_strong"}).json()["token"]
        web_headers = {"Authorization": f"Bearer {admin_tok}"}
        boot = client.post("/api/tg-admin/bootstrap", headers=web_headers)
        assert boot.status_code == 200
        boot_json = boot.json()
        assert boot_json["admin"]["auth_mode"] == "web"
        assert boot_json["admin"]["username"] == "admin"
        sys_info = boot_json["system"]
        assert "uptime_sec" in sys_info["host"]
        assert sys_info["host"]["disk_total_bytes"] > 0
        assert "total_read_bytes" in sys_info["traffic"]
        assert sys_info["counts"]["total_media_bytes"] >= 1024

        # 2b. Granular cache clear targets ("ram", "disk", "cover")
        for tgt in ("ram", "disk", "cover"):
            cres = client.post(f"/api/tg-admin/cache/clear?target={tgt}", headers=web_headers, json={})
            assert cres.status_code == 200
            assert cres.json()["target"] == tgt

        # 3. Synced LRC endpoint decodes GBK/GB18030 and parses timestamps cleanly
        lrc_bytes = "[00:01.50]测试第一句\n[00:05.00]测试第二句".encode("gb18030")

        async def _fake_fetcher(dc_id, loc, offset: int, limit: int, prefer_user: bool) -> bytes:
            return lrc_bytes[offset : offset + limit]

        c.chunk_engine._chunk_fetcher = _fake_fetcher
        lrc_res = client.get(f"/api/tg-admin/works/{wid}/lyrics/11", headers=web_headers)
        assert lrc_res.status_code == 200
        lines = lrc_res.json()["lines"]
        assert len(lines) == 2
        assert lines[0] == {"time": 1.5, "text": "测试第一句"}
        assert lines[1] == {"time": 5.0, "text": "测试第二句"}

        # 4. Direct browser backup download returns sanitized zip
        bak = client.get("/api/tg-admin/backup/download", headers=web_headers)
        assert bak.status_code == 200
        assert bak.headers["content-type"].startswith("application/zip")
        with zipfile.ZipFile(io.BytesIO(bak.content), "r") as zf:
            names = set(zf.namelist())
            assert {"koerelay.db", "config.redacted.json"}.issubset(names)
            cfg_dump = json.loads(zf.read("config.redacted.json").decode("utf-8"))
            assert cfg_dump["server"]["jwt_secret"] == "***REDACTED***"
            assert cfg_dump["users"][0]["password"] == "***REDACTED***"
