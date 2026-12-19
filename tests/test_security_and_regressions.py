import asyncio
import hashlib
import hmac
import io
import json
from pathlib import Path
import time
import types
from urllib.parse import urlencode
import zipfile

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
import pytest

from koerelay.api.app import create_app
from koerelay.api.auth import (
    _LOGIN_FAILURES,
    _LOGIN_LOCKOUTS,
    create_jwt,
    hash_password,
    validate_security_config,
)
from koerelay.api.routes.media import parse_byte_range
from koerelay.api.routes.tg_admin import verify_telegram_webapp_init_data
from koerelay.config import (
    AppConfig,
    ChannelConfig,
    CuratorConfig,
    MetadataConfig,
    ParserConfig,
    ServerConfig,
    StorageConfig,
    TelegramConfig,
    UserAccountConfig,
)
from koerelay.db.repository import DatabaseRepository, TrackLocation
from koerelay.logging_setup import _redact
from koerelay.metadata.dlsite import DLsiteMetadataClient
from koerelay.parser.grouper import ChannelWorkGrouper, parse_message_record
from koerelay.parser.media_classifier import classify_telethon_message
from koerelay.parser.models import MediaDescriptor
from koerelay.parser.text_cleaner import (
    clean_media_filename,
    extract_rj_code,
    is_seal_message,
    is_skip_message,
)
from koerelay.telegram.chunk_engine import MTProtoChunkEngine
from koerelay.telegram.client_pool import PoolClientSlot, TelegramClientPool
from koerelay.telegram.curator_bot import CuratorBotService
from koerelay.telegram.sync_worker import ChannelSyncWorker
from scripts.decrypt_backup import decrypt_backup_bytes

CHAT_ID = -100777666555


def _make_app_cfg(tmp_path: Path, *, auth_required: bool = True, jwt_secret: str = "x9K!mQ7#pL2$vR8@zW4&nF") -> AppConfig:
    return AppConfig(
        server=ServerConfig(
            host="127.0.0.1",
            port=8888,
            public_base_url="https://media.example.com",
            auth_required=auth_required,
            jwt_secret=jwt_secret,
            jwt_expire_days=7,
        ),
        users=[
            UserAccountConfig(
                username="admin_user",
                password=hash_password("strong-pass-1"),
                group="administrator",
            ),
            UserAccountConfig(
                username="viewer",
                password=hash_password("viewer-pass-1"),
                group="user",
            ),
        ],
        telegram=TelegramConfig(channel=ChannelConfig(chat_id=CHAT_ID, alias_tag="TG精选")),
        storage=StorageConfig(
            db_path=str(tmp_path / "koerelay.db"),
            cover_cache_dir=str(tmp_path / "covers"),
            stream_chunk_cache_mb=8,
            stream_chunk_size_kb=64,
        ),
        parser=ParserConfig(),
        metadata=MetadataConfig(dlsite_enabled=False),
    )


def _audio_media(doc_id: int, filename: str, size: int = 4096) -> MediaDescriptor:
    return MediaDescriptor(
        media_kind="audio",
        title=filename,
        ext="mp3",
        mime_type="audio/mpeg",
        size=size,
        duration=45.0,
        tg_type="document",
        doc_id=doc_id,
        access_hash=doc_id + 100,
        dc_id=1,
        file_reference_b64="cmVm",
        has_thumb=False,
        thumb_size_type="",
    )


def _photo_media(photo_id: int) -> MediaDescriptor:
    return MediaDescriptor(
        media_kind="image",
        title=f"cover_{photo_id}.jpg",
        ext="jpg",
        mime_type="image/jpeg",
        size=2048,
        duration=0.0,
        tg_type="photo",
        doc_id=photo_id,
        access_hash=photo_id + 50,
        dc_id=1,
        file_reference_b64="cGhvdG8tcmVm",
        has_thumb=False,
        thumb_size_type="y",
    )


