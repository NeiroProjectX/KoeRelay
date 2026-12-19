from __future__ import annotations

from pathlib import Path
import re
from typing import Iterable, Optional

_RJ_RE = re.compile(r"(?<![A-Z0-9])((?:RJ|BJ|VJ)\d{6,8})(?![A-Z0-9])", re.IGNORECASE)
_RJ_HASHTAG_RE = re.compile(r"(?<![A-Z0-9])#((?:RJ|BJ|VJ)\d{6,8})(?![A-Z0-9])", re.IGNORECASE)
_HASHTAG_RE = re.compile(r"#([^\s#\[\]【】()（）,，。!！?？]+)")
_VA_LINE_RE = re.compile(
    r"(?im)^[ \t]*(?:[·•\-*]\s*)?(?:CV|声优|声優)(?:[ \t]*[:：][ \t]*|[ \t\u3000]+)(.+)$"
)
_CIRCLE_LINE_RE = re.compile(
    r"(?im)^[ \t]*(?:[·•\-*]\s*)?(?:社团|サークル|Circle)(?:[ \t]*[:：][ \t]*|[ \t\u3000]+)(.+)$"
)
_CODE_LINE_RE = re.compile(r"(?im)^[ \t]*(?:编号|番号|作品号|Code|ID)[ \t]*[:：][ \t]*(.+)$")
_SYNOPSIS_PREFIX_RE = re.compile(r"^(?:简介|簡介|剧情|内容|內容|说明|介绍|故事)\s*[:：]?", re.IGNORECASE)
_PROSE_PUNCT_RE = re.compile(r"[。？！“”「」『』…]")
_META_SUMMARY_LINE_RE = re.compile(
    r"(?i)^[ \t]*(?:(?:RJ|BJ|VJ)\d{6,8}(?:\s*[·/]\s*.*)?|作品档案|·\s*(?:规格|发售|分级)[\s\u3000].*)$"
)
_CIRCLE_ID_PREFIX_RE = re.compile(r"^(?:RG|CP)\d{5,9}\s*[-—:：]\s*", re.IGNORECASE)
_BRACKET_PREFIX_RE = re.compile(r"^\s*(?:【[^】]{1,24}】|\[[^\]]{1,24}\])\s*")
_VTUBER_HEADER_RE = re.compile(r"^\s*#([^\s#\[\]【】()（）]+)\s*\[([^\]]+)\]\s*(.*)$")
_NON_VA_TECH_TOKENS = {
    "asmr", "ku100", "3dio", "mp3", "flac", "wav", "m4a", "aac",
    "高音质", "高音質", "両耳同時", "双耳", "睡眠", "睡眠導入", "vtuber",
    "中文配音版", "中文版", "汉化版", "中文音声", "全编", "完整版", "特典", "r18",
}
_MEANINGFUL_CHAR_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_KNOWN_MEDIA_SUFFIXES = {
    ".mp3", ".flac", ".wav", ".m4a", ".aac", ".alac", ".aiff", ".aif",
    ".mp4", ".m4v", ".mov", ".lrc", ".vtt", ".srt", ".ass", ".ssa",
    ".txt", ".md", ".markdown", ".pdf",
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp",
}
_FN_TG_LINK_BRACKET_RE = re.compile(
    r"[\[\(（【]\s*(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/[^\s\]\)）】]+\s*[\]\)）】]",
    re.IGNORECASE,
)
_FN_TG_LINK_RE = re.compile(
    r"(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/\S+",
    re.IGNORECASE,
)
_FN_AT_BRACKET_RE = re.compile(
    r"[\[\(（【][^\]\)）】\r\n]*?(?<![A-Za-z0-9])@[A-Za-z0-9_]{3,}[^\]\)）】\r\n]*?[\]\)）】]"
)
_FN_AT_BARE_RE = re.compile(r"(?<![A-Za-z0-9])@[A-Za-z0-9_]{3,}\b")
_FN_PROMO_BRACKET_RE = re.compile(
    r"[\[\(（【][^\]\)）】\r\n]{0,24}(?:频道|资源群|分享群|交流群|电报群|tg群|订阅|关注|搬运自|channel|telegram)[^\]\)）】\r\n]{0,24}[\]\)）】]",
    re.IGNORECASE,
)
_FN_PROMO_EDGE_RE = re.compile(
    r"(?:^|\s*[|\-–—·•/｜¦_]+\s*)(?:频道|资源群|分享群|交流群|tg群|搬运自)\s*[:：]?\s*[^\s|\-–—·•｜¦]{1,32}$"
    r"|^(?:频道|资源群|分享群|交流群|tg群|搬运自)\s*[:：]?\s*[^\s|\-–—·•｜¦]{1,32}\s*[|\-–—·•/｜¦_]+\s*",
    re.IGNORECASE,
)
_FN_EMPTY_WRAPPER_RE = re.compile(r"\[\s*\]|【\s*】|\(\s*\)|（\s*）")
_EMOJI_STRIP_RE = re.compile(
    r"[\U0001F1E6-\U0001F1FF\U0001F300-\U0001FAFF\u2600-\u27BF\u23E9-\u23FA\u25A0-\u25FF\uFE0E\uFE0F\u200D]+"
)
_STRIP_BOUNDARY_CHARS = " \t\r\n@#.,，。、·!！?？:："
_PAIR_WRAPPERS = (("(", ")"), ("（", "）"), ("[", "]"), ("【", "】"), ("「", "」"), ("『", "』"))


