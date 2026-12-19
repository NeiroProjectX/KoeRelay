"""向后兼容导出层：原 tg_admin 路由已合并至 console.py。"""

from koerelay.api.routes.console import (
    ops_router,
    require_tg_admin,
    router,
    verify_telegram_webapp_init_data,
)

__all__ = ["ops_router", "require_tg_admin", "router", "verify_telegram_webapp_init_data"]
