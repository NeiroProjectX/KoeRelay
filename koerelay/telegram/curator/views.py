"""投稿 Bot 预览文案渲染器与内联交互按钮拼装模块。"""

from __future__ import annotations

import asyncio
import base64
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import io
import json
import logging
from pathlib import Path
import re
import secrets
import tempfile
import time
from typing import Any, Awaitable, Callable, Iterable, Optional
import zipfile

import pyaes
from telethon import Button, TelegramClient, errors, events, utils
from telethon.extensions import BinaryReader
from telethon.tl.functions.bots import SetBotCommandsRequest, SetBotMenuButtonRequest
from telethon.tl.types import (
    BotCommand,
    BotCommandScopeDefault,
    BotMenuButton,
    InlineButtonTypeWebView,
    KeyboardInlineButton,
)

from koerelay.config import AppConfig, CuratorConfig, ParserConfig, TelegramConfig
from koerelay.db.repository import DatabaseRepository
from koerelay.metadata.dlsite import DLsiteMetadataClient
from koerelay.parser.media_classifier import (
    classify_telethon_message,
    describe_ignored_media,
    is_binary_raw_media,
)
from koerelay.parser.post_formatter import _esc, _plain_text_len, format_channel_post_html
from koerelay.parser.text_cleaner import (
    clean_media_filename,
    clean_message_text,
    extract_archive_va_from_filename,
    extract_hashtags,
    extract_rj_code,
    extract_trailing_artist_candidate,
    extract_va_and_circle,
    format_telegram_hashtag,
    infer_common_series_title,
    infer_non_rj_va_candidates,
    is_meaningful_text,
    is_platform_or_format_token,
    is_plausible_va_tag,
    is_seal_message,
    is_skip_message,
    is_standalone_archive_media,
    is_trailing_summary_line,
    normalize_circle_name,
    normalize_entity_name,
    split_compound_tag,
    split_multipart_suffix,
    strip_emojis,
)

logger = logging.getLogger(__name__)

_NATURAL_SPLIT_RE = re.compile(r"(\d+)")
_MEDIA_ALL_KINDS = ("audio", "video", "subtitle", "text")
DeleteMessagesCallback = Callable[[int, list[int]], Awaitable[None]]
SyncChannelCallback = Callable[[bool], Awaitable[dict[str, int]]]



from koerelay.telegram.curator.models import (
    CURATOR_BOT_COMMANDS,
    ArchiveBatchItem,
    ArchiveBatchQueue,
    CuratorDraft,
    CuratorMediaItem,
    _dlsite_work_url,
    _extract_media_doc_size,
    _stem_match_key,
    natural_sort_key,
)


_format_classic_channel_post = format_channel_post_html


def _format_dir_mode_summary(
    dir_mode: str,
    dir_folder_name: str,
    work_title: str,
    va_label: str = "",
) -> str:
    mode = (dir_mode or "auto").strip().lower()
    va_prefix = f"{va_label} / " if va_label else ""
    if mode == "flat":
        return f"直接平铺在声优目录（{va_label or '对应声优'}）下，不建子文件夹"
    if mode == "subfolder":
        folder = (dir_folder_name or "").strip() or (work_title or "").strip() or "未命名子文件夹"
        return f"强制折叠为子文件夹：{va_prefix}{folder}"
    return "默认自动（多视频同名平铺，异名建子文件夹）"


def render_channel_caption(draft: CuratorDraft, max_len: int = 1024) -> str:
    """Format RJ or non-RJ draft into classic bold hashtag post layout (Scheme A strips tags on non-RJ)."""
    return _format_classic_channel_post(
        title=draft.effective_title(),
        rj_code=draft.rj_code,
        circle=draft.effective_circle(),
        vas=draft.vas,
        tags=draft.merged_tags() if draft.rj_code else [],
        max_len=max_len,
    )


def render_start_html(has_draft: bool = False) -> str:
    """Render concise rich-HTML welcome & command reference card for /start and /help."""
    blocks = [
        "<b>KoeRelay 投稿排版助手</b>\n<i>零落盘直传 · 自动补全 DLsite · 极简卡片入库</i>",
        (
            "<blockquote><b>三步完成投稿</b>\n"
            "1. 发送 <b>封面图 / 文案 / RJ 编号</b> 生成预览\n"
            "2. 分批转发 <b>音频 / 视频 / LRC 字幕</b>（自动排序过滤）\n"
            "3. 微调后点击绿色按钮 <b>确认发布到频道</b></blockquote>"
        ),
        (
            "<blockquote expandable><b>全部斜杠命令</b>（点击命令可复制）\n\n"
            "<b>内容编辑</b>\n"
            "<code>/set_title</code> 修改主标题 · <code>/set_rj</code> 更换番号\n"
            "<code>/set_circle</code> 修改社团 · <code>/clear_photos</code> 换官方封面\n"
            "<code>/add_voice</code> / <code>/remove_voice</code> 管理声优\n"
            "<code>/add_tags</code> / <code>/remove_tags</code> 管理标签\n\n"
            "<b>草稿与同步</b>\n"
            "<code>/preview_card</code> 置底刷新预览 · <code>/refresh_dlsite</code> 重查元数据\n"
            "<code>/sync_channel</code> 同步频道变更 · <code>/backup</code> 备份数据库\n"
            "<code>/publish_work</code> 发布到频道 · <code>/cancel</code> 取消输入\n"
            "<code>/clear_draft</code> 清空草稿"
            "</blockquote>"
        ),
        (
            "<i>提示：直接转发带 #RJ 作品自动新建草稿；转发无编号的声优/录播音频将自动按声优分组排队并逐条独立发布。"
            + ("当前有未发布草稿。" if has_draft else "")
            + "</i>"
        ),
    ]
    return "\n\n".join(blocks)


def render_archive_item_caption(
    item: ArchiveBatchItem,
    *,
    max_len: int = 1000,
    queue_circle: Optional[str] = None,
    queue_manual_tags: Iterable[str] = (),
) -> str:
    """Render clean non-RJ archive post caption (explicit user circle/tags allowed; noisy raw hashtags omitted)."""
    explicit_tags: list[str] = []
    seen_t: set[str] = set()
    for t in [*item.manual_tags, *queue_manual_tags]:
        clean = normalize_entity_name(t)
        if clean and clean.lower() not in seen_t:
            seen_t.add(clean.lower())
            explicit_tags.append(clean)
    return _format_classic_channel_post(
        title=item.display_title,
        circle=item.circle_name or queue_circle,
        vas=item.active_vas(),
        tags=explicit_tags,
        max_len=max_len,
    )


