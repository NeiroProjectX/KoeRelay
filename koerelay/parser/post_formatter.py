from __future__ import annotations

import html
import re
from typing import Iterable, Optional

from koerelay.parser.text_cleaner import (
    format_telegram_hashtag,
    normalize_circle_name,
    split_compound_tag,
    strip_emojis,
)


def _esc(val: str) -> str:
    return html.escape(val, quote=False)


def _plain_text_len(raw_html: str) -> int:
    """Measure Telegram UTF-16 code-unit length after stripping HTML tags and unescaping entities."""
    unescaped = (
        re.sub(r"<[^>]+>", "", raw_html)
        .replace("&amp;", "&")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
    )
    return len(unescaped.encode("utf-16-le")) // 2


def format_channel_post_html(
    *,
    title: str,
    rj_code: Optional[str] = None,
    circle: Optional[str] = None,
    vas: Iterable[str] = (),
    tags: Iterable[str] = (),
    max_len: int = 1024,
    max_tags: Optional[int] = None,
) -> str:
    """Format RJ and non-RJ channel posts matching the classic bold-title + clickable hashtag layout."""
    clean_title = strip_emojis(title or "").strip() or (rj_code or "未命名作品")
    if len(clean_title) > 180:
        clean_title = clean_title[:177] + "..."

    blocks: list[str] = [f"<b>{_esc(clean_title)}</b>"]
    seen_low: set[str] = set()

    if rj_code:
        code = rj_code.strip().upper()
        seen_low.add(code.lower())
        blocks.append(f"编号：#{_esc(code)}")

    if circle:
        clean_circle = normalize_circle_name(circle) or circle.strip()
        tg_circle = format_telegram_hashtag(clean_circle)
        if tg_circle:
            seen_low.add(tg_circle.lower())
            seen_low.add(clean_circle.lower())
            blocks.append(f"社团：#{_esc(tg_circle)}")
        elif clean_circle:
            seen_low.add(clean_circle.lower())
            blocks.append(f"社团：{_esc(clean_circle)}")

    va_tokens: list[str] = []
    va_plain_seen: set[str] = set()
    for v in vas:
        v_clean = (v or "").strip()
        if not v_clean or v_clean == "未分组":
            continue
        tg_va = format_telegram_hashtag(v_clean)
        if tg_va:
            low = tg_va.lower()
            if low not in va_plain_seen:
                va_plain_seen.add(low)
                seen_low.add(low)
                seen_low.add(v_clean.lower())
                va_tokens.append(f"#{_esc(tg_va)}")
        else:
            low = v_clean.lower()
            if low not in va_plain_seen:
                va_plain_seen.add(low)
                seen_low.add(low)
                va_tokens.append(_esc(v_clean))
    if va_tokens:
        blocks.append("声优：" + " ".join(va_tokens))

    base_plain_len = _plain_text_len("\n\n".join(blocks))
    tag_tokens: list[str] = []
    for raw_tag in tags:
        for clean_tag in split_compound_tag(raw_tag):
            tg_tag = format_telegram_hashtag(clean_tag)
            if not tg_tag or tg_tag.lower() in seen_low:
                continue
            seen_low.add(tg_tag.lower())
            candidate_tokens = [*tag_tokens, f"#{_esc(tg_tag)}"]
            tag_block_html = "[" + " ".join(candidate_tokens) + "]"
            projected_plain = base_plain_len + 2 + _plain_text_len(tag_block_html)
            if projected_plain > max_len:
                break
            tag_tokens = candidate_tokens
            if max_tags is not None and len(tag_tokens) >= max_tags:
                break
        if max_tags is not None and len(tag_tokens) >= max_tags:
            break

    if tag_tokens:
        blocks.append("[" + " ".join(tag_tokens) + "]")

    rendered = "\n\n".join(blocks).strip()
    if _plain_text_len(rendered) <= max_len:
        return rendered
    while len(blocks) > 1 and _plain_text_len("\n\n".join(blocks)) > max_len:
        blocks.pop()
    return "\n\n".join(blocks).strip()
