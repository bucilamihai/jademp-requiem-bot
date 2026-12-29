"""Unit tests for UCP HTTP client, JSON parsing, 5-min caching, and session expiry detection."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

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
                        "joinedAt": int(
                            datetime(2026, 12, 27, 17, 42, tzinfo=timezone.utc).timestamp()
                        ),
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

        first = asyncio.run(client.fetch_members())
        assert len(first) == 2
        assert len(requests_seen) == 1

        now_time[0] += 120.0
        assert asyncio.run(client.fetch_members()) == first
        assert len(requests_seen) == 1

        asyncio.run(client.fetch_members(force_refresh=True))
        assert len(requests_seen) == 2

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
        assert len(asyncio.run(client.fetch_members())) == 68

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