@pytest.mark.asyncio
async def test_parser_seal_prose_safety_rj_priority_and_stale_guard(tmp_path: Path) -> None:
    cfg = ParserConfig()
    # 1. Pure punctuation seal '---' must produce msg_kind='seal' (not ignored)
    seal_parsed = parse_message_record(
        chat_id=CHAT_ID,
        msg_id=10,
        grouped_id=None,
        date_ts=1700000010,
        edit_date_ts=None,
        text="---",
        media=None,
        parser_cfg=cfg,
    )
    assert seal_parsed.msg_kind == "seal"

    # 2. Inline prose '---' must not misfire as seal
    assert is_seal_message("前文 --- 后文补充说明", has_media=False, seal_markers=cfg.seal_markers) is False
    assert is_seal_message("第一段\n---\n第二段", has_media=False, seal_markers=cfg.seal_markers) is False

    # 3. Skip markers respect boundary (don't swallow '#公告栏' when marker is '#公告') and skip media announcements
    assert is_skip_message("#公告栏 今日精选", skip_markers=cfg.skip_markers) is False
    assert is_skip_message("#公告：今晚停更", skip_markers=cfg.skip_markers) is True
    ad_photo = parse_message_record(
        chat_id=CHAT_ID,
        msg_id=11,
        grouped_id=None,
        date_ts=1700000011,
        edit_date_ts=None,
        text="#公告：维护通知",
        media=_photo_media(900),
        parser_cfg=cfg,
    )
    assert ad_photo.msg_kind == "ignored"

    # 4. Structured RJ line beats incidental mention in synopsis
    text_with_ref = "前作 RJ000001 的续篇\n编号：RJ01234567\nCV: 某声优"
    assert extract_rj_code(text_with_ref) == "RJ01234567"

    # 5. Stale out-of-order msg_id < open anchor does not pollute newer work; deleting seal restores open state
    repo = DatabaseRepository(tmp_path / "grouper.db")
    await repo.init()
    grouper = ChannelWorkGrouper(repo, cfg)
    try:
        w1 = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=99,
                grouped_id=None,
                date_ts=1700000990,
                edit_date_ts=None,
                text="编号：RJ01234567 最新作品\nCV: 声优A",
                media=_photo_media(99),
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=100,
                grouped_id=None,
                date_ts=1700001000,
                edit_date_ts=None,
                text="",
                media=_audio_media(100, "01.mp3"),
                parser_cfg=cfg,
            )
        )
        assert w1 is not None
        row_open = repo._require_conn().execute(
            "SELECT state FROM works WHERE id = ?", (w1,)
        ).fetchone()
        assert row_open is not None and row_open["state"] == "open"
        # Older backfilled message (msg_id=5 < 99) must not attach to newer open work w1
        w_old = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=5,
                grouped_id=None,
                date_ts=1700000005,
                edit_date_ts=None,
                text="早期遗漏补录 #历史",
                media=_audio_media(5, "old.mp3"),
                parser_cfg=cfg,
            )
        )
        assert w_old is not None and w_old != w1
        assert await repo.get_open_work_id(CHAT_ID) == w1
        seal_parsed_101 = parse_message_record(
            chat_id=CHAT_ID,
            msg_id=101,
            grouped_id=None,
            date_ts=1700001010,
            edit_date_ts=None,
            text="---",
            media=None,
            parser_cfg=cfg,
        )
        await grouper.ingest_message(seal_parsed_101)
        assert seal_parsed_101.msg_kind == "seal"
        row_sealed = repo._require_conn().execute(
            "SELECT state FROM works WHERE id = ?", (w1,)
        ).fetchone()
        assert row_sealed is not None and row_sealed["state"] == "sealed"
        await grouper.handle_delete(CHAT_ID, [101])
        row_reopened = repo._require_conn().execute(
            "SELECT state FROM works WHERE id = ?", (w1,)
        ).fetchone()
        assert row_reopened is not None and row_reopened["state"] == "open"
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_va_merge_preserves_reviews_playlists_and_better_random(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "merge.db")
    await repo.init()
    cfg = ParserConfig()
    grouper = ChannelWorkGrouper(repo, cfg)
    try:
        w1 = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=10,
                grouped_id=None,
                date_ts=1700000010,
                edit_date_ts=None,
                text="归档一\n声优: 同一声优",
                media=_audio_media(10, "a1.mp3"),
                parser_cfg=cfg,
            )
        )
        await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=11,
                grouped_id=None,
                date_ts=1700000011,
                edit_date_ts=None,
                text="#结束",
                media=None,
                parser_cfg=cfg,
            )
        )
        w2 = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=20,
                grouped_id=None,
                date_ts=1700000020,
                edit_date_ts=None,
                text="归档二\n声优: 同一声优",
                media=_audio_media(20, "a2.mp3"),
                parser_cfg=cfg,
            )
        )
        assert w1 is not None and w2 is not None and w1 != w2

        # Attach review & playlist to source work (w2 or older) before merging
        pl = await repo.create_playlist("demo", name="Favs")
        await repo.add_works_to_playlist("demo", pl["id"], [w2])
        await repo.upsert_review("demo", w2, rating=5, review_text="nice", progress="listened")

        merged = await repo.admin_merge_voice_works("同一声优")
        assert merged is not None
        survivor_id = int(merged["primary_work_id"])
        assert await repo.get_work(w2 if survivor_id == w1 else w1) is None

        survivor = await repo.get_work(survivor_id, user_name="demo")
        assert survivor is not None
        assert survivor["userRating"] == 5
        assert survivor["review_text"] == "nice"
        pl_detail = await repo.get_playlist_detail("demo", pl["id"])
        assert pl_detail is not None
        _, pl_works = pl_detail
        assert len(pl_works) == 1 and pl_works[0]["id"] == survivor_id

        # Check betterRandom & total_duration & multi-range header
        items_br, total_br = await repo.list_works(
            page=1, page_size=20, order="betterRandom", sort="desc", subtitle=0, nsfw=None
        )
        assert total_br == 1 and len(items_br) == 1
        items_dur, _ = await repo.list_works(
            page=1, page_size=20, order="total_duration", sort="desc", subtitle=0, nsfw=None
        )
        assert len(items_dur) == 1
        assert parse_byte_range("bytes=0-9, 20-29", 100) == (0, 9)
    finally:
        await repo.close()


