from __future__ import annotations

from collections import OrderedDict
from typing import Any


def build_pagination(page: int, page_size: int, total_count: int) -> dict[str, int]:
    """Build Neiro-strict pagination object (positive page & pageSize, non-negative totalCount)."""
    return {
        "currentPage": max(1, int(page)),
        "pageSize": max(1, int(page_size)),
        "totalCount": max(0, int(total_count)),
    }


def build_track_tree(
    work_id: int,
    work_title: str,
    rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Build Kikoeru/Neiro TrackNode hierarchy from flat DB track rows."""
    root_nodes: list[dict[str, Any]] = []
    folders: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()

    for row in rows:
        file_index = int(row["file_index"])
        media_kind = str(row["media_kind"])
        node_type = "text" if media_kind == "subtitle" else media_kind
        node = {
            "type": node_type,
            "title": row["title"],
            "hash": f"{work_id}/{file_index}",
            "workTitle": work_title,
            "mediaStreamUrl": f"/api/media/stream/{work_id}/{file_index}",
            "mediaDownloadUrl": f"/api/media/download/{work_id}/{file_index}",
            "size": int(row.get("size", 0)),
            "duration": max(0.0, float(row.get("duration", 0.0))),
            "formatHint": str(row.get("ext") or ""),
        }
        folder = str(row.get("folder_path") or "").strip()
        if folder:
            folders.setdefault(folder, []).append(node)
        else:
            root_nodes.append(node)

    folder_nodes: list[dict[str, Any]] = []
    priority = {"图片": 0, "视频": 1}
    ordered_folders = sorted(folders.items(), key=lambda kv: (priority.get(kv[0], 2), kv[0]))
    for folder_name, children in ordered_folders:
        folder_nodes.append(
            {
                "type": "folder",
                "title": folder_name,
                "hash": f"folder:{work_id}:{folder_name}",
                "children": children,
            }
        )
    return [*folder_nodes, *root_nodes]