def render_archive_merged_caption(queue: ArchiveBatchQueue, *, max_len: int = 1000) -> str:
    """Render clean header caption for merged multipart non-RJ work."""
    return _format_classic_channel_post(
        title=queue.resolved_merged_title(),
        circle=queue.effective_circle(),
        vas=queue.resolved_merged_vas(),
        tags=queue.resolved_active_tags(),
        max_len=max_len,
    )


def _format_batch_item_badge(item: ArchiveBatchItem) -> str:
    photo_cnt, audio_cnt, video_cnt = item.media_counts_summary()
    sub_cnt = sum(1 for k, _, _ in item.all_media_entries() if k in ("subtitle", "text"))
    parts: list[str] = []
    if photo_cnt > 0:
        parts.append(f"{photo_cnt}图")
    if video_cnt > 0:
        parts.append(f"{video_cnt}视频")
    if audio_cnt > 0:
        parts.append(f"{audio_cnt}音频")
    if sub_cnt > 0:
        parts.append(f"{sub_cnt}字幕/文档")
    if not parts:
        return "待补媒体"
    if len(parts) == 1 and photo_cnt == 0 and (audio_cnt + video_cnt) == 1 and sub_cnt == 0:
        return ""
    return " · ".join(parts)


def render_batch_prompt_html(queue: ArchiveBatchQueue, field_name: str) -> str:
    """Render rich-HTML prompt card when editing metadata in archive_batch mode."""
    if field_name == "item_title" and queue.editing_item_idx is not None and 0 <= queue.editing_item_idx < len(queue.items):
        it = queue.items[queue.editing_item_idx]
        return (
            f"<b>[修改第 {queue.editing_item_idx + 1} 部作品标题]</b>\n"
            f"<blockquote><b>当前标题</b>\n<code>{_esc(it.display_title)}</code></blockquote>\n"
            "<i>请直接发送新标题；点击上方标题可一键复制修改。</i>"
        )
    if field_name == "item_va" and queue.editing_item_idx is not None and 0 <= queue.editing_item_idx < len(queue.items):
        it = queue.items[queue.editing_item_idx]
        cur_va = " / ".join(it.active_vas()) or "未分组"
        return (
            f"<b>[修改第 {queue.editing_item_idx + 1} 部作品声优]</b>\n"
            f"<blockquote><b>当前作品</b>　{_esc(it.display_title)}\n<b>当前声优</b>　<code>{_esc(cur_va)}</code></blockquote>\n"
            "<i>请直接发送新的声优名（发送「未分组」或空格可清空）。</i>"
        )
    if field_name == "title":
        cur = _esc(
            queue.items[0].display_title
            if len(queue.items) == 1 and not queue.merge_as_single_work
            else queue.resolved_merged_title()
        )
        return (
            "<b>[修改归档标题]</b>\n"
            f"<blockquote><b>当前标题</b>\n<code>{cur}</code></blockquote>\n"
            "<i>请直接发送新标题；点击上方标题可一键复制编辑。</i>"
        )
    if field_name == "rj":
        return (
            "<b>[绑定番号并转为作品草稿]</b>\n"
            "<blockquote>将保留当前全部音频/视频与封面，自动切换为 RJ 作品草稿并拉取 DLsite 元数据。</blockquote>\n"
            "<i>请发送编号，例如 <code>RJ01234567</code></i>"
        )
    if field_name == "circle":
        cur_circle = _esc(queue.effective_circle() or "未设置")
        return (
            "<b>[设置归档社团]</b>\n"
            f"<blockquote><b>当前社团</b>　<code>{cur_circle}</code></blockquote>\n"
            "<i>请直接发送社团名称（用于 #社团 标签）。</i>"
        )
    if field_name in ("va_set", "va_add", "va_rm"):
        cur_vas = queue.resolved_merged_vas()
        cur_str = "\n".join(f"· <code>{_esc(v)}</code>" for v in cur_vas) if cur_vas else "未分组"
        title_txt = "[移除声优]" if field_name == "va_rm" else "[设置 / 追加声优]"
        tip = "请发送要移除的声优名。" if field_name == "va_rm" else "请发送声优/歌手名，多个可用空格或逗号分隔。"
        return f"<b>{title_txt}</b>\n<blockquote><b>当前声优</b>\n{cur_str}</blockquote>\n<i>{tip}</i>"
    if field_name in ("tag_add", "tag_rm"):
        tags = queue.resolved_active_tags()
        tag_str = " ".join(f"<code>{_esc(t)}</code>" for t in tags[:24]) if tags else "暂无已启用标签"
        title_txt = "[屏蔽 / 删除标签]" if field_name == "tag_rm" else "[手动追加标签]"
        tip = "请发送要删除的标签名。" if field_name == "tag_rm" else "请发送要追加的内容标签，多个可用空格或逗号分隔。"
        return f"<b>{title_txt}</b>\n<blockquote><b>已启用标签</b>\n{tag_str}</blockquote>\n<i>{tip}</i>"
    if field_name in ("dir_folder", "item_dir_folder"):
        is_item = field_name == "item_dir_folder"
        if is_item and queue.editing_item_idx is not None and 0 <= queue.editing_item_idx < len(queue.items):
            it = queue.items[queue.editing_item_idx]
            cur_folder = it.dir_folder_name or it.display_title
            va_label = it.active_vas()[0] if it.active_vas() else "未分组"
        else:
            cur_folder = queue.dir_folder_name or queue.resolved_merged_title()
            va_label = queue.resolved_merged_va()
        return (
            "<b>[命名子文件夹]</b>\n"
            f"<blockquote><b>所属声优</b>　<code>{_esc(va_label)}</code>\n"
            f"<b>当前名称</b>　<code>{_esc(cur_folder)}</code></blockquote>\n"
            "<i>请直接发送想要显示的子文件夹名称（即使与声优同名也会强制建立此子文件夹），或点击下方快捷按钮。</i>"
        )
    return "<b>[编辑归档属性]</b>\n<i>请直接发送新内容。</i>"


def _build_batch_prompt_buttons(
    queue: Optional[ArchiveBatchQueue] = None,
    field_name: str = "",
    *,
    styled: bool = True,
) -> list[list[Any]]:
    def _mk(label: str, data: bytes, style: Optional[str] = None) -> Any:
        return Button.inline(label, data, style=style) if (styled and style) else Button.inline(label, data)

    rows: list[list[Any]] = []
    if field_name in ("dir_folder", "item_dir_folder") and queue is not None:
        is_item = field_name == "item_dir_folder"
        use_title_cb = b"curator:batch_item_dir_use_title" if is_item else b"curator:batch_dir_use_title"
        use_va_cb = b"curator:batch_item_dir_use_va" if is_item else b"curator:batch_dir_use_va"
        va_name = (
            (queue.items[queue.editing_item_idx].active_vas()[0] if (is_item and queue.editing_item_idx is not None and 0 <= queue.editing_item_idx < len(queue.items) and queue.items[queue.editing_item_idx].active_vas()) else "")
            if is_item
            else queue.resolved_merged_va()
        )
        quick_row = [_mk("沿用当前标题", use_title_cb, "primary")]
        if va_name and va_name != "未分组":
            quick_row.append(_mk(f"设为 {va_name[:10]}", use_va_cb, "primary"))
        rows.append(quick_row)
    rows.append([_mk("取消输入（保留队列）", b"curator:batch_cancel_input", "danger")])
    return rows