@pytest.mark.asyncio
async def test_chunk_engine_short_read_and_photo_cache_isolation(tmp_path: Path) -> None:
    repo = DatabaseRepository(tmp_path / "chunk.db")
    await repo.init()

    async def short_fetcher(dc_id, loc, offset: int, limit: int, prefer_user: bool) -> bytes:
        # Truncate after initial chunk: photos tolerate EOF once bytes > 0, documents must fail short reads.
        if offset > 0:
            return b""
        if loc.__class__.__name__ == "InputDocumentFileLocation":
            return b"short"
        return b"\xff\xd8\xff\xe0" + b"X" * 100

    engine = MTProtoChunkEngine(
        pool=None,
        repo=repo,
        cache_max_mb=2,
        disk_cache_max_mb=2,
        disk_cache_dir=tmp_path / "chunks",
        chunk_size_kb=64,
        prefetch_blocks=0,
        chunk_fetcher=short_fetcher,
    )
    doc_track = TrackLocation(
        work_id=1,
        file_index=1,
        chat_id=CHAT_ID,
        msg_id=1,
        media_kind="audio",
        title="t.mp3",
        ext="mp3",
        mime_type="audio/mpeg",
        size=1024,
        duration=10.0,
        tg_type="document",
        doc_id=555,
        access_hash=1,
        dc_id=1,
        file_reference=b"r",
        file_ref_updated_at=0,
        thumb_size_type="",
    )
    photo_track = TrackLocation(
        work_id=1,
        file_index=0,
        chat_id=CHAT_ID,
        msg_id=1,
        media_kind="image",
        title="c.jpg",
        ext="jpg",
        mime_type="image/jpeg",
        size=512,
        duration=0.0,
        tg_type="photo",
        doc_id=555,
        access_hash=1,
        dc_id=1,
        file_reference=b"r",
        file_ref_updated_at=0,
        thumb_size_type="y",
    )

    # Photo variant loads cleanly into cache; document with same doc_id must NOT reuse photo cache and must fail short read
    photo_data = b"".join([c async for c in engine.stream_range(photo_track, 0, 103)])
    assert photo_data.startswith(b"\xff\xd8\xff\xe0")

    with pytest.raises((ConnectionError, RuntimeError)):
        async for _ in engine.stream_range(doc_track, 0, 1023):
            pass
    await repo.close()


