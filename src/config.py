"""Environment-driven configuration loader for the Requiem Discord bot."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_STAFF_ROLES: tuple[str, ...] = ("Leader", "Co-leader")
DEFAULT_DATABASE_PATH = Path("data/clan.db")
DEFAULT_UCP_CLAN_URL = "https://ucp.jade.mp/clans/48"
DEFAULT_UCP_FIXTURE_PATH = Path("tests/fixtures/sample_ucp.html")
DEFAULT_UCP_SOURCE = "live"
DEFAULT_UCP_CACHE_TTL_SECONDS = 300.0
DEFAULT_WEEKLY_START_DAY = 0  # Monday
DEFAULT_WEEKLY_START_HOUR = 0  # 00:00 UTC
DEFAULT_WEEKLY_END_DAY = 6  # Sunday
DEFAULT_WEEKLY_END_HOUR = 23  # 23:00 UTC

_PLACEHOLDER_TOKENS = {"", "your_discord_bot_token_here"}
_VALID_UCP_SOURCES = {"live", "fixture"}
_WEEKDAY_MAP: dict[str, int] = {
    "0": 0,
    "mon": 0,
    "monday": 0,
    "1": 1,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "2": 2,
    "wed": 2,
    "wednesday": 2,
    "3": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "4": 4,
    "fri": 4,
    "friday": 4,
    "5": 5,
    "sat": 5,
    "saturday": 5,
    "6": 6,
    "sun": 6,
    "sunday": 6,
}


@dataclass(frozen=True)
class BotConfig:
    """Validated runtime configuration loaded from environment variables."""

    discord_token: str
    allowed_staff_channels: frozenset[int]
    staff_role_names: frozenset[str]
    staff_role_ids: frozenset[int]
    database_path: Path
    ucp_clan_url: str
    ucp_session_cookie: str
    ucp_fixture_path: Path
    guild_id: int | None = None
    ucp_api_url: str = ""
    ucp_source: str = DEFAULT_UCP_SOURCE
    ucp_cache_ttl_seconds: float = DEFAULT_UCP_CACHE_TTL_SECONDS
    weekly_schedule_enabled: bool = True
    weekly_start_day: int = DEFAULT_WEEKLY_START_DAY
    weekly_start_hour: int = DEFAULT_WEEKLY_START_HOUR
    weekly_end_day: int = DEFAULT_WEEKLY_END_DAY
    weekly_end_hour: int = DEFAULT_WEEKLY_END_HOUR
    staff_alert_channel_id: int | None = None

    @property
    def staff_role_names_lower(self) -> frozenset[str]:
        """Lowercased staff role names for case-insensitive matching."""
        return frozenset(name.casefold() for name in self.staff_role_names)

    @property
    def resolved_alert_channel_id(self) -> int | None:
        """Channel ID for automated scheduler notifications and cookie-expiry alerts."""
        if self.staff_alert_channel_id is not None:
            return self.staff_alert_channel_id
        if self.allowed_staff_channels:
            return min(self.allowed_staff_channels)
        return None


def _parse_int_set(raw: str, env_name: str) -> frozenset[int]:
    values: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            values.add(int(cleaned))
        except ValueError as exc:
            raise ValueError(f"Invalid integer {cleaned!r} in {env_name}") from exc
    return frozenset(values)


def _parse_str_set(raw: str) -> frozenset[str]:
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def _parse_optional_int(raw: str, env_name: str) -> int | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid integer {cleaned!r} in {env_name}") from exc


def _parse_bool(raw: str, default: bool, env_name: str) -> bool:
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    if cleaned in {"1", "true", "yes", "on"}:
        return True
    if cleaned in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean {raw!r} in {env_name}")


def _parse_weekday(raw: str, default: int, env_name: str) -> int:
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    if cleaned not in _WEEKDAY_MAP:
        raise ValueError(
            f"Invalid weekday {raw!r} in {env_name}; expected mon..sun or 0..6"
        )
    return _WEEKDAY_MAP[cleaned]


def _parse_hour(raw: str, default: int, env_name: str) -> int:
    cleaned = raw.strip()
    if not cleaned:
        return default
    try:
        hour = int(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid hour {raw!r} in {env_name}") from exc
    if not 0 <= hour <= 23:
        raise ValueError(f"Hour in {env_name} must be between 0 and 23, got {hour}")
    return hour


def _parse_non_negative_float(raw: str, default: float, env_name: str) -> float:
    cleaned = raw.strip()
    if not cleaned:
        return default
    try:
        value = float(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid number {raw!r} in {env_name}") from exc
    if value < 0:
        raise ValueError(f"{env_name} must be non-negative, got {value}")
    return value


def load_config(
    env_file: str | Path | None = None,
    *,
    require_token: bool = True,
) -> BotConfig:
    """Load and validate bot configuration from `.env` and process environment.

    Args:
        env_file: Optional path to a `.env` file. If omitted, loads default
            `.env` from the current working directory if present.
        require_token: When True, raises `ValueError` if `DISCORD_TOKEN` is
            missing or left as the example placeholder.
    """
    if env_file is not None:
        load_dotenv(dotenv_path=env_file, override=False)
    else:
        load_dotenv(override=False)

    discord_token = os.getenv("DISCORD_TOKEN", "").strip()
    if require_token and discord_token in _PLACEHOLDER_TOKENS:
        raise ValueError(
            "DISCORD_TOKEN is missing or still set to a placeholder value in .env"
        )

    allowed_staff_channels = _parse_int_set(
        os.getenv("ALLOWED_STAFF_CHANNELS", ""),
        "ALLOWED_STAFF_CHANNELS",
    )

    raw_role_names = os.getenv("STAFF_ROLE_NAMES", "")
    staff_role_names = (
        _parse_str_set(raw_role_names)
        if raw_role_names.strip()
        else frozenset(DEFAULT_STAFF_ROLES)
    )

    staff_role_ids = _parse_int_set(
        os.getenv("STAFF_ROLE_IDS", ""),
        "STAFF_ROLE_IDS",
    )

    database_path = Path(
        os.getenv("DATABASE_PATH", str(DEFAULT_DATABASE_PATH)).strip()
        or str(DEFAULT_DATABASE_PATH)
    )
    ucp_clan_url = (
        os.getenv("UCP_CLAN_URL", DEFAULT_UCP_CLAN_URL).strip()
        or DEFAULT_UCP_CLAN_URL
    )
    ucp_api_url = os.getenv("UCP_API_URL", "").strip()
    ucp_session_cookie = os.getenv("UCP_SESSION_COOKIE", "").strip()
    ucp_fixture_path = Path(
        os.getenv("UCP_FIXTURE_PATH", str(DEFAULT_UCP_FIXTURE_PATH)).strip()
        or str(DEFAULT_UCP_FIXTURE_PATH)
    )
    ucp_source = (
        os.getenv("UCP_SOURCE", DEFAULT_UCP_SOURCE).strip().lower()
        or DEFAULT_UCP_SOURCE
    )
    if ucp_source not in _VALID_UCP_SOURCES:
        raise ValueError(
            f"Invalid UCP_SOURCE {ucp_source!r}; expected 'live' or 'fixture'"
        )

    ucp_cache_ttl_seconds = _parse_non_negative_float(
        os.getenv("UCP_CACHE_TTL_SECONDS", ""),
        DEFAULT_UCP_CACHE_TTL_SECONDS,
        "UCP_CACHE_TTL_SECONDS",
    )
    guild_id = _parse_optional_int(
        os.getenv("DISCORD_GUILD_ID", ""),
        "DISCORD_GUILD_ID",
    )

    weekly_schedule_enabled = _parse_bool(
        os.getenv("WEEKLY_SCHEDULE_ENABLED", ""),
        True,
        "WEEKLY_SCHEDULE_ENABLED",
    )
    weekly_start_day = _parse_weekday(
        os.getenv("WEEKLY_START_DAY", ""),
        DEFAULT_WEEKLY_START_DAY,
        "WEEKLY_START_DAY",
    )
    weekly_start_hour = _parse_hour(
        os.getenv("WEEKLY_START_HOUR", ""),
        DEFAULT_WEEKLY_START_HOUR,
        "WEEKLY_START_HOUR",
    )
    weekly_end_day = _parse_weekday(
        os.getenv("WEEKLY_END_DAY", ""),
        DEFAULT_WEEKLY_END_DAY,
        "WEEKLY_END_DAY",
    )
    weekly_end_hour = _parse_hour(
        os.getenv("WEEKLY_END_HOUR", ""),
        DEFAULT_WEEKLY_END_HOUR,
        "WEEKLY_END_HOUR",
    )
    staff_alert_channel_id = _parse_optional_int(
        os.getenv("STAFF_ALERT_CHANNEL_ID", ""),
        "STAFF_ALERT_CHANNEL_ID",
    )

    return BotConfig(
        discord_token=discord_token,
        allowed_staff_channels=allowed_staff_channels,
        staff_role_names=staff_role_names,
        staff_role_ids=staff_role_ids,
        database_path=database_path,
        ucp_clan_url=ucp_clan_url,
        ucp_session_cookie=ucp_session_cookie,
        ucp_fixture_path=ucp_fixture_path,
        guild_id=guild_id,
        ucp_api_url=ucp_api_url,
        ucp_source=ucp_source,
        ucp_cache_ttl_seconds=ucp_cache_ttl_seconds,
        weekly_schedule_enabled=weekly_schedule_enabled,
        weekly_start_day=weekly_start_day,
        weekly_start_hour=weekly_start_hour,
        weekly_end_day=weekly_end_day,
        weekly_end_hour=weekly_end_hour,
        staff_alert_channel_id=staff_alert_channel_id,
    )
