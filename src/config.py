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
DEFAULT_WEB_HOST = "0.0.0.0"
DEFAULT_WEB_PORT = 8080

_PLACEHOLDER_TOKENS = {"", "your_discord_bot_token_here"}
_VALID_UCP_SOURCES = {"live", "fixture"}


@dataclass(frozen=True)
class BotConfig:
    """Validated runtime configuration loaded from environment variables."""

    discord_token: str
    allowed_staff_channels: frozenset[int]
    allowed_staff_categories: frozenset[int]
    staff_role_names: frozenset[str]
    staff_role_ids: frozenset[int]
    database_path: Path
    report_output_channel_id: int | None = None
    guild_id: int | None = None
    web_host: str = DEFAULT_WEB_HOST
    web_port: int = DEFAULT_WEB_PORT
    public_base_url: str = ""
    web_server_enabled: bool = True
    # Legacy/optional UCP fields kept for backwards compatibility
    ucp_clan_url: str = DEFAULT_UCP_CLAN_URL
    ucp_api_url: str = ""
    ucp_session_cookie: str = ""
    ucp_fixture_path: Path = DEFAULT_UCP_FIXTURE_PATH
    ucp_source: str = DEFAULT_UCP_SOURCE
    ucp_cache_ttl_seconds: float = DEFAULT_UCP_CACHE_TTL_SECONDS

    @property
    def staff_role_names_lower(self) -> frozenset[str]:
        """Lowercased staff role names for case-insensitive matching."""
        return frozenset(name.casefold() for name in self.staff_role_names)

    @property
    def normalized_public_base_url(self) -> str:
        """Return `PUBLIC_BASE_URL` without a trailing slash, or empty string."""
        return self.public_base_url.strip().rstrip("/")

    def build_report_url(self, web_token: str) -> str | None:
        """Return full public URL for a report HTML page if `PUBLIC_BASE_URL` is set."""
        base = self.normalized_public_base_url
        if not base or not web_token:
            return None
        return f"{base}/reports/{web_token}"

    def build_comparison_url(self, web_token: str) -> str | None:
        """Return full public URL for a comparison HTML page if `PUBLIC_BASE_URL` is set."""
        base = self.normalized_public_base_url
        if not base or not web_token:
            return None
        return f"{base}/comparisons/{web_token}"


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


def _parse_port(raw: str, default: int, env_name: str) -> int:
    cleaned = raw.strip()
    if not cleaned:
        return default
    try:
        port = int(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid port {raw!r} in {env_name}") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"{env_name} must be between 1 and 65535, got {port}")
    return port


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
    """Load and validate bot configuration from `.env` and process environment."""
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
    allowed_staff_categories = _parse_int_set(
        os.getenv("ALLOWED_STAFF_CATEGORIES", ""),
        "ALLOWED_STAFF_CATEGORIES",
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
    report_output_channel_id = _parse_optional_int(
        os.getenv("REPORT_OUTPUT_CHANNEL_ID", ""),
        "REPORT_OUTPUT_CHANNEL_ID",
    )
    guild_id = _parse_optional_int(
        os.getenv("DISCORD_GUILD_ID", ""),
        "DISCORD_GUILD_ID",
    )

    web_host = os.getenv("WEB_HOST", DEFAULT_WEB_HOST).strip() or DEFAULT_WEB_HOST
    # Respect platform PORT (Railway, Render, Fly.io) if WEB_PORT is not explicitly set
    raw_port = os.getenv("WEB_PORT", "").strip() or os.getenv("PORT", "").strip()
    web_port = _parse_port(raw_port, DEFAULT_WEB_PORT, "WEB_PORT")
    public_base_url = os.getenv("PUBLIC_BASE_URL", "").strip()
    web_server_enabled = _parse_bool(
        os.getenv("WEB_SERVER_ENABLED", ""),
        True,
        "WEB_SERVER_ENABLED",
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

    return BotConfig(
        discord_token=discord_token,
        allowed_staff_channels=allowed_staff_channels,
        allowed_staff_categories=allowed_staff_categories,
        staff_role_names=staff_role_names,
        staff_role_ids=staff_role_ids,
        database_path=database_path,
        report_output_channel_id=report_output_channel_id,
        guild_id=guild_id,
        web_host=web_host,
        web_port=web_port,
        public_base_url=public_base_url,
        web_server_enabled=web_server_enabled,
        ucp_clan_url=ucp_clan_url,
        ucp_api_url=ucp_api_url,
        ucp_session_cookie=ucp_session_cookie,
        ucp_fixture_path=ucp_fixture_path,
        ucp_source=ucp_source,
        ucp_cache_ttl_seconds=ucp_cache_ttl_seconds,
    )
