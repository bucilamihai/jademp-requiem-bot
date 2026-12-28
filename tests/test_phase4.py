"""Unit tests for Phase 4: live UCP fetching, 5-min caching, cookie expiry alerts, and weekly scheduler."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import httpx
import pytest

from src.cogs.clan import ClanCog
from src.config import BotConfig, load_config
from src.database import ClanDatabase
from src.main import RequiemBot, determine_due_snapshot_type
from src.scraper import (
    Member,
    UCPClient,
    UCPFetchError,
    UCPSessionExpiredError,
    parse_clan_members_json,
    resolve_ucp_api_url,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "sample_ucp.html"
REF_TIME = datetime(2026, 12, 28, 0, 11, tzinfo=timezone.utc)


def _make_config(tmp_path: Path, **overrides: object) -> BotConfig:
    defaults: dict[str, object] = {
        "discord_token": "test-token",
        "allowed_staff_channels": frozenset({1001, 1002}),
        "staff_role_names": frozenset({"Leader", "Co-leader"}),
        "staff_role_ids": frozenset(),
        "database_path": tmp_path / "clan.db",
        "ucp_clan_url": "https://ucp.jade.mp/clans/48",
        "ucp_api_url": "",
        "ucp_session_cookie": "session=valid_cookie",
        "ucp_fixture_path": FIXTURE_PATH,
        "ucp_source": "live",
        "ucp_cache_ttl_seconds": 300.0,
        "weekly_schedule_enabled": True,
        "weekly_start_day": 0,  # Monday
        "weekly_start_hour": 0,
        "weekly_end_day": 6,  # Sunday
        "weekly_end_hour": 23,
        "staff_alert_channel_id": 1001,
    }
    defaults.update(overrides)
    return BotConfig(**defaults)  # type: ignore[arg-type]


class TestScraperSeparation:
    def test_scraper_has_no_discord_or_sqlite_imports(self) -> None:
        source = Path("src/scraper.py").read_text(encoding="utf-8")
        assert "import discord" not in source
        assert "from discord" not in source
        assert "import sqlite3" not in source
        assert "from src.database" not in source


class TestResolveApiUrlAndJsonParsing:
    def test_resolve_ucp_api_url(self) -> None:
        assert (
            resolve_ucp_api_url("https://ucp.jade.mp/clans/48")
            == "https://ucp-api.jade.mp/api/clans/48"
        )
        assert (
            resolve_ucp_api_url("https://ucp.jade.mp/clans/48", "https://custom/api")
            == "https://custom/api"
        )
        assert resolve_ucp_api_url("https://example.com/roster") is None

    def test_parse_clan_members_json_flexible_shapes(self) -> None:
        payload = {
            "clan": {
                "id": 48,
                "name": "Requiem",
                "members": [
                    {
                        "name": "IAmHelyx",
                        "rank": 7,
                        "joined_at": "2026-12-19T13:03:00Z",
                        "deposited": {"money": 57_567_278, "coins": 86_291},
                    },
                    {
                        "ign": "Woody",
                        "clanRank": "[1] Initiate",
                        "days": 5,
                        "totalDeposited": "$2,000,000",
                    },
                    {
                        "username": "aespa",
                        "rank": 2,
                        "joinedAt": int(datetime(2026, 12, 27, 17, 42, tzinfo=timezone.utc).timestamp()),
                        "money": 5_000_000,
                    },
                ],
            }
        }
        members = parse_clan_members_json(payload, reference_time=REF_TIME)
        assert members == [
            Member(ign="IAmHelyx", rank=7, days=8, total_deposited=57_567_278),
            Member(ign="Woody", rank=1, days=5, total_deposited=2_000_000),
            Member(ign="aespa", rank=2, days=0, total_deposited=5_000_000),
        ]

    def test_parse_json_unauthenticated_raises_session_expired(self) -> None:
        with pytest.raises(UCPSessionExpiredError):
            parse_clan_members_json({"authenticated": False})
        with pytest.raises(UCPSessionExpiredError):
            parse_clan_members_json({"error": "unauthorized"})
        # Real jade.mp behavior: HTTP 200 with isMember=false and deposited=null on all members
        with pytest.raises(UCPSessionExpiredError, match="isMember=false"):
            parse_clan_members_json(
                {
                    "id": 48,
                    "name": "Requiem",
                    "isMember": False,
                    "isLeader": False,
                    "members": [
                        {"name": "IAmHelyx", "rank": 7, "joinedAt": 1797678225783, "deposited": None},
                        {"name": "Casmol3", "rank": 6, "joinedAt": 1797764211962, "deposited": None},
                    ],
                }
            )


class TestLiveUCPClient:
    def test_fetches_json_api_sends_cookie_and_caches_for_5_minutes(self) -> None:
        requests_seen: list[httpx.Request] = []
        now_time = [1000.0]

        def handler(request: httpx.Request) -> httpx.Response:
            requests_seen.append(request)
            assert request.headers.get("cookie") == "ucp_sid=secret123"
            return httpx.Response(
                200,
                json={
                    "members": [
                        {"name": "IAmHelyx", "rank": 7, "days": 8, "deposited": 57_567_278},
                        {"name": "Woody", "rank": 1, "days": 5, "deposited": 2_000_000},
                    ]
                },
            )

        client = UCPClient(
            "https://ucp.jade.mp/clans/48",
            session_cookie="ucp_sid=secret123",
            cache_ttl_seconds=300.0,
            transport=httpx.MockTransport(handler),
            clock=lambda: now_time[0],
        )

        # First fetch hits the derived API endpoint
        first = asyncio.run(client.fetch_members())
        assert len(first) == 2
        assert len(requests_seen) == 1
        assert str(requests_seen[0].url) == "https://ucp-api.jade.mp/api/clans/48"

        # Within 5 minutes -> served from in-memory cache
        now_time[0] += 120.0
        second = asyncio.run(client.fetch_members())
        assert second == first
        assert len(requests_seen) == 1

        # force_refresh bypasses cache
        asyncio.run(client.fetch_members(force_refresh=True))
        assert len(requests_seen) == 2

        # After 300s -> cache expires and refetches
        now_time[0] += 301.0
        asyncio.run(client.fetch_members())
        assert len(requests_seen) == 3

    def test_falls_back_to_html_when_api_returns_404(self) -> None:
        fixture_html = FIXTURE_PATH.read_text(encoding="utf-8")

        def handler(request: httpx.Request) -> httpx.Response:
            if "ucp-api.jade.mp" in str(request.url):
                return httpx.Response(404, json={"error": "not_found"})
            return httpx.Response(
                200,
                text=fixture_html,
                headers={"content-type": "text/html; charset=utf-8"},
            )

        client = UCPClient(
            "https://ucp.jade.mp/clans/48",
            transport=httpx.MockTransport(handler),
        )
        members = asyncio.run(client.fetch_members())
        assert len(members) == 68

    @pytest.mark.parametrize("status_code", [401, 403])
    def test_http_401_403_raises_session_expired(self, status_code: int) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, json={"error": "forbidden"})

        client = UCPClient(
            "https://ucp.jade.mp/clans/48",
            session_cookie="expired=1",
            transport=httpx.MockTransport(handler),
        )
        with pytest.raises(UCPSessionExpiredError):
            asyncio.run(client.fetch_members())

    def test_login_redirect_raises_session_expired(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if "ucp-api.jade.mp" in str(request.url):
                return httpx.Response(404)
            if str(request.url).endswith("/login"):
                return httpx.Response(
                    200,
                    text="<html><body><form action='/login'><input type='password'/></form></body></html>",
                    headers={"content-type": "text/html"},
                )
            return httpx.Response(302, headers={"location": "https://ucp.jade.mp/login"})

        client = UCPClient(
            "https://ucp.jade.mp/clans/48",
            transport=httpx.MockTransport(handler),
        )
        with pytest.raises(UCPSessionExpiredError):
            asyncio.run(client.fetch_members())

    def test_unrendered_spa_shell_raises_clear_fetch_error(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if "ucp-api.jade.mp" in str(request.url):
                return httpx.Response(200, json={})
            return httpx.Response(
                200,
                text="<html><body><ucp-root></ucp-root></body></html>",
                headers={"content-type": "text/html"},
            )

        client = UCPClient(
            "https://ucp.jade.mp/clans/48",
            transport=httpx.MockTransport(handler),
        )
        with pytest.raises(UCPFetchError, match="Angular SPA"):
            asyncio.run(client.fetch_members())


class TestPhase4Config:
    def test_loads_schedule_and_live_ucp_settings(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        for key in (
            "DISCORD_TOKEN",
            "UCP_SOURCE",
            "UCP_API_URL",
            "UCP_CACHE_TTL_SECONDS",
            "WEEKLY_SCHEDULE_ENABLED",
            "WEEKLY_START_DAY",
            "WEEKLY_START_HOUR",
            "WEEKLY_END_DAY",
            "WEEKLY_END_HOUR",
            "STAFF_ALERT_CHANNEL_ID",
        ):
            monkeypatch.delenv(key, raising=False)

        env_file = tmp_path / ".env"
        env_file.write_text(
            "\n".join(
                [
                    "DISCORD_TOKEN=secret",
                    "ALLOWED_STAFF_CHANNELS=2001,2002",
                    "UCP_SOURCE=live",
                    "UCP_API_URL=https://ucp-api.jade.mp/api/clans/48",
                    "UCP_CACHE_TTL_SECONDS=600",
                    "WEEKLY_SCHEDULE_ENABLED=true",
                    "WEEKLY_START_DAY=tue",
                    "WEEKLY_START_HOUR=6",
                    "WEEKLY_END_DAY=sun",
                    "WEEKLY_END_HOUR=22",
                    "STAFF_ALERT_CHANNEL_ID=2002",
                ]
            ),
            encoding="utf-8",
        )
        cfg = load_config(env_file=env_file, require_token=True)
        assert cfg.ucp_source == "live"
        assert cfg.ucp_api_url == "https://ucp-api.jade.mp/api/clans/48"
        assert cfg.ucp_cache_ttl_seconds == 600.0
        assert cfg.weekly_schedule_enabled is True
        assert cfg.weekly_start_day == 1
        assert cfg.weekly_start_hour == 6
        assert cfg.weekly_end_day == 6
        assert cfg.weekly_end_hour == 22
        assert cfg.resolved_alert_channel_id == 2002


class TestWeeklySchedulerAndStaffAlerts:
    def test_determine_due_snapshot_type_idempotent(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")

        # Monday 2026-12-28 00:10 UTC -> 'start' is due
        mon_window = datetime(2026, 12, 28, 0, 10, tzinfo=timezone.utc)
        assert determine_due_snapshot_type(mon_window, cfg, None, None) == "start"

        # After recording a start snapshot today -> NOT due again
        snap_start = db.create_snapshot("start", [], created_at=mon_window)
        assert determine_due_snapshot_type(mon_window, cfg, snap_start, None) is None

        # Sunday 2026-12-27 23:05 UTC -> 'end' is due
        sun_window = datetime(2026, 12, 27, 23, 5, tzinfo=timezone.utc)
        assert determine_due_snapshot_type(sun_window, cfg, snap_start, None) == "end"

        # Wednesday 12:00 UTC -> nothing due
        wed_time = datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)
        assert determine_due_snapshot_type(wed_time, cfg, None, None) is None

        # Disabled schedule -> always None
        disabled_cfg = _make_config(tmp_path, weekly_schedule_enabled=False)
        assert determine_due_snapshot_type(mon_window, disabled_cfg, None, None) is None
        db.close()

    def test_scheduled_snapshot_saves_and_alerts_staff_channel(self, tmp_path: Path) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "members": [
                        {"name": "IAmHelyx", "rank": 7, "days": 8, "deposited": 57_567_278},
                        {"name": "Woody", "rank": 1, "days": 5, "deposited": 2_000_000},
                    ]
                },
            )

        ucp_client = UCPClient(
            cfg.ucp_clan_url,
            session_cookie=cfg.ucp_session_cookie,
            transport=httpx.MockTransport(handler),
        )
        bot = RequiemBot(cfg, db=db, ucp_client=ucp_client)

        fake_channel = SimpleNamespace(send=AsyncMock())
        bot.get_channel = lambda cid: fake_channel if cid == 1001 else None  # type: ignore[method-assign]

        mon_window = datetime(2026, 12, 28, 0, 5, tzinfo=timezone.utc)
        snapshot = asyncio.run(bot.check_weekly_schedule(now=mon_window))

        assert snapshot is not None
        assert snapshot.period_type == "start"
        assert snapshot.member_count == 2
        assert snapshot.note == "scheduled:weekly"
        assert fake_channel.send.await_count == 1
        embed = fake_channel.send.await_args.kwargs["embed"]
        assert isinstance(embed, discord.Embed)
        assert "Scheduled Weekly Snapshot" in (embed.title or "")

        # Running again in the same hour is a no-op (no duplicate snapshot)
        second = asyncio.run(bot.check_weekly_schedule(now=mon_window))
        assert second is None
        assert fake_channel.send.await_count == 1
        db.close()

    def test_expired_cookie_produces_clean_staff_alert_without_crashing(
        self, tmp_path: Path
    ) -> None:
        cfg = _make_config(tmp_path)
        db = ClanDatabase(":memory:")

        def expired_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"error": "unauthorized"})

        ucp_client = UCPClient(
            cfg.ucp_clan_url,
            session_cookie="expired_cookie",
            transport=httpx.MockTransport(expired_handler),
        )
        bot = RequiemBot(cfg, db=db, ucp_client=ucp_client)
        fake_channel = SimpleNamespace(send=AsyncMock())
        bot.get_channel = lambda cid: fake_channel if cid == 1001 else None  # type: ignore[method-assign]

        # 1. Scheduled task catches UCPSessionExpiredError cleanly & alerts staff channel
        mon_window = datetime(2026, 12, 28, 0, 5, tzinfo=timezone.utc)
        result = asyncio.run(bot.check_weekly_schedule(now=mon_window))
        assert result is None
        assert db.get_latest_snapshot() is None
        assert fake_channel.send.await_count == 1
        alert_embed = fake_channel.send.await_args.kwargs["embed"]
        assert isinstance(alert_embed, discord.Embed)
        assert "Cookie Expired" in (alert_embed.title or "")
        assert "UCP_SESSION_COOKIE" in (alert_embed.description or "")

        # 2. /makesnapshot also handles UCPSessionExpiredError cleanly with an alert embed
        cog = ClanCog(bot, db, cfg, ucp_client=ucp_client)
        followup_messages: list[dict[str, object]] = []
        interaction = SimpleNamespace(
            response=SimpleNamespace(defer=AsyncMock()),
            followup=SimpleNamespace(
                send=AsyncMock(side_effect=lambda *a, **kw: followup_messages.append(kw))
            ),
        )
        asyncio.run(cog.makesnapshot.callback(cog, interaction, None, False))  # type: ignore[arg-type]
        assert len(followup_messages) == 1
        cmd_embed = followup_messages[0]["embed"]
        assert isinstance(cmd_embed, discord.Embed)
        assert "Session Expired" in (cmd_embed.title or "")
        db.close()
