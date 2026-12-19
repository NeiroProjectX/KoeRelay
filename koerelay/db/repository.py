"""DatabaseRepository 统一入口：按职责组合同步、目录检索、用户交互与控制台管理四个子模块。"""

from __future__ import annotations

from koerelay.db.repos.admin_repo import AdminRepoMixin
from koerelay.db.repos.base import (
    ARCHIVE_VA_OFFSET,
    UNGROUPED_VOICE_ID,
    UNGROUPED_VOICE_NAME,
    BaseRepository,
    StoredMessage,
    TrackLocation,
    normalize_va_alias_key,
)
from koerelay.db.repos.catalog_repo import CatalogRepoMixin
from koerelay.db.repos.sync_repo import SyncRepoMixin
from koerelay.db.repos.user_repo import UserRepoMixin


class DatabaseRepository(
    SyncRepoMixin,
    CatalogRepoMixin,
    UserRepoMixin,
    AdminRepoMixin,
    BaseRepository,
):
    """SQLite 异步数据访问层，对外保持单一仓库接口，内部按业务域拆分维护。"""


__all__ = [
    "ARCHIVE_VA_OFFSET",
    "UNGROUPED_VOICE_ID",
    "UNGROUPED_VOICE_NAME",
    "DatabaseRepository",
    "StoredMessage",
    "TrackLocation",
    "normalize_va_alias_key",
]
