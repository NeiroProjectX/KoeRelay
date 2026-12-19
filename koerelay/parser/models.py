from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any, Optional


@dataclass(slots=True)
class MediaDescriptor:
    media_kind: str  # "audio" | "video" | "subtitle" | "image"
    title: str
    ext: str
    mime_type: str
    size: int
    duration: float
    tg_type: str  # "document" | "photo"
    doc_id: int
    access_hash: int
    dc_id: int
    file_reference_b64: str
    has_thumb: bool = False
    thumb_size_type: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "media_kind": self.media_kind,
            "title": self.title,
            "ext": self.ext,
            "mime_type": self.mime_type,
            "size": self.size,
            "duration": self.duration,
            "tg_type": self.tg_type,
            "doc_id": self.doc_id,
            "access_hash": self.access_hash,
            "dc_id": self.dc_id,
            "file_reference_b64": self.file_reference_b64,
            "has_thumb": self.has_thumb,
            "thumb_size_type": self.thumb_size_type,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> MediaDescriptor:
        return cls(
            media_kind=str(data["media_kind"]),
            title=str(data["title"]),
            ext=str(data["ext"]),
            mime_type=str(data["mime_type"]),
            size=int(data.get("size", 0)),
            duration=float(data.get("duration", 0.0)),
            tg_type=str(data.get("tg_type", "document")),
            doc_id=int(data["doc_id"]),
            access_hash=int(data["access_hash"]),
            dc_id=int(data["dc_id"]),
            file_reference_b64=str(data.get("file_reference_b64", "")),
            has_thumb=bool(data.get("has_thumb", False)),
            thumb_size_type=str(data.get("thumb_size_type", "")),
        )

    @property
    def file_reference_bytes(self) -> bytes:
        if not self.file_reference_b64:
            return b""
        return base64.b64decode(self.file_reference_b64.encode("ascii"))


@dataclass(slots=True)
class ParsedChannelMessage:
    chat_id: int
    msg_id: int
    grouped_id: Optional[int]
    date_ts: int
    edit_date_ts: Optional[int]
    text: str
    msg_kind: str  # "photo" | "text" | "media" | "seal" | "ignored"
    media: Optional[MediaDescriptor] = None
    rj_code: Optional[str] = None
