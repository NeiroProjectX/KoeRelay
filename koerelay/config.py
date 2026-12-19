from __future__ import annotations

import os
from pathlib import Path
from typing import List, Union

import yaml
from pydantic import BaseModel, Field, field_validator


class ServerConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8888
    public_base_url: str = ""
    auth_required: bool = True
    jwt_secret: str = "CHANGE_ME_TO_A_LONG_RANDOM_SECRET"
    jwt_expire_days: int = Field(default=30, ge=1, le=365)
    directories_enabled: bool = True
    directories_label: str = "声优"


class UserAccountConfig(BaseModel):
    username: str
    password: str
    group: str = "user"


class ChannelConfig(BaseModel):
    chat_id: Union[int, str] = ""
    alias_tag: str = "TG精选"

    @field_validator("chat_id", mode="before")
    @classmethod
    def _coerce_chat_id(cls, value: Union[int, str]) -> Union[int, str]:
        if isinstance(value, str):
            stripped = value.strip()
            if stripped and (stripped.lstrip("-").isdigit()):
                return int(stripped)
            return stripped
        return value


class TelegramConfig(BaseModel):
    api_id: int = 0
    api_hash: str = ""
    session_dir: str = "./data/sessions"
    user_session_name: str = "user"
    bot_tokens: List[str] = Field(default_factory=list)
    channel: ChannelConfig = Field(default_factory=ChannelConfig)
    flood_sleep_threshold: int = Field(default=60, ge=0, le=600)
    history_batch_size: int = Field(default=100, ge=10, le=200)
    history_batch_delay_sec: float = Field(default=1.2, ge=0.2, le=30.0)
    reconcile_window: int = Field(default=200, ge=20, le=2000)
    reconcile_interval_sec: int = Field(default=180, ge=0, le=86400)
    full_reconcile_interval_sec: int = Field(default=21600, ge=0, le=604800)
    allow_user_fallback_on_bot_flood: bool = False


class StorageConfig(BaseModel):
    db_path: str = "./data/koerelay.db"
    cover_cache_dir: str = "./data/covers"
    cover_disk_max_mb: int = Field(default=100, ge=0, le=4096)
    cover_mem_max_mb: int = Field(default=8, ge=0, le=256)
    default_cover_path: str = ""
    stream_chunk_cache_mb: int = Field(default=128, ge=4, le=1024)
    stream_chunk_size_kb: int = Field(default=512, ge=64, le=1024)
    stream_prefetch_blocks: int = Field(default=3, ge=0, le=12)
    stream_disk_cache_dir: str = "./data/stream_cache"
    stream_disk_cache_mb: int = Field(default=0, ge=0, le=16384)

    @field_validator("stream_chunk_size_kb")
    @classmethod
    def _validate_chunk_kb(cls, value: int) -> int:
        if (value * 1024) % 4096 != 0 or (1024 * 1024) % (value * 1024) != 0:
            raise ValueError("stream_chunk_size_kb must be a 4KB-aligned divisor of 1024KB (e.g. 128, 256, 512)")
        return value


class ParserConfig(BaseModel):
    seal_markers: List[str] = Field(default_factory=lambda: ["#结束", "#end", "#done", "---"])
    skip_markers: List[str] = Field(default_factory=lambda: ["#跳过", "#公告", "#ignore", "#skip"])
    cleanup_regexes: List[str] = Field(
        default_factory=lambda: [
            r"(?im)^[ \t]*[-_=~─━┄]{3,}[ \t]*$",
            r"(?im)^[ \t]*(?:解压密码|密码|提取码)\s*[:：].*$",
            r"(?im)(?:https?://)?(?:t\.me|telegram\.me)/\S+",
            r"(?im)(?<![A-Za-z0-9._%+-])@[A-Za-z0-9_]{3,}\b",
        ]
    )


class MetadataConfig(BaseModel):
    dlsite_enabled: bool = True
    dlsite_locale: str = "zh-cn"
    dlsite_proxy: str = ""
    dlsite_concurrency: int = Field(default=2, ge=1, le=4)
    dlsite_timeout_sec: float = Field(default=12.0, ge=2.0, le=60.0)
    dlsite_poll_interval_sec: int = Field(default=300, ge=0, le=86400)
    dlsite_overwrite_title: bool = True
    dlsite_prefer_channel_cover: bool = True


class CuratorConfig(BaseModel):
    enabled: bool = True
    bot_token: str = ""
    admin_user_ids: List[int] = Field(default_factory=list)
    session_name: str = "curator"
    default_sort_by_name: bool = True
    send_delay_sec: float = Field(default=0.4, ge=0.1, le=5.0)
    backup_password: str = ""
    input_timeout_sec: int = Field(default=600, ge=30, le=3600)
    reject_unauthorized_notice: bool = True


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    users: List[UserAccountConfig] = Field(default_factory=list)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    parser: ParserConfig = Field(default_factory=ParserConfig)
    metadata: MetadataConfig = Field(default_factory=MetadataConfig)
    curator: CuratorConfig = Field(default_factory=CuratorConfig)


def load_config(path: str | Path | None = None) -> AppConfig:
    """Load configuration from YAML file with optional environment variable overrides."""
    config_path = Path(path or os.environ.get("KOERELAY_CONFIG", "config.yaml"))
    raw: dict = {}
    if config_path.exists():
        with config_path.open("r", encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh)
            if isinstance(loaded, dict):
                raw = loaded

    cfg = AppConfig.model_validate(raw)

    # Allow clean secret injection in Docker without modifying YAML on disk.
    if env_secret := os.environ.get("KOERELAY_JWT_SECRET"):
        cfg.server.jwt_secret = env_secret.strip()
    if env_api_id := os.environ.get("KOERELAY_TG_API_ID"):
        cfg.telegram.api_id = int(env_api_id)
    if env_api_hash := os.environ.get("KOERELAY_TG_API_HASH"):
        cfg.telegram.api_hash = env_api_hash.strip()
    if env_chat := os.environ.get("KOERELAY_TG_CHANNEL"):
        cfg.telegram.channel.chat_id = ChannelConfig._coerce_chat_id(env_chat)
    if env_bots := os.environ.get("KOERELAY_TG_BOT_TOKENS"):
        tokens = [t.strip() for t in env_bots.split(",") if t.strip()]
        if tokens:
            cfg.telegram.bot_tokens = tokens
    if env_curator := os.environ.get("KOERELAY_CURATOR_BOT_TOKEN"):
        cfg.curator.bot_token = env_curator.strip()
    if env_bak_pw := os.environ.get("KOERELAY_BACKUP_PASSWORD"):
        cfg.curator.backup_password = env_bak_pw.strip()
    return cfg
