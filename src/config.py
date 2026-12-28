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
_PLACEHOLDER_TOKENS = {"", "your_discord_bot_token_here"}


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

    @property
    def staff_role_names_lower(self) -> frozenset[str]:
        """Lowercased staff role names for case-insensitive matching."""
        return frozenset(name.casefold() for name in self.staff_role_names)


def _parse_int_set(raw: str, env_name: str) -> frozenset[int]:
    values: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            values.add(int(cleaned))
        except ValueError as exc:
            raise ValueError(
                f"Invalid integer {cleaned!r} in {env_name}"
            ) from exc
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
    ucp_session_cookie = os.getenv("UCP_SESSION_COOKIE", "").strip()
    ucp_fixture_path = Path(
        os.getenv("UCP_FIXTURE_PATH", str(DEFAULT_UCP_FIXTURE_PATH)).strip()
        or str(DEFAULT_UCP_FIXTURE_PATH)
    )
    guild_id = _parse_optional_int(
        os.getenv("DISCORD_GUILD_ID", ""),
        "DISCORD_GUILD_ID",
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
    )
