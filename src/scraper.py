"""HTML parser for SA-MP jade.mp UCP clan member pages."""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup, Tag
import httpx


@dataclass(frozen=True)
class Member:
    """Structured representation of a clan member from the UCP roster."""

    ign: str
    rank: int
    days: int
    total_deposited: int


class UCPScraperError(RuntimeError):
    """Base error raised when fetching or parsing live UCP clan data fails."""


class UCPSessionExpiredError(UCPScraperError):
    """Raised when the UCP rejects or redirects due to an expired/missing session cookie."""


class UCPFetchError(UCPScraperError):
    """Raised on network, HTTP, or payload errors while fetching live UCP data."""


DEFAULT_CACHE_TTL_SECONDS = 300.0
DEFAULT_HTTP_TIMEOUT_SECONDS = 15.0
_JADE_CLAN_PATH_RE = re.compile(r"^/clans/(\d+)/?$")
_LOGIN_HTML_MARKERS = (
    'action="/login"',
    'href="/login"',
    "type=\"password\"",
    "type='password'",
    "ucp-login",
)


_DASH_VALUES = {"", "-", "–", "—", "n/a", "none"}

_TIMESTAMP_FORMATS = (
    "%d %b %Y, %H:%M",
    "%d %B %Y, %H:%M",
    "%d %b %Y %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d.%m.%Y, %H:%M",
    "%d.%m.%Y %H:%M",
    "%d.%m.%Y",
    "%d/%m/%Y %H:%M",
    "%d/%m/%Y",
)

_DOLLAR_AMOUNT_RE = re.compile(r"\$\s*([\d.,\s]+)")
_PLAIN_NUMBER_RE = re.compile(r"^\s*([\d.,\s]+)\s*$")
_BRACKET_RANK_RE = re.compile(r"\[(\d+)\]")
_FIRST_INT_RE = re.compile(r"\b(\d+)\b")


def parse_money_amount(raw: str) -> int:
    """Parse a formatted UCP currency string into an integer dollar amount.

    Supports comma, dot, or space thousands separators (e.g. "$57,567,278",
    "$57.567.278", "5 000 000"), combined money/coins strings like
    "$57,567,278 · 86,291", and dash placeholders ("–", "-", "—") as 0.
    """
    cleaned = raw.strip()
    if cleaned.lower() in _DASH_VALUES:
        return 0

    dollar_match = _DOLLAR_AMOUNT_RE.search(cleaned)
    if dollar_match:
        digits = re.sub(r"[^\d]", "", dollar_match.group(1))
        if digits:
            return int(digits)

    # If multiple values are separated by middle dot without a '$' sign,
    # take the first segment as the money value.
    first_part = cleaned.split("·", 1)[0].strip()
    if first_part.lower() in _DASH_VALUES:
        return 0

    plain_match = _PLAIN_NUMBER_RE.match(first_part)
    if plain_match:
        digits = re.sub(r"[^\d]", "", plain_match.group(1))
        if digits:
            return int(digits)

    raise ValueError(f"Unable to parse money amount from {raw!r}")


def parse_rank(raw: str) -> int:
    """Extract numeric rank from UCP rank text such as '[7] Sovereign 7' or 'Rank 3'."""
    cleaned = raw.strip()
    bracket_match = _BRACKET_RANK_RE.search(cleaned)
    if bracket_match:
        return int(bracket_match.group(1))

    int_match = _FIRST_INT_RE.search(cleaned)
    if int_match:
        return int(int_match.group(1))

    raise ValueError(f"Unable to parse rank from {raw!r}")