def render_batch_preview_html(queue: ArchiveBatchQueue) -> str:
    """Render rich-HTML summary of multi-VA non-RJ archive batch queue."""
    if queue.subview == "vas":
        active_vas = queue.resolved_merged_vas()
        va_lines = [f"· <code>{_esc(v)}</code>" for v in active_vas] if active_vas else ["<i>未分组（暂未指定声优）</i>"]
        cands = [c for c in queue.all_suggested_vas() if c.lower() not in {v.lower() for v in active_vas}]
        cand_txt = " · ".join(f"<code>{_esc(c)}</code>" for c in cands[:8]) if cands else "<i>无自动候选</i>"
        return (
            f"<b>[归档声优管理]</b>　共 {len(queue.items)} 部作品\n\n"
            "<blockquote expandable><b>当前生效声优</b>\n" + "\n".join(va_lines) + f"\n\n<b>识别 / 常用候选</b>\n{cand_txt}</blockquote>\n\n"
            "<i>点下方按钮可直接选用或移除声优，也可点「手动设声优」或发送 <code>/va 名称</code>。</i>"
        )

    if queue.subview == "tags":
        active_tags = queue.resolved_active_tags()
        cands = queue.candidate_tags()
        active_line = (
            " ".join(f"#{_esc(format_telegram_hashtag(t))}" for t in active_tags[:24] if format_telegram_hashtag(t))
            if active_tags
            else "<i>暂无启用标签（默认不附带来源噪点标签）</i>"
        )
        cand_line = (
            " ".join(f"<code>{_esc(t)}</code>" for t in cands[:20])
            if cands
            else "<i>暂无待选标签</i>"
        )
        return (
            f"<b>[归档标签管理]</b>　共 {len(queue.items)} 部作品\n\n"
            f"<blockquote expandable><b>发往频道标签（{len(active_tags)}）</b>\n{active_line}\n\n"
            f"<b>检测到待选标签（{len(cands)}）</b>\n{cand_line}</blockquote>\n\n"
            "<i>点击下方待选标签即可启用发布，或点「+ 手动加标签」自行添加。</i>"
        )

    if queue.subview == "items":
        lines: list[str] = []
        for idx, it in enumerate(queue.items, start=1):
            badge = _format_batch_item_badge(it)
            badge_str = f" · {badge}" if badge else ""
            dup_flag = " [疑重]" if it.duplicate_work_id is not None else ""
            va_label = " / ".join(it.active_vas()) or "未分组"
            lines.append(f"{idx}. <b>{_esc(it.display_title[:36])}</b>{dup_flag}\n   <i>{_esc(va_label)}{badge_str}</i>")
        body = "\n".join(lines) if lines else "<i>队列为空</i>"
        return (
            f"<b>[条目微调]</b>　共 {len(queue.items)} 部独立作品\n\n"
            f"<blockquote expandable>{body}</blockquote>\n\n"
            "<i>点击下方对应编号可单独改标题或声优，点「× 移除」可将误发的条目移出队列。</i>"
        )

    if queue.subview == "item_edit" and queue.items:
        idx = min(max(0, queue.editing_item_idx or 0), len(queue.items) - 1)
        it = queue.items[idx]
        badge = _format_batch_item_badge(it) or "1 文件"
        va_label = " / ".join(it.active_vas()) or "未分组"
        circle_label = it.circle_name or queue.effective_circle() or "未设置"
        dup_line = (
            f"\n<b>查重</b>　疑似重复（库内 #ID {it.duplicate_work_id} · {_esc(it.duplicate_hint)}）"
            if it.duplicate_work_id is not None
            else ""
        )
        is_multi = it.media_items_count() >= 2 or len(it.photos) >= 2 or it.dir_mode != "auto"
        dir_line = (
            f"\n<b>目录</b>　{_esc(_format_dir_mode_summary(it.dir_mode, it.dir_folder_name, it.display_title, va_label))}"
            if is_multi
            else ""
        )
        return (
            f"<b>[第 {idx + 1} / {len(queue.items)} 部作品微调]</b>\n\n"
            f"<blockquote><b>标题</b>　<code>{_esc(it.display_title)}</code>\n"
            f"<b>声优</b>　{_esc(va_label)}\n"
            f"<b>社团</b>　{_esc(circle_label)}\n"
            f"<b>内容</b>　{_esc(badge)}{dir_line}{dup_line}</blockquote>\n\n"
            "<i>这里的修改仅作用于这一部作品，不会影响队列中的其他消息组。</i>"
        )

    circle = queue.effective_circle()
    active_tags = queue.resolved_active_tags()
    meta_chips: list[str] = []
    if circle:
        meta_chips.append(f"社团: {_esc(circle)}")
    if active_tags:
        meta_chips.append("标签: " + " ".join(f"#{_esc(format_telegram_hashtag(t) or t)}" for t in active_tags[:6]))

    if queue.merge_as_single_work:
        va_name = " / ".join(queue.resolved_merged_vas()) or "未分组"
        work_title = queue.resolved_merged_title()
        total_segs = queue.total_media_tracks_count()
        total_pics = queue.total_photos_count()
        pic_hint = f" · {total_pics} 张图" if total_pics else ""
        blocks: list[str] = [
            f"<b>[全队列合并为 1 部]</b>　共 {total_segs} 段{pic_hint} · 将合并发往频道"
        ]
        if queue.status_note:
            blocks.append(f"<i>{_esc(queue.status_note)}</i>")
        meta_extra = ("\n" + " · ".join(meta_chips)) if meta_chips else ""
        dir_summary = _format_dir_mode_summary(queue.dir_mode, queue.dir_folder_name, work_title, va_name)
        blocks.append(
            f"<blockquote><b>声优分类</b>　{_esc(va_name)}\n"
            f"<b>目录呈现</b>　{_esc(dir_summary)}{_esc(meta_extra)}</blockquote>"
        )
        seg_lines: list[str] = []
        ordinal = 0
        for it in queue.items:
            for _, fname, _ in it.all_media_entries():
                ordinal += 1
                if ordinal <= 15:
                    seg_lines.append(f"{ordinal}. {_esc(fname or it.display_title)}")
        if total_segs > 15:
            seg_lines.append(f"...（其余 {total_segs - 15} 段）")
        blocks.append("<blockquote expandable>" + "\n".join(seg_lines) + "</blockquote>")
        blocks.append(
            "<i>确认后将合并发往频道；若不需要全队列合并，请点下方「拆回独立发布」。</i>"
        )
        return "\n\n".join(blocks)

    groups = queue.grouped_by_va()
    total_pics = queue.total_photos_count()
    dup_cnt = queue.duplicate_items_count()
    header_suffix = f"（含 {total_pics} 张独立封面）" if total_pics else ""
    dup_suffix = f" · 疑似重复 {dup_cnt}" if dup_cnt else ""
    blocks = [
        f"<b>[声优作品批量归档]</b>　共 {len(queue.items)} 部独立作品{header_suffix} · {len(groups)} 个声优分组{dup_suffix}"
    ]
    if queue.status_note:
        blocks.append(f"<i>{_esc(queue.status_note)}</i>")

    group_lines: list[str] = []
    for va_name, items in groups:
        group_lines.append(f"<b>{_esc(va_name)}（{len(items)}）</b>")
        for it in items[:10]:
            badge = _format_batch_item_badge(it)
            suffix = f" ({badge})" if badge else ""
            dup_tag = " [疑重]" if it.duplicate_work_id is not None else ""
            dir_tag = ""
            if it.dir_mode == "flat":
                dir_tag = " [平铺]"
            elif it.dir_mode == "subfolder":
                dir_tag = f" [子目录:{it.dir_folder_name or it.display_title}]"
            va_extra = f" · {'/'.join(it.active_vas()[1:])}" if len(it.active_vas()) > 1 else ""
            group_lines.append(f"· {_esc(it.display_title)}{_esc(va_extra)}{suffix}{_esc(dir_tag)}{dup_tag}")
        if len(items) > 10:
            group_lines.append(f"· ...（其余 {len(items) - 10} 部）")
        group_lines.append("")
    if meta_chips:
        group_lines.append("<b>附加属性</b>　" + " · ".join(meta_chips))

    detail = "\n".join(group_lines).strip()
    if detail:
        blocks.append(f"<blockquote expandable>{detail}</blockquote>")
    if queue.pure_audio_pack_groups():
        blocks.append(
            "<i>发布规则：同声优纯音频（无图）将按每 10 首打包为 1 组相册发往频道（客户端目录内仍直接平铺）；带图/视频消息组各自独立发送。</i>"
        )
    else:
        blocks.append(
            "<i>每组消息将严格保持各自独立发送，互不混并；可用下方按钮批量设声优/社团/标签，或点「条目微调」单独修改或删减某一部。</i>"
        )
    return "\n\n".join(blocks)


