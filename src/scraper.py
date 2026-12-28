"""HTML parser for SA-MP jade.mp UCP clan member pages."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import re
import sys

from bs4 import BeautifulSoup, Tag


@dataclass(frozen=True)
class Member:
    """Structured representation of a clan member from the UCP roster."""

    ign: str
    rank: int
    days: int
    total_deposited: int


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
