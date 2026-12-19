from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys

from telethon import TelegramClient

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from koerelay.config import load_config  # noqa: E402


async def _interactive_login() -> None:
    cfg = load_config()
    if not cfg.telegram.api_id or not cfg.telegram.api_hash:
        print("请先在 config.yaml 中填写 telegram.api_id 与 telegram.api_hash。")
        sys.exit(1)

    session_dir = Path(cfg.telegram.session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            os.chmod(session_dir, 0o700)
        except OSError:
            pass
    session_path = session_dir / cfg.telegram.user_session_name

    client = TelegramClient(str(session_path), cfg.telegram.api_id, cfg.telegram.api_hash)
    await client.start()
    me = await client.get_me()
    print(f"登录成功！当前小号: {getattr(me, 'first_name', '')} (@{getattr(me, 'username', None)}, id={me.id})")

    if cfg.telegram.channel.chat_id:
        entity = await client.get_entity(cfg.telegram.channel.chat_id)
        print(f"已确认可访问目标频道: {getattr(entity, 'title', '')} (id={entity.id})")
    await client.disconnect()
    if os.name != "nt":
        for suf in (".session", ".session-journal", ".session-wal", ".session-shm"):
            p = Path(f"{session_path}{suf}")
            if p.exists():
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass


if __name__ == "__main__":
    asyncio.run(_interactive_login())