def strip_emojis(text: str) -> str:
    """Remove decorative/UI emoji symbols while keeping normal CJK/Latin punctuation intact."""
    cleaned = _EMOJI_STRIP_RE.sub("", text or "")
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned).strip()
    return cleaned


def normalize_entity_name(raw: str, *, unescape_hashtag: bool = False) -> str:
    """Strip emojis, outer punctuation, and balanced outer brackets without breaking inner '(alias)'."""
    raw_str = raw or ""
    if unescape_hashtag or raw_str.lstrip().startswith("#"):
        raw_str = raw_str.replace("_", " ")
    cleaned = strip_emojis(raw_str).strip(_STRIP_BOUNDARY_CHARS)
    changed = True
    while changed and len(cleaned) >= 2:
        changed = False
        for left, right in _PAIR_WRAPPERS:
            if cleaned.startswith(left) and cleaned.endswith(right):
                inner = cleaned[len(left) : -len(right)].strip(_STRIP_BOUNDARY_CHARS)
                if inner:
                    cleaned = inner
                    changed = True
                    break
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def normalize_circle_name(raw: str, *, unescape_hashtag: bool = False) -> str:
    """Normalize circle name and strip DLsite maker ID prefix like 'RG01012045 - '."""
    raw_str = raw or ""
    has_hash = unescape_hashtag or raw_str.lstrip().startswith("#")
    cleaned = normalize_entity_name(raw_str, unescape_hashtag=has_hash)
    cleaned = _CIRCLE_ID_PREFIX_RE.sub("", cleaned).strip()
    return normalize_entity_name(cleaned, unescape_hashtag=has_hash)


def split_compound_tag(raw: str, *, unescape_hashtag: bool = False) -> list[str]:
    """Split slash/pipe-joined tags (e.g. '主题A/主题B') into valid single Telegram tags."""
    raw_str = raw or ""
    has_hash = unescape_hashtag or raw_str.lstrip().startswith("#")
    out: list[str] = []
    for part in re.split(r"[/／|｜、,，]+", raw_str):
        clean = normalize_entity_name(part, unescape_hashtag=has_hash)
        if clean:
            out.append(clean)
    return out


def format_telegram_hashtag(tag: str) -> str:
    """Convert a tag or circle/VA name into an unbroken Telegram hashtag (valid characters only)."""
    clean = normalize_entity_name(tag)
    clean = re.sub(r"[\s\u3000\-/／|｜()（）\[\]【】「」『』.,，。、·!！?？:：]+", "_", clean).strip("_")
    return clean


def is_meaningful_text(text: str) -> bool:
    """Return True if text contains at least one alphanumeric/CJK/kana character (not pure symbols like '✿')."""
    return bool(_MEANINGFUL_CHAR_RE.search(text or ""))


