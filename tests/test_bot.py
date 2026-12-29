"""Unit tests for the focused v2 Discord bot: config, category/role guards, and report/compare commands."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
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
        "allowed_staff_channels": frozenset({1001}),
        "allowed_staff_categories": frozenset({5001}),
        "staff_role_names": frozenset({"Leader", "Co-leader"}),
        "staff_role_ids": frozenset({9001}),
        "database_path": tmp_path / "clan.db",
        "report_output_channel_id": 2001,
        "guild_id": None,
        "web_server_enabled": False,
        "public_base_url": "https://reports.requiem.example",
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
    category_id: int | None = 5001,
    roles: list[_FakeRole] | None = None,
    user_id: int = 555,
    display_name: str = "IAmHelyx",
) -> SimpleNamespace:
    user = SimpleNamespace(
        id=user_id,
        name="staff_user",
        display_name=display_name,
        roles=roles if roles is not None else [_FakeRole(id=1, name="Leader")],
    )
    channel = SimpleNamespace(
        id=channel_id,
        category_id=category_id,
        send=AsyncMock(return_value=SimpleNamespace(jump_url="https://discord.com/channels/1/2/3")),
    )
    return SimpleNamespace(
        client=bot,
        channel_id=channel_id,
        channel=channel,
        user=user,
        response=_FakeResponse(),
        followup=_FakeFollowup(),
    )


class TestConfigLoader:
    def test_load_config_from_env(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        for key in (
            "DISCORD_TOKEN",
            "ALLOWED_STAFF_CHANNELS",
            "ALLOWED_STAFF_CATEGORIES",
            "STAFF_ROLE_NAMES",
            "STAFF_ROLE_IDS",
            "REPORT_OUTPUT_CHANNEL_ID",
            "DATABASE_PATH",
            "DISCORD_GUILD_ID",
            "WEB_HOST",
            "WEB_PORT",
            "PORT",
            "PUBLIC_BASE_URL",
            "WEB_SERVER_ENABLED",
        ):
            monkeypatch.delenv(key, raising=False)

        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "DISCORD_TOKEN=real_secret_token",
                    "ALLOWED_STAFF_CATEGORIES=5001, 5002",
                    "ALLOWED_STAFF_CHANNELS=111",
                    "STAFF_ROLE_NAMES=Leader, Co-leader",
                    "STAFF_ROLE_IDS=999",
                    "REPORT_OUTPUT_CHANNEL_ID=7777",
                    f"DATABASE_PATH={tmp_path / 'bot.db'}",
                    "DISCORD_GUILD_ID=123456",
                    "PORT=9090",
                    "PUBLIC_BASE_URL=https://requiem.up.railway.app/",
                ]
            ),
            encoding="utf-8",
        )
        cfg = load_config(env_file=env_file, require_token=True)
        assert cfg.discord_token == "real_secret_token"
        assert cfg.allowed_staff_categories == frozenset({5001, 5002})
        assert cfg.allowed_staff_channels == frozenset({111})
        assert cfg.staff_role_ids == frozenset({999})
        assert cfg.report_output_channel_id == 7777
        assert cfg.web_port == 9090
        assert cfg.normalized_public_base_url == "https://requiem.up.railway.app"
        assert (
            cfg.build_report_url("abc123")
            == "https://requiem.up.railway.app/reports/abc123"
        )
        assert (
            cfg.build_comparison_url("xyz789")
            == "https://requiem.up.railway.app/comparisons/xyz789"
        )

    def test_placeholder_token_raises_when_required(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("DISCORD_TOKEN", "your_discord_bot_token_here")
        with pytest.raises(ValueError, match="DISCORD_TOKEN"):
            load_config(env_file=tmp_path / "missing.env", require_token=True)

        cfg = load_config(env_file=tmp_path / "missing.env", require_token=False)
        assert cfg.discord_token == "your_discord_bot_token_here"

    def test_invalid_category_or_port_raises(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("DISCORD_TOKEN", "valid_token")
        monkeypatch.setenv("ALLOWED_STAFF_CATEGORIES", "bad_id")
        with pytest.raises(ValueError, match="ALLOWED_STAFF_CATEGORIES"):
            load_config(env_file=tmp_path / "missing.env")


class TestPlainTextRosterParser:
    def test_parses_tab_and_pipe_formats(self) -> None:
        tab_text = (
            "Player\tRank\tLevel\tJoined\tDeposited\n"
            "IAmHelyx\t[7] Sovereign 7\t50\t8 days ago\t$57,567,278 · 86,291\n"
            "Woody\t[1] Initiate\t20\t5 days ago\t$2,000,000\n"
        )
        assert parse_plain_text_members(tab_text) == [
            Member(ign="IAmHelyx", rank=7, days=8, total_deposited=57_567_278),
            Member(ign="Woody", rank=1, days=5, total_deposited=2_000_000),
        ]

        pipe_text = "Player | Rank | Days | Deposited\nAlpha | 3 | 14 | $5.000.000\n"
        assert parse_roster_input(pipe_text) == [
            Member(ign="Alpha", rank=3, days=14, total_deposited=5_000_000),
        ]


class TestStaffGuards:
    def test_check_staff_access_category_and_role_matrix(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)

        # Allowed via category ID (even if channel ID isn't explicitly listed!)
        assert check_staff_access(8888, [], ["co-leader"], cfg, category_id=5001) == (
            True,
            None,
        )
        # Allowed via explicit channel ID even without category
        assert check_staff_access(1001, [9001], ["Member"], cfg, category_id=None) == (
            True,
            None,
        )

        # Blocked: outside both allowed channels and allowed categories
        ok, reason = check_staff_access(9999, [9001], ["Leader"], cfg, category_id=9999)
        assert ok is False
        assert "category" in (reason or "").lower()

        # Blocked: inside staff category, but missing Rank 6-7 role
        ok, reason = check_staff_access(8888, [123], ["Initiate"], cfg, category_id=5001)
        assert ok is False
        assert "staff roles" in (reason or "").lower()

        # Fail closed if neither channels nor categories configured
        empty_cfg = _make_config(
            tmp_path,
            allowed_staff_channels=frozenset(),
            allowed_staff_categories=frozenset(),
        )
        ok, reason = check_staff_access(1001, [9001], ["Leader"], empty_cfg, category_id=5001)
        assert ok is False

    def test_only_focused_commands_exposed_and_all_guarded(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        commands_list = cog.get_app_commands()
        command_names = {cmd.name for cmd in commands_list}
        assert command_names == {"report", "compare", "reports", "ignore-member"}

        for cmd in commands_list:
            assert cmd.checks, f"Command /{cmd.name} is missing staff_only() check!"

            outside = _make_interaction(bot, channel_id=99999, category_id=99999)
            with pytest.raises(StaffAccessError):
                asyncio.run(cmd.checks[0](outside))

            no_role = _make_interaction(
                bot, channel_id=8888, category_id=5001, roles=[_FakeRole(id=1, name="Member")]
            )
            with pytest.raises(StaffAccessError):
                asyncio.run(cmd.checks[0](no_role))

            inside_category = _make_interaction(bot, channel_id=8888, category_id=5001)
            assert asyncio.run(cmd.checks[0](inside_category)) is True

        db.close()

    def test_cog_error_handler_replies_ephemerally(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        interaction = _make_interaction(bot, channel_id=99999, category_id=99999)
        asyncio.run(
            cog.cog_app_command_error(
                interaction,  # type: ignore[arg-type]
                StaffAccessError("Access denied"),
            )
        )
        assert interaction.response.messages[0]["ephemeral"] is True
        db.close()


class TestFocusedReportAndCompareCommands:
    def test_report_command_posts_embed_and_html_link_to_dedicated_channel(
        self, tmp_path: Path
    ) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        output_channel = SimpleNamespace(
            send=AsyncMock(
                return_value=SimpleNamespace(jump_url="https://discord.com/channels/1/2001/999")
            )
        )
        bot.get_channel = lambda cid: output_channel if cid == 2001 else None  # type: ignore[method-assign]

        attachment = SimpleNamespace(
            filename="jade.mp - user control panel.html",
            read=AsyncMock(return_value=FIXTURE_PATH.read_bytes()),
        )
        interaction = _make_interaction(bot, user_id=777, display_name="Casmol3")

        asyncio.run(
            cog.report.callback(
                cog,
                interaction,  # type: ignore[arg-type]
                attachment,  # type: ignore[arg-type]
                "Week 1 Start",
            )
        )

        # Verify persisted report metadata (code, token, creator, 68 members)
        snap = db.get_latest_snapshot()
        assert snap is not None
        assert snap.report_code == "RPT-0001"
        assert snap.member_count == 68
        assert snap.created_by_id == 777
        assert snap.created_by_name == "Casmol3"
        assert snap.note == "Week 1 Start"
        assert len(snap.web_token) >= 10

        # Verify post sent to dedicated output channel with Embed + Link Button
        assert output_channel.send.await_count == 1
        call_kwargs = output_channel.send.await_args.kwargs
        embed = call_kwargs["embed"]
        view = call_kwargs["view"]
        assert isinstance(embed, discord.Embed)
        assert "RPT-0001" in (embed.title or "")
        assert "Casmol3" in (embed.description or "")
        assert f"/reports/{snap.web_token}" in (embed.description or "")
        assert isinstance(view, discord.ui.View)
        assert "file" not in call_kwargs

        # Ephemeral confirmation back to staff user with jump link
        assert len(interaction.followup.messages) == 1
        assert interaction.followup.messages[0]["ephemeral"] is True
        assert "RPT-0001" in str(interaction.followup.messages[0]["content"])
        assert "https://discord.com/channels/1/2001/999" in str(
            interaction.followup.messages[0]["content"]
        )
        db.close()

    def test_report_command_supports_forum_channel_and_local_html_fallback(
        self, tmp_path: Path
    ) -> None:
        cfg = _make_config(tmp_path, public_base_url="")
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        # Simulated ForumChannel (has create_thread, no send)
        forum_channel = SimpleNamespace(
            create_thread=AsyncMock(
                return_value=SimpleNamespace(
                    thread=SimpleNamespace(jump_url="https://discord.com/channels/1/3001/1")
                )
            )
        )
        bot.get_channel = lambda cid: forum_channel if cid == 2001 else None  # type: ignore[method-assign]

        attachment = SimpleNamespace(
            filename="clan.html",
            read=AsyncMock(return_value=FIXTURE_PATH.read_bytes()),
        )
        interaction = _make_interaction(bot)
        asyncio.run(cog.report.callback(cog, interaction, attachment, None))  # type: ignore[arg-type]

        assert forum_channel.create_thread.await_count == 1
        kwargs = forum_channel.create_thread.await_args.kwargs
        assert "RPT-0001" in kwargs["name"]
        assert isinstance(kwargs["file"], discord.File)
        assert kwargs["file"].filename == "RPT-0001.html"
        db.close()

    def test_report_command_warns_on_empty_angular_spa_shell(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        bad_html = SimpleNamespace(
            filename="empty_shell.html",
            read=AsyncMock(return_value=b"<html><body><ucp-root></ucp-root></body></html>"),
        )
        interaction = _make_interaction(bot)
        asyncio.run(cog.report.callback(cog, interaction, bad_html, None))  # type: ignore[arg-type]

        assert db.get_latest_snapshot() is None
        msg = str(interaction.followup.messages[0]["content"])
        assert "Webpage, Complete" in msg
        db.close()

    def test_compare_command_computes_deposit_diff_by_report_code(
        self, tmp_path: Path
    ) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        output_channel = SimpleNamespace(
            send=AsyncMock(
                return_value=SimpleNamespace(jump_url="https://discord.com/channels/1/2001/555")
            )
        )
        bot.get_channel = lambda cid: output_channel if cid == 2001 else None  # type: ignore[method-assign]

        r1 = db.create_snapshot(
            "report",
            [
                Member(ign="Woody", rank=1, days=5, total_deposited=2_000_000),
                Member(ign="ClanBot", rank=6, days=99, total_deposited=10_000_000),
            ],
            created_by_id=10,
            created_by_name="Leader1",
        )
        r2 = db.create_snapshot(
            "report",
            [
                Member(ign="Woody", rank=2, days=12, total_deposited=6_500_000),
                Member(ign="aespa", rank=1, days=2, total_deposited=1_000_000),
                Member(ign="ClanBot", rank=6, days=106, total_deposited=99_000_000),
            ],
            created_by_id=20,
            created_by_name="CoLeader2",
        )

        # Exclude ClanBot via /ignore-member
        i_ignore = _make_interaction(bot)
        asyncio.run(cog.ignore_member.callback(cog, i_ignore, "ClanBot", True))  # type: ignore[arg-type]

        # Compare by report codes (case-insensitive)
        i_cmp = _make_interaction(bot, user_id=30, display_name="IAmHelyx")
        asyncio.run(
            cog.compare.callback(
                cog,
                i_cmp,  # type: ignore[arg-type]
                r1.report_code.lower(),
                r2.report_code,
                "Week 1 Summary",
            )
        )

        comps = db.list_comparisons()
        assert len(comps) == 1
        assert comps[0].comparison_code == "CMP-0001"
        assert comps[0].created_by_name == "IAmHelyx"

        assert output_channel.send.await_count == 1
        embed = output_channel.send.await_args.kwargs["embed"]
        assert isinstance(embed, discord.Embed)
        assert "CMP-0001" in (embed.title or "")
        assert "RPT-0001" in (embed.description or "")
        assert "RPT-0002" in (embed.description or "")
        assert f"/comparisons/{comps[0].web_token}" in (embed.description or "")

        # Verify total delta is $4,500,000 (Woody) + $1,000,000 (aespa NEW) = $5,500,000 (ClanBot ignored)
        fields_text = " ".join(f"{f.name} {f.value}" for f in embed.fields)
        assert "+$5,500,000" in fields_text
        assert "Woody" in fields_text
        assert "aespa" in fields_text
        assert "ClanBot" not in fields_text
        db.close()

    def test_reports_list_command(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")
        bot = RequiemBot(cfg, db=db)
        cog = ClanCog(bot, db, cfg)

        db.create_snapshot(
            "report",
            [Member(ign="IAmHelyx", rank=7, days=10, total_deposited=57_567_278)],
            note="Sunday",
            created_by_id=1,
            created_by_name="IAmHelyx",
        )
        interaction = _make_interaction(bot)
        asyncio.run(cog.reports.callback(cog, interaction, 10))  # type: ignore[arg-type]

        msg = interaction.response.messages[0]
        assert msg["ephemeral"] is True
        embed = msg["embed"]
        assert isinstance(embed, discord.Embed)
        assert "RPT-0001" in (embed.description or "")
        assert "IAmHelyx" in (embed.description or "")
        db.close()
