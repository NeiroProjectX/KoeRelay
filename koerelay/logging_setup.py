from __future__ import annotations

import logging
import re

_BOT_TOKEN_RE = re.compile(r"\b\d{7,12}:[A-Za-z0-9_-]{25,}\b")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._-]+", re.IGNORECASE)
_QUERY_TOKEN_RE = re.compile(r"([?&](?:token|init_data|auth)=)[^&\s\"']+", re.IGNORECASE)


class RedactingFilter(logging.Filter):
    """Scrub Telegram bot tokens and Bearer JWTs from log records."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = _redact(record.msg)
        if record.args:
            if isinstance(record.args, tuple):
                record.args = tuple(_redact(a) if isinstance(a, str) else a for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {
                    k: (_redact(v) if isinstance(v, str) else v) for k, v in record.args.items()
                }
        return True


def _redact(text: str) -> str:
    text = _BOT_TOKEN_RE.sub("<redacted-bot-token>", text)
    text = _BEARER_RE.sub(r"\1<redacted-jwt>", text)
    text = _QUERY_TOKEN_RE.sub(r"\1<redacted-token>", text)
    return text


def setup_logging(level: int = logging.INFO) -> None:
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(
            logging.Formatter(
                fmt="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
                datefmt="%Y-%m-%d %H:%M:%S",
            )
        )
        root.addHandler(handler)
    root.setLevel(level)
    redact_filter = RedactingFilter()
    for handler in root.handlers:
        handler.addFilter(redact_filter)
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
