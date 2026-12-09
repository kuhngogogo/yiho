"""Read the private TOML configuration used by the weather client."""

import os
import re
import stat
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

CONFIG_ENV = "YIHOU_WEATHER_CONFIG"
DEFAULT_CONFIG_PATH = Path.home() / ".config/yihou-weather-cloud/config.toml"
API_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+qweatherapi\.com")


class ConfigError(ValueError):
    """A configuration or credential file could not be used safely."""


def read_private_file(path: Path, label: str) -> bytes:
    """Read an owner-only regular file without following a terminal symlink."""
    error = f"Cannot read {label}."
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except (OSError, ValueError):
        raise ConfigError(error) from None
    try:
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_uid != os.geteuid()):
                raise ConfigError(f"{label} must be a regular file owned by the current user with mode 0600.")
            return stream.read()
    except OSError:
        raise ConfigError(error) from None


@dataclass(frozen=True, slots=True)
class CloudConfig:
    enabled: bool
    device_id: str = field(repr=False)
    page_id: int
    api_key_file: Path = field(repr=False)

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool:
            raise ConfigError("cloud.enabled must be a boolean.")
        if not isinstance(self.device_id, str) or not re.fullmatch(
            r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", self.device_id
        ):
            raise ConfigError("cloud.device_id must be the NOTE4 MAC from ZECTRIX Cloud.")
        if type(self.page_id) is not int or not 1 <= self.page_id <= 5:
            raise ConfigError("cloud.page_id must be an integer from 1 to 5.")
        if not self.api_key_file.is_absolute():
            raise ConfigError("cloud.api_key_file must be an absolute path.")
        try:
            parent = self.api_key_file.parent.resolve()
            markers = (directory / ".git" for directory in (parent, *parent.parents))
            in_worktree = any(marker.is_file() or (marker / "HEAD").is_file() for marker in markers)
        except (OSError, RuntimeError, ValueError):
            raise ConfigError("Cannot resolve cloud.api_key_file.") from None
        if in_worktree:
            raise ConfigError("Keep cloud.api_key_file outside Git worktrees.")

    @classmethod
    def from_section(cls, section) -> "CloudConfig":
        if (not isinstance(section, dict)
                or section.keys() != {"enabled", "device_id", "page_id", "api_key_file"}
                or not isinstance(section["api_key_file"], str)):
            raise ConfigError("Cloud settings require enabled, device_id, page_id and api_key_file.")
        return cls(section["enabled"], section["device_id"], section["page_id"],
                   Path(section["api_key_file"]))


@dataclass(frozen=True, slots=True)
class Config:
    api_host: str = field(repr=False)
    developer_id: str = field(repr=False)
    project_id: str = field(repr=False)
    credential_id: str = field(repr=False)
    private_key_path: Path = field(repr=False)
    city: str = "杭州"
    timezone: str = "Asia/Shanghai"
    forecast_refresh_hours: int = 3
    cloud: CloudConfig | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if len(self.api_host) > 253 or not API_HOST.fullmatch(self.api_host):
            raise ConfigError("api_host must be a bare, dedicated QWeather hostname.")
        for name in ("developer_id", "project_id", "credential_id"):
            if not re.fullmatch(r"[A-Za-z0-9]+", getattr(self, name)):
                raise ConfigError(f"{name} must contain only letters and digits.")
        if not self.private_key_path.is_absolute():
            raise ConfigError("private_key_path must be absolute.")
        if not self.city.strip():
            raise ConfigError("city must not be empty.")
        if self.timezone != "Asia/Shanghai":
            raise ConfigError("timezone must be Asia/Shanghai for this weather window.")
        if type(self.forecast_refresh_hours) is not int or self.forecast_refresh_hours <= 0:
            raise ConfigError("forecast_refresh_hours must be a positive integer.")


def load_config(path: Path | None = None) -> Config:
    try:
        if path is None:
            path = Path(os.environ.get(CONFIG_ENV, str(DEFAULT_CONFIG_PATH))).expanduser()
    except RuntimeError:
        raise ConfigError("Cannot resolve the QWeather TOML configuration path.") from None
    data = read_private_file(path, "the QWeather TOML configuration")
    try:
        raw = tomllib.loads(data.decode("utf-8"))
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ConfigError("The QWeather configuration is not valid UTF-8 TOML.") from None

    names = ("api_host", "developer_id", "project_id", "credential_id",
             "private_key_path", "city", "timezone")
    for name in names:
        if not isinstance(raw.get(name), str) or not raw[name].strip():
            raise ConfigError(f"{name} is required and must be a non-empty string.")
    if "device" in raw or "bridge" in raw:
        raise ConfigError("Use the Cloud configuration template for this version.")
    return Config(
        api_host=raw["api_host"], developer_id=raw["developer_id"],
        project_id=raw["project_id"], credential_id=raw["credential_id"],
        private_key_path=Path(raw["private_key_path"]), city=raw["city"],
        timezone=raw["timezone"], forecast_refresh_hours=raw.get("forecast_refresh_hours"),
        cloud=CloudConfig.from_section(raw["cloud"]) if "cloud" in raw else None,
    )
