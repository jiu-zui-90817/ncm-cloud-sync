"""配置加载：YAML + 环境变量。

优先级：CLI 参数 > 环境变量 > YAML 配置文件 > 内置默认值。
配置文件位置：--config 指定；否则 NCM_CLOUD_SYNC_CONFIG；否则依次尝试
./config.yaml 与 /config/config.yaml（Docker 默认挂载点）。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable, Mapping

from .errors import ConfigError
from .notify import mask_channels, normalize_channels

DEFAULT_CONFIG_CANDIDATES = (Path("config.yaml"), Path("/config/config.yaml"))
DEFAULT_AUDIO_EXTENSIONS = (
    "mp3",
    "flac",
    "m4a",
    "aac",
    "ogg",
    "opus",
    "wav",
    "wma",
    "ape",
)
# 网易云云盘对部分格式支持有限，默认只上传常见格式。
DEFAULT_UPLOAD_EXTENSIONS = ("mp3", "flac", "m4a", "aac", "ogg", "opus", "wav")


def parse_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "y", "on"}:
        return True
    if text in {"0", "false", "no", "n", "off"}:
        return False
    return default


CLOCK_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def normalize_clock(value: Any, label: str = "时间") -> str:
    """把 HH:MM 规范成两位小时；非法值抛 ConfigError。"""
    text = str(value or "").strip()
    match = CLOCK_RE.fullmatch(text)
    if match is None:
        raise ConfigError(f"{label}必须是 HH:MM（00:00–23:59）: {text or '空'}")
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def normalize_signin_window(start: Any, end: Any) -> tuple[str, str]:
    """校验并返回签到时间范围；必须同一天且开始早于结束。"""
    start_text = normalize_clock(start, "签到开始时间")
    end_text = normalize_clock(end, "签到结束时间")
    if start_text >= end_text:
        raise ConfigError("签到开始时间必须早于结束时间")
    return start_text, end_text


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = value.replace(",", " ").split()
        return [part.strip() for part in parts if part.strip()]
    if isinstance(value, Iterable):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()]


def _normalise_extensions(values: Any) -> tuple[str, ...]:
    result: list[str] = []
    for item in _as_list(values):
        ext = item.lower().lstrip(".")
        if ext and ext not in result:
            result.append(ext)
    return tuple(result)


def _resolve_path(value: str | Path, base: Path) -> Path:
    path = Path(str(value)).expanduser()
    if not path.is_absolute():
        path = (base / path).resolve()
    return path


@dataclass
class Config:
    music_dirs: list[Path] = field(default_factory=list)
    data_dir: Path = Path("data")
    cookie: str = ""
    cookie_file: Path | None = None
    extensions: tuple[str, ...] = DEFAULT_AUDIO_EXTENSIONS
    upload_extensions: tuple[str, ...] = DEFAULT_UPLOAD_EXTENSIONS
    interval: int = 3600
    rate_limit: float = 1.0
    timeout: float = 30.0
    retries: int = 3
    min_size: int = 0
    max_upload_size: int = 0
    exclude: tuple[str, ...] = (".*", "@eaDir", "#recycle", "lost+found")
    exclude_dirs: tuple[Path, ...] = ()
    auto_sync: bool = True
    post_sync_action: str = "none"
    move_target: Path | None = None
    check_missing: bool = True
    metadata_fill: bool = True
    download_missing: bool = False
    download_dir: Path | None = None
    daily_signin: bool = False
    signin_window_start: str = "08:00"
    signin_window_end: str = "23:00"
    notify_on: str = "always"
    notify_empty: bool = False
    notify_channels: tuple[dict[str, Any], ...] = ()
    log_level: str = "INFO"
    config_path: Path | None = None

    @property
    def session_path(self) -> Path:
        return self.data_dir / "session.json"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.db"

    @property
    def qr_path(self) -> Path:
        return self.data_dir / "qr.png"

    @property
    def last_run_path(self) -> Path:
        return self.data_dir / "last_run.json"

    @property
    def scan_exclude_dirs(self) -> tuple[Path, ...]:
        """扫描时真正跳过的目录：用户排除目录、音乐目录内的归档和下载目录。"""
        result = list(self.exclude_dirs)
        targets: list[Path] = []
        if self.post_sync_action == "move" and self.move_target is not None:
            targets.append(self.move_target)
        if self.download_missing and self.download_dir is not None:
            targets.append(self.download_dir)
        for target in targets:
            if any(target == root for root in self.music_dirs):
                continue
            for root in self.music_dirs:
                try:
                    target.relative_to(root)
                except ValueError:
                    continue
                if target not in result:
                    result.append(target)
                break
        return tuple(result)

    def ensure_data_dir(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.data_dir, 0o700)
        except OSError:
            pass

    def redacted(self) -> dict[str, Any]:
        return {
            "music_dirs": [str(path) for path in self.music_dirs],
            "data_dir": str(self.data_dir),
            "cookie": "***" if self.cookie else "",
            "cookie_file": str(self.cookie_file) if self.cookie_file else None,
            "extensions": list(self.extensions),
            "upload_extensions": list(self.upload_extensions),
            "interval": self.interval,
            "rate_limit": self.rate_limit,
            "timeout": self.timeout,
            "retries": self.retries,
            "min_size": self.min_size,
            "max_upload_size": self.max_upload_size,
            "exclude": list(self.exclude),
            "exclude_dirs": [str(path) for path in self.exclude_dirs],
            "auto_sync": self.auto_sync,
            "post_sync_action": self.post_sync_action,
            "move_target": str(self.move_target) if self.move_target else None,
            "check_missing": self.check_missing,
            "metadata_fill": self.metadata_fill,
            "download_missing": self.download_missing,
            "download_dir": str(self.download_dir) if self.download_dir else None,
            "daily_signin": self.daily_signin,
            "signin_window_start": self.signin_window_start,
            "signin_window_end": self.signin_window_end,
            "notify_on": self.notify_on,
            "notify_empty": self.notify_empty,
            "notify_channels": mask_channels(self.notify_channels),
            "log_level": self.log_level,
        }

    @classmethod
    def load(
        cls,
        config_path: str | Path | None = None,
        env: Mapping[str, str] | None = None,
        validate: bool = True,
        **overrides: Any,
    ) -> "Config":
        env = env if env is not None else os.environ
        yaml_path = cls._find_config_path(config_path, env)
        raw: dict[str, Any] = {}
        base = Path.cwd()
        if yaml_path is not None:
            raw = cls._read_yaml(yaml_path)
            base = yaml_path.parent

        values: dict[str, Any] = {}
        if "music_dirs" in raw:
            values["music_dirs"] = [
                _resolve_path(item, base) for item in _as_list(raw["music_dirs"])
            ]
        if "data_dir" in raw:
            values["data_dir"] = _resolve_path(raw["data_dir"], base)
        if "cookie" in raw:
            values["cookie"] = str(raw["cookie"] or "")
        if "cookie_file" in raw and raw["cookie_file"]:
            values["cookie_file"] = _resolve_path(raw["cookie_file"], base)
        if "extensions" in raw:
            values["extensions"] = _normalise_extensions(raw["extensions"])
        if "upload_extensions" in raw:
            values["upload_extensions"] = _normalise_extensions(raw["upload_extensions"])
        for key in (
            "interval",
            "rate_limit",
            "timeout",
            "retries",
            "min_size",
            "max_upload_size",
        ):
            if key in raw and raw[key] is not None:
                values[key] = type(getattr(cls, key))(raw[key])
        if "exclude" in raw:
            values["exclude"] = tuple(_as_list(raw["exclude"]))
        if "exclude_dirs" in raw:
            values["exclude_dirs"] = tuple(
                _resolve_path(item, base) for item in _as_list(raw["exclude_dirs"])
            )
        if "auto_sync" in raw:
            values["auto_sync"] = parse_bool(raw["auto_sync"], True)
        if "post_sync_action" in raw:
            values["post_sync_action"] = (
                str(raw["post_sync_action"] or "none").strip().lower()
            )
        if "move_target" in raw and raw["move_target"]:
            values["move_target"] = _resolve_path(raw["move_target"], base)
        if "check_missing" in raw:
            values["check_missing"] = parse_bool(raw["check_missing"], True)
        if "metadata_fill" in raw:
            values["metadata_fill"] = parse_bool(raw["metadata_fill"], True)
        if "download_missing" in raw:
            values["download_missing"] = parse_bool(raw["download_missing"], False)
        if "download_dir" in raw and raw["download_dir"]:
            values["download_dir"] = _resolve_path(raw["download_dir"], base)
        if "daily_signin" in raw:
            values["daily_signin"] = parse_bool(raw["daily_signin"], False)
        for key in ("signin_window_start", "signin_window_end"):
            if key in raw and raw[key] is not None:
                values[key] = str(raw[key]).strip()
        if "notify_on" in raw:
            values["notify_on"] = str(raw["notify_on"]).strip().lower()
        if "notify_empty" in raw:
            values["notify_empty"] = parse_bool(raw["notify_empty"], False)
        if "notify_channels" in raw:
            values["notify_channels"] = tuple(normalize_channels(raw["notify_channels"]))
        if "log_level" in raw:
            values["log_level"] = str(raw["log_level"]).upper()

        values.update(cls._from_env(env, base))

        for key, value in overrides.items():
            if value is not None:
                values[key] = value

        action = str(values.get("post_sync_action", cls.post_sync_action)).strip().lower()
        values["post_sync_action"] = action
        if values.get("move_target") is not None:
            values["move_target"] = Path(str(values["move_target"])).expanduser()
        # 开启“同步后删除/移动”但配置里没有显式写 check_missing 时，
        # 默认不再校验本地缺失；显式 true 仍然尊重用户选择。
        if "check_missing" not in values:
            values["check_missing"] = action == "none"

        config = cls(**values)
        config.config_path = yaml_path
        if validate:
            config.validate()
        return config

    @classmethod
    def _find_config_path(
        cls, config_path: str | Path | None, env: Mapping[str, str]
    ) -> Path | None:
        candidate = config_path or env.get("NCM_CLOUD_SYNC_CONFIG")
        if candidate:
            path = Path(candidate).expanduser()
            if not path.is_file():
                raise ConfigError(f"配置文件不存在: {path}")
            return path.resolve()
        for path in DEFAULT_CONFIG_CANDIDATES:
            if path.is_file():
                return path.resolve()
        return None

    @staticmethod
    def _read_yaml(path: Path) -> dict[str, Any]:
        try:
            import yaml
        except ImportError as exc:  # pragma: no cover - 依赖缺失时给出明确提示
            raise ConfigError("缺少 PyYAML，请先安装依赖: pip install PyYAML") from exc
        try:
            with path.open("r", encoding="utf-8") as fh:
                data = yaml.safe_load(fh) or {}
        except OSError as exc:
            raise ConfigError(f"读取配置文件失败: {exc}") from exc
        except Exception as exc:
            raise ConfigError(f"解析配置文件失败: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError("配置文件顶层必须是对象")
        return data

    @classmethod
    def _from_env(cls, env: Mapping[str, str], base: Path) -> dict[str, Any]:
        values: dict[str, Any] = {}

        def text(name: str) -> str | None:
            value = env.get(name)
            return value.strip() if value and value.strip() else None

        dirs = text("NCM_CLOUD_SYNC_DIRS")
        if dirs:
            values["music_dirs"] = [
                _resolve_path(item, base) for item in _as_list(dirs)
            ]
        data_dir = text("NCM_CLOUD_SYNC_DATA_DIR")
        if data_dir:
            values["data_dir"] = _resolve_path(data_dir, base)
        cookie = text("NCM_CLOUD_SYNC_COOKIE")
        if cookie:
            values["cookie"] = cookie
        cookie_file = text("NCM_CLOUD_SYNC_COOKIE_FILE")
        if cookie_file:
            values["cookie_file"] = _resolve_path(cookie_file, base)
        for name, key in (
            ("NCM_CLOUD_SYNC_EXTENSIONS", "extensions"),
            ("NCM_CLOUD_SYNC_UPLOAD_EXTENSIONS", "upload_extensions"),
        ):
            value = text(name)
            if value:
                values[key] = _normalise_extensions(value)
        exclude = text("NCM_CLOUD_SYNC_EXCLUDE")
        if exclude:
            values["exclude"] = tuple(_as_list(exclude))
        exclude_dirs = text("NCM_CLOUD_SYNC_EXCLUDE_DIRS")
        if exclude_dirs:
            values["exclude_dirs"] = tuple(
                _resolve_path(item, base) for item in _as_list(exclude_dirs)
            )
        for name, key in (
            ("NCM_CLOUD_SYNC_INTERVAL", "interval"),
            ("NCM_CLOUD_SYNC_RATE_LIMIT", "rate_limit"),
            ("NCM_CLOUD_SYNC_TIMEOUT", "timeout"),
            ("NCM_CLOUD_SYNC_RETRIES", "retries"),
            ("NCM_CLOUD_SYNC_MIN_SIZE", "min_size"),
            ("NCM_CLOUD_SYNC_MAX_UPLOAD_SIZE", "max_upload_size"),
        ):
            value = text(name)
            if value:
                try:
                    values[key] = type(getattr(cls, key))(value)
                except ValueError as exc:
                    raise ConfigError(f"{name} 不是合法数字: {value}") from exc
        auto_sync = text("NCM_CLOUD_SYNC_AUTO_SYNC")
        if auto_sync is not None:
            values["auto_sync"] = parse_bool(auto_sync, True)
        post_sync_action = text("NCM_CLOUD_SYNC_POST_SYNC_ACTION")
        if post_sync_action:
            values["post_sync_action"] = post_sync_action.lower()
        move_target = text("NCM_CLOUD_SYNC_MOVE_TARGET")
        if move_target:
            values["move_target"] = _resolve_path(move_target, base)
        check_missing = text("NCM_CLOUD_SYNC_CHECK_MISSING")
        if check_missing is not None:
            values["check_missing"] = parse_bool(check_missing, True)
        metadata_fill = text("NCM_CLOUD_SYNC_METADATA_FILL")
        if metadata_fill is not None:
            values["metadata_fill"] = parse_bool(metadata_fill, True)
        download_missing = text("NCM_CLOUD_SYNC_DOWNLOAD_MISSING")
        if download_missing is not None:
            values["download_missing"] = parse_bool(download_missing, False)
        download_dir = text("NCM_CLOUD_SYNC_DOWNLOAD_DIR")
        if download_dir:
            values["download_dir"] = _resolve_path(download_dir, base)
        daily_signin = text("NCM_CLOUD_SYNC_DAILY_SIGNIN")
        if daily_signin is not None:
            values["daily_signin"] = parse_bool(daily_signin, False)
        for name, key in (
            ("NCM_CLOUD_SYNC_SIGNIN_WINDOW_START", "signin_window_start"),
            ("NCM_CLOUD_SYNC_SIGNIN_WINDOW_END", "signin_window_end"),
        ):
            value = text(name)
            if value:
                values[key] = value
        notify_on = text("NCM_CLOUD_SYNC_NOTIFY_ON")
        if notify_on:
            values["notify_on"] = notify_on.lower()
        notify_empty = text("NCM_CLOUD_SYNC_NOTIFY_EMPTY")
        if notify_empty is not None:
            values["notify_empty"] = parse_bool(notify_empty, False)
        notify_channels = text("NCM_CLOUD_SYNC_NOTIFY_CHANNELS")
        if notify_channels:
            try:
                values["notify_channels"] = tuple(normalize_channels(json.loads(notify_channels)))
            except (ValueError, json.JSONDecodeError) as exc:
                raise ConfigError(f"NCM_CLOUD_SYNC_NOTIFY_CHANNELS 不是合法 JSON: {exc}") from exc
        log_level = text("NCM_CLOUD_SYNC_LOG_LEVEL")
        if log_level:
            values["log_level"] = log_level.upper()
        return values

    def validate(self) -> None:
        if not self.music_dirs:
            raise ConfigError(
                "没有配置音乐目录。请设置 NCM_CLOUD_SYNC_DIRS 或在 config.yaml 中配置 music_dirs。"
            )
        for directory in self.music_dirs:
            if not directory.is_dir():
                raise ConfigError(f"音乐目录不存在或不可读: {directory}")
        if not self.extensions:
            raise ConfigError("extensions 不能为空")
        if not self.upload_extensions:
            raise ConfigError("upload_extensions 不能为空")
        if self.interval < 0:
            raise ConfigError("interval 不能为负数")
        if self.rate_limit < 0:
            raise ConfigError("rate_limit 不能为负数")
        if self.retries < 0:
            raise ConfigError("retries 不能为负数")
        self.signin_window_start, self.signin_window_end = normalize_signin_window(
            self.signin_window_start, self.signin_window_end
        )
        if self.post_sync_action not in {"none", "delete", "move"}:
            raise ConfigError("post_sync_action 必须是 none/delete/move")
        if self.post_sync_action == "move":
            if self.move_target is None:
                raise ConfigError("同步后移动需要配置 move_target")
            if not self.move_target.is_absolute():
                raise ConfigError(f"移动目录必须是绝对路径: {self.move_target}")
            for root in self.music_dirs:
                if self.move_target == root:
                    raise ConfigError(
                        f"移动目录不能是音乐根目录: {self.move_target}"
                    )
        if self.download_dir is not None:
            if not self.download_dir.is_absolute():
                raise ConfigError(f"下载目录必须是绝对路径: {self.download_dir}")
            if self.download_dir.exists() and not self.download_dir.is_dir():
                raise ConfigError(f"下载目录必须是目录: {self.download_dir}")
        for directory in self.exclude_dirs:
            if not directory.is_absolute():
                raise ConfigError(f"排除目录必须是绝对路径: {directory}")

    def with_overrides(self, **kwargs: Any) -> "Config":
        return replace(self, **{key: value for key, value in kwargs.items() if value is not None})