def _collect_batch_va_candidates(queue: ArchiveBatchQueue) -> list[tuple[int, int, str]]:
    """Collect up to 3 distinct tag candidates from unassigned ('未分组') items for quick VA promotion."""
    seen: set[str] = set()
    cands: list[tuple[int, int, str]] = []
    for item_idx, it in enumerate(queue.items):
        if (it.va_name or "未分组") != "未分组":
            continue
        for tag_idx, raw_tag in enumerate(it.tags):
            clean = normalize_entity_name(raw_tag)
            if not clean or is_platform_or_format_token(clean):
                continue
            low = clean.lower()
            if low in seen:
                continue
            seen.add(low)
            cands.append((item_idx, tag_idx, clean))
            if len(cands) >= 3:
                return cands
    return cands


def _collect_batch_suggested_va_buttons(queue: ArchiveBatchQueue) -> list[tuple[str, str]]:
    """Return up to 3 quick-assign VA tuples of (label_text, callback_data) prioritizing clean suggested VAs."""
    picked: list[tuple[str, str]] = []
    seen: set[str] = set()
    for item_idx, it in enumerate(queue.items):
        if (it.va_name or "未分组") != "未分组":
            continue
        for cand_idx, cand in enumerate(it.suggested_vas):
            clean = normalize_entity_name(cand)
            if not clean or is_platform_or_format_token(clean):
                continue
            low = clean.lower()
            if low in seen:
                continue
            seen.add(low)
            picked.append((clean, f"curator:batch_pick_va:{item_idx}:{cand_idx}"))
            if len(picked) >= 3:
                return picked
    for item_idx, tag_idx, clean in _collect_batch_va_candidates(queue):
        low = clean.lower()
        if low in seen:
            continue
        seen.add(low)
        picked.append((clean, f"curator:batch_va:{item_idx}:{tag_idx}"))
        if len(picked) >= 3:
            break
    return picked


