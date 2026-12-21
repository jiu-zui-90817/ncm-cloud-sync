from __future__ import annotations

import io
import json
import runpy
import sys
import threading
import time
import types
import warnings
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import ncm_cloud_sync.notify as notify
from ncm_cloud_sync.config import Config
from ncm_cloud_sync.errors import ApiError
from ncm_cloud_sync.session import load_session, save_session
from ncm_cloud_sync.state import StateStore
from ncm_cloud_sync.syncer import SyncStats
from ncm_cloud_sync.web import (
    LoginFlow,
    SessionService,
    SettingsStore,
    SyncManager,
    WebApp,
    make_qr_svg,
)


def make_app(tmp_path: Path) -> WebApp:
    music = tmp_path / "music"
    music.mkdir()
    config = Config(music_dirs=[music], data_dir=tmp_path / "data")
    config.ensure_data_dir()
    sessions = SessionService(config)
    return WebApp(
        config=config,
        settings=SettingsStore(tmp_path / "settings.json"),
        sessions=sessions,
        sync=SyncManager(config, sessions),
        login=LoginFlow(config, sessions),
        log_paths=[tmp_path / "app.log"],
        data_dir=config.data_dir,
    )


def call(
    app: WebApp,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    admin: bool = True,
    verify: bool = True,
    query: str = "",
) -> tuple[str, dict[str, str], Any]:
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    environ: dict[str, Any] = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "QUERY_STRING": query,
        "CONTENT_LENGTH": str(len(raw)),
        "wsgi.input": io.BytesIO(raw),
        "REMOTE_ADDR": "127.0.0.1",
    }
    if admin:
        environ["HTTP_X_TRIM_ISADMIN"] = "true"
    if verify:
        environ["HTTP_X_NCM_CLOUD_SYNC"] = "web"
    captured: dict[str, Any] = {}

    def start_response(status: str, headers: list[tuple[str, str]]) -> None:
        captured["status"] = status
        captured["headers"] = dict(headers)

    payload = b"".join(app(environ, start_response))
    content_type = captured.get("headers", {}).get("Content-Type", "")
    if payload and "json" in content_type:
        parsed = json.loads(payload.decode("utf-8"))
    else:
        parsed = payload.decode("utf-8")
    return captured["status"], captured["headers"], parsed


