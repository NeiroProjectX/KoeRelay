from __future__ import annotations

import base64
from pathlib import Path
from typing import Any, Optional

from koerelay.parser.models import MediaDescriptor
from koerelay.parser.text_cleaner import clean_media_filename

AUDIO_EXTS = {"mp3", "flac", "wav", "m4a", "aac", "alac", "aiff", "aif"}
VIDEO_EXTS = {"mp4", "m4v", "mov"}
SUBTITLE_EXTS = {"lrc", "vtt", "srt", "ass", "ssa"}
TEXT_DOC_EXTS = {"txt", "md", "markdown", "pdf"}
IMAGE_EXTS = {"jpg", "jpeg", "png", "webp", "gif", "bmp"}
IGNORED_EXTS = {
    "zip", "rar", "7z", "tar", "gz", "bz2", "xz", "exe", "apk", "bat", "url", "html", "htm", "lnk",
    "ogg", "opus", "wma", "mkv", "avi", "webm", "flv", "wmv",
}

_MIME_BY_EXT = {
    "mp3": "audio/mpeg",
    "flac": "audio/flac",
    "wav": "audio/wav",
    "m4a": "audio/mp4",
    "aac": "audio/aac",
    "alac": "audio/mp4",
    "aiff": "audio/aiff",
    "aif": "audio/aiff",
    "mp4": "video/mp4",
    "m4v": "video/x-m4v",
    "mov": "video/quicktime",
    "lrc": "text/plain; charset=utf-8",
    "vtt": "text/vtt; charset=utf-8",
    "srt": "application/x-subrip; charset=utf-8",
    "ass": "text/plain; charset=utf-8",
    "ssa": "text/plain; charset=utf-8",
    "txt": "text/plain; charset=utf-8",
    "md": "text/markdown; charset=utf-8",
    "markdown": "text/markdown; charset=utf-8",
    "pdf": "application/pdf",
    "jpg": "image/jpeg",
    "jpeg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "gif": "image/gif",
    "bmp": "image/bmp",
}

_EXT_BY_MIME = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/mp4": "m4a",
    "audio/x-m4a": "m4a",
    "audio/m4a": "m4a",
    "audio/aac": "aac",
    "audio/x-aac": "aac",
    "audio/aacp": "aac",
    "audio/wave": "wav",
    "audio/vnd.wave": "wav",
    "audio/x-alac": "alac",
    "audio/aiff": "aiff",
    "video/mp4": "mp4",
    "video/x-m4v": "m4v",
    "video/quicktime": "mov",
    "application/x-lrc": "lrc",
    "text/x-lrc": "lrc",
    "text/vtt": "vtt",
    "application/x-subrip": "srt",
    "text/x-ssa": "ssa",
    "text/x-ass": "ass",
    "text/plain": "txt",
    "text/markdown": "md",
    "application/pdf": "pdf",
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}


def describe_ignored_media(message: Any) -> str:
    """Return a concise human-readable reason why an unsupported attachment was skipped."""
    media = getattr(message, "media", None)
    doc = getattr(media, "document", None) if media is not None else None
    if doc is None:
        cls_name = type(media).__name__ if media is not None else "UnknownMedia"
        return f"不支持的媒体类型 ({cls_name})"

    attrs = getattr(doc, "attributes", []) or []
    file_name = ""
    is_voice = False
    is_sticker = False
    for attr in attrs:
        cname = type(attr).__name__
        if cname == "DocumentAttributeFilename":
            file_name = str(getattr(attr, "file_name", "") or "").strip()
        elif cname == "DocumentAttributeAudio" and bool(getattr(attr, "voice", False)):
            is_voice = True
        elif cname == "DocumentAttributeSticker":
            is_sticker = True

    if is_sticker:
        return "表情贴纸 (已忽略)"
    if is_voice:
        return "Voice 语音条 (请发送音频文件 mp3/flac/wav/m4a)"
    ext = Path(file_name).suffix.lower().lstrip(".") if file_name else ""
    raw_mime = str(getattr(doc, "mime_type", "") or "").lower().split(";")[0].strip()
    label = file_name or raw_mime or "未知文件"
    if ext in {"zip", "rar", "7z", "tar", "gz", "bz2", "xz"}:
        return f"{label} (已忽略压缩包 .{ext})"
    if ext:
        return f"{label} (不支持格式 .{ext})"
    return f"{label} (不支持媒体格式)"


def guess_mime_type(ext: str, fallback: str = "application/octet-stream") -> str:
    return _MIME_BY_EXT.get(ext.lower().lstrip("."), fallback)


def _pick_largest_photo_size(sizes: list[Any]) -> tuple[str, int]:
    best_type = ""
    best_size = 0
    for s in sizes or []:
        cls_name = type(s).__name__
        if cls_name in ("PhotoSizeEmpty", "PhotoPathSize", "PhotoStrippedSize"):
            continue
        sz = 0
        if hasattr(s, "size") and isinstance(s.size, int):
            sz = s.size
        elif hasattr(s, "bytes") and isinstance(s.bytes, (bytes, bytearray)):
            sz = len(s.bytes)
        elif hasattr(s, "sizes") and isinstance(s.sizes, list) and s.sizes:
            sz = max(s.sizes)
        if sz >= best_size:
            best_size = sz
            best_type = str(getattr(s, "type", ""))
    return best_type, best_size