def _build_batch_buttons(
    queue: ArchiveBatchQueue,
    *,
    styled: bool = True,
    known_vas: Iterable[str] = (),
) -> list[list[Any]]:
    def _mk(label: str, data: bytes, style: Optional[str] = None) -> Any:
        if styled and style:
            return Button.inline(label, data, style=style)
        return Button.inline(label, data)

    if queue.subview == "vas":
        active = queue.resolved_merged_vas()[:16]
        queue._va_active_cache = list(active)
        rows: list[list[Any]] = []
        for i in range(0, len(active), 2):
            rows.append([
                _mk(f"× {v[:12]}", f"curator:batch_rm_va:{i + j}".encode("ascii"))
                for j, v in enumerate(active[i : i + 2])
            ])
        choices = queue.all_suggested_vas(known_vas=known_vas)[:8]
        queue._va_choice_cache = choices
        for i in range(0, len(choices), 2):
            rows.append([
                _mk(f"+ {c[:12]}", f"curator:batch_set_va_choice:{i + j}".encode("ascii"), "primary")
                for j, c in enumerate(choices[i : i + 2])
            ])
        rows.append([
            _mk("+ 手动设唯一声优", b"curator:batch_ask:va_set", "primary"),
            _mk("+ 追加声优", b"curator:batch_ask:va_add"),
        ])
        action_row: list[Any] = []
        if active:
            action_row.append(_mk("清空声优(未分组)", b"curator:batch_va_reset", "danger"))
        action_row.append(_mk("返回队列", b"curator:batch_view:main"))
        rows.append(action_row)
        return rows

    if queue.subview == "tags":
        active = queue.resolved_active_tags()[:12]
        cands = queue.candidate_tags()[:9]
        rows = []
        for i in range(0, len(active), 3):
            rows.append([
                _mk(f"× {t[:10]}", f"curator:batch_rm_mtag:{i + j}".encode("ascii"))
                for j, t in enumerate(active[i : i + 3])
            ])
        for i in range(0, len(cands), 3):
            rows.append([
                _mk(f"+ {t[:10]}", f"curator:batch_adopt_tag:{i + j}".encode("ascii"), "primary")
                for j, t in enumerate(cands[i : i + 3])
            ])
        action_row = [_mk("+ 手动加标签", b"curator:batch_ask:tag_add", "primary")]
        if active:
            action_row.append(_mk("清空标签", b"curator:batch_clear_tags"))
        action_row.append(_mk("返回队列", b"curator:batch_view:main"))
        rows.append(action_row)
        return rows

    if queue.subview == "items":
        per_page = 6
        total_pages = max(1, (len(queue.items) + per_page - 1) // per_page)
        page = min(max(0, queue.item_page), total_pages - 1)
        queue.item_page = page
        start = page * per_page
        end = min(len(queue.items), start + per_page)
        rows = []
        for idx in range(start, end):
            it = queue.items[idx]
            short_title = it.display_title[:14] + ("..." if len(it.display_title) > 14 else "")
            rows.append([
                _mk(f"{idx + 1}. {short_title}", f"curator:batch_item:{idx}".encode("ascii")),
                _mk(f"× 删第{idx + 1}部", f"curator:batch_item_rm:{idx}".encode("ascii"), "danger"),
            ])
        if total_pages > 1:
            nav_row: list[Any] = []
            if page > 0:
                nav_row.append(_mk("上一页", f"curator:batch_items_page:{page - 1}".encode("ascii")))
            if page + 1 < total_pages:
                nav_row.append(_mk("下一页", f"curator:batch_items_page:{page + 1}".encode("ascii")))
            if nav_row:
                rows.append(nav_row)
        pure_cnt = sum(
            1 for it in queue.items
            if not it.photos and it.media_kind == "audio" and it.media_items_count() == 1
        )
        if pure_cnt >= 2:
            pack_label = "同声优音频合并相册: 开" if queue.pack_same_va_audios else "同声优音频合并相册: 关"
            rows.append([_mk(pack_label, b"curator:batch_toggle_audio_pack")])
        dup_cnt = queue.duplicate_items_count()
        if dup_cnt > 0:
            rows.append([_mk(f"剔除重复项 ({dup_cnt})", b"curator:batch_drop_dups", "primary")])
        rows.append([_mk("返回主队列", b"curator:batch_view:main", "primary")])
        return rows

    if queue.subview == "item_edit" and queue.items:
        idx = min(max(0, queue.editing_item_idx or 0), len(queue.items) - 1)
        queue.editing_item_idx = idx
        it = queue.items[idx]
        item_va_low = {v.lower() for v in it.active_vas()}
        item_choices: list[str] = []
        seen_ic: set[str] = set(item_va_low)
        for cand in [*it.suggested_vas, *known_vas]:
            clean_c = normalize_entity_name(cand)
            if not clean_c or clean_c == "未分组" or is_platform_or_format_token(clean_c):
                continue
            low_c = clean_c.lower()
            if low_c not in seen_ic:
                seen_ic.add(low_c)
                item_choices.append(clean_c)
                if len(item_choices) >= 4:
                    break
        queue._item_va_choice_cache = item_choices
        rows = [
            [
                _mk("改标题", b"curator:batch_ask:item_title", "primary"),
                _mk("改声优", b"curator:batch_ask:item_va"),
            ],
        ]
        if it.media_items_count() >= 2 or len(it.photos) >= 2 or it.dir_mode != "auto":
            rows.append([
                _mk("✓ 自动目录" if it.dir_mode == "auto" else "自动目录", b"curator:batch_item_dir_auto", "primary" if it.dir_mode == "auto" else None),
                _mk("✓ 声优平铺" if it.dir_mode == "flat" else "声优平铺", b"curator:batch_item_dir_flat", "primary" if it.dir_mode == "flat" else None),
                _mk("✓ 改子文件夹" if it.dir_mode == "subfolder" else "放入子文件夹", b"curator:batch_item_dir_subfolder", "primary" if it.dir_mode == "subfolder" else None),
            ])
        for ci in range(0, len(item_choices), 2):
            rows.append([
                _mk(f"+ 声优: {c[:10]}", f"curator:batch_item_pick_va:{idx}:{ci + cj}".encode("ascii"), "primary")
                for cj, c in enumerate(item_choices[ci : ci + 2])
            ])
        rows.extend([
            [
                _mk("移出队列", f"curator:batch_item_rm:{idx}".encode("ascii"), "danger"),
            ],
            [
                _mk("返回条目清单", b"curator:batch_view:items"),
                _mk("回主队列", b"curator:batch_view:main"),
            ],
        ])
        return rows

    va_btn_pairs = _collect_batch_suggested_va_buttons(queue)
    has_unassigned = any((it.va_name or "未分组") == "未分组" for it in queue.items)
    quick_vas: list[str] = []
    if has_unassigned and len(va_btn_pairs) < 3:
        seen_q = {name.lower() for name, _ in va_btn_pairs} | set(queue.excluded_vas)
        for kv in known_vas:
            clean_kv = normalize_entity_name(kv)
            if not clean_kv or clean_kv == "未分组":
                continue
            low_kv = clean_kv.lower()
            if low_kv not in seen_q:
                seen_q.add(low_kv)
                quick_vas.append(clean_kv)
                if len(va_btn_pairs) + len(quick_vas) >= 3:
                    break
    queue._quick_va_cache = quick_vas
    all_quick_btns: list[tuple[str, str]] = [
        *va_btn_pairs,
        *((name, f"curator:batch_quick_va:{i}") for i, name in enumerate(quick_vas)),
    ]

    if queue.merge_as_single_work:
        rows = [
            [_mk(f"确认合并发布 (1 部 · {len(queue.items)} 段)", b"curator:batch_pub", "success")],
        ]
        if queue.resolved_merged_va() == "未分组" and all_quick_btns:
            rows.append([
                _mk(f"设为声优: {name[:10]}", cb_data.encode("ascii"), "primary")
                for name, cb_data in all_quick_btns[:3]
            ])
        rows.extend([
            [
                _mk("改作品名", b"curator:batch_rename", "primary"),
                _mk("声优管理", b"curator:batch_view:vas"),
                _mk("设社团", b"curator:batch_ask:circle"),
            ],
            [
                _mk("✓ 自动目录" if queue.dir_mode == "auto" else "自动目录", b"curator:batch_dir_auto", "primary" if queue.dir_mode == "auto" else None),
                _mk("✓ 声优平铺" if queue.dir_mode == "flat" else "声优平铺", b"curator:batch_dir_flat", "primary" if queue.dir_mode == "flat" else None),
                _mk("✓ 改子文件夹" if queue.dir_mode == "subfolder" else "放入子文件夹", b"curator:batch_dir_subfolder", "primary" if queue.dir_mode == "subfolder" else None),
            ],
            [
                _mk("标签管理", b"curator:batch_view:tags"),
                _mk("拆回独立发布", b"curator:batch_split", "primary"),
                _mk("清空队列", b"curator:batch_clear", "danger"),
            ],
        ])
        return rows

    rows = [
        [_mk(f"确认发往频道 ({len(queue.items)} 部)", b"curator:batch_pub", "success")],
    ]
    dup_cnt = queue.duplicate_items_count()
    if dup_cnt > 0:
        rows.append([_mk(f"剔除重复项 ({dup_cnt})", b"curator:batch_drop_dups", "primary")])
    if all_quick_btns:
        rows.append([
            _mk(f"设为声优: {name[:10]}", cb_data.encode("ascii"), "primary")
            for name, cb_data in all_quick_btns[:3]
        ])
    if len(queue.items) == 1:
        it0 = queue.items[0]
        rows.extend([
            [
                _mk("改标题", b"curator:batch_ask:title"),
                _mk("声优管理", b"curator:batch_view:vas"),
                _mk("标签管理", b"curator:batch_view:tags"),
            ],
        ])
        if it0.media_items_count() >= 2 or len(it0.photos) >= 2 or it0.dir_mode != "auto":
            rows.append([
                _mk("✓ 自动目录" if it0.dir_mode == "auto" else "自动目录", b"curator:batch_dir_auto", "primary" if it0.dir_mode == "auto" else None),
                _mk("✓ 声优平铺" if it0.dir_mode == "flat" else "声优平铺", b"curator:batch_dir_flat", "primary" if it0.dir_mode == "flat" else None),
                _mk("✓ 改子文件夹" if it0.dir_mode == "subfolder" else "放入子文件夹", b"curator:batch_dir_subfolder", "primary" if it0.dir_mode == "subfolder" else None),
            ])
        rows.append([
            _mk("设社团", b"curator:batch_ask:circle"),
            _mk("清空队列", b"curator:batch_clear", "danger"),
        ])
    else:
        rows.extend([
            [
                _mk("声优管理", b"curator:batch_view:vas"),
                _mk("设社团", b"curator:batch_ask:circle"),
                _mk("标签管理", b"curator:batch_view:tags"),
            ],
            [
                _mk(f"条目微调 ({len(queue.items)})", b"curator:batch_view:items", "primary"),
                _mk("清空队列", b"curator:batch_clear", "danger"),
            ],
        ])
    return rows


def _web_app_button(
    text: str, url: str, *, style: Optional[str] = None, styled: bool = True
) -> KeyboardInlineButton:
    btn_style = Button._get_style(style, None) if (styled and style) else None
    return KeyboardInlineButton(text, InlineButtonTypeWebView(url), style=btn_style)


def _build_start_buttons(
    has_draft: bool, *, styled: bool = True, mini_app_url: str = ""
) -> Optional[list[list[Any]]]:
    rows: list[list[Any]] = []
    if has_draft:
        if styled:
            rows.append([
                Button.inline("查看当前草稿", b"curator:open_preview", style="primary"),
                Button.inline("清空草稿", b"curator:clear_from_start", style="danger"),
            ])
        else:
            rows.append([
                Button.inline("查看当前草稿", b"curator:open_preview"),
                Button.inline("清空草稿", b"curator:clear_from_start"),
            ])
    if mini_app_url:
        rows.append([_web_app_button("打开管理", mini_app_url, style="primary", styled=styled)])
    return rows or None


def render_prompt_html(draft: CuratorDraft, field_name: str) -> str:
    """Render structured rich-HTML card for interactive field edits."""
    if field_name == "title":
        cur = _esc(draft.effective_title())
        dl = _esc(strip_emojis(draft.dlsite_title)) if draft.dlsite_title else "暂无 DLsite 标题"
        return (
            "<b>[修改作品标题]</b>\n"
            f"<blockquote><b>当前使用</b>\n<code>{cur}</code>\n\n<b>DLsite 原题</b>\n{dl}</blockquote>\n"
            "<i>请直接发送新的主标题；点击上方标题可一键复制修改。</i>"
        )
    if field_name == "rj":
        cur_rj = _esc(draft.rj_code or "未绑定")
        return (
            "<b>[绑定 / 更换番号]</b>\n"
            f"<blockquote><b>当前番号</b>　<code>{cur_rj}</code>\n"
            "<b>自动行为</b>　更换后将清空旧番号标签与声优，重新拉取新番号 DLsite 档案，但<b>保留已传音轨与自传封面</b>。</blockquote>\n"
            "<i>请发送新番号，例如 <code>RJ01739418</code></i>"
        )
    if field_name == "circle":
        cur_circle = _esc(draft.effective_circle() or "未设置")
        dl_circle = _esc(draft.dlsite_circle or "暂无 DLsite 社团")
        return (
            "<b>[修改制作社团]</b>\n"
            f"<blockquote><b>当前社团</b>　<code>{cur_circle}</code>\n<b>DLsite 官方</b>　{dl_circle}</blockquote>\n"
            "<i>请直接发送新的社团名称，或点击下方按钮还原。</i>"
        )
    if field_name in ("va_set", "va_add", "va_rm"):
        cur_vas = "\n".join(f"· <code>{_esc(v)}</code>" for v in draft.vas) if draft.vas else "暂无声优"
        if field_name == "va_set":
            title_txt = "[设为唯一声优]"
            tip = "请发送新的声优名，将直接替换清空现有全部声优。"
        elif field_name == "va_add":
            title_txt = "[追加声优]"
            tip = "请发送要追加的声优名，多个可用空格或逗号隔开。"
        else:
            title_txt = "[删除声优]"
            tip = "请发送要移除的声优名，多个可用空格或逗号隔开。"
        return f"<b>{title_txt}</b>\n<blockquote><b>当前声优</b>\n{cur_vas}</blockquote>\n<i>{tip}</i>"
    if field_name in ("tag_add", "tag_rm"):
        tags = draft.merged_tags()
        tag_str = " ".join(f"<code>{_esc(t)}</code>" for t in tags[:24]) if tags else "暂无标签"
        title_txt = "[追加标签]" if field_name == "tag_add" else "[屏蔽 / 删除标签]"
        tip = "请发送要追加的标签，多个可用空格或逗号隔开。" if field_name == "tag_add" else "请发送要屏蔽的标签名，多个可用空格或逗号隔开。"
        return f"<b>{title_txt}</b>\n<blockquote><b>当前标签</b>\n{tag_str}</blockquote>\n<i>{tip}</i>"
    if field_name == "dir_folder":
        cur_folder = draft.dir_folder_name or draft.effective_title()
        cur_va = draft.vas[0] if draft.vas else "未分组"
        return (
            "<b>[命名子文件夹]</b>\n"
            f"<blockquote><b>所属声优</b>　<code>{_esc(cur_va)}</code>\n"
            f"<b>当前名称</b>　<code>{_esc(cur_folder)}</code></blockquote>\n"
            "<i>请直接发送要创建的子文件夹名称（即使与声优同名也会强制建为子文件夹），或点下方快捷按钮。</i>"
        )
    return "<b>[输入参数]</b>\n<i>请直接发送新内容。</i>"


def _build_prompt_buttons(draft: CuratorDraft, field_name: str, *, styled: bool = True) -> list[list[Any]]:
    def _mk(label: str, data: bytes, style: Optional[str] = None) -> Any:
        if styled and style:
            return Button.inline(label, data, style=style)
        return Button.inline(label, data)

    if field_name == "dir_folder":
        rows: list[list[Any]] = []
        quick_row = [_mk("沿用当前标题", b"curator:dir_use_title", "primary")]
        if draft.vas:
            quick_row.append(_mk(f"设为 {draft.vas[0][:10]}", b"curator:dir_use_va", "primary"))
        rows.append(quick_row)
        rows.append([_mk("取消输入（保留草稿）", b"curator:cancel_input", "danger")])
        return rows

    row: list[Any] = []
    if field_name == "title" and draft.dlsite_title and not draft.use_dlsite_title:
        row.append(_mk("还原 DLsite 标题", b"curator:restore:title", "primary"))
    elif field_name == "circle" and draft.dlsite_circle:
        row.append(_mk("还原 DLsite 社团", b"curator:restore:circle", "primary"))
    row.append(_mk("取消输入（保留草稿）", b"curator:cancel_input", "danger"))
    return [row]


def render_preview_text(draft: CuratorDraft) -> str:
    """Render clean HTML preview (main channel preview + expandable draft box, or dedicated manager panel)."""
    code_badge = f"<code>{_esc(draft.rj_code or '未绑番号')}</code>"

    if draft.subview == "vas":
        va_lines = [f"· <code>{_esc(v)}</code>" for v in draft.vas] if draft.vas else ["<i>暂无声优</i>"]
        return (
            f"<b>[声优管理面板]</b>　{code_badge}\n\n"
            f"<blockquote expandable><b>当前声优（{len(draft.vas)} 位）</b>\n" + "\n".join(va_lines) + "</blockquote>\n\n"
            "<i>点击下方「× 声优」即可移除；也可直接发送 <code>/add_voice 声优名</code></i>"
        )

    if draft.subview == "tags":
        tags = draft.merged_tags()
        active_line = " ".join(f"#{_esc(format_telegram_hashtag(t))}" for t in tags[:28] if format_telegram_hashtag(t))
        if not active_line:
            active_line = "<i>暂无生效标签</i>"
        inner_parts = [f"<b>生效标签（{len(tags)} 个）</b>\n{active_line}"]
        if draft.excluded_tags:
            ex_list = sorted(draft.excluded_tags)[:16]
            ex_line = " ".join(f"<s>#{_esc(format_telegram_hashtag(t) or t)}</s>" for t in ex_list)
            inner_parts.append(f"\n<b>已屏蔽标签（{len(draft.excluded_tags)} 个）</b>\n{ex_line}")
        return (
            f"<b>[标签管理面板]</b>　{code_badge}\n\n"
            "<blockquote expandable>" + "\n".join(inner_parts) + "</blockquote>\n\n"
            "<i>点击下方按钮移除单个标签；发 <code>/add_tags 标签1 标签2</code> 可批量追加。</i>"
        )

    has_photo = bool(draft.photos or draft.dlsite_cover_bytes)
    caption = render_channel_caption(draft, max_len=600 if has_photo else 1800)
    ordered = draft.ordered_tracks()

    audio_cnt = sum(1 for t in ordered if t.media_kind == "audio")
    video_cnt = sum(1 for t in ordered if t.media_kind == "video")
    sub_cnt = sum(1 for t in ordered if t.media_kind in ("subtitle", "text"))
    photo_cnt = len(draft.photos)

    cover_txt = (
        f"封面 {photo_cnt} 张(自传)"
        if photo_cnt > 0
        else ("封面 DLsite" if draft.dlsite_cover_bytes else "待发封面图")
    )
    sort_label = "按文件名" if draft.sort_by_name else "按接收序"

    draft_lines: list[str] = [
        f"<b>[草稿状态]</b>　{cover_txt} · 音频 {audio_cnt} · 视频 {video_cnt} · 字幕 {sub_cnt} · {sort_label}"
        + (f" · 已滤 {draft.ignored_count}" if draft.ignored_count else "")
    ]

    if ordered:
        for i, t in enumerate(ordered[:4], start=1):
            t_name = t.title if len(t.title) <= 44 else t.title[:41] + "..."
            draft_lines.append(f"{i}. {_esc(t_name)}")
        if len(ordered) > 4:
            draft_lines.append(f"... 共 {len(ordered)} 条媒体")
    else:
        draft_lines.append("<i>待传媒体：请继续发送或转发 音频 / 视频 / LRC 字幕</i>")

    if draft.rj_code and ordered:
        draft_lines.append(f"<i>入库结尾：将把 #{_esc(draft.rj_code)} 写入最后一条媒体，不再单独发送结束帖</i>")
    elif not draft.rj_code and draft.photos:
        videos_only = [t for t in ordered if t.media_kind == "video"]
        has_audio_or_sub = any(t.media_kind in ("audio", "subtitle") for t in ordered)
        if videos_only and not has_audio_or_sub and len(draft.photos) + len(videos_only) <= 10:
            draft_lines.append("<i>发布形式：图片与视频将合并为同一条媒体组发布（不发 #结束）</i>")

    if not draft.rj_code and ((audio_cnt + video_cnt >= 2) or photo_cnt >= 2 or draft.dir_mode != "auto"):
        va_label = draft.vas[0] if draft.vas else "未分组"
        draft_lines.append(
            f"<b>目录层级</b>：{_esc(_format_dir_mode_summary(draft.dir_mode, draft.dir_folder_name, draft.effective_title(), va_label))}"
        )

    if draft.status_note:
        draft_lines.append(f"<i>提示：{_esc(draft.status_note)}</i>")

    if draft.ignored_notes:
        ignored_line = "；".join(_esc(n) for n in draft.ignored_notes[-2:])
        draft_lines.append(f"<i>已跳过：{ignored_line}</i>")

    if draft.duplicate_work:
        dup_id = draft.duplicate_work.get("id")
        dup_tracks = draft.duplicate_work.get("track_count", 0)
        draft_lines.append(f"<b>查重</b>：库中已存在 {_esc(draft.rj_code or '')} (id={dup_id}, {dup_tracks} 轨)")

    if draft.subview == "dup_confirm":
        draft_lines.append("<b>重复确认</b>：请在下方按钮选择替换旧版、保留共存或忽略")

    draft_box = "<blockquote expandable>" + "\n".join(draft_lines) + "</blockquote>"
    return f"{caption}\n\n{draft_box}"


def _build_preview_buttons(
    draft: CuratorDraft,
    *,
    styled: bool = True,
    known_vas: Iterable[str] = (),
) -> list[list[Any]]:
    def _mk(label: str, data: bytes, style: Optional[str] = None) -> Any:
        if styled and style:
            return Button.inline(label, data, style=style)
        return Button.inline(label, data)

    if draft.subview == "tags":
        tags = draft.merged_tags()[:18]
        rows: list[list[Any]] = []
        for i in range(0, len(tags), 3):
            rows.append([
                _mk(f"× {t[:12]}", f"curator:rm_tag:{i + j}".encode("ascii"))
                for j, t in enumerate(tags[i : i + 3])
            ])
        action_row = [_mk("+ 新增标签", b"curator:ask:tag_add", "primary")]
        if draft.excluded_tags:
            action_row.append(_mk("恢复已屏蔽", b"curator:restore_tags"))
        action_row.append(_mk("返回预览", b"curator:view:main"))
        rows.append(action_row)
        return rows

    if draft.subview == "vas":
        vas = draft.vas[:16]
        active_low = {normalize_entity_name(v).lower() for v in vas}
        choices: list[str] = []
        seen_c: set[str] = set(active_low)
        for kv in known_vas:
            clean_kv = normalize_entity_name(kv)
            if not clean_kv or clean_kv == "未分组":
                continue
            low_kv = clean_kv.lower()
            if low_kv not in seen_c:
                seen_c.add(low_kv)
                choices.append(clean_kv)
                if len(choices) >= 6:
                    break
        draft.va_choice_cache = choices
        rows = []
        for i in range(0, len(vas), 2):
            rows.append([
                _mk(f"× {v[:14]}", f"curator:rm_va:{i + j}".encode("ascii"))
                for j, v in enumerate(vas[i : i + 2])
            ])
        for i in range(0, len(choices), 2):
            rows.append([
                _mk(f"+ {c[:12]}", f"curator:draft_pick_va:{i + j}".encode("ascii"), "primary")
                for j, c in enumerate(choices[i : i + 2])
            ])
        rows.append([
            _mk("+ 设为唯一声优", b"curator:ask:va_set", "primary"),
            _mk("+ 追加声优", b"curator:ask:va_add"),
        ])
        bottom_row: list[Any] = []
        if vas:
            bottom_row.append(_mk("清空声优", b"curator:clear_vas", "danger"))
        bottom_row.append(_mk("返回预览", b"curator:view:main"))
        rows.append(bottom_row)
        return rows

    if draft.subview == "dup_confirm":
        return [
            [_mk("替换旧版（删旧贴后重发）", b"curator:dup_replace", "primary")],
            [_mk("保留旧版，新增共存", b"curator:dup_keep", "success")],
            [_mk("忽略本次并清空", b"curator:clear", "danger")],
            [_mk("返回预览", b"curator:view:main")],
        ]

    rows: list[list[Any]] = [
        [_mk("确认发布到频道", b"curator:pub", "success")],
    ]
    if not draft.rj_code:
        if not draft.vas:
            tag_cands = draft.merged_tags()[:3]
            quick_btns: list[tuple[str, str]] = [
                (t, f"curator:set_va_tag:{i}") for i, t in enumerate(tag_cands)
            ]
            if len(quick_btns) < 3:
                seen_qc = {t.lower() for t in tag_cands}
                known_picks: list[str] = []
                for kv in known_vas:
                    clean_kv = normalize_entity_name(kv)
                    if not clean_kv or clean_kv == "未分组" or clean_kv.lower() in seen_qc:
                        continue
                    seen_qc.add(clean_kv.lower())
                    known_picks.append(clean_kv)
                    if len(quick_btns) + len(known_picks) >= 3:
                        break
                draft.va_choice_cache = known_picks
                quick_btns.extend((n, f"curator:draft_pick_va:{i}") for i, n in enumerate(known_picks))
            if quick_btns:
                rows.append([
                    _mk(f"设为声优: {name[:10]}", cb.encode("ascii"), "primary")
                    for name, cb in quick_btns[:3]
                ])
        rows.extend([
            [
                _mk("改标题", b"curator:ask:title"),
                _mk("声优管理", b"curator:view:vas"),
                _mk("标签管理", b"curator:view:tags"),
            ],
            [
                _mk("改社团", b"curator:ask:circle"),
                _mk("改番号", b"curator:ask:rj"),
                _mk("清空草稿", b"curator:clear", "danger"),
            ],
        ])
        audio_cnt = sum(1 for t in draft.tracks if t.media_kind == "audio")
        video_cnt = sum(1 for t in draft.tracks if t.media_kind == "video")
        has_video = video_cnt > 0
        if audio_cnt + video_cnt >= 2 or len(draft.photos) >= 2 or draft.dir_mode != "auto":
            rows.append([
                _mk("✓ 自动目录" if draft.dir_mode == "auto" else "自动目录", b"curator:dir_auto", "primary" if draft.dir_mode == "auto" else None),
                _mk("✓ 声优平铺" if draft.dir_mode == "flat" else "声优平铺", b"curator:dir_flat", "primary" if draft.dir_mode == "flat" else None),
                _mk("✓ 改子文件夹" if draft.dir_mode == "subfolder" else "放入子文件夹", b"curator:dir_subfolder", "primary" if draft.dir_mode == "subfolder" else None),
            ])
        if audio_cnt >= 2 and not has_video:
            rows.append([_mk("拆为平铺单曲(不建文件夹)", b"curator:draft_unpack", "primary")])
        return rows

    title_mode = "DLsite" if draft.use_dlsite_title else "原文"
    sort_mode = "文件名" if draft.sort_by_name else "顺序"
    mode_row = [
        _mk(f"标题:{title_mode}", b"curator:toggle_title"),
        _mk(f"排序:{sort_mode}", b"curator:toggle_sort"),
    ]
    if draft.photos:
        mode_row.insert(0, _mk("清自传图", b"curator:clear_photos"))
    rows.extend([
        [
            _mk("改标题", b"curator:ask:title"),
            _mk("改番号", b"curator:ask:rj"),
            _mk("改社团", b"curator:ask:circle"),
        ],
        [
            _mk("声优管理", b"curator:view:vas"),
            _mk("标签管理", b"curator:view:tags"),
        ],
        mode_row,
        [
            _mk("重查 DLsite", b"curator:refetch", "primary"),
            _mk("清空草稿", b"curator:clear", "danger"),
        ],
    ])
    return rows