def _parse_timestamp(raw: str) -> datetime | None:
    text = raw.strip()
    if not text:
        return None
    for fmt in _TIMESTAMP_FORMATS:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def parse_days(
    raw: str,
    *,
    title: str | None = None,
    reference_time: datetime | None = None,
) -> int:
    """Compute clan membership duration in whole days.

    Prefers an exact timestamp in the cell's `title` attribute (e.g.
    "19 Dec 2026, 13:03") relative to `reference_time` (defaults to now),
    and falls back to parsing numeric or relative day text ("6 days ago",
    "last week", "6 hours ago", "14", "14 days").
    """
    if title:
        joined_dt = _parse_timestamp(title)
        if joined_dt is not None:
            ref = reference_time or datetime.now()
            delta_seconds = (ref - joined_dt).total_seconds()
            return max(0, int(delta_seconds // 86400))

    text = " ".join(raw.strip().lower().split())
    if text in _DASH_VALUES:
        return 0

    if text.isdigit():
        return int(text)

    if text in {"today", "just now"}:
        return 0
    if text == "yesterday":
        return 1
    if text in {"last week", "a week ago", "1 week ago"}:
        return 7
    if text in {"last month", "a month ago", "1 month ago"}:
        return 30
    if text in {"last year", "a year ago", "1 year ago"}:
        return 365

    patterns: tuple[tuple[str, int], ...] = (
        (r"^(\d+)\s+days?(?:\s+ago)?$", 1),
        (r"^(\d+)\s+weeks?(?:\s+ago)?$", 7),
        (r"^(\d+)\s+months?(?:\s+ago)?$", 30),
        (r"^(\d+)\s+years?(?:\s+ago)?$", 365),
        (r"^(?:\d+|an?)\s+(?:hours?|minutes?|mins?|seconds?|secs?)(?:\s+ago)?$", 0),
    )
    for pattern, multiplier in patterns:
        match = re.match(pattern, text)
        if match:
            if multiplier == 0:
                return 0
            return int(match.group(1)) * multiplier

    raise ValueError(f"Unable to parse days from text={raw!r}, title={title!r}")


def _extract_ign(cell: Tag) -> str:
    link = cell.find("a")
    if link is not None:
        ign = link.get_text(strip=True)
        if ign:
            return ign
    text = " ".join(cell.get_text(" ", strip=True).split())
    if not text:
        raise ValueError("Empty player cell")
    return text


def _extract_deposited(cell: Tag) -> int:
    # Check spans explicitly so a coins-only cell (with an icon and no '$')
    # does not get mistaken for dollars.
    spans = cell.find_all("span")
    if spans:
        for span in spans:
            span_text = span.get_text(strip=True)
            if "$" in span_text:
                return parse_money_amount(span_text)

        # If there are icon-bearing spans (e.g. coins) and no '$' span, money is 0.
        if cell.find("fa-icon") is not None or cell.find(attrs={"data-icon": True}) is not None:
            return 0

    return parse_money_amount(cell.get_text(" ", strip=True))


def _resolve_column_indices(table: Tag) -> dict[str, int] | None:
    header_row = None
    thead = table.find("thead")
    if thead is not None:
        header_row = thead.find("tr")
    if header_row is None:
        first_tr = table.find("tr")
        if first_tr is not None and first_tr.find("th") is not None:
            header_row = first_tr

    if header_row is None:
        return None

    headers = [th.get_text(" ", strip=True).lower() for th in header_row.find_all(["th", "td"])]
    mapping: dict[str, int] = {}
    for idx, label in enumerate(headers):
        if any(key in label for key in ("player", "member", "name", "ign")):
            mapping.setdefault("ign", idx)
        elif "rank" in label:
            mapping.setdefault("rank", idx)
        elif any(key in label for key in ("joined", "days", "day")):
            mapping.setdefault("days", idx)
        elif any(key in label for key in ("deposit", "money", "donat")):
            mapping.setdefault("deposited", idx)

    if {"ign", "rank", "days", "deposited"}.issubset(mapping):
        return mapping
    return None


def _select_member_table(soup: BeautifulSoup) -> tuple[Tag | None, dict[str, int] | None]:
    tables = soup.find_all("table")
    for table in tables:
        col_map = _resolve_column_indices(table)
        if col_map is not None:
            return table, col_map

    if tables:
        return tables[0], None
    return None, None


def parse_clan_members(
    html: str,
    *,
    reference_time: datetime | None = None,
) -> list[Member]:
    """Parse a UCP clan HTML page and return all clan members.

    Args:
        html: Raw HTML string of the UCP clan page.
        reference_time: Optional reference timestamp used to convert exact
            `Joined` tooltip timestamps into whole days. Defaults to the
            current local time.

    Returns:
        A list of `Member` instances in table order.
    """
    if not html or not html.strip():
        return []

    soup = BeautifulSoup(html, "html.parser")
    table, col_map = _select_member_table(soup)
    if table is None:
        return []

    tbody = table.find("tbody")
    rows = tbody.find_all("tr") if tbody is not None else table.find_all("tr")

    members: list[Member] = []
    for row in rows:
        cells = row.find_all("td")
        if not cells:
            continue

        if col_map is not None:
            indices = col_map
        elif len(cells) >= 5:
            # Default 5-column jade.mp layout: Player | Rank | Level | Joined | Deposited
            indices = {"ign": 0, "rank": 1, "days": 3, "deposited": 4}
        elif len(cells) == 4:
            # Simplified 4-column layout: Player | Rank | Days | Deposited
            indices = {"ign": 0, "rank": 1, "days": 2, "deposited": 3}
        else:
            continue

        if max(indices.values()) >= len(cells):
            continue

        ign = _extract_ign(cells[indices["ign"]])
        rank = parse_rank(cells[indices["rank"]].get_text(" ", strip=True))
        days_cell = cells[indices["days"]]
        days_title = days_cell.get("title")
        days = parse_days(
            days_cell.get_text(" ", strip=True),
            title=str(days_title) if days_title else None,
            reference_time=reference_time,
        )
        total_deposited = _extract_deposited(cells[indices["deposited"]])

        members.append(
            Member(
                ign=ign,
                rank=rank,
                days=days,
                total_deposited=total_deposited,
            )
        )

    return members


def parse_plain_text_members(
    text: str,
    *,
    reference_time: datetime | None = None,
) -> list[Member]:
    """Parse plain-text or tab/pipe/semicolon-separated clan roster lines.

    Supports lines copied directly from the UCP table or formatted manually:
    - 5 columns: ``Player | Rank | Level | Joined | Deposited``
    - 4 columns: ``Player | Rank | Days | Deposited``
    Header lines (e.g. starting with ``Player``) and blank lines are skipped.
    """
    members: list[Member] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or set(line) <= {"-", "="}:
            continue

        if "\t" in line:
            parts = [part.strip() for part in line.split("\t") if part.strip()]
        elif "|" in line:
            parts = [part.strip() for part in line.split("|") if part.strip()]
        elif ";" in line:
            parts = [part.strip() for part in line.split(";") if part.strip()]
        else:
            continue

        if len(parts) < 4:
            continue

        first_lower = parts[0].lower()
        if first_lower in {"player", "member", "ign", "name", "#"}:
            continue

        if len(parts) >= 5:
            ign_raw, rank_raw, days_raw, deposited_raw = (
                parts[0],
                parts[1],
                parts[3],
                parts[4],
            )
        else:
            ign_raw, rank_raw, days_raw, deposited_raw = (
                parts[0],
                parts[1],
                parts[2],
                parts[3],
            )

        try:
            rank = parse_rank(rank_raw)
            days = parse_days(days_raw, reference_time=reference_time)
            deposited = parse_money_amount(deposited_raw)
        except ValueError:
            continue

        if not ign_raw:
            continue

        members.append(
            Member(
                ign=ign_raw,
                rank=rank,
                days=days,
                total_deposited=deposited,
            )
        )

    return members


def parse_roster_input(
    raw: str,
    *,
    reference_time: datetime | None = None,
) -> list[Member]:
    """Parse either UCP HTML or plain-text table rows into `Member` records."""
    if not raw or not raw.strip():
        return []
    html_members = parse_clan_members(raw, reference_time=reference_time)
    if html_members:
        return html_members
    return parse_plain_text_members(raw, reference_time=reference_time)


def resolve_ucp_api_url(clan_url: str, api_url: str = "") -> str | None:
    """Resolve the JSON API URL for a UCP clan page.

    ``ucp.jade.mp`` is an Angular SPA whose frontend routes ``/api/...`` calls
    to ``https://ucp-api.jade.mp/api/...``. When ``api_url`` is not explicitly
    provided, ``https://ucp.jade.mp/clans/<id>`` automatically maps to
    ``https://ucp-api.jade.mp/api/clans/<id>``.
    """
    explicit = api_url.strip()
    if explicit:
        return explicit

    parsed = urlparse(clan_url.strip())
    if parsed.hostname and parsed.hostname.lower() == "ucp.jade.mp":
        match = _JADE_CLAN_PATH_RE.match(parsed.path)
        if match:
            clan_id = match.group(1)
            return f"https://ucp-api.jade.mp/api/clans/{clan_id}"
    return None


def _parse_json_days(
    raw_value: Any,
    *,
    reference_time: datetime | None = None,
) -> int:
    if isinstance(raw_value, bool):
        return 0
    if isinstance(raw_value, (int, float)):
        numeric = float(raw_value)
        # Heuristic: treat large numbers as Unix epoch timestamps (seconds or ms).
        if numeric > 1_000_000_000_000:
            numeric /= 1000.0
        if numeric > 1_000_000_000:
            ref = reference_time or datetime.now(timezone.utc)
            if ref.tzinfo is None:
                ref = ref.replace(tzinfo=timezone.utc)
            joined_dt = datetime.fromtimestamp(numeric, tz=timezone.utc)
            return max(0, int((ref - joined_dt).total_seconds() // 86400))
        return max(0, int(numeric))

    text = str(raw_value).strip()
    if not text:
        return 0

    # Try ISO-8601 timestamp (e.g. "2026-12-19T13:03:00Z" or with offset).
    iso_candidate = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        joined_dt = datetime.fromisoformat(iso_candidate)
        ref = reference_time or (
            datetime.now(timezone.utc) if joined_dt.tzinfo is not None else datetime.now()
        )
        if joined_dt.tzinfo is not None and ref.tzinfo is None:
            ref = ref.replace(tzinfo=timezone.utc)
        elif joined_dt.tzinfo is None and ref.tzinfo is not None:
            joined_dt = joined_dt.replace(tzinfo=timezone.utc)
        return max(0, int((ref - joined_dt).total_seconds() // 86400))
    except ValueError:
        pass

    return parse_days(text, title=text, reference_time=reference_time)


def _extract_json_member_list(payload: Any) -> list[Mapping[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, Mapping)]
    if not isinstance(payload, Mapping):
        return []

    for key in ("members", "roster", "players"):
        val = payload.get(key)
        if isinstance(val, list):
            return [item for item in val if isinstance(item, Mapping)]

    for container_key in ("clan", "data", "result"):
        nested = payload.get(container_key)
        if isinstance(nested, Mapping):
            extracted = _extract_json_member_list(nested)
            if extracted:
                return extracted

    return []


def _first_present(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def parse_clan_members_json(
    payload: Any,
    *,
    reference_time: datetime | None = None,
) -> list[Member]:
    """Parse clan member records from a JSON API response payload."""
    if isinstance(payload, Mapping):
        if payload.get("authenticated") is False:
            raise UCPSessionExpiredError(
                "UCP API indicated the session is not authenticated."
            )
        error_val = str(payload.get("error", "")).strip().lower()
        if error_val in {"unauthorized", "unauthenticated", "invalid_session", "session_expired"}:
            raise UCPSessionExpiredError(
                f"UCP API rejected the session ({payload.get('error')!r})."
            )

    raw_members = _extract_json_member_list(payload)
    if (
        isinstance(payload, Mapping)
        and payload.get("isMember") is False
        and raw_members
        and all(item.get("deposited") is None for item in raw_members)
    ):
        raise UCPSessionExpiredError(
            "UCP API returned public roster data (isMember=false) with deposit amounts hidden. "
            "Set a valid clan member UCP_SESSION_COOKIE in .env (or use UCP_SOURCE=fixture for offline testing)."
        )

    members: list[Member] = []
    for item in raw_members:
        ign_raw = _first_present(
            item,
            ("ign", "name", "username", "player", "player_name", "playerName", "nickname"),
        )
        if ign_raw is None:
            player_obj = item.get("player")
            if isinstance(player_obj, Mapping):
                ign_raw = _first_present(player_obj, ("name", "username", "ign"))
        if not ign_raw:
            continue
        ign = str(ign_raw).strip()
        if not ign:
            continue

        rank_raw = _first_present(
            item,
            ("rank", "clan_rank", "clanRank", "rank_id", "rankId"),
        )
        if rank_raw is None:
            continue
        rank = (
            int(rank_raw)
            if isinstance(rank_raw, int) and not isinstance(rank_raw, bool)
            else parse_rank(str(rank_raw))
        )

        days_raw = _first_present(
            item,
            ("days", "clan_days", "clanDays", "joined_at", "joinedAt", "joined", "join_date", "joinDate"),
        )
        days = (
            _parse_json_days(days_raw, reference_time=reference_time)
            if days_raw is not None
            else 0
        )

        deposited_raw = _first_present(
            item,
            (
                "total_deposited",
                "totalDeposited",
                "deposited_money",
                "depositedMoney",
                "deposited",
                "money",
                "cash",
                "donated",
            ),
        )
        if isinstance(deposited_raw, Mapping):
            deposited_raw = _first_present(
                deposited_raw, ("money", "dollars", "cash", "amount", "value", "total")
            )
        if deposited_raw is None:
            total_deposited = 0
        elif isinstance(deposited_raw, int) and not isinstance(deposited_raw, bool):
            total_deposited = max(0, deposited_raw)
        elif isinstance(deposited_raw, float):
            total_deposited = max(0, int(deposited_raw))
        else:
            total_deposited = parse_money_amount(str(deposited_raw))

        members.append(
            Member(
                ign=ign,
                rank=rank,
                days=days,
                total_deposited=total_deposited,
            )
        )

    return members


def _looks_like_login_page(response: httpx.Response) -> bool:
    url_path = urlparse(str(response.url)).path.lower()
    if any(token in url_path for token in ("/login", "/signin", "/auth")):
        return True
    body_lower = response.text.lower()
    return any(marker in body_lower for marker in _LOGIN_HTML_MARKERS)


class UCPClient:
    """Async HTTP client for fetching live clan rosters from jade.mp UCP.

    Features:
    - Sends session cookie from configuration without logging secret values.
    - Supports both JSON API endpoints (for the jade.mp Angular SPA) and
      server-rendered HTML pages.
    - 5-minute in-memory TTL cache (configurable via ``cache_ttl_seconds``).
    - Raises ``UCPSessionExpiredError`` on 401/403 or login redirects so callers
      can alert staff cleanly instead of crashing.
    """

    def __init__(
        self,
        clan_url: str,
        *,
        session_cookie: str = "",
        api_url: str = "",
        cache_ttl_seconds: float = DEFAULT_CACHE_TTL_SECONDS,
        timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.clan_url = clan_url.strip()
        self.api_url = resolve_ucp_api_url(self.clan_url, api_url)
        self._session_cookie = session_cookie.strip()
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self.timeout_seconds = float(timeout_seconds)
        self._transport = transport
        self._clock = clock or time.monotonic

        self._cached_members: list[Member] | None = None
        self._cached_at: float | None = None

    def clear_cache(self) -> None:
        """Invalidate any cached roster."""
        self._cached_members = None
        self._cached_at = None

    def _get_cached_members(self) -> list[Member] | None:
        if self._cached_members is None or self._cached_at is None:
            return None
        if self.cache_ttl_seconds <= 0:
            return None
        if (self._clock() - self._cached_at) < self.cache_ttl_seconds:
            return list(self._cached_members)
        return None

    def _build_headers(self, *, prefer_json: bool) -> dict[str, str]:
        headers = {
            "User-Agent": "RequiemClanBot/1.0 (+https://ucp.jade.mp)",
            "Accept": (
                "application/json, text/plain, */*"
                if prefer_json
                else "text/html, application/xhtml+xml, application/json;q=0.9, */*;q=0.8"
            ),
        }
        if self._session_cookie:
            headers["Cookie"] = self._session_cookie
        return headers

    async def _request_and_parse(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        prefer_json: bool,
        reference_time: datetime | None,
    ) -> list[Member]:
        try:
            response = await client.get(
                url,
                headers=self._build_headers(prefer_json=prefer_json),
            )
        except httpx.TimeoutException as exc:
            raise UCPFetchError(f"Timed out connecting to UCP ({url}).") from exc
        except httpx.HTTPError as exc:
            raise UCPFetchError(f"Network error while fetching UCP ({url}): {exc}") from exc

        if response.status_code in (401, 403):
            raise UCPSessionExpiredError(
                f"UCP returned HTTP {response.status_code} for {url}. "
                "The UCP session cookie is missing or expired."
            )

        if response.status_code >= 400:
            raise UCPFetchError(
                f"UCP returned HTTP {response.status_code} for {url}."
            )

        content_type = response.headers.get("content-type", "").lower()
        if "application/json" in content_type or response.text.lstrip().startswith(("{", "[")):
            try:
                payload = response.json()
            except ValueError as exc:
                raise UCPFetchError(
                    f"UCP returned invalid JSON from {url}."
                ) from exc
            return parse_clan_members_json(payload, reference_time=reference_time)

        members = parse_clan_members(response.text, reference_time=reference_time)
        if members:
            return members

        if _looks_like_login_page(response):
            raise UCPSessionExpiredError(
                "UCP redirected to a login page. The UCP session cookie has expired."
            )

        return []

    async def fetch_members(
        self,
        *,
        force_refresh: bool = False,
        reference_time: datetime | None = None,
    ) -> list[Member]:
        """Fetch live clan members from UCP, using the 5-minute in-memory cache."""
        if not force_refresh:
            cached = self._get_cached_members()
            if cached is not None:
                return cached

        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=self.timeout_seconds,
            transport=self._transport,
        ) as client:
            api_error: UCPScraperError | None = None

            if self.api_url:
                try:
                    members = await self._request_and_parse(
                        client,
                        self.api_url,
                        prefer_json=True,
                        reference_time=reference_time,
                    )
                    if members:
                        self._cached_members = list(members)
                        self._cached_at = self._clock()
                        return members
                except UCPSessionExpiredError:
                    raise
                except UCPScraperError as exc:
                    api_error = exc

            members = await self._request_and_parse(
                client,
                self.clan_url,
                prefer_json=False,
                reference_time=reference_time,
            )
            if members:
                self._cached_members = list(members)
                self._cached_at = self._clock()
                return members

            if api_error is not None:
                raise api_error

            raise UCPFetchError(
                "UCP responded without a parseable clan member list. "
                "Because ucp.jade.mp is an Angular SPA, verify UCP_API_URL and "
                "UCP_SESSION_COOKIE in .env, or use /import-text as a fallback."
            )


def format_members_table(members: Sequence[Member]) -> str:
    """Format parsed clan members as a human-readable aligned table."""
    lines = [
        f"Total: {len(members)} members",
        "",
        f"{'#':>3}  {'IGN':<22}  {'Rank':>4}  {'Days':>4}  {'Deposited':>14}",
        "-" * 55,
    ]
    for idx, member in enumerate(members, start=1):
        deposited_str = f"${member.total_deposited:,}"
        lines.append(
            f"{idx:3d}  {member.ign:<22}  {member.rank:4d}  {member.days:4d}  {deposited_str:>14}"
        )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point to parse and display clan members from a local HTML file."""
    parser = argparse.ArgumentParser(
        prog="python -m src.scraper",
        description="Parse a saved jade.mp UCP clan HTML file and print member data.",
    )
    parser.add_argument(
        "html_file",
        nargs="?",
        default="tests/fixtures/sample_ucp.html",
        help="Path to the saved UCP HTML file (default: tests/fixtures/sample_ucp.html).",
    )
    args = parser.parse_args(argv)

    html_path = Path(args.html_file)
    if not html_path.is_file():
        print(f"Error: file not found: {html_path}", file=sys.stderr)
        return 1

    html = html_path.read_text(encoding="utf-8")
    members = parse_clan_members(html)
    print(format_members_table(members))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