def is_binary_raw_media(message: Any) -> bool:
    """Return True if message has real file/photo/unsupported binary media (ignoring webpage link previews)."""
    media = getattr(message, "media", None)
    if media is None:
        return False
    cls_name = type(media).__name__
    if cls_name in ("MessageMediaEmpty", "MessageMediaWebPage"):
        return False
    return True


def classify_telethon_message(message: Any) -> Optional[MediaDescriptor]:
    """Classify a Telethon Message into a supported MediaDescriptor, or None if ignored/text-only."""
    media = getattr(message, "media", None)
    if media is None:
        return None

    # 1. Photo post (MessageMediaPhoto)
    photo = getattr(media, "photo", None)
    if photo is not None and hasattr(photo, "id") and hasattr(photo, "access_hash"):
        thumb_type, approx_size = _pick_largest_photo_size(getattr(photo, "sizes", []) or [])
        file_ref = bytes(getattr(photo, "file_reference", b"") or b"")
        return MediaDescriptor(
            media_kind="image",
            title=f"cover_{getattr(message, 'id', 0)}.jpg",
            ext="jpg",
            mime_type="image/jpeg",
            size=approx_size,
            duration=0.0,
            tg_type="photo",
            doc_id=int(photo.id),
            access_hash=int(photo.access_hash),
            dc_id=int(getattr(photo, "dc_id", 2)),
            file_reference_b64=base64.b64encode(file_ref).decode("ascii"),
            has_thumb=True,
            thumb_size_type=thumb_type,
        )

    # 2. Document post (audio / video / subtitle / image-as-file)
    doc = getattr(media, "document", None)
    if doc is None or not hasattr(doc, "id"):
        return None

    attrs = getattr(doc, "attributes", []) or []
    file_name = ""
    duration = 0.0
    is_voice = False
    is_audio_attr = False
    is_video_attr = False
    is_sticker = False
    perf_title = ""

    for attr in attrs:
        cname = type(attr).__name__
        if cname == "DocumentAttributeFilename":
            file_name = str(getattr(attr, "file_name", "") or "").strip()
        elif cname == "DocumentAttributeAudio":
            is_audio_attr = True
            is_voice = bool(getattr(attr, "voice", False))
            duration = float(getattr(attr, "duration", 0) or 0)
            perf = clean_media_filename(
                str(getattr(attr, "performer", "") or "").strip(),
                preserve_ext=False,
            )
            t = clean_media_filename(
                str(getattr(attr, "title", "") or "").strip(),
                preserve_ext=False,
            )
            if perf and t:
                perf_title = f"{perf} - {t}"
            elif t:
                perf_title = t
        elif cname == "DocumentAttributeVideo":
            is_video_attr = True
            duration = float(getattr(attr, "duration", 0) or 0)
        elif cname == "DocumentAttributeSticker":
            is_sticker = True

    if is_sticker or is_voice:
        return None

    raw_mime = str(getattr(doc, "mime_type", "") or "").lower().split(";")[0].strip()
    ext = Path(file_name).suffix.lower().lstrip(".") if file_name else ""
    if not ext and raw_mime in _EXT_BY_MIME:
        ext = _EXT_BY_MIME[raw_mime]

    if ext in IGNORED_EXTS:
        return None

    if ext in AUDIO_EXTS or (not ext and is_audio_attr and raw_mime.startswith("audio/")):
        media_kind = "audio"
        if not ext:
            ext = _EXT_BY_MIME.get(raw_mime, "mp3")
    elif ext in VIDEO_EXTS or (not ext and is_video_attr and raw_mime == "video/mp4"):
        media_kind = "video"
        if not ext:
            ext = "mp4"
    elif ext in SUBTITLE_EXTS:
        media_kind = "subtitle"
    elif ext in TEXT_DOC_EXTS:
        media_kind = "text"
    elif ext in IMAGE_EXTS:
        media_kind = "image"
    else:
        return None

    fallback_base = perf_title or f"track_{getattr(message, 'id', 0)}"
    if not file_name:
        file_name = f"{fallback_base}.{ext}"
    elif not Path(file_name).suffix:
        file_name = f"{file_name}.{ext}"
    file_name = clean_media_filename(
        file_name,
        preserve_ext=True,
        fallback_stem=fallback_base,
    )

    thumbs = getattr(doc, "thumbs", None) or []
    thumb_type, _ = _pick_largest_photo_size(thumbs)
    file_ref = bytes(getattr(doc, "file_reference", b"") or b"")
    mime_type = guess_mime_type(ext, raw_mime or "application/octet-stream")

    return MediaDescriptor(
        media_kind=media_kind,
        title=file_name,
        ext=ext,
        mime_type=mime_type,
        size=int(getattr(doc, "size", 0) or 0),
        duration=max(0.0, duration),
        tg_type="document",
        doc_id=int(doc.id),
        access_hash=int(doc.access_hash),
        dc_id=int(getattr(doc, "dc_id", 2)),
        file_reference_b64=base64.b64encode(file_ref).decode("ascii"),
        has_thumb=bool(thumb_type),
        thumb_size_type=thumb_type,
    )