@pytest.mark.asyncio
async def test_dlsite_waf_retry_and_cover_validation() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "product.json" in str(request.url):
            return httpx.Response(403, text="<html>WAF</html>")
        if str(request.url) == "https://img.dlsite.jp/bad.jpg":
            return httpx.Response(200, content=b"<html>not an image</html>")
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    client = DLsiteMetadataClient(MetadataConfig(dlsite_enabled=True))
    client._client = httpx.AsyncClient(transport=transport)
    try:
        status, meta = await client.fetch_work("RJ01234567")
        assert status == "failed" and meta is None
        assert await client.download_cover("https://evil.example/a.jpg") is None
        assert await client.download_cover("http://img.dlsite.jp/a.jpg") is None
        assert await client.download_cover("https://img.dlsite.jp/bad.jpg") is None
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_auth_hardening_logging_and_encrypted_backup(tmp_path: Path) -> None:
    # 1. Weak secret rejected by validate_security_config
    weak_cfg = _make_app_cfg(tmp_path, auth_required=True, jwt_secret="aaaaaaaaaaaaaaaaaaaa")
    assert validate_security_config(weak_cfg)

    # 2. Anonymous mode grants 'user', never 'administrator', and blocks admin routes
    anon_cfg = _make_app_cfg(tmp_path / "anon", auth_required=False)
    app_anon = create_app(anon_cfg, enable_telegram=False)
    with TestClient(app_anon) as client_anon:
        res_admin = client_anon.get("/api/admin/stats")
        assert res_admin.status_code == 403

    # 3. Login rate limiter (10 fails -> 429), JWT password version invalidation, log redaction
    _LOGIN_FAILURES.clear()
    _LOGIN_LOCKOUTS.clear()
    auth_cfg = _make_app_cfg(tmp_path / "auth", auth_required=True)
    app = create_app(auth_cfg, enable_telegram=False)
    with TestClient(app) as client:
        for _ in range(10):
            r = client.post("/api/auth/me", json={"name": "admin_user", "password": "wrong"})
            assert r.status_code == 401
        r_locked = client.post("/api/auth/me", json={"name": "admin_user", "password": "wrong"})
        assert r_locked.status_code == 429

        # Legacy token without 'ver' and token with mismatched 'ver' are both rejected cleanly
        legacy_no_ver = create_jwt(
            "admin_user",
            "administrator",
            auth_cfg.server.jwt_secret,
            7,
        )
        assert client.get("/api/works", headers={"Authorization": f"Bearer {legacy_no_ver}"}).status_code == 401

        stale_token = create_jwt(
            "admin_user",
            "administrator",
            auth_cfg.server.jwt_secret,
            7,
            pw_ver="000000000000",
        )
        r_stale = client.get("/api/works", headers={"Authorization": f"Bearer {stale_token}"})
        assert r_stale.status_code == 401

        # Spoofing left-most X-Forwarded-For cannot bypass lockout when rightmost hop / X-Real-IP matches proxy
        for idx in range(10):
            r = client.post(
                "/api/auth/me",
                json={"name": "admin_user", "password": "wrong"},
                headers={"X-Forwarded-For": f"10.0.0.{idx}, 198.51.100.2"},
            )
            assert r.status_code == 401
        r_xff_locked = client.post(
            "/api/auth/me",
            json={"name": "admin_user", "password": "wrong"},
            headers={"X-Forwarded-For": "203.0.113.99, 198.51.100.2"},
        )
        assert r_xff_locked.status_code == 429
    _LOGIN_FAILURES.clear()
    _LOGIN_LOCKOUTS.clear()

    # 4. initData future timestamp & stale timestamp (>3600s) rejected
    bot_token = "123456789:ABCDEFGH_test_bot_token_12345"
    now = int(time.time())
    for bad_ts in (now + 120, now - 4000):
        fields = {"auth_date": str(bad_ts), "user": json.dumps({"id": 42})}
        dcs = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
        sk = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
        fields["hash"] = hmac.new(sk, dcs.encode(), hashlib.sha256).hexdigest()
        with pytest.raises(HTTPException) as ei:
            verify_telegram_webapp_init_data(urlencode(fields), bot_token, [42], now_ts=now)
        assert ei.value.status_code == 401

    # 5. Query token log redaction
    assert _redact("GET /api/cover/1?token=abc.def.ghi&foo=1") == "GET /api/cover/1?token=<redacted-token>&foo=1"

    # 6. Encrypted hot backup (.krbak) + decrypt_backup_bytes roundtrip
    repo = DatabaseRepository(tmp_path / "bak.db")
    await repo.init()
    sent_files: list[tuple[int, bytes, str]] = []

    class _DummyBotClient:
        def is_connected(self) -> bool:
            return True

        async def send_file(self, uid: int, file: str, caption: str = "", parse_mode: str = ""):
            sent_files.append((uid, Path(file).read_bytes(), Path(file).name))

    app_cfg = _make_app_cfg(tmp_path / "bak_cfg")
    curator_cfg = CuratorConfig(enabled=True, admin_user_ids=[42], backup_password="backup-secret-pw")
    app_cfg.curator = curator_cfg
    dlsite_client = DLsiteMetadataClient(app_cfg.metadata)
    bot = CuratorBotService(
        curator_cfg=curator_cfg,
        tg_cfg=app_cfg.telegram,
        parser_cfg=app_cfg.parser,
        repo=repo,
        dlsite_client=dlsite_client,
        app_config=app_cfg,
    )
    bot._client = _DummyBotClient()
    try:
        res = await bot.send_hot_backup_to(42)
    finally:
        await dlsite_client.close()
    assert res["encrypted"] is True
    assert len(sent_files) == 1
    uid, blob, fname = sent_files[0]
    assert uid == 42 and fname.endswith(".krbak")
    assert blob.startswith(b"KRBK1")

    with pytest.raises(ValueError):
        decrypt_backup_bytes(blob, "wrong-pw")
    zip_bytes = decrypt_backup_bytes(blob, "backup-secret-pw")
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        assert "koerelay.db" in zf.namelist()
        cfg_json = json.loads(zf.read("config.redacted.json").decode("utf-8"))
        assert cfg_json["curator"]["backup_password"] == "***REDACTED***"
    await repo.close()


