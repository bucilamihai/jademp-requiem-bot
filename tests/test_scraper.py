"""Unit tests for the jade.mp UCP clan HTML parser."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import Path

import pytest

from src.scraper import (
    Member,
    main,
    parse_clan_members,
    parse_days,
    parse_money_amount,
    parse_rank,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "sample_ucp.html"
# Fixture was captured on 28 Dec 2026 around 00:11 (see "27 Dec 2026, 23:53" -> "18 minutes ago").
FIXTURE_REFERENCE_TIME = datetime(2026, 12, 28, 0, 11)


class TestParseMoneyAmount:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("$57,567,278", 57_567_278),
            ("$57.567.278", 57_567_278),
            ("$57 567 278", 57_567_278),
            ("2,000,000", 2_000_000),
            ("2.000.000", 2_000_000),
            ("500.000", 500_000),
            ("$57,567,278 · 86,291", 57_567_278),
            ("$2.000.000 · 84", 2_000_000),
            ("$0", 0),
            ("0", 0),
            ("–", 0),
            ("-", 0),
            ("—", 0),
            ("", 0),
        ],
    )
    def test_valid_formats(self, raw: str, expected: int) -> None:
        assert parse_money_amount(raw) == expected

    def test_invalid_money_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_money_amount("invalid_amount")


class TestParseRank:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("[7] Sovereign 7", 7),
            ("[6] Archon 6", 6),
            ("[1] Initiate", 1),
            ("Rank 3", 3),
            ("2", 2),
        ],
    )
    def test_valid_ranks(self, raw: str, expected: int) -> None:
        assert parse_rank(raw) == expected

    def test_invalid_rank_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_rank("Leader")


class TestParseDays:
    def test_parses_exact_tooltip_timestamp(self) -> None:
        assert (
            parse_days(
                "last week",
                title="19 Dec 2026, 13:03",
                reference_time=FIXTURE_REFERENCE_TIME,
            )
            == 8
        )
        assert (
            parse_days(
                "6 hours ago",
                title="27 Dec 2026, 17:42",
                reference_time=FIXTURE_REFERENCE_TIME,
            )
            == 0
        )

    def test_future_timestamp_clamps_to_zero(self) -> None:
        assert (
            parse_days(
                "just now",
                title="29 Dec 2026, 10:00",
                reference_time=FIXTURE_REFERENCE_TIME,
            )
            == 0
        )

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("14", 14),
            ("14 days", 14),
            ("6 days ago", 6),
            ("1 day ago", 1),
            ("yesterday", 1),
            ("last week", 7),
            ("2 weeks ago", 14),
            ("last month", 30),
            ("3 months ago", 90),
            ("last year", 365),
            ("6 hours ago", 0),
            ("18 minutes ago", 0),
            ("today", 0),
            ("–", 0),
        ],
    )
    def test_fallback_relative_and_numeric_text(self, raw: str, expected: int) -> None:
        assert parse_days(raw) == expected

    def test_invalid_days_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_days("sometime ago")


@pytest.fixture(scope="module")
def fixture_members() -> list[Member]:
    html = FIXTURE_PATH.read_text(encoding="utf-8")
    return parse_clan_members(html, reference_time=FIXTURE_REFERENCE_TIME)


class TestParseClanMembersFixture:
    def test_member_count_and_rank_distribution(
        self, fixture_members: list[Member]
    ) -> None:
        assert len(fixture_members) == 68
        counts = Counter(member.rank for member in fixture_members)
        assert counts == {7: 1, 6: 4, 3: 3, 2: 8, 1: 52}

    def test_specific_members_parsed_accurately(
        self, fixture_members: list[Member]
    ) -> None:
        by_ign = {member.ign: member for member in fixture_members}

        # Rank 7 with both dollars and coins ("$57,567,278 · 86,291")
        assert by_ign["IAmHelyx"] == Member(
            ign="IAmHelyx",
            rank=7,
            days=8,
            total_deposited=57_567_278,
        )
        # Rank 6 money only
        assert by_ign["Casmol3"] == Member(
            ign="Casmol3",
            rank=6,
            days=7,
            total_deposited=32_195_069,
        )
        # Rank 6 with coins ignored
        assert by_ign["LeCata"] == Member(
            ign="LeCata",
            rank=6,
            days=7,
            total_deposited=61_100_000,
        )
        # Joined hours ago (0 whole days)
        assert by_ign["aespa"] == Member(
            ign="aespa",
            rank=2,
            days=0,
            total_deposited=5_000_000,
        )
        # Dash deposit -> 0
        assert by_ign["AlessioAlbanezu"] == Member(
            ign="AlessioAlbanezu",
            rank=1,
            days=0,
            total_deposited=0,
        )
        # Joined 22 Dec 2026, 09:50 -> 5 whole days before 28 Dec 2026, 00:11
        assert by_ign["Woody"] == Member(
            ign="Woody",
            rank=1,
            days=5,
            total_deposited=2_000_000,
        )
        # Special characters in IGN preserved
        assert "tokyo." in by_ign
        assert "Alex.K" in by_ign
        assert "Moldoveanu_Joaca" in by_ign


class TestParseClanMembersEdgeCases:
    def test_simplified_table_with_dot_and_comma_formatting(self) -> None:
        html = """
        <table>
          <thead>
            <tr>
              <th>Player</th>
              <th>Rank</th>
              <th>Days</th>
              <th>Deposited</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td><a href="/profile/Alpha">Alpha</a></td>
              <td>[4] Harbinger</td>
              <td>21</td>
              <td>$12.500.000</td>
            </tr>
            <tr>
              <td>Beta_Player</td>
              <td>2</td>
              <td>10 days</td>
              <td>3,250,000</td>
            </tr>
            <tr>
              <td>Gamma</td>
              <td>1</td>
              <td>yesterday</td>
              <td><span><fa-icon data-icon="coins"></fa-icon>4,500</span></td>
            </tr>
          </tbody>
        </table>
        """
        members = parse_clan_members(html)
        assert members == [
            Member(ign="Alpha", rank=4, days=21, total_deposited=12_500_000),
            Member(ign="Beta_Player", rank=2, days=10, total_deposited=3_250_000),
            Member(ign="Gamma", rank=1, days=1, total_deposited=0),
        ]

    def test_empty_or_tableless_html_returns_empty_list(self) -> None:
        assert parse_clan_members("") == []
        assert parse_clan_members("<html><body><p>No clan data</p></body></html>") == []


class TestScraperCli:
    def test_cli_prints_parsed_members(self, capsys: pytest.CaptureFixture[str]) -> None:
        exit_code = main([str(FIXTURE_PATH)])
        captured = capsys.readouterr()
        assert exit_code == 0
        assert "Total: 68 members" in captured.out
        assert "IAmHelyx" in captured.out
        assert "$57,567,278" in captured.out

    def test_cli_missing_file_returns_error(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        exit_code = main(["nonexistent_ucp_file.html"])
        captured = capsys.readouterr()
        assert exit_code == 1
        assert "file not found" in captured.err
