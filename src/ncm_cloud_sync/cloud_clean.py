"""云盘清理：识别重复条目与非 VIP（免费可播放）歌曲；无版权/灰色歌曲会被标记并排除。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .errors import AuthError, RateLimitError

_AUDIO_SUFFIXES = {
    ".mp3",
    ".flac",
    ".m4a",
    ".aac",
    ".ogg",
    ".opus",
    ".wav",
    ".wma",
    ".ape",
}


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _artist_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        return str(value.get("name") or "").strip()
    if isinstance(value, list):
        names = []
        for item in value:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
            else:
                name = str(item or "").strip()
            if name:
                names.append(name)
        return " / ".join(names)
    return ""


def _name_key(value: str) -> str:
    """文件名判重键：去扩展名、忽略大小写，并去掉末尾的 " (数字)"。"""
    name = Path(str(value)).name
    suffix = Path(name).suffix.lower()
    stem = Path(name).stem if suffix in _AUDIO_SUFFIXES else name
    if stem.endswith(")") and " (" in stem:
        head, tail = stem.rsplit(" (", 1)
        if tail[:-1].isdigit():
            stem = head
    return stem.strip().casefold()


def _copyright_hint(*sources: Any) -> str:
    for source in sources:
        if not isinstance(source, dict):
            continue
        hint = source.get("noCopyrightRcmd")
        if not isinstance(hint, dict):
            continue
        text = str(hint.get("typeDesc") or "").strip()
        if text:
            return text
        if hint.get("songId") or _as_int(hint.get("type"), 0) > 0:
            return "无版权"
    return ""


def _parse_cloud_item(song: dict[str, Any]) -> dict[str, Any] | None:
    private = song.get("privateCloud")
    detail = private if isinstance(private, dict) else song
    simple = song.get("simpleSong")
    simple = simple if isinstance(simple, dict) else {}
    inner_song = song.get("song")
    inner_song = inner_song if isinstance(inner_song, dict) else {}
    song_id = _as_int(
        detail.get("songId") or song.get("songId") or 0,
        0,
    )
    md5 = str(detail.get("md5") or song.get("md5") or "").strip().lower()
    name = str(
        detail.get("name")
        or detail.get("songName")
        or detail.get("fileName")
        or simple.get("name")
        or song.get("name")
        or song.get("songName")
        or ""
    ).strip()
    artist = _artist_text(
        detail.get("artist")
        or simple.get("ar")
        or simple.get("artists")
        or inner_song.get("ar")
        or inner_song.get("artists")
        or song.get("artist")
        or ""
    )
    album_value = detail.get("album") or simple.get("al") or simple.get("album") or {}
    if isinstance(album_value, dict):
        album = str(album_value.get("name") or "").strip()
    else:
        album = str(album_value or "").strip()
    size = _as_int(
        detail.get("fileSize")
        or detail.get("size")
        or song.get("fileSize")
        or song.get("size")
        or 0,
        0,
    )
    public_id = _as_int(
        simple.get("id") or inner_song.get("id") or song.get("publicId") or 0,
        0,
    )
    fee_value = simple.get("fee")
    if fee_value is None:
        fee_value = inner_song.get("fee", song.get("fee"))
    fee = _as_int(fee_value, -1) if fee_value is not None else None
    privilege = song.get("privilege")
    st = None
    for source in (privilege, simple, inner_song, song, detail):
        if isinstance(source, dict) and source.get("st") is not None:
            st = _as_int(source.get("st"), 0)
            break
    copyright_hint = _copyright_hint(song, detail, simple, inner_song)
    return {
        "song_id": song_id,
        "md5": md5,
        "name": name,
        "artist": artist,
        "album": album,
        "size": size,
        "public_id": public_id,
        "fee": fee,
        "st": st,
        "copyright_hint": copyright_hint,
        "copyright_blocked": False,
        "exact_duplicate": False,
        "same_name_duplicate": False,
        "duplicate_of": None,
        "non_vip": False,
    }


def _group_exact(items: list[dict[str, Any]]) -> None:
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        if item["song_id"] > 0 and item["md5"]:
            groups.setdefault(item["md5"], []).append(item)
    for group in groups.values():
        if len(group) < 2:
            continue
        keep = min(group, key=lambda item: item["song_id"])
        for item in group:
            if item is not keep:
                item["exact_duplicate"] = True
                item["duplicate_of"] = keep["song_id"]


def _group_same_name(items: list[dict[str, Any]]) -> None:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in items:
        if item["song_id"] <= 0 or not item["name"]:
            continue
        key = (_name_key(item["name"]), _name_key(item["artist"]))
        groups.setdefault(key, []).append(item)
    for group in groups.values():
        if len(group) < 2:
            continue
        candidates = [item for item in group if not item["exact_duplicate"]]
        if len({item["md5"] for item in candidates}) < 2:
            continue
        keep = min(candidates, key=lambda item: item["song_id"])
        for item in candidates:
            if item is not keep:
                item["same_name_duplicate"] = True
                item["duplicate_of"] = keep["song_id"]


def _load_details(client: Any, items: list[dict[str, Any]]) -> None:
    need = [item for item in items if item["public_id"] > 0]
    if not need:
        return
    loader = getattr(client, "song_details", None)
    if not callable(loader):
        return
    details = loader(sorted({item["public_id"] for item in need}))
    if not isinstance(details, dict):
        return
    for item in need:
        info = details.get(item["public_id"])
        if not isinstance(info, dict):
            continue
        if info.get("fee") is not None:
            item["fee"] = _as_int(info.get("fee"), -1)
        if info.get("st") is not None:
            item["st"] = _as_int(info.get("st"), 0)


def scan_cloud(client: Any) -> dict[str, Any]:
    """扫描云盘，返回重复条目、同名版本和免费可播放歌曲；排除无版权/灰色条目。"""
    raw = client.cloud_songs()
    items = []
    for song in raw:
        if not isinstance(song, dict):
            continue
        parsed = _parse_cloud_item(song)
        if parsed is not None:
            items.append(parsed)
    _group_exact(items)
    _group_same_name(items)
    _load_details(client, items)
    for item in items:
        blocked = bool(
            (item["st"] is not None and item["st"] < 0)
            or item["copyright_hint"]
        )
        item["copyright_blocked"] = blocked
        item["non_vip"] = bool(
            item["public_id"] > 0
            and item["fee"] == 0
            and item["st"] is not None
            and item["st"] >= 0
            and not blocked
        )
    items.sort(key=lambda item: (-item["song_id"], item["md5"]))
    duplicate_ids = [
        item["song_id"]
        for item in items
        if item["exact_duplicate"] or item["same_name_duplicate"]
    ]
    non_vip_ids = [item["song_id"] for item in items if item["non_vip"]]
    return {
        "total": len(items),
        "total_bytes": sum(int(item["size"] or 0) for item in items),
        "duplicate_count": len(duplicate_ids),
        "duplicate_bytes": sum(
            int(item["size"] or 0)
            for item in items
            if item["exact_duplicate"] or item["same_name_duplicate"]
        ),
        "exact_duplicate_count": sum(1 for item in items if item["exact_duplicate"]),
        "same_name_duplicate_count": sum(
            1 for item in items if item["same_name_duplicate"]
        ),
        "copyright_blocked_count": sum(
            1 for item in items if item["copyright_blocked"]
        ),
        "copyright_blocked_bytes": sum(
            int(item["size"] or 0)
            for item in items
            if item["copyright_blocked"]
        ),
        "non_vip_count": len(non_vip_ids),
        "non_vip_bytes": sum(
            int(item["size"] or 0) for item in items if item["non_vip"]
        ),
        "items": items,
        "duplicate_ids": duplicate_ids,
        "non_vip_ids": non_vip_ids,
    }


def delete_cloud_songs(
    client: Any,
    state: Any,
    song_ids: list[int],
    *,
    reason: str = "云盘清理删除",
) -> dict[str, Any]:
    """删除云盘歌曲；若某 MD5 已无云端副本，则标记本地文件不再自动上传。"""
    ids: list[int] = []
    seen: set[int] = set()
    for raw in song_ids or []:
        sid = _as_int(raw, 0)
        if sid > 0 and sid not in seen:
            seen.add(sid)
            ids.append(sid)
    if not ids:
        raise ValueError("缺少要删除的云盘歌曲 ID")
    raw_songs = client.cloud_songs()
    by_id: dict[int, dict[str, Any]] = {}
    md5_counts: dict[str, int] = {}
    for song in raw_songs:
        if not isinstance(song, dict):
            continue
        parsed = _parse_cloud_item(song)
        if parsed is None or parsed["song_id"] <= 0:
            continue
        by_id[parsed["song_id"]] = parsed
        if parsed["md5"]:
            md5_counts[parsed["md5"]] = md5_counts.get(parsed["md5"], 0) + 1
    deleted: list[int] = []
    failed: list[dict[str, Any]] = []
    deleted_md5: dict[str, int] = {}
    for sid in ids:
        if sid not in by_id:
            failed.append({"song_id": sid, "error": "云盘条目不存在"})
            continue
        try:
            client.cloud_delete(sid)
        except AuthError:
            raise
        except RateLimitError as exc:
            failed.append({"song_id": sid, "error": str(exc)})
            break
        except Exception as exc:
            failed.append({"song_id": sid, "error": str(exc) or exc.__class__.__name__})
            continue
        deleted.append(sid)
        md5 = by_id[sid]["md5"]
        if md5:
            deleted_md5[md5] = deleted_md5.get(md5, 0) + 1
    marked_local = 0
    for md5, removed in deleted_md5.items():
        if md5_counts.get(md5, 0) <= removed:
            marked_local += state.mark_cloud_skipped_by_md5(md5, reason)
    return {
        "deleted": deleted,
        "failed": failed,
        "deleted_count": len(deleted),
        "failed_count": len(failed),
        "marked_local": marked_local,
    }