def clean_media_filename(
    filename: str,
    cleanup_regexes: Iterable[str] = (),
    *,
    preserve_ext: bool = True,
    fallback_stem: str = "",
) -> str:
    """Strip @mentions, t.me links, and channel-promo tags from media filenames/titles while preserving extension."""
    raw = (filename or "").strip()
    if not raw:
        return fallback_stem
    suffix = ""
    stem = raw
    if preserve_ext:
        cand_ext = Path(raw).suffix
        if cand_ext and cand_ext.lower() in _KNOWN_MEDIA_SUFFIXES:
            suffix = cand_ext.lower()
            stem = raw[: -len(cand_ext)]

    cleaned = _FN_TG_LINK_BRACKET_RE.sub(" ", stem)
    cleaned = _FN_TG_LINK_RE.sub(" ", cleaned)
    cleaned = _FN_AT_BRACKET_RE.sub(" ", cleaned)
    cleaned = _FN_PROMO_BRACKET_RE.sub(" ", cleaned)
    cleaned = _FN_AT_BARE_RE.sub(" ", cleaned)
    cleaned = _FN_PROMO_EDGE_RE.sub(" ", cleaned)

    for pat in cleanup_regexes:
        try:
            cleaned = re.sub(pat, " ", cleaned)
        except re.error:
            continue

    # Collapse dangling brackets and repeated separators left by stripped tokens.
    for _ in range(3):
        prev = cleaned
        cleaned = _FN_EMPTY_WRAPPER_RE.sub(" ", cleaned)
        cleaned = re.sub(r"\s{2,}", " ", cleaned)
        cleaned = re.sub(r"[_\-]{2,}", "-", cleaned)
        cleaned = cleaned.strip(" \t\r\n_-·•|｜¦:：/\\")
        if cleaned == prev:
            break

    if not cleaned or not is_meaningful_text(cleaned):
        cleaned = fallback_stem.strip()
    if not cleaned:
        return f"track{suffix}" if suffix else ""
    return f"{cleaned}{suffix}" if suffix else cleaned


def extract_rj_code(text: str) -> Optional[str]:
    if not text:
        return None
    for code_line in _CODE_LINE_RE.finditer(text):
        m = _RJ_RE.search(code_line.group(1))
        if m:
            return m.group(1).upper()
    tag_m = _RJ_HASHTAG_RE.search(text)
    if tag_m:
        return tag_m.group(1).upper()
    m = _RJ_RE.search(text)
    return m.group(1).upper() if m else None


def is_seal_message(text: str, has_media: bool, seal_markers: Iterable[str]) -> bool:
    """Return True if a pure-text message acts as an end-of-work seal (#结束 / --- / standalone #RJ)."""
    if has_media:
        return False
    stripped = (text or "").strip()
    if not stripped:
        return False
    lowered = stripped.lower()
    lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
    tokens = set(lowered.split())
    for marker in seal_markers:
        m = marker.strip().lower()
        if not m:
            continue
        if lowered == m:
            return True
        if is_meaningful_text(m):
            if (
                any(ln.lower() == m for ln in lines)
                or (m.startswith("#") and m in tokens)
                or (len(stripped) <= 64 and m in tokens)
            ):
                return True
        else:
            # Punctuation-only markers (e.g. '---') must not fire inside multi-clause prose.
            if lines and all(ln.lower() == m for ln in lines):
                return True

    # Standalone "#RJ123456" (optionally with trailing #tags) with no prose lines acts as a seal.
    if len(lines) == 1 and re.match(r"^#?(?:RJ|BJ|VJ)\d{6,8}(?:\s+#\S+)*$", stripped, re.IGNORECASE):
        return True
    return False


