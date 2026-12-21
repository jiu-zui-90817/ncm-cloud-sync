from __future__ import annotations

from pathlib import Path

from ncm_cloud_sync.cloud_clean import delete_cloud_songs, scan_cloud
from ncm_cloud_sync.state import StateStore


class FakeCleanClient:
    def __init__(self, songs, details=None) -> None:
        self.songs = [dict(item) for item in songs]
        self.details = details or {}
        self.detail_calls: list[list[int]] = []
        self.deleted: list[int] = []

    def cloud_songs(self):
        return [dict(item) for item in self.songs]

    def song_details(self, ids):
        self.detail_calls.append(list(ids))
        return dict(self.details)

    def cloud_delete(self, song_id):
        self.deleted.append(song_id)
        self.songs = [
            item
            for item in self.songs
            if int((item.get("privateCloud") or item).get("songId") or 0) != song_id
        ]
        return {"code": 200}


def cloud_song(song_id, md5, name, *, artist="周杰伦", size=100, public_id=0, fee=None, st=0, no_copyright=None):
    private = {
        "songId": song_id,
        "md5": md5,
        "songName": name,
        "artist": [{"name": artist}] if artist else [],
        "fileSize": size,
    }
    item = {"privateCloud": private, "simpleSong": {"id": public_id}}
    if fee is not None:
        item["simpleSong"]["fee"] = fee
    if st is not None:
        item["privilege"] = {"st": st}
    if no_copyright is not None:
        item["simpleSong"]["noCopyrightRcmd"] = no_copyright
    return item


def test_scan_cloud_classifies_duplicates_and_non_vip() -> None:
    client = FakeCleanClient(
        [
            cloud_song(10, "aaa", "晴天", public_id=1, fee=0),
            cloud_song(11, "aaa", "晴天", public_id=1, fee=0),
            cloud_song(12, "bbb", "晴天", public_id=1, fee=None, st=None),
            cloud_song(13, "ccc", "稻香", public_id=2, fee=1),
            cloud_song(14, "ddd", "云盘未匹配", artist="", public_id=0),
        ],
        details={1: {"id": 1, "name": "晴天", "fee": 0, "st": 0}},
    )
    result = scan_cloud(client)

    assert result["total"] == 5
    assert result["total_bytes"] == 500
    assert result["exact_duplicate_count"] == 1
    assert result["same_name_duplicate_count"] == 1
    assert set(result["duplicate_ids"]) == {11, 12}
    assert result["duplicate_bytes"] == 200
    assert set(result["non_vip_ids"]) == {10, 11, 12}
    assert result["non_vip_bytes"] == 300
    by_id = {item["song_id"]: item for item in result["items"]}
    assert by_id[11]["exact_duplicate"] is True
    assert by_id[12]["same_name_duplicate"] is True
    assert by_id[12]["duplicate_of"] == 10
    assert by_id[13]["non_vip"] is False
    assert by_id[14]["non_vip"] is False
    assert client.detail_calls == [[1, 2]]


def test_scan_cloud_excludes_gray_and_copyright_hint() -> None:
    client = FakeCleanClient(
        [
            cloud_song(20, "aaa", "免费可播", public_id=1, fee=0, st=0),
            cloud_song(21, "bbb", "无版权灰色", public_id=2, fee=0, st=-200),
            cloud_song(
                22,
                "ccc",
                "其它版本可播",
                public_id=3,
                fee=0,
                st=0,
                no_copyright={"type": 1, "typeDesc": "其它版本可播", "songId": "22"},
            ),
            cloud_song(23, "ddd", "详情无版权", public_id=4, fee=0, st=0),
            cloud_song(24, "eee", "详情可播", public_id=5, fee=None, st=None),
        ],
        details={
            1: {"id": 1, "fee": 0, "st": 0},
            2: {"id": 2, "fee": 0, "st": -200},
            3: {"id": 3, "fee": 0, "st": 0},
            4: {"id": 4, "fee": 0, "st": -200},
            5: {"id": 5, "fee": 0, "st": 0},
        },
    )
    result = scan_cloud(client)

    assert set(result["non_vip_ids"]) == {20, 24}
    assert result["copyright_blocked_count"] == 3
    assert result["copyright_blocked_bytes"] == 300
    by_id = {item["song_id"]: item for item in result["items"]}
    assert by_id[20]["copyright_blocked"] is False
    assert by_id[20]["non_vip"] is True
    assert by_id[21]["copyright_blocked"] is True
    assert by_id[21]["non_vip"] is False
    assert by_id[22]["copyright_blocked"] is True
    assert by_id[22]["non_vip"] is False
    assert by_id[22]["copyright_hint"] == "其它版本可播"
    assert by_id[23]["copyright_blocked"] is True
    assert by_id[23]["non_vip"] is False
    assert by_id[24]["copyright_blocked"] is False
    assert by_id[24]["non_vip"] is True
    assert client.detail_calls == [[1, 2, 3, 4, 5]]


def test_delete_cloud_songs_marks_only_fully_removed_md5(tmp_path: Path) -> None:
    songs = [
        cloud_song(10, "aaa", "晴天", public_id=1, fee=0),
        cloud_song(11, "aaa", "晴天", public_id=1, fee=0),
        cloud_song(12, "bbb", "简单爱", public_id=2, fee=1),
    ]
    client = FakeCleanClient(songs)
    first = tmp_path / "first.mp3"
    second = tmp_path / "second.mp3"
    with StateStore(tmp_path / "state.db") as state:
        for path, md5 in ((first, "aaa"), (second, "bbb")):
            state.mark_seen(path, 10, 20)
            state.set_md5(path, md5)
            state.mark_uploaded(path, song_id=10, cloud_name=path.name)

        partial = delete_cloud_songs(client, state, [11])
        assert partial["deleted"] == [11]
        assert partial["marked_local"] == 0
        assert state.get(first).status == "uploaded"

        rest = delete_cloud_songs(client, state, [10, 12])
        assert rest["deleted"] == [10, 12]
        assert rest["marked_local"] == 2
        assert state.get(first).status == "cloud_skipped"
        assert state.get(second).status == "cloud_skipped"
    assert client.deleted == [11, 10, 12]


def test_delete_cloud_songs_reports_missing_ids(tmp_path: Path) -> None:
    client = FakeCleanClient([cloud_song(10, "aaa", "晴天", public_id=1, fee=0)])
    with StateStore(tmp_path / "state.db") as state:
        result = delete_cloud_songs(client, state, [10, 999])
    assert result["deleted"] == [10]
    assert result["failed_count"] == 1
    assert result["failed"][0]["song_id"] == 999
    assert "不存在" in result["failed"][0]["error"]