@pytest.mark.asyncio
async def test_dc_migration_release_key_bot_protection_and_sync_nonblocking(tmp_path: Path) -> None:
    from telethon import errors
    from telethon.tl import types as tl

    # 1. FileMigrateError must remove old DC cached sender and avoid leaking old connection under new DC key
    pool = TelegramClientPool(TelegramConfig(allow_user_fallback_on_bot_flood=False))
    old_sender = object()
    new_sender = object()
    returned: list[object] = []

    class _MigClient:
        session = types.SimpleNamespace(dc_id=1)
        _sender = object()

        async def _borrow_exported_sender(self, dc_id: int) -> object:
            return old_sender if dc_id == 2 else new_sender

        async def _return_exported_sender(self, sender: object) -> None:
            returned.append(sender)

        async def _call(self, sender: object, req: object) -> object:
            if sender is old_sender:
                raise errors.FileMigrateError(request=req, capture=4)
            return tl.upload.File(type=tl.storage.FileUnknown(), mtime=0, bytes=b"ok")

    bot_slot = PoolClientSlot(key="bot_0", client=_MigClient(), is_bot=True)  # type: ignore[arg-type]
    loc = tl.InputDocumentFileLocation(id=1, access_hash=1, file_reference=b"r", thumb_size="")
    chunk = await pool.get_file_chunk(slot=bot_slot, dc_id=2, location=loc, offset=0, limit=4096)
    assert chunk == b"ok"
    assert ("bot_0", 2) not in pool._dc_senders
    assert pool._dc_senders.get(("bot_0", 4)) is new_sender
    assert old_sender in returned

    # 2. Protected user isolation: when bots exist and are cooling down, acquire_stream_slot must never select user
    user_slot = PoolClientSlot(key="user", client=_MigClient(), is_bot=False)  # type: ignore[arg-type]
    pool._slots = {"user": user_slot, "bot_0": bot_slot}
    pool.mark_cooldown(bot_slot, 120)
    picked = pool.acquire_stream_slot(prefer_user=False)
    assert picked.key == "bot_0"
    pool.release_stream_slot(picked)

    # 3. sync_worker must NOT sleep inside _sync_lock on long FloodWait
    repo = DatabaseRepository(tmp_path / "sync_fw.db")
    await repo.init()

    class _FloodUserClient:
        async def iter_messages(self, *args, **kwargs):
            raise errors.FloodWaitError(request=None, capture=1800)
            yield  # pragma: no cover

    class _StubPool:
        user_client = _FloodUserClient()

    cfg = ParserConfig()
    worker = ChannelSyncWorker(
        cfg=TelegramConfig(),
        repo=repo,
        pool=_StubPool(),  # type: ignore[arg-type]
        grouper=ChannelWorkGrouper(repo, cfg),
    )
    worker._entity = object()
    worker._chat_id = CHAT_ID
    t0 = time.monotonic()
    res = await worker.sync_now(full=False)
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0
    assert res["added"] == 0
    assert worker._backfill_cooldown_until > t0 + 1700
    await repo.close()


def test_smart_media_filename_and_audio_tag_cleaning() -> None:
    from telethon.tl.types import DocumentAttributeAudio, DocumentAttributeFilename

    assert (
        clean_media_filename("[@SomeChannel] 01. 掏耳助眠 (t.me/foo_bar) _@abc_bak.mp3")
        == "01. 掏耳助眠.mp3"
    )
    assert (
        clean_media_filename("[某资源频道分享] 直播切片 | 羊娘めめ @chan123.mp4")
        == "直播切片 | 羊娘めめ.mp4"
    )

    msg = types.SimpleNamespace(
        id=88,
        media=types.SimpleNamespace(
            document=types.SimpleNamespace(
                id=888,
                access_hash=999,
                dc_id=1,
                size=1024,
                mime_type="audio/mpeg",
                file_reference=b"ref",
                thumbs=[],
                attributes=[
                    DocumentAttributeAudio(duration=120, voice=False, performer="@ChannelSpam", title="02. 温柔低语"),
                    DocumentAttributeFilename(file_name=""),
                ],
            )
        ),
    )
    md = classify_telethon_message(msg)
    assert md is not None
    assert md.title == "02. 温柔低语.mp3"