def is_skip_message(text: str, skip_markers: Iterable[str]) -> bool:
    """Return True if a message contains a standalone skip/announcement marker."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    lowered = stripped.lower()
    tokens = set(lowered.split())
    line_list = [ln.strip() for ln in lowered.splitlines() if ln.strip()]
    delims = " \t:：,，-—!/"
    for marker in skip_markers:
        m = marker.strip().lower()
        if not m:
            continue
        if lowered == m or m in tokens:
            return True
        for ln in line_list:
            if ln == m or (ln.startswith(m) and (len(ln) == len(m) or ln[len(m)] in delims)):
                return True
    return False


def extract_archive_va_from_filename(filename: str) -> Optional[str]:
    """Infer creator/VA name from piped archive filename suffixes like 'ASMR_title｜羊娘めめ.mp3'."""
    stem = Path(filename or "").stem.strip()
    if not stem:
        return None
    parts = [p.strip() for p in re.split(r"[|｜¦]+", stem) if p.strip()]
    if len(parts) < 2:
        return None
    candidate = re.sub(r"(?i)\s*(?:vtuber|asmr|直播|录播|生放送)\b", "", parts[-1]).strip()
    candidate = normalize_entity_name(candidate)
    if not candidate or len(candidate) > 28 or candidate.lower() in _NON_VA_TECH_TOKENS:
        return None
    if re.fullmatch(r"[\d._-]+", candidate):
        return None
    return candidate


def is_standalone_archive_media(text: str) -> bool:
    """Return True if a media message carries its own standalone non-RJ work caption."""
    stripped = (text or "").strip()
    if not stripped or extract_rj_code(stripped) is not None:
        return False
    for ln in stripped.splitlines():
        s = ln.strip()
        if _VTUBER_HEADER_RE.match(s) or _VA_LINE_RE.match(s):
            return True
    non_meta_lines = [
        ln.strip()
        for ln in stripped.splitlines()
        if ln.strip() and not (_VA_LINE_RE.match(ln) or _CIRCLE_LINE_RE.match(ln) or _CODE_LINE_RE.match(ln))
    ]
    if not non_meta_lines:
        return False
    first_clean = _HASHTAG_RE.sub("", non_meta_lines[0]).strip(" []【】-|：:·")
    if not is_meaningful_text(first_clean):
        return False
    has_cjk = any("\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff" for ch in first_clean)
    return len(first_clean) >= (2 if has_cjk else 4)


def extract_hashtags(text: str, seal_markers: Iterable[str]) -> list[str]:
    if not text:
        return []
    marker_set = {m.strip().lstrip("#").lower() for m in seal_markers if m.strip()}
    seen: set[str] = set()
    result: list[str] = []
    # Skip structured metadata lines (社团:/声优:/编号:) and strip leading #VA in #VA[#tag1 #tag2] headers.
    content_lines: list[str] = []
    for ln in text.splitlines():
        if _VA_LINE_RE.match(ln) or _CIRCLE_LINE_RE.match(ln) or _CODE_LINE_RE.match(ln):
            continue
        vm = _VTUBER_HEADER_RE.match(ln)
        if vm:
            content_lines.append(f"{vm.group(2)} {vm.group(3)}")
        else:
            content_lines.append(ln)
    for m in _HASHTAG_RE.finditer("\n".join(content_lines)):
        for tag in split_compound_tag(m.group(1), unescape_hashtag=True):
            low = tag.lower()
            if low in marker_set:
                continue
            if re.fullmatch(r"(?:rj|bj|vj)\d{6,8}", low):
                continue
            if low not in seen:
                seen.add(low)
                result.append(tag)
    return result


def extract_va_and_circle(text: str) -> tuple[list[str], Optional[str]]:
    vas: list[str] = []
    va_index: dict[str, int] = {}
    circle: Optional[str] = None
    if not text:
        return vas, circle

    def _looks_like_valid_entity(name: str) -> bool:
        if not name or len(name) > 40:
            return False
        if _SYNOPSIS_PREFIX_RE.match(name) or _PROSE_PUNCT_RE.search(name):
            return False
        return True

    def _add_va(raw_name: str, *, unescape_hashtag: bool = False) -> None:
        name = normalize_entity_name(raw_name, unescape_hashtag=unescape_hashtag)
        if not _looks_like_valid_entity(name):
            return
        dedup_key = re.sub(r"[\s_]+", " ", name).lower()
        if dedup_key not in va_index:
            va_index[dedup_key] = len(vas)
            vas.append(name)
        else:
            idx = va_index[dedup_key]
            if "_" in vas[idx] and "_" not in name:
                vas[idx] = name

    for m in _VA_LINE_RE.finditer(text):
        raw_val = m.group(1).strip()
        if not raw_val or _SYNOPSIS_PREFIX_RE.match(raw_val):
            continue
        parts = re.split(r"[,，、/|·]+|\u3000+|\s+(?=[@#])|\s{2,}", raw_val)
        for p in parts:
            _add_va(p)

    for ln in text.splitlines():
        vm = _VTUBER_HEADER_RE.match(ln)
        if vm:
            _add_va(vm.group(1), unescape_hashtag=True)

    cm = _CIRCLE_LINE_RE.search(text)
    if cm:
        raw_circle = cm.group(1).strip()
        if raw_circle and not _SYNOPSIS_PREFIX_RE.match(raw_circle):
            first_part = re.split(r"[\s\u3000]+(?=[@#])|[,，、/|]+", raw_circle, maxsplit=1)[0]
            c = normalize_circle_name(first_part)
            if _looks_like_valid_entity(c):
                circle = c
    return vas, circle


_TRAILING_SUMMARY_TOKEN_RE = re.compile(
    r"^(?:"
    r"\d+|"
    r"[共全第]?\d+[首部集话話期篇条段]|"
    r"结束|完结|完毕|已完结|全集|全集完|全篇|完|"
    r"感谢分享|谢谢分享|感谢|谢谢|分享|致谢|自存|搬运|收录|整理|合集|"
    r"end|done|over|finish|finished|thanks?|thank|thx|share|shared|archive"
    r")$",
    re.IGNORECASE,
)


def is_trailing_summary_line(text: str) -> bool:
    """Return True if text (after stripping hashtags/RJ codes) is only a closing/gratitude/count phrase."""
    cleaned = _HASHTAG_RE.sub("", text or "")
    cleaned = _RJ_RE.sub("", cleaned).strip(" -|：:·.,，。!！?？[]【】()（）")
    if not cleaned:
        return True
    tokens = re.findall(
        r"全?\d+[首部集话話期篇条段]|[A-Za-z]+|\d+|[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+",
        cleaned,
    )
    if not tokens:
        return True
    has_closing_keyword = False
    for tok in tokens:
        if not _TRAILING_SUMMARY_TOKEN_RE.match(tok):
            return False
        if not tok.isdigit():
            has_closing_keyword = True
    return has_closing_keyword


def clean_message_text(
    raw_text: str,
    cleanup_regexes: Iterable[str],
    seal_markers: Iterable[str],
) -> tuple[str, str]:
    """Return (cleaned_full_text, inferred_title)."""
    text = (raw_text or "").replace("\r\n", "\n").strip()
    for pat in cleanup_regexes:
        try:
            text = re.sub(pat, "", text)
        except re.error:
            continue

    marker_set = {m.strip().lower() for m in seal_markers if m.strip()}
    cleaned_lines: list[str] = []
    for line in text.splitlines():
        ln = line.strip()
        if not ln:
            continue
        if ln.lower() in marker_set:
            continue
        cleaned_lines.append(ln)

    cleaned_full = "\n".join(cleaned_lines).strip()
    vas_hint, _ = extract_va_and_circle(cleaned_full)

    # Pick first meaningful non-hashtag-only line as candidate title.
    title = ""
    for ln in cleaned_lines:
        if (
            _VA_LINE_RE.match(ln)
            or _CIRCLE_LINE_RE.match(ln)
            or _CODE_LINE_RE.match(ln)
            or _META_SUMMARY_LINE_RE.match(ln)
        ):
            continue
        vm = _VTUBER_HEADER_RE.match(ln)
        if vm:
            candidate = vm.group(3).strip()
        else:
            candidate = ln
        # Remove inline hashtags and RJ prefixes for cleaner display title.
        candidate = _HASHTAG_RE.sub("", candidate)
        candidate = _RJ_RE.sub("", candidate).strip(" -|：:·")
        if is_trailing_summary_line(candidate):
            continue
        # Strip trailing duplicate '| VA VTuber' / '¦ VA' signature from livestream titles.
        for va in vas_hint:
            candidate = re.sub(
                rf"\s*[|｜¦]\s*{re.escape(va)}(?:\s+VTuber)?\s*$",
                "",
                candidate,
                flags=re.IGNORECASE,
            ).strip()
        if candidate:
            title = candidate
            break
    return cleaned_full, title


_MULTIPART_SUFFIX_RE = re.compile(
    r"(?:"
    r"[_\-\s·]*(?:part|pt|p|ep|vol|disc|cd)\s*0*\d{1,3}"
    r"|[_\-\s·]*第\s*0*\d{1,3}\s*[话話部集回段]"
    r"|[_\-\s·]*[\(\[（【]0*\d{1,3}[\)\]）】]"
    r"|[_\-\s·]+(?:0*\d{1,3}|[上中下]|[前后前後][篇編话話部]?)"
    r")$",
    re.IGNORECASE,
)


def split_multipart_suffix(text: str) -> tuple[str, bool]:
    """Strip trailing part/episode markers like 'Part1', 'P2', '(01)', '上/下'."""
    raw = (text or "").strip()
    if not raw:
        return "", False
    stripped = _MULTIPART_SUFFIX_RE.sub("", raw).strip(" _-·|｜:：")
    if stripped and stripped != raw and is_meaningful_text(stripped):
        return stripped, True
    return raw, False


def infer_common_series_title(titles: Iterable[str]) -> str:
    """Infer shared series title from multipart track/work titles."""
    cleaned_list = [strip_emojis(t or "").strip() for t in titles if (t or "").strip()]
    if not cleaned_list:
        return ""
    stripped_bases = [split_multipart_suffix(t)[0] for t in cleaned_list]
    first_base = stripped_bases[0]
    first_key = re.sub(r"[\s_\-·]+", "", first_base).lower()
    if first_key and all(re.sub(r"[\s_\-·]+", "", b).lower() == first_key for b in stripped_bases):
        return first_base
    if len(cleaned_list) >= 2:
        prefix = cleaned_list[0]
        for other in cleaned_list[1:]:
            limit = min(len(prefix), len(other))
            idx = 0
            while idx < limit and prefix[idx].lower() == other[idx].lower():
                idx += 1
            prefix = prefix[:idx]
        prefix = prefix.strip(" _-·|｜:：([（【#")
        if is_meaningful_text(prefix):
            has_cjk = any("\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff" for ch in prefix)
            if len(prefix) >= (2 if has_cjk else 4):
                return prefix
    return first_base or cleaned_list[0]


_GENERIC_CONTENT_TAGS = {
    "asmr", "ku100", "3dio", "黑3dio", "binaural", "mp3", "flac", "wav", "m4a", "aac", "mp4",
    "掏耳", "舔耳", "耳かき", "耳掃除", "睡眠", "睡眠導入", "助眠", "触发音",
    "音压", "透明水压", "透明水圧", "有人声", "无人声", "杂谈", "雑談", "吃播",
    "咀嚼音", "按摩", "推油", "双耳", "立体声", "双声道", "双声道立体声", "人头麦",
    "白噪音", "雨声", "自然音", "环境音", "催眠", "剧情", "情景剧", "bgm", "sfx",
    "中文", "日语", "日语音声", "中文音声", "中文配音版", "中文版", "汉化版", "字幕",
    "简体中文", "繁体中文", "日本語", "录播", "直播", "生放送", "实写", "実写",
    "高音质", "高音質", "高画质", "无修", "無修正", "完整版", "试听",
    "fanclub", "fc", "r18", "r15", "all", "全年龄", "全年齡", "一般向",
    "纯爱", "温馨", "角色扮演", "vr", "vtuber", "结束", "合集", "免费", "sfw", "nsfw",
    "动画", "動畫", "애니메이션", "with", "live", "clip", "full", "ver", "preview", "teaser", "shorts",
}
_SINGLE_BRACKET_HASHTAG_RE = re.compile(r"\[\s*#([^\s#\[\]【】()（）,，。!！?？]+)\s*\]")
_DATE_TOKEN_RE = re.compile(r"^(?:\d{4}[./\-年]?\d{1,2}(?:[./\-月]\d{1,2}日?)?|\d{1,2}[./\-月]\d{1,2}日?|\d{3,4}p|\d+fps)$", re.IGNORECASE)
_NOISE_MIC_OR_FORMAT_RE = re.compile(r"(?:ku\s*100|3\s*dio|binaural|\basmr\b)", re.IGNORECASE)


_MEDIA_PLATFORM_FORMAT_TOKENS = {
    "mp3", "flac", "wav", "m4a", "aac", "alac", "aiff", "ogg", "opus", "mp4", "mov", "m4v",
    "lossless", "无损", "无损音质", "hires", "hi-res",
    "网易云音乐", "网易云", "qq音乐", "酷狗音乐", "酷我音乐", "spotify", "apple music",
    "youtube", "bilibili", "b站", "niconico", "twitter", "x", "fanbox", "fantia", "patreon",
    "音乐", "歌曲", "单曲", "未知", "未知歌手", "unknown", "unknown artist", "various artists",
}


def is_platform_or_format_token(name: str) -> bool:
    clean = normalize_entity_name(name)
    if not clean:
        return True
    return clean.lower() in _MEDIA_PLATFORM_FORMAT_TOKENS


def is_plausible_va_tag(name: str) -> bool:
    clean = normalize_entity_name(name)
    if not clean or len(clean) > 28:
        return False
    low = clean.lower()
    if low in _GENERIC_CONTENT_TAGS or low in _MEDIA_PLATFORM_FORMAT_TOKENS:
        return False
    if _NOISE_MIC_OR_FORMAT_RE.search(clean):
        return False
    if _DATE_TOKEN_RE.match(clean) or re.fullmatch(r"[\d._\-]+", clean):
        return False
    return is_meaningful_text(clean)


def _is_plausible_va_tag(name: str) -> bool:
    return is_plausible_va_tag(name)


def extract_trailing_artist_candidate(text: str) -> Optional[str]:
    """Infer trailing 'Title - Artist' performer/VA candidate from music/clip titles."""
    raw = strip_emojis(text or "").strip()
    if not raw:
        return None
    first_line = raw.splitlines()[0].strip()
    first_line = _HASHTAG_RE.sub("", first_line).strip()
    parts = [p.strip() for p in re.split(r"\s+[-–—]\s+", first_line) if p.strip()]
    if len(parts) < 2:
        return None
    cand = normalize_entity_name(parts[-1])
    if not cand or len(cand) > 32:
        return None
    if not is_plausible_va_tag(cand):
        return None
    # Reject trailing episode/part indicators such as 'Part 1', 'Ep 2', '上/下'.
    if re.fullmatch(r"(?:part|pt|p|ep|vol|disc|cd)\s*0*\d{1,3}|第\s*0*\d{1,3}\s*[话話部集回段]|[上中下]|[前后前後][篇編话話部]?", cand, re.IGNORECASE):
        return None
    return cand


def infer_non_rj_va_candidates(
    raw_text: str,
    title_hint: str = "",
    tags: Iterable[str] = (),
    known_vas: Iterable[str] = (),
) -> list[str]:
    """Recover VA names for non-RJ posts when source omits explicit '声优：' prefix."""
    tag_list = [normalize_entity_name(t) for t in tags if normalize_entity_name(t)]
    tag_low_map = {t.lower(): t for t in tag_list}
    known_map: dict[str, str] = {}
    for kv in known_vas:
        clean_kv = normalize_entity_name(kv)
        if clean_kv:
            known_map[re.sub(r"[\s_]+", "", clean_kv).lower()] = clean_kv

    # 1. Check extracted hashtags against known DB VA names first.
    if known_map:
        matched: list[str] = []
        seen_m: set[str] = set()
        for t in tag_list:
            key = re.sub(r"[\s_]+", "", t).lower()
            if key in known_map:
                canon = known_map[key]
                if canon.lower() not in seen_m:
                    seen_m.add(canon.lower())
                    matched.append(canon)
        if matched:
            return matched

    # 2. Bracketed 【VA】 inside title matching either known VAs or a hashtag.
    for br in re.findall(r"【([^】]{1,32})】", title_hint or raw_text or ""):
        clean_br = normalize_entity_name(br)
        if not clean_br:
            continue
        compact = re.sub(r"[\s_]+", "", clean_br).lower()
        if compact in known_map:
            return [known_map[compact]]
        if clean_br.lower() in tag_low_map and _is_plausible_va_tag(clean_br):
            return [tag_low_map[clean_br.lower()]]

    # 3. Single bracketed [#ポメ子] when source wrapped only the VA name in square brackets.
    for m in _SINGLE_BRACKET_HASHTAG_RE.finditer(raw_text or ""):
        cand = normalize_entity_name(m.group(1))
        if _is_plausible_va_tag(cand):
            return [cand]

    return []
