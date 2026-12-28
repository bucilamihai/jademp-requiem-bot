"""Unit tests for Phase 3: config loading, staff guards, and Discord slash commands."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
from discord import app_commands
import pytest

from src.cogs.clan import ClanCog, StaffAccessError, check_staff_access
from src.config import BotConfig, load_config
from src.database import ClanDatabase
from src.main import RequiemBot
from src.scraper import Member, parse_plain_text_members, parse_roster_input

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "sample_ucp.html"


def _make_config(tmp_path: Path, **overrides: object) -> BotConfig:
    defaults: dict[str, object] = {
        "discord_token": "test-token",
        "allowed_staff_channels": frozenset({1001, 1002}),
        "staff_role_names": frozenset({"Leader", "Co-leader"}),
        "staff_role_ids": frozenset({9001}),
        "database_path": tmp_path / "clan.db",
        "ucp_clan_url": "https://ucp.jade.mp/clans/48",
        "ucp_session_cookie": "",
        "ucp_fixture_path": FIXTURE_PATH,
        "ucp_source": "fixture",
        "guild_id": None,
    }
    defaults.update(overrides)
    return BotConfig(**defaults)  # type: ignore[arg-type]


@dataclass
class _FakeRole:
    id: int
    name: str


class _FakeResponse:
    def __init__(self) -> None:
        self._done = False
        self.messages: list[dict[str, object]] = []
        self.deferred = False

    def is_done(self) -> bool:
        return self._done

    async def defer(self, *, thinking: bool = False, ephemeral: bool = False) -> None:
        self.deferred = True
        self._done = True

    async def send_message(self, content: str | None = None, **kwargs: object) -> None:
        self._done = True
        self.messages.append({"content": content, **kwargs})


class _FakeFollowup:
    def __init__(self) -> None:
        self.messages: list[dict[str, object]] = []

    async def send(self, content: str | None = None, **kwargs: object) -> None:
        self.messages.append({"content": content, **kwargs})


def _make_interaction(
    bot: object,
    *,
    channel_id: int | None = 1001,
    roles: list[_FakeRole] | None = None,
    guild_members: list[object] | None = None,
) -> SimpleNamespace:
    user = SimpleNamespace(
        id=555,
        name="staff_user",
        display_name="StaffUser",
        roles=roles if roles is not None else [_FakeRole(id=1, name="Leader")],
    )
    guild = SimpleNamespace(members=guild_members or [])
    return SimpleNamespace(
        client=bot,
        channel_id=channel_id,
        user=user,
        guild=guild,
        response=_FakeResponse(),
        followup=_FakeFollowup(),
    )


class TestConfigLoader:
    def test_load_config_from_env(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        for key in (
            "DISCORD_TOKEN",
            "ALLOWED_STAFF_CHANNELS",
            "STAFF_ROLE_NAMES",
            "STAFF_ROLE_IDS",
            "DATABASE_PATH",
            "UCP_CLAN_URL",
            "UCP_SESSION_COOKIE",
            "UCP_FIXTURE_PATH",
            "DISCORD_GUILD_ID",
        ):
            monkeypatch.delenv(key, raising=False)

        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "DISCORD_TOKEN=real_secret_token",
                    "ALLOWED_STAFF_CHANNELS=111, 222",
                    "STAFF_ROLE_NAMES=Leader, Co-leader, Sovereign",
                    "STAFF_ROLE_IDS=999",
                    f"DATABASE_PATH={tmp_path / 'bot.db'}",
                    "DISCORD_GUILD_ID=123456",
                ]
            ),
            encoding="utf-8",
        )
        cfg = load_config(env_file=env_file, require_token=True)
        assert cfg.discord_token == "real_secret_token"
        assert cfg.allowed_staff_channels == frozenset({111, 222})
        assert cfg.staff_role_names == frozenset({"Leader", "Co-leader", "Sovereign"})
        assert cfg.staff_role_ids == frozenset({999})
        assert cfg.guild_id == 123456

    def test_placeholder_token_raises_when_required(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("DISCORD_TOKEN", "your_discord_bot_token_here")
        with pytest.raises(ValueError, match="DISCORD_TOKEN"):
            load_config(env_file=tmp_path / "missing.env", require_token=True)

        cfg = load_config(env_file=tmp_path / "missing.env", require_token=False)
        assert cfg.discord_token == "your_discord_bot_token_here"

    def test_invalid_channel_id_raises(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("DISCORD_TOKEN", "valid_token")
        monkeypatch.setenv("ALLOWED_STAFF_CHANNELS", "123,not_an_int")
        with pytest.raises(ValueError, match="ALLOWED_STAFF_CHANNELS"):
            load_config(env_file=tmp_path / "missing.env")


class TestPlainTextRosterParser:
    def test_parses_tab_and_pipe_formats(self) -> None:
        tab_text = (
            "Player\tRank\tLevel\tJoined\tDeposited\n"
            "IAmHelyx\t[7] Sovereign 7\t50\t8 days ago\t$57,567,278 · 86,291\n"
            "Woody\t[1] Initiate\t20\t5 days ago\t$2,000,000\n"
        )
        members = parse_plain_text_members(tab_text)
        assert members == [
            Member(ign="IAmHelyx", rank=7, days=8, total_deposited=57_567_278),
            Member(ign="Woody", rank=1, days=5, total_deposited=2_000_000),
        ]

        pipe_text = (
            "Player | Rank | Days | Deposited\n"
            "Alpha | 3 | 14 | $5.000.000\n"
            "Beta | 1 | 0 | –\n"
        )
        assert parse_roster_input(pipe_text) == [
            Member(ign="Alpha", rank=3, days=14, total_deposited=5_000_000),
            Member(ign="Beta", rank=1, days=0, total_deposited=0),
        ]


class TestStaffGuards:
    def test_check_staff_access_matrix(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)

        # Authorized by role name (case-insensitive) in allowed channel
        assert check_staff_access(1001, [], ["co-leader"], cfg) == (True, None)
        # Authorized by role ID in allowed channel
        assert check_staff_access(1002, [9001], ["Member"], cfg) == (True, None)

        # Blocked: wrong channel even with Leader role
        ok, reason = check_staff_access(9999, [9001], ["Leader"], cfg)
        assert ok is False
        assert "staff channel" in (reason or "").lower()

        # Blocked: missing staff role even in allowed channel
        ok, reason = check_staff_access(1001, [123], ["Member"], cfg)
        assert ok is False
        assert "staff roles" in (reason or "").lower()

        # Blocked: no staff channels configured (fail closed)
        empty_cfg = _make_config(tmp_path, allowed_staff_channels=frozenset())
        ok, reason = check_staff_access(1001, [9001], ["Leader"], empty_cfg)
        assert ok is False
        assert "ALLOWED_STAFF_CHANNELS" in (reason or "")

    def test_every_slash_command_enforces_staff_check(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        commands_list = cog.get_app_commands()
        command_names = {cmd.name for cmd in commands_list}
        assert {
            "makesnapshot",
            "snapshots",
            "raport",
            "sync-members",
            "rankups",
            "config-rank",
            "import-text",
            "member-override",
        }.issubset(command_names)

        for cmd in commands_list:
            assert cmd.checks, f"Command /{cmd.name} is missing staff_only() check!"
            # Verify unauthorized channel fails the command's check predicate
            bad_interaction = _make_interaction(bot, channel_id=99999)
            with pytest.raises(StaffAccessError):
                asyncio.run(cmd.checks[0](bad_interaction))

            # Verify unauthorized role fails the command's check predicate
            no_role_interaction = _make_interaction(
                bot, channel_id=1001, roles=[_FakeRole(id=1, name="Member")]
            )
            with pytest.raises(StaffAccessError):
                asyncio.run(cmd.checks[0](no_role_interaction))

            # Verify authorized staff succeeds
            good_interaction = _make_interaction(bot, channel_id=1001)
            assert asyncio.run(cmd.checks[0](good_interaction)) is True

        db.close()

    def test_cog_error_handler_replies_ephemerally_on_check_failure(
        self, tmp_path: Path
    ) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        interaction = _make_interaction(bot, channel_id=99999)
        asyncio.run(
            cog.cog_app_command_error(
                interaction,  # type: ignore[arg-type]
                StaffAccessError("Access denied: wrong channel"),
            )
        )
        assert len(interaction.response.messages) == 1
        assert interaction.response.messages[0]["ephemeral"] is True
        assert "Access denied" in str(interaction.response.messages[0]["content"])
        db.close()


class TestClanSlashCommands:
    def test_bot_enables_server_members_intent(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        assert bot.intents.members is True
        db.close()

    def test_makesnapshot_reads_fixture_and_persists_68_members(
        self, tmp_path: Path
    ) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        interaction = _make_interaction(bot)
        asyncio.run(
            cog.makesnapshot.callback(
                cog,
                interaction,  # type: ignore[arg-type]
                app_commands.Choice(name="start", value="start"),
            )
        )

        snap = db.get_latest_snapshot("start")
        assert snap is not None
        assert snap.member_count == 68
        assert interaction.response.deferred is True
        assert len(interaction.followup.messages) == 1
        embed = interaction.followup.messages[0]["embed"]
        assert isinstance(embed, discord.Embed)
        assert f"Snapshot #{snap.id}" in (embed.title or "")
        db.close()

    def test_raport_computes_delta_and_attaches_report_file(
        self, tmp_path: Path
    ) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        db.create_snapshot(
            "start",
            [
                Member(ign="Woody", rank=1, days=5, total_deposited=2_000_000),
                Member(ign="ClanBot", rank=6, days=99, total_deposited=10_000_000),
            ],
        )
        db.create_snapshot(
            "end",
            [
                Member(ign="Woody", rank=2, days=12, total_deposited=6_000_000),
                Member(ign="aespa", rank=1, days=2, total_deposited=1_000_000),
                Member(ign="ClanBot", rank=6, days=106, total_deposited=99_000_000),
            ],
        )
        db.upsert_member_override("ClanBot", ignored_in_reports=True)

        interaction = _make_interaction(bot)
        asyncio.run(cog.raport.callback(cog, interaction))  # type: ignore[arg-type]

        assert len(interaction.response.messages) == 1
        msg = interaction.response.messages[0]
        embed = msg["embed"]
        file_obj = msg["file"]
        assert isinstance(embed, discord.Embed)
        assert isinstance(file_obj, discord.File)

        content = file_obj.fp.read().decode("utf-8")
        assert "Woody" in content
        assert "+$4,000,000" in content
        assert "aespa" in content
        assert "NEW" in content
        assert "Ignored Accounts: ClanBot" in content
        db.close()

    def test_config_rank_and_rankups_commands(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        db.create_snapshot(
            "manual",
            [
                Member(ign="Woody", rank=1, days=10, total_deposited=3_000_000),
                Member(ign="Freshie", rank=1, days=2, total_deposited=500_000),
            ],
        )

        # Before rules exist -> ephemeral guidance
        i_empty = _make_interaction(bot)
        asyncio.run(cog.rankups.callback(cog, i_empty))  # type: ignore[arg-type]
        assert i_empty.response.messages[0]["ephemeral"] is True

        # Configure Rank 2 rule
        i_cfg = _make_interaction(bot)
        asyncio.run(
            cog.config_rank.callback(cog, i_cfg, 2, 7, 2_000_000)  # type: ignore[arg-type]
        )
        assert db.get_rank_rule(2) is not None

        # Check rankups -> Woody eligible, Freshie not eligible
        i_rankups = _make_interaction(bot)
        asyncio.run(cog.rankups.callback(cog, i_rankups))  # type: ignore[arg-type]
        embed = i_rankups.response.messages[0]["embed"]
        assert isinstance(embed, discord.Embed)
        assert "Woody" in (embed.description or "")
        assert "Freshie" not in (embed.description or "")
        db.close()

    def test_sync_members_matches_and_optionally_saves_overrides(
        self, tmp_path: Path
    ) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        db.create_snapshot(
            "manual",
            [
                Member(ign="IAmHelyx", rank=7, days=8, total_deposited=57_567_278),
                Member(ign="GhostIGN", rank=1, days=1, total_deposited=0),
            ],
        )
        guild_members = [
            SimpleNamespace(
                id=777, name="helyx", display_name="[REQ] IAmHelyx", global_name=None, bot=False
            ),
            SimpleNamespace(
                id=888, name="RequiemBot", display_name="IAmHelyx", global_name=None, bot=True
            ),
        ]
        interaction = _make_interaction(bot, guild_members=guild_members)
        asyncio.run(
            cog.sync_members.callback(cog, interaction, save_matches=True)  # type: ignore[arg-type]
        )

        override = db.get_member_override("IAmHelyx")
        assert override is not None
        assert override.discord_id == 777
        assert db.get_member_override("GhostIGN") is None
        db.close()

    def test_import_text_supports_content_and_attachment(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        # Pasted plain-text
        i_text = _make_interaction(bot)
        asyncio.run(
            cog.import_text.callback(
                cog,
                i_text,  # type: ignore[arg-type]
                app_commands.Choice(name="manual", value="manual"),
                "Alpha | 2 | 10 | $4,000,000\nBeta | 1 | 3 | $500,000",
                None,
            )
        )
        snap1 = db.get_latest_snapshot("manual")
        assert snap1 is not None
        assert snap1.member_count == 2

        # File attachment (real fixture HTML)
        attachment = SimpleNamespace(
            filename="sample_ucp.html",
            read=AsyncMock(return_value=FIXTURE_PATH.read_bytes()),
        )
        i_file = _make_interaction(bot)
        asyncio.run(
            cog.import_text.callback(
                cog,
                i_file,  # type: ignore[arg-type]
                app_commands.Choice(name="end", value="end"),
                None,
                attachment,  # type: ignore[arg-type]
            )
        )
        snap2 = db.get_latest_snapshot("end")
        assert snap2 is not None
        assert snap2.member_count == 68
        db.close()

    def test_member_override_command(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        discord_member = SimpleNamespace(id=321321)
        interaction = _make_interaction(bot)
        asyncio.run(
            cog.member_override.callback(
                cog,
                interaction,  # type: ignore[arg-type]
                "ClanBank",
                discord_member,  # type: ignore[arg-type]
                True,
            )
        )
        override = db.get_member_override("ClanBank")
        assert override is not None
        assert override.discord_id == 321321
        assert override.ignored_in_reports is True
        db.close()

    def test_snapshots_lists_and_exports_formatted_html(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        # Empty DB -> ephemeral error
        i_empty = _make_interaction(bot)
        asyncio.run(cog.snapshots.callback(cog, i_empty, None, False))  # type: ignore[arg-type]
        assert i_empty.response.messages[0]["ephemeral"] is True

        snap = db.create_snapshot(
            "start",
            [
                Member(ign="IAmHelyx", rank=7, days=8, total_deposited=57_567_278),
                Member(ign="Woody<script>", rank=1, days=5, total_deposited=2_000_000),
            ],
            note="test note",
        )

        # List view -> compact embed, no attachment
        i_list = _make_interaction(bot)
        asyncio.run(cog.snapshots.callback(cog, i_list, None, False))  # type: ignore[arg-type]
        list_embed = i_list.response.messages[0]["embed"]
        assert isinstance(list_embed, discord.Embed)
        assert f"#{snap.id}" in (list_embed.description or "")
        assert "file" not in i_list.response.messages[0]

        # Detail view via latest=True -> summary embed + escaped standalone HTML attachment
        i_detail = _make_interaction(bot)
        asyncio.run(cog.snapshots.callback(cog, i_detail, None, True))  # type: ignore[arg-type]
        detail_msg = i_detail.response.messages[0]
        detail_embed = detail_msg["embed"]
        html_file = detail_msg["file"]
        assert isinstance(detail_embed, discord.Embed)
        assert isinstance(html_file, discord.File)
        assert html_file.filename == f"snapshot_{snap.id}.html"

        html_text = html_file.fp.read().decode("utf-8")
        assert "<!DOCTYPE html>" in html_text
        assert "IAmHelyx" in html_text
        assert "$57,567,278" in html_text
        # XSS / special characters in IGN are safely HTML-escaped
        assert "Woody&lt;script&gt;" in html_text
        assert "Woody<script>" not in html_text
        db.close()