@pytest.mark.asyncio
async def test_curator_fallback_rollback_and_dup_replace_publish_first(tmp_path: Path) -> None:
    from telethon import errors

    repo = DatabaseRepository(tmp_path / "curator_fb.db")
    await repo.init()
    deleted_calls: list[list[int]] = []
    sent_calls = 0

    class _PartialFailClient:
        async def send_file(self, entity, **kwargs):
            nonlocal sent_calls
            file_arg = kwargs.get("file")
            if isinstance(file_arg, list):
                raise errors.RPCError(request=None, message="ALBUM_REJECTED")
            sent_calls += 1
            if sent_calls == 2:
                raise RuntimeError("mid-fallback failure")
            return types.SimpleNamespace(id=500 + sent_calls)

        async def delete_messages(self, entity, ids):
            deleted_calls.append(list(ids))

    app_cfg = _make_app_cfg(tmp_path / "c_cfg")
    dlsite_client = DLsiteMetadataClient(app_cfg.metadata)
    bot = CuratorBotService(
        curator_cfg=CuratorConfig(enabled=True, admin_user_ids=[42]),
        tg_cfg=app_cfg.telegram,
        parser_cfg=app_cfg.parser,
        repo=repo,
        dlsite_client=dlsite_client,
        app_config=app_cfg,
    )
    bot._client = _PartialFailClient()  # type: ignore[assignment]
    bot._channel_entity = CHAT_ID
    try:
        # 1. Partial failure inside _send_album_or_fallback must still record sent_ids_out for rollback
        tracked: list[int] = []
        with pytest.raises(RuntimeError, match="mid-fallback failure"):
            await bot._send_album_or_fallback(["F1", "F2"], ["c1", ""], sent_ids_out=tracked)
        assert tracked == [501]
        await bot._rollback_sent_messages(tracked)
        assert deleted_calls == [[501]]

        # 2. _run_publish_flow with dup_replace must NOT delete old post if new publish fails
        dup_deleted: list[tuple[int, list[int]]] = []

        async def fake_delete_dup(cid: int, mids: list[int]) -> None:
            dup_deleted.append((cid, list(mids)))

        bot.delete_work_messages = fake_delete_dup
        draft = bot._get_or_create_draft(42)
        draft.rj_code = "RJ01234567"
        draft.duplicate_work = {"id": 9, "chat_id": CHAT_ID, "msg_ids": [10]}
        from koerelay.telegram.curator_bot import CuratorMediaItem

        draft.tracks.append(
            CuratorMediaItem(
                msg_id=101,
                doc_id=101,
                media_kind="audio",
                title="01.mp3",
                ext="mp3",
                size=100,
                raw_media="RAW",
            )
        )

        async def failing_publish(*args, **kwargs):
            raise RuntimeError("publish exploded")

        bot._publish_draft_to_channel = failing_publish  # type: ignore[method-assign]

        class _FakeEvt:
            async def answer(self, *a, **kw):
                pass

            async def reply(self, *a, **kw):
                pass

        await bot._run_publish_flow(_FakeEvt(), 42, draft, mode="curator:dup_replace", from_callback=True)
        assert dup_deleted == []
    finally:
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_curator_persistence_timeout_unauth_and_lrc_mixed_media(tmp_path: Path) -> None:
    from datetime import datetime, timezone as dt_tz
    from typing import Any
    from telethon.tl import types as tl

    repo = DatabaseRepository(tmp_path / "persist_lrc.db")
    await repo.init()
    dlsite_client = DLsiteMetadataClient(MetadataConfig(dlsite_enabled=False))

    sent_channel: list[tuple[str, Any, str]] = []
    private_replies: list[tuple[int, str]] = []

    class _FakeEvt:
        def __init__(self, msg: Any = None, sender_id: int = 42):
            self.message = msg
            self.sender_id = sender_id
            self.is_private = True

        async def reply(self, text: str = "", **kwargs):
            private_replies.append((self.sender_id, text))
            return types.SimpleNamespace(id=777)

        async def answer(self, *a, **kw):
            pass

        async def edit(self, *a, **kw):
            pass

    class _FakeClient:
        def __init__(self) -> None:
            self._handlers: list[tuple[Any, Any]] = []

        def on(self, event_builder):
            def _dec(fn):
                self._handlers.append((event_builder, fn))
                return fn

            return _dec

        async def send_file(self, entity, file=None, caption="", **kwargs):
            sent_channel.append(("file", file, str(caption or "")))
            if isinstance(file, list):
                return [types.SimpleNamespace(id=900 + i) for i in range(len(file))]
            return types.SimpleNamespace(id=950)

        async def send_message(self, entity, text="", **kwargs):
            sent_channel.append(("msg", None, str(text or "")))
            return types.SimpleNamespace(id=880)

        async def delete_messages(self, entity, ids):
            return None

    cfg1 = AppConfig(
        server=ServerConfig(jwt_secret="super_secret_jwt_val_999"),
        telegram=TelegramConfig(api_id=1, api_hash="h", channel_id=CHAT_ID),
        curator=CuratorConfig(
            enabled=True,
            bot_token="111:CURATOR",
            admin_user_ids=[42],
            send_delay_sec=0.1,
            input_timeout_sec=30,
            reject_unauthorized_notice=True,
        ),
    )
    bot1 = CuratorBotService(
        curator_cfg=cfg1.curator,
        tg_cfg=cfg1.telegram,
        parser_cfg=cfg1.parser,
        repo=repo,
        dlsite_client=dlsite_client,
        app_config=cfg1,
    )
    bot1._client = _FakeClient()  # type: ignore[assignment]
    bot1._channel_entity = CHAT_ID
    bot1._register_handlers(bot1._client)  # type: ignore[arg-type]

    try:
        # 1. Unauthorized private user gets ONE polite notice within 1h cooldown (with own UID), spam stays silent
        priv_handler = bot1._client._handlers[0][1]
        await priv_handler(_FakeEvt(types.SimpleNamespace(id=1, raw_text="/start"), sender_id=99999))
        await priv_handler(_FakeEvt(types.SimpleNamespace(id=2, raw_text="hello"), sender_id=99999))
        assert len(private_replies) == 1
        assert "99999" in private_replies[0][1]

        # 2. Mixed media (.mp3 + .lrc + .ass + .txt) in ArchiveBatchQueue stays paired and restores after restart
        doc_mp3 = tl.Document(
            id=1001, access_hash=11, file_reference=b"r1", date=datetime.now(dt_tz.utc),
            mime_type="audio/mpeg", size=4096, dc_id=4, thumbs=[],
            attributes=[tl.DocumentAttributeFilename(file_name="01 夜间耳语｜某声优.mp3"), tl.DocumentAttributeAudio(duration=90)],
        )
        doc_lrc = tl.Document(
            id=1002, access_hash=12, file_reference=b"r2", date=datetime.now(dt_tz.utc),
            mime_type="text/plain", size=256, dc_id=4, thumbs=[],
            attributes=[tl.DocumentAttributeFilename(file_name="01 夜间耳语.lrc")],
        )
        doc_ass = tl.Document(
            id=1003, access_hash=13, file_reference=b"r3", date=datetime.now(dt_tz.utc),
            mime_type="text/x-ass", size=256, dc_id=4, thumbs=[],
            attributes=[tl.DocumentAttributeFilename(file_name="01.ass")],
        )
        doc_txt = tl.Document(
            id=1004, access_hash=14, file_reference=b"r4", date=datetime.now(dt_tz.utc),
            mime_type="text/plain", size=128, dc_id=4, thumbs=[],
            attributes=[tl.DocumentAttributeFilename(file_name="台本.txt")],
        )
        assert classify_telethon_message(types.SimpleNamespace(id=1, media=tl.MessageMediaDocument(document=doc_ass))).media_kind == "subtitle"  # type: ignore[union-attr]
        assert classify_telethon_message(types.SimpleNamespace(id=2, media=tl.MessageMediaDocument(document=doc_txt))).media_kind == "text"  # type: ignore[union-attr]

        for idx_m, doc_obj in enumerate((doc_mp3, doc_lrc, doc_txt), start=10):
            ev = _FakeEvt(
                types.SimpleNamespace(
                    id=idx_m,
                    grouped_id=None,
                    raw_text="",
                    message="",
                    fwd_from=object(),
                    media=tl.MessageMediaDocument(document=doc_obj),
                ),
                sender_id=42,
            )
            await bot1._handle_private_message(ev, 42)  # type: ignore[arg-type]

        assert 42 in bot1._archive_batches
        bq = bot1._archive_batches[42]
        assert len(bq.items) == 1
        assert {k for k, _, _ in bq.items[0].all_media_entries()} == {"audio", "subtitle", "text"}

        # Simulate expired input timeout before incoming text: should NOT apply old awaiting_input
        bq.awaiting_input = "title"
        bq.awaiting_title = True
        bq.awaiting_input_at = time.monotonic() - 120.0
        await bot1._handle_private_message(
            _FakeEvt(types.SimpleNamespace(id=19, grouped_id=None, raw_text="普通消息", message="普通消息", fwd_from=None, media=None), sender_id=42),  # type: ignore[arg-type]
            42,
        )
        assert bq.awaiting_input is None
        assert bq.items[0].display_title != "普通消息"

        # Simulate container restart into bot2 using the same SQLite DB
        bot2 = CuratorBotService(
            curator_cfg=cfg1.curator,
            tg_cfg=cfg1.telegram,
            parser_cfg=cfg1.parser,
            repo=repo,
            dlsite_client=dlsite_client,
            app_config=cfg1,
        )
        bot2._client = _FakeClient()  # type: ignore[assignment]
        bot2._channel_entity = CHAT_ID
        await bot2._restore_persisted_states()
        assert 42 in bot2._archive_batches
        restored_q = bot2._archive_batches[42]
        assert len(restored_q.items) == 1
        assert len(restored_q.items[0].extra_medias) == 2
        assert isinstance(restored_q.items[0].raw_media, tl.InputMediaDocument)

        # Publishing restored batch emits caption message + audio + subtitle + text without dropping LRC
        await bot2._run_batch_publish_flow(_FakeEvt(sender_id=42), 42, restored_q, from_callback=False)
        assert any("某声优" in cap for kind, _, cap in sent_channel if kind == "msg")
        assert len([1 for kind, _, _ in sent_channel if kind == "file"]) == 3
        assert await repo.load_all_curator_states() == []

        # 3. Grouper adjacent-sealed LRC healing: captionless .lrc immediately after standalone sealed non-RJ attaches cleanly
        grouper = ChannelWorkGrouper(repo, ParserConfig(), channel_alias_tag="TG精选")
        w_audio = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=500,
                grouped_id=None,
                date_ts=1700001000,
                edit_date_ts=None,
                text="深夜耳语\n\n声优：#某声优",
                media=classify_telethon_message(types.SimpleNamespace(id=500, media=tl.MessageMediaDocument(document=doc_mp3))),
                parser_cfg=cfg1.parser,
            )
        )
        w_lrc = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=501,
                grouped_id=None,
                date_ts=1700001002,
                edit_date_ts=None,
                text="",
                media=classify_telethon_message(types.SimpleNamespace(id=501, media=tl.MessageMediaDocument(document=doc_lrc))),
                parser_cfg=cfg1.parser,
            )
        )
        assert w_audio is not None and w_lrc == w_audio
        work_data = await repo.get_work(w_audio)
        assert work_data is not None and work_data["has_subtitle"] is True
        tracks = await repo.get_tracks(w_audio)
        assert tracks is not None and len(tracks) == 2

        # 4. DLsite failed auto-backoff retry eligibility after cooldown
        w_rj = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=600,
                grouped_id=None,
                date_ts=1700002000,
                edit_date_ts=None,
                text="测试失败自动重查 #RJ01777888",
                media=classify_telethon_message(types.SimpleNamespace(id=600, media=tl.MessageMediaDocument(document=doc_mp3))),
                parser_cfg=cfg1.parser,
            )
        )
        assert w_rj is not None
        await repo.apply_dlsite_metadata(w_rj, status="failed")
        assert await repo.list_pending_dlsite_works(limit=10, retry_failed_after_sec=3600) == []
        eligible = await repo.list_pending_dlsite_works(limit=10, retry_failed_after_sec=0)
        assert [item["id"] for item in eligible] == [w_rj]
    finally:
        await dlsite_client.close()
        await repo.close()


