from __future__ import annotations

import argparse
import os
import sys
import uvicorn

from koerelay.api.app import create_app
from koerelay.api.auth import validate_security_config
from koerelay.config import load_config
from koerelay.logging_setup import setup_logging


def main() -> None:
    parser = argparse.ArgumentParser(description="KoeRelay Telegram-to-Kikoeru streaming gateway")
    parser.add_argument("--config", default=None, help="Path to config.yaml")
    parser.add_argument("--no-telegram", action="store_true", help="Run HTTP API only without TG connection")
    args = parser.parse_args()

    setup_logging()
    cfg = load_config(args.config)
    sec_issues = validate_security_config(cfg)
    if sec_issues:
        for issue in sec_issues:
            print(f"[安全配置阻止启动] {issue}", file=sys.stderr)
        print("请先修改 config.yaml 后再启动 KoeRelay。", file=sys.stderr)
        sys.exit(1)

    app = create_app(cfg, enable_telegram=not args.no_telegram)
    # Single worker process is required because Telethon SQLite sessions are single-process safe.
    trusted_proxies = os.environ.get(
        "KOERELAY_FORWARDED_ALLOW_IPS",
        "127.0.0.1,::1,172.16.0.0/12,10.0.0.0/8,192.168.0.0/16",
    )
    uvicorn.run(
        app,
        host=cfg.server.host,
        port=cfg.server.port,
        workers=1,
        proxy_headers=True,
        forwarded_allow_ips=trusted_proxies,
        log_level="info",
    )


if __name__ == "__main__":
    main()
