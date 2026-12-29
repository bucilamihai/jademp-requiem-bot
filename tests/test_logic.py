"""Comprehensive unit tests for Phase 2: SQLite database, snapshot deltas, IGN matching, and rank-ups."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys

import pytest

from src.database import ClanDatabase, MemberOverride, RankRule
from src.logic import (
    DiscordUserRecord,
    calculate_snapshot_delta,
    evaluate_member_rankup,
    find_eligible_rankups,
    match_members_to_discord,
    normalize_ign,
)
from src.scraper import Member, parse_clan_members

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "sample_ucp.html"
FIXTURE_REFERENCE_TIME = datetime(2026, 12, 28, 0, 11)


class TestModuleSeparation:
    def test_database_and_logic_do_not_import_discord(self) -> None:
        # Ensure strict separation of concerns (no discord imports in DB/logic layers).
        db_source = Path("src/database.py").read_text(encoding="utf-8")
        logic_source = Path("src/logic.py").read_text(encoding="utf-8")
        assert "import discord" not in db_source
        assert "from discord" not in db_source
        assert "import discord" not in logic_source
        assert "from discord" not in logic_source
        assert "src.database" in sys.modules
        assert "src.logic" in sys.modules


class TestClanDatabase:
    def test_snapshot_crud_and_cascade_delete(self, tmp_path: Path) -> None:
        db_file = tmp_path / "nested" / "clan.db"
        db = ClanDatabase(db_file)
        assert db_file.exists()

        start_members = [
            Member(ign="IAmHelyx", rank=7, days=8, total_deposited=50_000_000),
            Member(ign="Woody", rank=1, days=5, total_deposited=2_000_000),
        ]
        end_members = [
            Member(ign="IAmHelyx", rank=7, days=15, total_deposited=57_567_278),
            Member(ign="Woody", rank=2, days=12, total_deposited=5_000_000),
            Member(ign="aespa", rank=1, days=2, total_deposited=1_000_000),
        ]

        snap1 = db.create_snapshot(
            "start",
            start_members,
            created_at=datetime(2026, 12, 21, 0, 0, tzinfo=timezone.utc),
            note="week 51 start",
        )
        snap2 = db.create_snapshot(
            "end",
            end_members,
            created_at=datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc),
            note="week 51 end",
        )
        snap3 = db.create_snapshot(
            "manual",
            end_members[:1],
            created_at=datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc),
        )

        assert snap1.member_count == 2
        assert snap2.member_count == 3
        assert snap3.member_count == 1

        assert db.get_snapshot(snap1.id) == snap1
        assert db.get_snapshot(9999) is None
        assert db.get_snapshot_members(snap1.id) == start_members
        assert db.get_snapshot_members(snap2.id) == end_members

        # Latest queries
        assert db.get_latest_snapshot() == snap3
        assert db.get_latest_snapshot("start") == snap1
        assert db.get_latest_snapshot("end") == snap2
        assert db.get_latest_snapshot("manual") == snap3

        # Listing newest first
        all_snaps = db.list_snapshots(limit=10)
        assert [s.id for s in all_snaps] == [snap3.id, snap2.id, snap1.id]
        assert db.list_snapshots(limit=0) == []

        # Delete cascades to snapshot_members
        assert db.delete_snapshot(snap2.id) is True
        assert db.delete_snapshot(snap2.id) is False
        assert db.get_snapshot(snap2.id) is None
        assert db.get_snapshot_members(snap2.id) == []

    def test_resolve_snapshot_by_code_and_legacy_db_migration(self, tmp_path: Path) -> None:
        import sqlite3

        legacy_db = tmp_path / "legacy.db"
        conn = sqlite3.connect(legacy_db)
        conn.executescript(
            """
            CREATE TABLE snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                period_type TEXT NOT NULL,
                created_at TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT ''
            );
            INSERT INTO snapshots (period_type, created_at, note)
            VALUES ('start', '2026-12-28T10:00:00+00:00', 'legacy row');
            """
        )
        conn.commit()
        conn.close()

        db = ClanDatabase(legacy_db)
        migrated = db.resolve_snapshot("RPT-0001")
        assert migrated is not None
        assert migrated.id == 1
        assert migrated.report_code == "RPT-0001"
        assert len(migrated.web_token) >= 10
        assert db.resolve_snapshot("rpt-0001") == migrated
        assert db.resolve_snapshot("#1") == migrated
        assert db.resolve_snapshot("1") == migrated
        assert db.get_snapshot_by_token(migrated.web_token) == migrated
        assert db.resolve_snapshot("RPT-9999") is None

    def test_invalid_period_type_raises(self) -> None:
        with ClanDatabase(":memory:") as db:
            with pytest.raises(ValueError, match="Invalid period_type"):
                db.create_snapshot("weekly", [])
            with pytest.raises(ValueError, match="Invalid period_type"):
                db.list_snapshots(period_type="invalid")

    def test_duplicate_ign_in_snapshot_deduplicates_case_insensitively(self) -> None:
        with ClanDatabase(":memory:") as db:
            snap = db.create_snapshot(
                "manual",
                [
                    Member(ign="Woody", rank=1, days=5, total_deposited=1_000_000),
                    Member(ign="woody", rank=1, days=5, total_deposited=2_000_000),
                ],
            )
            assert snap.member_count == 1
            members = db.get_snapshot_members(snap.id)
            assert len(members) == 1
            assert members[0].total_deposited == 2_000_000

    def test_member_overrides_upsert_preserves_unspecified_fields(self) -> None:
        with ClanDatabase(":memory:") as db:
            created = db.upsert_member_override("RequiemBot", ignored_in_reports=True)
            assert created.ign == "RequiemBot"
            assert created.discord_id is None
            assert created.ignored_in_reports is True

            # Case-insensitive update of discord_id preserves ignored_in_reports=True
            updated = db.upsert_member_override("requiembot", discord_id=111222333)
            assert updated.discord_id == 111222333
            assert updated.ignored_in_reports is True

            fetched = db.get_member_override("REQUIEMBOT")
            assert fetched == updated

            # Explicitly clear discord_id to None while keeping ignored_in_reports
            cleared = db.upsert_member_override("RequiemBot", discord_id=None)
            assert cleared.discord_id is None
            assert cleared.ignored_in_reports is True

            assert len(db.list_member_overrides()) == 1
            assert db.delete_member_override("requiembot") is True
            assert db.delete_member_override("requiembot") is False
            assert db.get_member_override("RequiemBot") is None

    def test_member_overrides_empty_ign_raises(self) -> None:
        with ClanDatabase(":memory:") as db:
            with pytest.raises(ValueError):
                db.upsert_member_override("   ", discord_id=123)

    def test_rank_rules_crud_and_validation(self) -> None:
        with ClanDatabase(":memory:") as db:
            r3 = db.set_rank_rule(3, min_days=14, min_deposited=5_000_000)
            r2 = db.set_rank_rule(2, min_days=7, min_deposited=2_000_000)
            assert db.list_rank_rules() == [r2, r3]

            # Update existing rule
            r2_updated = db.set_rank_rule(2, min_days=10, min_deposited=3_000_000)
            assert db.get_rank_rule(2) == r2_updated
            assert db.get_rank_rule(5) is None

            assert db.delete_rank_rule(3) is True
            assert db.delete_rank_rule(3) is False
            assert db.list_rank_rules() == [r2_updated]

            with pytest.raises(ValueError):
                db.set_rank_rule(1, min_days=0, min_deposited=0)
            with pytest.raises(ValueError):
                db.set_rank_rule(2, min_days=-1, min_deposited=0)
            with pytest.raises(ValueError):
                db.set_rank_rule(2, min_days=7, min_deposited=-100)


class TestNormalizeIgn:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("IAmHelyx", "iamhelyx"),
            ("[REQ] IAmHelyx", "iamhelyx"),
            ("[Requiem] Casmol3", "casmol3"),
            ("(REQ) Woody", "woody"),
            ("{RQM} LeCata", "lecata"),
            ("<REQ> aespa", "aespa"),
            ("Woody [REQ]", "woody"),
            ("Woody (Requiem)", "woody"),
            ("REQ.Woody", "woody"),
            ("REQ_Woody", "woody"),
            ("REQ-Woody", "woody"),
            ("REQ|Woody", "woody"),
            ("Requiem | Woody", "woody"),
            ("Woody | REQ", "woody"),
            ("[REQ] [Leader] IAmHelyx", "iamhelyx"),
            ("tokyo.", "tokyo."),
            ("Alex.K", "alex.k"),
            ("Moldoveanu_Joaca", "moldoveanu_joaca"),
            ("   ", ""),
        ],
    )
    def test_normalization_cases(self, raw: str, expected: str) -> None:
        assert normalize_ign(raw) == expected


class TestCalculateSnapshotDelta:
    def test_delta_with_existing_new_left_and_ignored_members(self) -> None:
        start_members = [
            Member(ign="IAmHelyx", rank=7, days=8, total_deposited=50_000_000),
            Member(ign="Woody", rank=1, days=5, total_deposited=2_000_000),
            Member(ign="Casmol3", rank=6, days=7, total_deposited=30_000_000),
            Member(ign="LeftPlayer", rank=1, days=3, total_deposited=500_000),
            Member(ign="ClanBot", rank=6, days=99, total_deposited=100_000_000),
        ]
        end_members = [
            Member(ign="IAmHelyx", rank=7, days=15, total_deposited=57_500_000),
            Member(ign="Woody", rank=2, days=12, total_deposited=5_000_000),
            Member(ign="Casmol3", rank=6, days=14, total_deposited=30_000_000),
            Member(ign="aespa", rank=1, days=2, total_deposited=4_000_000),
            Member(ign="ClanBot", rank=6, days=106, total_deposited=150_000_000),
        ]
        overrides = [
            MemberOverride(
                ign="ClanBot",
                discord_id=None,
                ignored_in_reports=True,
                updated_at="2026-12-28T00:00:00+00:00",
            ),
            MemberOverride(
                ign="woody",
                discord_id=424242,
                ignored_in_reports=False,
                updated_at="2026-12-28T00:00:00+00:00",
            ),
        ]

        report = calculate_snapshot_delta(start_members, end_members, overrides)

        # ClanBot is skipped from entries
        assert report.ignored_igns == ["ClanBot"]
        assert [e.ign for e in report.entries] == [
            "IAmHelyx",  # +7,500,000
            "aespa",     # +4,000,000 (NEW)
            "Woody",     # +3,000,000 (rank 1 -> 2)
            "Casmol3",   # +0
        ]

        by_ign = {e.ign: e for e in report.entries}

        assert by_ign["IAmHelyx"].delta_deposited == 7_500_000
        assert by_ign["IAmHelyx"].is_new is False
        assert by_ign["IAmHelyx"].rank_changed is False

        assert by_ign["aespa"].is_new is True
        assert by_ign["aespa"].start_deposited is None
        assert by_ign["aespa"].previous_rank is None
        assert by_ign["aespa"].delta_deposited == 4_000_000

        assert by_ign["Woody"].delta_deposited == 3_000_000
        assert by_ign["Woody"].previous_rank == 1
        assert by_ign["Woody"].rank == 2
        assert by_ign["Woody"].rank_changed is True
        assert by_ign["Woody"].discord_id == 424242

        assert by_ign["Casmol3"].delta_deposited == 0

        # Left members excludes ignored accounts
        assert report.left_members == [
            Member(ign="LeftPlayer", rank=1, days=3, total_deposited=500_000)
        ]
        assert report.total_delta_deposited == 14_500_000

    def test_negative_delta_is_preserved_transparently(self) -> None:
        start = [Member(ign="ResetUser", rank=2, days=10, total_deposited=5_000_000)]
        end = [Member(ign="ResetUser", rank=2, days=17, total_deposited=1_000_000)]
        report = calculate_snapshot_delta(start, end)
        assert report.entries[0].delta_deposited == -4_000_000
        assert report.total_delta_deposited == -4_000_000

    def test_ignored_member_who_left_is_not_in_left_members(self) -> None:
        start = [Member(ign="AltAccount", rank=1, days=1, total_deposited=0)]
        end: list[Member] = []
        overrides = [
            MemberOverride(
                ign="AltAccount",
                discord_id=None,
                ignored_in_reports=True,
                updated_at="2026-12-28T00:00:00+00:00",
            )
        ]
        report = calculate_snapshot_delta(start, end, overrides)
        assert report.left_members == []
        assert report.ignored_igns == ["AltAccount"]


class TestMatchMembersToDiscord:
    def test_override_normalized_relaxed_ambiguous_and_ignored(self) -> None:
        clan_members = [
            Member(ign="IAmHelyx", rank=7, days=8, total_deposited=57_567_278),
            Member(ign="Moldoveanu_Joaca", rank=1, days=4, total_deposited=1_000_000),
            Member(ign="tokyo.", rank=2, days=6, total_deposited=3_000_000),
            Member(ign="SpecialCase", rank=1, days=2, total_deposited=0),
            Member(ign="Ambiguous_One", rank=1, days=1, total_deposited=0),
            Member(ign="NoDiscord", rank=1, days=1, total_deposited=0),
            Member(ign="ClanBot", rank=6, days=99, total_deposited=0),
        ]
        discord_users = [
            DiscordUserRecord(discord_id=1, username="helyx_user", display_name="[REQ] IAmHelyx"),
            DiscordUserRecord(discord_id=2, username="moldo", display_name="REQ | Moldoveanu Joaca"),
            DiscordUserRecord(discord_id=3, username="tokyo_samp", display_name="tokyo"),
            DiscordUserRecord(discord_id=4, username="completely_different", display_name="Mihai"),
            DiscordUserRecord(discord_id=5, username="ambig1", display_name="Ambiguous One"),
            DiscordUserRecord(discord_id=6, username="ambig2", display_name="Ambiguous.One"),
            DiscordUserRecord(discord_id=7, username="outsider", display_name="RandomGuest"),
        ]
        overrides = [
            MemberOverride(
                ign="SpecialCase",
                discord_id=4,
                ignored_in_reports=False,
                updated_at="2026-12-28T00:00:00+00:00",
            ),
            MemberOverride(
                ign="ClanBot",
                discord_id=None,
                ignored_in_reports=True,
                updated_at="2026-12-28T00:00:00+00:00",
            ),
        ]

        summary = match_members_to_discord(clan_members, discord_users, overrides)

        matched_by_ign = {m.member.ign: m for m in summary.matched}
        assert matched_by_ign["IAmHelyx"].discord_id == 1
        assert matched_by_ign["IAmHelyx"].matched_via == "normalized"

        assert matched_by_ign["Moldoveanu_Joaca"].discord_id == 2
        assert matched_by_ign["Moldoveanu_Joaca"].matched_via == "relaxed"

        assert matched_by_ign["tokyo."].discord_id == 3
        assert matched_by_ign["tokyo."].matched_via == "relaxed"

        assert matched_by_ign["SpecialCase"].discord_id == 4
        assert matched_by_ign["SpecialCase"].matched_via == "override"
        assert matched_by_ign["SpecialCase"].discord_display_name == "Mihai"

        # Ambiguous relaxed collision (users 5 and 6) is NOT guessed
        unmatched_igns = [m.ign for m in summary.unmatched_clan_members]
        assert unmatched_igns == ["Ambiguous_One", "NoDiscord"]

        assert [m.ign for m in summary.ignored_members] == ["ClanBot"]
        assert [u.discord_id for u in summary.unmatched_discord_users] == [5, 6, 7]

    def test_matches_via_discord_username_or_global_name(self) -> None:
        clan_members = [
            Member(ign="Alex.K", rank=1, days=3, total_deposited=1_000_000),
            Member(ign="Casmol3", rank=6, days=7, total_deposited=32_195_069),
        ]
        discord_users = [
            DiscordUserRecord(
                discord_id=10,
                username="alex.k",
                display_name="SomeOtherNick",
                global_name="Alexandru",
            ),
            DiscordUserRecord(
                discord_id=11,
                username="random99",
                display_name="AFK",
                global_name="[REQ] Casmol3",
            ),
        ]
        summary = match_members_to_discord(clan_members, discord_users)
        matched = {m.member.ign: m.discord_id for m in summary.matched}
        assert matched == {"Alex.K": 10, "Casmol3": 11}


class TestRankUpEligibility:
    def test_boundary_conditions_and_sorting(self) -> None:
        rules = [
            RankRule(target_rank=2, min_days=7, min_deposited=2_000_000),
            RankRule(target_rank=3, min_days=14, min_deposited=5_000_000),
            RankRule(target_rank=4, min_days=30, min_deposited=10_000_000),
        ]
        members = [
            # Exactly meets Rank 2 thresholds -> eligible
            Member(ign="ExactRank2", rank=1, days=7, total_deposited=2_000_000),
            # Short by 1 day -> NOT eligible
            Member(ign="ShortDay", rank=1, days=6, total_deposited=10_000_000),
            # Short by $1 -> NOT eligible
            Member(ign="ShortMoney", rank=1, days=20, total_deposited=1_999_999),
            # Exceeds Rank 3 thresholds -> eligible (sorted above Rank 2)
            Member(ign="ReadyRank3", rank=2, days=20, total_deposited=8_000_000),
            # Already Rank 6 -> no rule for Rank 7 -> not eligible
            Member(ign="Archon", rank=6, days=100, total_deposited=100_000_000),
            # Ignored account meeting Rank 2 -> excluded by default
            Member(ign="BotAccount", rank=1, days=50, total_deposited=50_000_000),
        ]
        overrides = [
            MemberOverride(
                ign="BotAccount",
                discord_id=None,
                ignored_in_reports=True,
                updated_at="2026-12-28T00:00:00+00:00",
            ),
            MemberOverride(
                ign="ReadyRank3",
                discord_id=999,
                ignored_in_reports=False,
                updated_at="2026-12-28T00:00:00+00:00",
            ),
        ]

        candidates = find_eligible_rankups(members, rules, overrides)
        assert [c.member.ign for c in candidates] == ["ReadyRank3", "ExactRank2"]

        first = candidates[0]
        assert first.current_rank == 2
        assert first.target_rank == 3
        assert first.days_surplus == 6
        assert first.deposited_surplus == 3_000_000
        assert first.discord_id == 999

        second = candidates[1]
        assert second.days_surplus == 0
        assert second.deposited_surplus == 0

        # include_ignored=True brings BotAccount in
        with_ignored = find_eligible_rankups(
            members, rules, overrides, include_ignored=True
        )
        assert "BotAccount" in [c.member.ign for c in with_ignored]

    def test_evaluate_member_rankup_progress(self) -> None:
        rules = [RankRule(target_rank=2, min_days=7, min_deposited=2_000_000)]

        short = evaluate_member_rankup(
            Member(ign="Woody", rank=1, days=5, total_deposited=1_250_000),
            rules,
        )
        assert short.target_rank == 2
        assert short.eligible is False
        assert short.missing_days == 2
        assert short.missing_deposited == 750_000

        no_rule = evaluate_member_rankup(
            Member(ign="IAmHelyx", rank=7, days=8, total_deposited=57_567_278),
            rules,
        )
        assert no_rule.target_rank is None
        assert no_rule.eligible is False


class TestFixtureEndToEndIntegration:
    def test_real_requiem_fixture_pipeline(self, tmp_path: Path) -> None:
        html = FIXTURE_PATH.read_text(encoding="utf-8")
        members = parse_clan_members(html, reference_time=FIXTURE_REFERENCE_TIME)
        assert len(members) == 68

        db = ClanDatabase(tmp_path / "requiem.db")
        db.set_rank_rule(target_rank=2, min_days=5, min_deposited=2_000_000)
        db.set_rank_rule(target_rank=3, min_days=7, min_deposited=5_000_000)
        db.upsert_member_override("IAmHelyx", ignored_in_reports=True)

        snap_start = db.create_snapshot("start", members)
        # Simulate one week passing for Woody (+$3M) and a new recruit joining
        updated_members = [
            Member(
                ign=m.ign,
                rank=m.rank,
                days=m.days + 7,
                total_deposited=m.total_deposited + (3_000_000 if m.ign == "Woody" else 0),
            )
            for m in members
        ] + [Member(ign="NewRecruit", rank=1, days=1, total_deposited=1_500_000)]
        snap_end = db.create_snapshot("end", updated_members)

        report = calculate_snapshot_delta(
            db.get_snapshot_members(snap_start.id),
            db.get_snapshot_members(snap_end.id),
            db.list_member_overrides(),
        )
        assert report.ignored_igns == ["IAmHelyx"]
        assert report.entries[0].ign == "Woody"
        assert report.entries[0].delta_deposited == 3_000_000
        assert report.entries[1].ign == "NewRecruit"
        assert report.entries[1].is_new is True
        assert report.total_delta_deposited == 4_500_000

        eligible = find_eligible_rankups(
            db.get_snapshot_members(snap_start.id),
            db.list_rank_rules(),
            db.list_member_overrides(),
        )
        # Woody has rank=1, days=5, total_deposited=2_000_000 -> eligible for Rank 2
        assert any(c.member.ign == "Woody" and c.target_rank == 2 for c in eligible)
        # IAmHelyx is ignored and rank 7
        assert all(c.member.ign != "IAmHelyx" for c in eligible)