@pytest.mark.asyncio
async def test_primary_sender_force_reconnect_and_bot_first_admin_caption(tmp_path: Path) -> None:
    from koerelay.api.app import create_app

    # 1. Primary DC connection TimeoutError triggers force_reconnect on slot when is_connected() still claims True
    pool = TelegramClientPool(TelegramConfig(allow_user_fallback_on_bot_flood=False))
    events_log: list[str] = []

    class _StalePrimaryClient:
        session = types.SimpleNamespace(dc_id=2)
        _sender = object()

        def is_connected(self) -> bool:
            return True

        async def disconnect(self) -> None:
            events_log.append("disconnect")

        async def connect(self) -> None:
            events_log.append("connect")

        async def _call(self, sender, req):
            raise TimeoutError("half-open primary socket")

    bot_slot = PoolClientSlot(key="bot_0", client=_StalePrimaryClient(), is_bot=True)  # type: ignore[arg-type]
    from telethon.tl import types as tl

    loc = tl.InputDocumentFileLocation(id=1, access_hash=1, file_reference=b"r", thumb_size="")
    with pytest.raises(TimeoutError):
        await pool.get_file_chunk(slot=bot_slot, dc_id=2, location=loc, offset=0, limit=4096)
    assert events_log == ["disconnect"]

    # 2. AppContainer prefers curator_bot for channel caption editing over user_client
    app_cfg = _make_app_cfg(tmp_path / "bot_edit")
    app = create_app(app_cfg, enable_telegram=False)
    container = app.state.container
    await container.repo.init()
    try:
        grouper = ChannelWorkGrouper(container.repo, app_cfg.parser, channel_alias_tag="TG精选")
        wid = await grouper.ingest_message(
            parse_message_record(
                chat_id=CHAT_ID,
                msg_id=700,
                grouped_id=None,
                date_ts=1700003000,
                edit_date_ts=None,
                text="原标题\n\n声优：#某声优",
                media=MediaDescriptor(
                    media_kind="audio",
                    title="01.mp3",
                    ext="mp3",
                    mime_type="audio/mpeg",
                    size=2048,
                    duration=60.0,
                    tg_type="document",
                    doc_id=700,
                    access_hash=700,
                    dc_id=2,
                    file_reference_b64="",
                ),
                parser_cfg=app_cfg.parser,
            )
        )
        assert wid is not None
        bot_edits: list[tuple[Any, int, str]] = []

        class _BotCapClient:
            async def edit_message(self, entity, msg_id, html_text, **kwargs):
                bot_edits.append((entity, msg_id, html_text))

        container.curator_bot = types.SimpleNamespace(_client=_BotCapClient(), _channel_entity=CHAT_ID)
        res = await container.edit_channel_work_caption(wid)
        assert res["synced"] is True
        assert "投稿 Bot" in res["note"]
        assert len(bot_edits) == 1 and bot_edits[0][1] == 700
    finally:
        await container.repo.close()