def test_health_is_public(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, data = call(app, "/api/health", admin=False)
    assert status == "200 OK"
    assert data["ok"] is True


def test_api_requires_admin(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, data = call(app, "/api/status", admin=False)
    assert status == "403 Forbidden"
    assert "管理员" in data["error"]


def test_status_shape_and_static(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, headers, data = call(app, "/api/status")
    assert status == "200 OK"
    assert data["logged_in"] is False
    assert data["stats"]["total"] == 0
    assert data["settings"]["music_dirs"] == [str(app.config.music_dirs[0])]
    assert data["settings"]["exclude_dirs"] == []
    assert data["settings"]["post_sync_action"] == "none"
    assert data["settings"]["move_target"] == ""
    assert data["settings"]["check_missing"] is True
    assert data["settings"]["metadata_fill"] is True
    assert data["settings"]["download_missing"] is False
    assert data["settings"]["download_dir"] == ""
    assert data["settings"]["daily_signin"] is False
    assert data["settings"]["signin_window_start"] == "08:00"
    assert data["settings"]["signin_window_end"] == "23:00"
    assert data["signin"]["enabled"] is False
    assert data["signin"]["status"] == ""
    assert data["signin"]["window_start"] == "08:00"
    assert data["signin"]["window_end"] == "23:00"
    assert data["sync"]["state"] == "idle"
    assert data["sync"]["can_pause"] is False
    assert data["runs"] == []
    assert data["pending_scan"] is None
    status, headers, _ = call(app, "/")
    assert status == "200 OK"
    assert headers["Content-Type"].startswith("text/html")


def test_capacity_api_returns_cloud_space(tmp_path: Path, monkeypatch: Any) -> None:
    app = make_app(tmp_path)
    capacity = {
        "supported": True,
        "total_bytes": 1000,
        "used_bytes": 250,
        "free_bytes": 750,
        "percent": 25.0,
        "songs": 3,
    }

    class FakeCapacityClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def cloud_capacity(self):
            return dict(capacity)

    monkeypatch.setattr(app.sessions, "client", lambda: FakeCapacityClient())
    status, _, data = call(app, "/api/capacity")
    assert status == "200 OK"
    assert data["capacity"] == capacity


def test_gateway_prefix_is_stripped(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, data = call(app, "/app/ncm-cloud-sync/api/health", admin=False)
    assert status == "200 OK"
    assert data["ok"] is True


def test_sync_requires_header_and_login(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, data = call(app, "/api/sync", method="POST", body={}, verify=False)
    assert status == "403 Forbidden"
    assert "校验头" in data["error"]
    status, _, data = call(app, "/api/sync", method="POST", body={})
    assert status == "401 Unauthorized"
    assert "登录" in data["error"]


def test_settings_save_updates_config(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    music = tmp_path / "music2"
    music.mkdir()
    excluded = music / "有声书"
    excluded.mkdir()
    status, _, data = call(
        app,
        "/api/settings",
        method="PUT",
        body={
            "music_dirs": [str(music)],
            "exclude_dirs": [str(excluded)],
            "interval": 300,
            "rate_limit": 2.5,
            "metadata_fill": False,
            "download_missing": True,
            "download_dir": str(tmp_path / "downloads"),
            "signin_window_start": "09:30",
            "signin_window_end": "21:15",
            "log_level": "DEBUG",
        },
    )
    assert status == "200 OK"
    assert data["ok"] is True
    assert app.config.music_dirs == [music]
    assert app.config.interval == 300
    assert app.config.rate_limit == 2.5
    assert app.config.exclude_dirs == (excluded.resolve(),)
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["music_dirs"] == [str(music)]
    assert saved["exclude_dirs"] == [str(excluded.resolve())]
    assert saved["rate_limit"] == 2.5
    assert saved["metadata_fill"] is False
    assert app.config.metadata_fill is False
    assert saved["download_missing"] is True
    assert app.config.download_missing is True
    assert saved["download_dir"] == str((tmp_path / "downloads").resolve())
    assert app.config.download_dir == (tmp_path / "downloads").resolve()
    assert saved["signin_window_start"] == "09:30"
    assert saved["signin_window_end"] == "21:15"
    assert app.config.signin_window_start == "09:30"
    assert app.config.signin_window_end == "21:15"
    assert saved["log_level"] == "DEBUG"


def test_settings_rejects_invalid_download_dir(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, data = call(
        app,
        "/api/settings",
        method="PUT",
        body={
            "music_dirs": [str(app.config.music_dirs[0])],
            "download_dir": "relative/downloads",
        },
    )
    assert status == "400 Bad Request"
    assert "下载目录" in data["error"]


def test_settings_rejects_invalid_signin_window(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    base = {"music_dirs": [str(app.config.music_dirs[0])]}
    invalid = [
        {"signin_window_start": "25:00", "signin_window_end": "23:00"},
        {"signin_window_start": "22:00", "signin_window_end": "21:00"},
    ]
    for extra in invalid:
        status, _, data = call(
            app, "/api/settings", method="PUT", body={**base, **extra}
        )
        assert status == "400 Bad Request"
        assert "签到" in data["error"]


def test_signin_requires_enabled_and_records_manual_result(
    tmp_path: Path, monkeypatch: Any
) -> None:
    app = make_app(tmp_path)

    status, _, data = call(app, "/api/signin", method="POST")
    assert status == "400 Bad Request"
    assert "启用每日签到" in data["error"]

    status, _, _ = call(
        app,
        "/api/settings",
        method="PUT",
        body={
            "music_dirs": [str(app.config.music_dirs[0])],
            "daily_signin": True,
        },
    )
    assert status == "200 OK"
    assert app.config.daily_signin is True

    class FakeSigninClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def daily_signin(self):
            return {"already": False, "message": "签到成功", "points": 2}

    monkeypatch.setattr(app.sessions, "client", lambda: FakeSigninClient())
    status, _, data = call(app, "/api/signin", method="POST")
    assert status == "200 OK"
    assert data["signin"]["status"] == "success"
    assert data["signin"]["points"] == 2

    with StateStore(app.config.db_path) as state:
        assert state.get_meta("signin_status") == "success"


def test_signin_api_reports_cloud_shell_failure(
    tmp_path: Path, monkeypatch: Any
) -> None:
    app = make_app(tmp_path)
    status, _, _ = call(
        app,
        "/api/settings",
        method="PUT",
        body={
            "music_dirs": [str(app.config.music_dirs[0])],
            "daily_signin": True,
        },
    )
    assert status == "200 OK"

    class FakePartialClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def daily_signin(self):
            raise ApiError("云贝中心风控", code=-462)

    monkeypatch.setattr(app.sessions, "client", lambda: FakePartialClient())
    status, _, data = call(app, "/api/signin", method="POST")
    assert status == "502 Bad Gateway"
    assert "风控" in data["error"]
    with StateStore(app.config.db_path) as state:
        assert state.get_meta("signin_status") == "failed"


def test_settings_post_sync_delete_disables_missing_by_default(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    music = app.config.music_dirs[0]
    status, _, data = call(
        app,
        "/api/settings",
        method="PUT",
        body={
            "music_dirs": [str(music)],
            "post_sync_action": "delete",
            "interval": 1800,
        },
    )
    assert status == "200 OK"
    assert data["ok"] is True
    assert app.config.post_sync_action == "delete"
    assert app.config.check_missing is False
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["post_sync_action"] == "delete"
    assert saved["check_missing"] is False


def test_settings_can_reenable_missing_check(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    music = app.config.music_dirs[0]
    status, _, _ = call(
        app,
        "/api/settings",
        method="PUT",
        body={
            "music_dirs": [str(music)],
            "post_sync_action": "delete",
            "check_missing": True,
        },
    )
    assert status == "200 OK"
    assert app.config.check_missing is True


def test_settings_move_requires_valid_target(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    music = app.config.music_dirs[0]
    base = {"music_dirs": [str(music)], "post_sync_action": "move"}

    status, _, data = call(app, "/api/settings", method="PUT", body=base)
    assert status == "400 Bad Request"
    assert "移动目录" in data["error"]

    status, _, data = call(
        app,
        "/api/settings",
        method="PUT",
        body={**base, "move_target": "relative/archive"},
    )
    assert status == "400 Bad Request"
    assert "绝对路径" in data["error"]

    inside = music / "archive"
    status, _, _ = call(
        app, "/api/settings", method="PUT", body={**base, "move_target": str(inside)}
    )
    assert status == "200 OK"
    assert app.config.move_target == inside
    assert inside in app.config.scan_exclude_dirs

    status, _, data = call(
        app, "/api/settings", method="PUT", body={**base, "move_target": str(music)}
    )
    assert status == "400 Bad Request"
    assert "不能是音乐根目录" in data["error"]

    archive = tmp_path / "archive"
    archive.mkdir()
    status, _, _ = call(
        app, "/api/settings", method="PUT", body={**base, "move_target": str(archive)}
    )
    assert status == "200 OK"
    assert app.config.move_target == archive
    assert app.config.check_missing is False


def test_settings_reject_missing_directory(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, data = call(
        app,
        "/api/settings",
        method="PUT",
        body={"music_dirs": [str(tmp_path / "nope")], "interval": 3600},
    )
    assert status == "400 Bad Request"
    assert "不存在" in data["error"]


def test_sync_controls_return_conflict_when_idle(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    save_session(app.config.session_path, {"MUSIC_U": "token", "__csrf": "csrf"})
    for path in ("/api/sync/pause", "/api/sync/stop", "/api/sync/resume"):
        status, _, data = call(app, path, method="POST")
        assert status == "409 Conflict"
        assert data["ok"] is False
        assert data["status"]["state"] == "idle"


def test_qr_svg_contains_path() -> None:
    svg = make_qr_svg("https://example.com")
    assert svg.startswith("<svg")
    assert "<path" in svg


def test_login_flow_uses_official_qr_url(tmp_path: Path, monkeypatch: Any) -> None:
    app = make_app(tmp_path)
    monkeypatch.setattr(
        "ncm_cloud_sync.web.CloudClient.qr_unikey", lambda self: "testkey"
    )
    result = app.login.start()
    try:
        parsed = urlparse(result["qr_url"])
        query = parse_qs(parsed.query)
        assert parsed.scheme == "https"
        assert parsed.netloc == "music.163.com"
        assert parsed.path == "/login"
        assert query["codekey"] == ["testkey"]
        assert "chainId" not in query
        assert "music.y.163.com" not in result["qr_url"]
    finally:
        app.login.close()


def test_settings_save_notifications_and_auto_sync(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    music = app.config.music_dirs[0]
    status, _, data = call(
        app,
        "/api/settings",
        method="PUT",
        body={
            "music_dirs": [str(music)],
            "exclude_dirs": [],
            "interval": 1800,
            "rate_limit": 1.0,
            "log_level": "INFO",
            "auto_sync": False,
            "notify_on": "failure",
            "notify_empty": True,
            "notifications": [
                {"type": "bark", "name": "手机", "config": {"url": "https://api.day.app/abc"}}
            ],
        },
    )
    assert status == "200 OK"
    assert data["ok"] is True
    assert app.config.auto_sync is False
    assert app.config.notify_on == "failure"
    assert app.config.notify_empty is True
    assert len(app.config.notify_channels) == 1
    assert app.config.notify_channels[0]["type"] == "bark"
    saved = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert saved["auto_sync"] is False
    assert saved["notify_on"] == "failure"
    assert saved["notify_empty"] is True
    assert saved["notifications"][0]["config"]["url"] == "https://api.day.app/abc"


def test_settings_reject_invalid_notification(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, data = call(
        app,
        "/api/settings",
        method="PUT",
        body={
            "music_dirs": [str(app.config.music_dirs[0])],
            "interval": 3600,
            "notifications": [{"type": "bark", "config": {}}],
        },
    )
    assert status == "400 Bad Request"
    assert "缺少必填项" in data["error"]


def test_problems_api_lists_and_retries(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with StateStore(app.config.db_path) as state:
        state.mark_seen("denied.mp3", 10, 1)
        state.mark_failed("denied.mp3", "读取文件失败：没有读取权限")
        state.mark_seen("boom.mp3", 10, 1)
        state.mark_failed("boom.mp3", "网络错误")

    status, _, data = call(app, "/api/problems", query="kind=permission")
    assert status == "200 OK"
    assert data["counts"] == {"failed": 1, "permission": 1}
    assert [item["path"] for item in data["items"]] == ["denied.mp3"]
    assert data["items"][0]["kind"] == "permission"

    status, _, data = call(app, "/api/problems")
    assert status == "200 OK"
    assert data["kind"] == "all"
    assert {item["path"]: item["kind"] for item in data["items"]} == {
        "boom.mp3": "failed",
        "denied.mp3": "permission",
    }

    status, _, data = call(app, "/api/status")
    assert data["stats"]["failed"] == 1
    assert data["stats"]["permission"] == 1
    assert data["stats"]["problems_total"] == 2

    status, _, data = call(app, "/api/problems/retry", method="POST", body={"kind": "failed"})
    assert status == "200 OK"
    assert data["reset"] == 1
    assert data["counts"] == {"failed": 0, "permission": 1}


def test_notify_types_and_test_endpoint(tmp_path: Path, monkeypatch: Any) -> None:
    app = make_app(tmp_path)
    status, _, data = call(app, "/api/notify/types")
    assert status == "200 OK"
    types = {item["type"]: item for item in data["types"]}
    assert "telegram" in types
    assert "dingtalk" in types
    assert "secret" in types["dingtalk"]["secret"]
    assert "url" in types["bark"]["fields"]
    assert types["bark"]["secret"] == ["url"]

    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(notify, "send_test", lambda channel: sent.append(channel))
    status, _, data = call(
        app,
        "/api/notify/test",
        method="POST",
        body={"channel": {"type": "bark", "config": {"url": "https://api.day.app/abc"}}},
    )
    assert status == "200 OK"
    assert data["ok"] is True
    assert sent[0]["type"] == "bark"

    status, _, data = call(
        app,
        "/api/notify/test",
        method="POST",
        body={"type": "bark", "config": {}},
    )
    assert status == "400 Bad Request"
    assert data["ok"] is False


def test_status_total_excludes_ignored(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with StateStore(app.config.db_path) as state:
        state.mark_seen("hidden.mp3", 10, 1)
        state.mark_ignored("hidden.mp3", "命中排除规则")
        state.mark_seen("pending.mp3", 10, 1)
    status, _, data = call(app, "/api/status")
    assert status == "200 OK"
    assert data["stats"]["total"] == 1
    assert data["stats"]["pending"] == 1


def test_update_api_and_force_refresh(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    calls: list[int] = []

    def fake_fetch():
        calls.append(1)
        return {
            "latest": "9.9.9",
            "release_url": "https://example.com/release",
            "published_at": "2026-11-15T00:00:00Z",
            "notes": "更新内容",
        }

    app.updates._fetch = fake_fetch
    status, _, data = call(app, "/api/update")
    assert status == "200 OK"
    assert data["latest"] == "9.9.9"
    assert data["update_available"] is True
    assert data["repo_url"].startswith("https://github.com/")
    assert len(calls) == 1

    status, _, data = call(app, "/api/update", query="force=1")
    assert status == "200 OK"
    assert len(calls) == 2

    app.updates._fetch = lambda: (_ for _ in ()).throw(RuntimeError("boom"))
    status, _, data = call(app, "/api/update", query="force=1")
    assert status == "200 OK"
    assert "boom" in data["error"]


def test_static_page_has_about_and_update(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, html = call(app, "/")
    assert status == "200 OK"
    assert 'data-page="about"' in html
    assert "checkUpdateButton" in html
    assert "updateNotes" in html
    assert "favicon.png" in html
    assert "favicon.svg" not in html


def test_scan_only_trigger_is_readonly_and_resets(tmp_path: Path, monkeypatch: Any) -> None:
    app = make_app(tmp_path)
    save_session(app.config.session_path, {"MUSIC_U": "token", "__csrf": "csrf"})
    captured: dict[str, Any] = {}

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def close(self) -> None:
            pass

    class ScanSyncer:
        def __init__(self, *args, **kwargs) -> None:
            captured["scan_only"] = kwargs.get("scan_only")

        def run_once(self):
            stats = SyncStats()
            stats.mode = "scan"
            stats.scanned = 2
            return stats

    monkeypatch.setattr("ncm_cloud_sync.web.CloudClient", FakeClient)
    monkeypatch.setattr("ncm_cloud_sync.web.Syncer", ScanSyncer)
    assert app.sync.trigger(scan_only=True) is True
    app.sync._thread.join(timeout=5)
    assert captured["scan_only"] is True
    status = app.sync.status()
    assert status["state"] == "idle"
    assert status["scan_only"] is False


def test_stop_current_keeps_auto_sync_enabled(tmp_path: Path, monkeypatch: Any) -> None:
    app = make_app(tmp_path)
    save_session(app.config.session_path, {"MUSIC_U": "token", "__csrf": "csrf"})
    started = threading.Event()
    release = threading.Event()

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def close(self) -> None:
            pass

    class BlockingSyncer:
        def __init__(self, *args, **kwargs) -> None:
            self.stop_event = kwargs["stop_event"]

        def run_once(self):
            started.set()
            release.wait(5)
            stats = SyncStats()
            stats.stopped = self.stop_event.is_set()
            return stats

    monkeypatch.setattr("ncm_cloud_sync.web.CloudClient", FakeClient)
    monkeypatch.setattr("ncm_cloud_sync.web.Syncer", BlockingSyncer)
    assert app.sync.trigger() is True
    assert started.wait(5) is True
    assert app.sync.stop_current() is True
    assert app.sync.status()["state"] == "stopping"
    assert app.sync._auto_paused is False
    release.set()
    app.sync._thread.join(timeout=5)
    status = app.sync.status()
    assert status["state"] == "stopped"
    assert status["auto_paused"] is False
    assert status["auto_sync"] is True


def test_login_flow_saves_cookies(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    class FakeClient:
        def __init__(self) -> None:
            self.cookies: dict[str, str] = {}

        def qr_status(self, key: str) -> dict[str, Any]:
            assert key == "key"
            return {"code": 803, "cookies": [{"name": "MUSIC_U", "value": "token"}]}

        def login_status(self) -> dict[str, Any]:
            return {"nickname": "tester", "userId": 42}

        def close(self) -> None:
            pass

    app.login._client = FakeClient()
    app.login._key = "key"
    app.login._created = time.monotonic()
    result = app.login.poll("key")
    assert result["logged_in"] is True
    cookies, profile = load_session(app.config.session_path)
    assert cookies["MUSIC_U"] == "token"
    assert cookies["os"] == "pc"
    assert profile["nickname"] == "tester"


def test_login_flow_accepts_singular_cookie(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    class FakeClient:
        def __init__(self) -> None:
            self.cookies: dict[str, str] = {}

        def qr_status(self, key: str) -> dict[str, Any]:
            return {"code": 803, "cookie": "MUSIC_U=singular; __csrf=csrf"}

        def login_status(self) -> dict[str, Any]:
            return {"nickname": "tester", "userId": 42}

        def close(self) -> None:
            pass

    app.login._client = FakeClient()
    app.login._key = "key"
    app.login._created = time.monotonic()
    result = app.login.poll("key")
    assert result["logged_in"] is True
    cookies, _ = load_session(app.config.session_path)
    assert cookies["MUSIC_U"] == "singular"
    assert cookies["__csrf"] == "csrf"
    assert cookies["os"] == "pc"


def test_login_flow_verification_required_keeps_session(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    class FakeClient:
        def __init__(self) -> None:
            self.cookies: dict[str, str] = {}

        def qr_status(self, key: str) -> dict[str, Any]:
            return {"code": 8821, "message": "需要安全验证"}

        def close(self) -> None:
            pass

    app.login._client = FakeClient()
    app.login._key = "key"
    app.login._created = time.monotonic()
    result = app.login.poll("key")
    assert result["code"] == 8821
    assert result["verification_required"] is True
    assert app.login._client is not None
    assert not app.config.session_path.exists()


def test_qr_poll_malformed_body_returns_401(tmp_path: Path) -> None:
    app = make_app(tmp_path)

    class FakeClient:
        def __init__(self) -> None:
            self.cookies: dict[str, str] = {}

        def qr_status(self, key: str) -> Any:
            return None

        def close(self) -> None:
            pass

    app.login._client = FakeClient()
    app.login._key = "key"
    app.login._created = time.monotonic()
    status, _, data = call(app, "/api/qr/status", query="key=key")
    assert status == "401 Unauthorized"
    assert "异常" in data["error"]


def test_cookie_login_saves_session(tmp_path: Path, monkeypatch: Any) -> None:
    app = make_app(tmp_path)

    class FakeClient:
        def __init__(self, cookies, **_kwargs) -> None:
            self.cookies = dict(cookies)

        def login_status(self) -> dict[str, Any]:
            return {"nickname": "cookie user", "userId": 7}

        def close(self) -> None:
            pass

    monkeypatch.setattr("ncm_cloud_sync.web.CloudClient", FakeClient)
    status, _, data = call(
        app,
        "/api/login/cookie",
        method="POST",
        body={"cookie": "MUSIC_U=token; __csrf=csrf"},
    )
    assert status == "200 OK"
    assert data["logged_in"] is True
    cookies, profile = load_session(app.config.session_path)
    assert cookies["MUSIC_U"] == "token"
    assert cookies["os"] == "pc"
    assert profile["userId"] == 7


def test_cookie_login_requires_music_u(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, data = call(
        app,
        "/api/login/cookie",
        method="POST",
        body={"cookie": "__csrf=csrf"},
    )
    assert status == "401 Unauthorized"
    assert "MUSIC_U" in data["error"]


def test_diagnostics_and_log_paths(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, data = call(app, "/api/diagnostics")
    assert status == "200 OK"
    assert data["version"]
    assert data["data_dir"] == str(app.config.data_dir)
    assert data["log_paths"][0]["path"].endswith("app.log")
    assert data["log_paths"][0]["exists"] is False
    assert "TRIM_PKGVAR" in data["env"]
    assert isinstance(data["logs"], str)

    status, _, logs = call(app, "/api/logs")
    assert status == "200 OK"
    assert logs["log_paths"]
    assert logs["log_exists"] is False
    assert logs["log_files"][0]["path"].endswith("app.log")
    assert logs["log_files"][0]["exists"] is False
    assert logs["log_limit_bytes"] == 6 * 1024 * 1024


def test_runs_api_and_status(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with StateStore(app.config.db_path) as state:
        for index in range(6):
            run_id = state.start_run()
            state.finish_run(run_id, scanned=index, uploaded=index)

    status, _, data = call(app, "/api/status")
    assert status == "200 OK"
    assert len(data["runs"]) == 5
    assert data["runs"][0]["uploaded"] == 5

    status, _, data = call(app, "/api/runs", query="limit=99")
    assert status == "200 OK"
    assert len(data["runs"]) == 5

    status, _, data = call(app, "/api/runs", query="limit=1")
    assert status == "200 OK"
    assert len(data["runs"]) == 1


def test_files_api_lists_statuses_and_scan_pending(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with StateStore(app.config.db_path) as state:
        state.mark_seen("uploaded.mp3", 100, 1)
        state.mark_uploaded("uploaded.mp3", song_id=1, cloud_name="uploaded")
        state.mark_seen("pending.mp3", 100, 1)
        run_id = state.start_run("scan")
        state.finish_run(
            run_id,
            stats={"mode": "scan", "to_upload": 1},
            items=[{"kind": "to_upload", "name": "scan.mp3", "detail": "待上传"}],
        )

    status, _, data = call(app, "/api/files", query="kind=pending")
    assert status == "200 OK"
    assert data["source"] == "scan"
    assert data["total"] == 1
    assert data["items"][0]["name"] == "scan.mp3"
    assert data["items"][0]["kind"] == "to_upload"
    assert data["counts"]["uploaded"] == 1
    assert data["counts"]["pending"] == 1

    status, _, data = call(app, "/api/files", query="kind=uploaded")
    assert status == "200 OK"
    assert data["total"] == 1
    assert data["items"][0]["name"] == "uploaded.mp3"

    status, _, data = call(app, "/api/files", query="kind=nope")
    assert status == "400 Bad Request"


def test_status_and_files_mask_missing_when_disabled(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with StateStore(app.config.db_path) as state:
        state.mark_seen("gone.mp3", 100, 1)
        state.mark_uploaded("gone.mp3", song_id=1, cloud_name="gone")
        state.mark_missing("gone.mp3")

    status, _, data = call(app, "/api/status")
    assert status == "200 OK"
    assert data["stats"]["missing"] == 1

    status, _, _ = call(
        app,
        "/api/settings",
        method="PUT",
        body={"music_dirs": [str(app.config.music_dirs[0])], "check_missing": False},
    )
    assert status == "200 OK"

    status, _, data = call(app, "/api/status")
    assert status == "200 OK"
    assert data["stats"]["missing"] == 0

    status, _, data = call(app, "/api/files", query="kind=missing")
    assert status == "200 OK"
    assert data["disabled"] is True
    assert data["total"] == 0
    assert data["counts"]["missing"] == 0


def test_permissions_check_api(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    (app.config.music_dirs[0] / "a.mp3").write_bytes(b"a")

    status, _, data = call(app, "/api/permissions/check")

    assert status == "200 OK"
    assert data["ok"] is True
    assert data["files"] == 1
    assert data["directories"][0]["path"] == str(app.config.music_dirs[0])
    assert isinstance(data["guidance"], list)
    assert isinstance(data["notes"], list)


def test_status_uses_latest_scan_for_pending(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with StateStore(app.config.db_path) as state:
        run_id = state.start_run("scan")
        state.finish_run(run_id, stats={"mode": "scan", "to_upload": 7})

    status, _, data = call(app, "/api/status")

    assert status == "200 OK"
    assert data["runs"][0]["mode"] == "scan"
    assert data["pending_scan"] == {
        "run_id": run_id,
        "finished_at": data["runs"][0]["finished_at"],
        "to_upload": 7,
        "incomplete": False,
    }

    with StateStore(app.config.db_path) as state:
        normal_id = state.start_run("sync")
        state.finish_run(normal_id, uploaded=1)

    status, _, data = call(app, "/api/status")
    assert status == "200 OK"
    assert data["runs"][0]["mode"] == "sync"
    assert data["pending_scan"] is None


def test_run_detail_api(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    with StateStore(app.config.db_path) as state:
        run_id = state.start_run("scan")
        state.finish_run(
            run_id,
            stats={"mode": "scan", "to_upload": 1, "cloud_only": 1},
            items=[
                {"kind": "to_upload", "name": "a.mp3", "detail": "待上传"},
                {"kind": "cloud_only", "name": "b", "detail": "仅云端"},
            ],
        )

    status, _, data = call(app, f"/api/runs/{run_id}")
    assert status == "200 OK"
    assert data["run"]["mode"] == "scan"
    assert data["counts"] == {"to_upload": 1, "cloud_only": 1}
    assert data["total"] == 2
    assert len(data["items"]) == 2

    status, _, data = call(app, f"/api/runs/{run_id}", query="kind=cloud_only")
    assert status == "200 OK"
    assert data["total"] == 1
    assert [item["name"] for item in data["items"]] == ["b"]

    status, _, data = call(app, "/api/runs/99999")
    assert status == "404 Not Found"
    status, _, data = call(app, "/api/runs/abc")
    assert status == "400 Bad Request"


def test_web_module_entrypoint(tmp_path: Path, monkeypatch: Any) -> None:
    music = tmp_path / "music"
    music.mkdir()
    monkeypatch.setenv("NCM_CLOUD_SYNC_DIRS", str(music))
    monkeypatch.setenv("NCM_CLOUD_SYNC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NCM_CLOUD_SYNC_SETTINGS", str(tmp_path / "settings.json"))
    monkeypatch.setenv("NCM_CLOUD_SYNC_LOG_FILE", str(tmp_path / "app.log"))
    monkeypatch.setenv("NCM_CLOUD_SYNC_SOCKET", "")
    monkeypatch.setenv("NCM_CLOUD_SYNC_DEV", "1")

    fake_waitress = types.ModuleType("waitress")

    def fake_serve(*_args: Any, **_kwargs: Any) -> None:
        raise KeyboardInterrupt

    fake_waitress.serve = fake_serve
    monkeypatch.setitem(sys.modules, "waitress", fake_waitress)

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        try:
            runpy.run_module("ncm_cloud_sync.web", run_name="__main__")
        except SystemExit as exc:
            assert exc.code == 0
        else:
            raise AssertionError("ncm_cloud_sync.web 没有执行 __main__ 入口")


def test_static_assets_put_signin_in_header(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, html = call(app, "/")
    assert status == "200 OK"
    assert 'id="headerSignin"' in html
    assert 'id="signinWindowStart"' in html
    assert 'id="signinWindowEnd"' in html
    assert 'id="metadataFill"' in html
    assert 'id="downloadMissing"' in html
    assert 'id="downloadDir"' in html
    assert "下载目录" in html
    assert "下载云端独有歌曲" in html
    assert "只检查本次准备上传且缺标签的文件" in html
    assert 'id="signinNow"' not in html

    status, _, script = call(app, "/app.js")
    assert status == "200 OK"
    assert 'el("dailySignin").checked = settings.daily_signin === true;' in script
    assert 'el("metadataFill").checked = settings.metadata_fill !== false;' in script
    assert 'metadata_fill: el("metadataFill").checked,' in script
    assert 'el("downloadMissing").checked = settings.download_missing === true;' in script
    assert 'download_missing: el("downloadMissing").checked,' in script
    assert 'el("downloadDir").value = settings.download_dir || "";' in script
    assert 'download_dir: el("downloadDir").value.trim(),' in script
    assert "syncDownloadDirVisibility" in script
    assert "data.metadata_checked" in script
    assert "元信息 " in script
    assert 'el("signinWindowStart").value = settings.signin_window_start || "08:00";' in script
    assert 'signin_window_start: el("signinWindowStart").value || "08:00",' in script
    assert "function signinDetailText(details)" in script
    assert 'el("headerSignin").addEventListener("click", signinNow);' in script
    assert 'el("signinNow")' not in script


def test_static_page_has_cookie_login(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, html = call(app, "/")
    assert status == "200 OK"
    assert "cookieInput" in html
    assert "diagnosticsButton" in html
    assert "copyDiagnosticsDashboard" in html
    assert "logCopyDiagnostics" in html
    assert "forceRecheck" in html
    assert "loginDiagnosticsButton" in html
    assert "copyDiagnosticsButton" in html


def test_cloud_cleanup_scan_and_delete(tmp_path: Path, monkeypatch: Any) -> None:
    app = make_app(tmp_path)
    songs = [
        {
            "privateCloud": {
                "songId": 10, "md5": "aaa", "songName": "晴天",
                "artist": [{"name": "周杰伦"}], "fileSize": 100,
            },
            "simpleSong": {"id": 1, "fee": 0},
            "privilege": {"st": 0},
        },
        {
            "privateCloud": {
                "songId": 11, "md5": "aaa", "songName": "晴天",
                "artist": [{"name": "周杰伦"}], "fileSize": 100,
            },
            "simpleSong": {"id": 1, "fee": 0},
            "privilege": {"st": 0},
        },
        {
            "privateCloud": {
                "songId": 12, "md5": "bbb", "songName": "稻香",
                "artist": [{"name": "周杰伦"}], "fileSize": 200,
            },
            "simpleSong": {"id": 2, "fee": 1},
            "privilege": {"st": 0},
        },
    ]
    local = tmp_path / "a.mp3"
    with StateStore(app.config.db_path) as state:
        state.mark_seen(local, 10, 20)
        state.set_md5(local, "aaa")
        state.mark_uploaded(local, song_id=10, cloud_name=local.name)

    class FakeCleanupClient:
        def __enter__(self):
            return self

        def __exit__(self, *exc_info):
            return False

        def cloud_songs(self):
            return list(songs)

        def song_details(self, ids):
            return {}

        def cloud_delete(self, song_id):
            songs[:] = [
                item for item in songs
                if item["privateCloud"]["songId"] != song_id
            ]
            return {"code": 200}

    monkeypatch.setattr(app.sessions, "client", lambda: FakeCleanupClient())
    status, _, data = call(app, "/api/cloud/cleanup/scan", method="POST")
    assert status == "200 OK"
    assert data["total"] == 3
    assert data["duplicate_count"] == 1
    assert data["non_vip_count"] == 2
    assert set(data["non_vip_ids"]) == {10, 11}

    status, _, data = call(
        app,
        "/api/cloud/cleanup/delete",
        method="POST",
        body={"song_ids": [10, 11]},
    )
    assert status == "200 OK"
    assert data["deleted_count"] == 2
    assert data["marked_local"] == 1
    with StateStore(app.config.db_path) as state:
        assert state.get(local).status == "cloud_skipped"

    status, _, data = call(
        app, "/api/cloud/cleanup/delete", method="POST", body={"song_ids": "10"}
    )
    assert status == "400 Bad Request"
    assert "song_ids" in data["error"]


def test_cloud_cleanup_static_assets(tmp_path: Path) -> None:
    app = make_app(tmp_path)
    status, _, html = call(app, "/")
    assert status == "200 OK"
    assert 'id="cloudScan"' in html
    assert 'id="cloudDelete"' in html
    assert "云盘清理" in html
    assert "非 VIP" in html
    assert "无版权/灰色" in html
    status, _, script = call(app, "/app.js")
    assert status == "200 OK"
    assert "无版权/灰色" in script
    assert "copyright_blocked" in script
    assert "/api/cloud/cleanup/scan" in script
    assert "/api/cloud/cleanup/delete" in script
    assert "function scanCloudCleanup()" in script
    assert 'el("cloudDelete").addEventListener("click", deleteCloudCleanup);' in script
    assert "statProblems" in html
    assert "statProblemBreakdown" in html
    assert "fileDetailModal" in html
    assert 'data-file-kind="uploaded"' in html
    assert "rateLimit" in html
    assert "excludeDirs" in html
    assert "pauseButton" in html
    assert "stopButton" in html
    assert "resumeButton" in html
    assert "scanOnlyButton" in html
    assert "runDetailModal" in html
    assert "runDetailList" in html