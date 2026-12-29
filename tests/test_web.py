"""Unit tests for the built-in HTML report renderer and aiohttp web server."""

from __future__ import annotations

import asyncio
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from src.database import ClanDatabase
from src.scraper import Member
from src.web import create_web_app


class TestWebModuleSeparation:
    def test_web_module_does_not_import_discord(self) -> None:
        source = Path("src/web.py").read_text(encoding="utf-8")
        assert "import discord" not in source
        assert "from discord" not in source


class TestReportWebApp:
    def test_health_report_and_comparison_endpoints(self) -> None:
        async def _run() -> None:
            with ClanDatabase(":memory:") as db:
                r1 = db.create_snapshot(
                    "report",
                    [
                        Member(ign="IAmHelyx", rank=7, days=8, total_deposited=50_000_000),
                        Member(ign="Woody<script>", rank=1, days=5, total_deposited=2_000_000),
                        Member(ign="LeftGuy", rank=1, days=3, total_deposited=100_000),
                    ],
                    note="Start of Week",
                    created_by_id=101,
                    created_by_name="LeaderOne",
                )
                r2 = db.create_snapshot(
                    "report",
                    [
                        Member(ign="IAmHelyx", rank=7, days=15, total_deposited=57_500_000),
                        Member(ign="Woody<script>", rank=2, days=12, total_deposited=5_000_000),
                        Member(ign="NewRecruit", rank=1, days=2, total_deposited=1_000_000),
                    ],
                    note="End of Week",
                    created_by_id=102,
                    created_by_name="CoLeaderTwo",
                )
                cmp_rec = db.create_comparison(
                    r1.id,
                    r2.id,
                    created_by_id=101,
                    created_by_name="LeaderOne",
                    note="Week 1 Diff",
                )

                app = create_web_app(db)
                async with TestClient(TestServer(app)) as client:
                    # 1. Health endpoint
                    resp = await client.get("/health")
                    assert resp.status == 200
                    assert await resp.json() == {"status": "ok"}

                    # 2. Report HTML endpoint
                    resp = await client.get(f"/reports/{r1.web_token}")
                    assert resp.status == 200
                    assert resp.content_type == "text/html"
                    body = await resp.text()
                    assert "RPT-0001" in body
                    assert "LeaderOne" in body
                    assert "Start of Week" in body
                    assert "$50,000,000" in body
                    # XSS safely escaped
                    assert "Woody&lt;script&gt;" in body
                    assert "Woody<script>" not in body

                    # 3. Comparison HTML endpoint
                    resp = await client.get(f"/comparisons/{cmp_rec.web_token}")
                    assert resp.status == 200
                    assert resp.content_type == "text/html"
                    diff_html = await resp.text()
                    assert "CMP-0001" in diff_html
                    assert "RPT-0001" in diff_html
                    assert "RPT-0002" in diff_html
                    assert "+$11,500,000" in diff_html
                    assert "+$7,500,000" in diff_html
                    assert "+$3,000,000" in diff_html
                    assert "NewRecruit" in diff_html
                    assert "LeftGuy" in diff_html
                    assert "Deposited &gt; $0" in diff_html
                    assert "$0 Deposited" in diff_html
                    assert "Woody<script>" not in diff_html

                    # 4. Invalid tokens return 404
                    assert (await client.get("/reports/nonexistent")).status == 404
                    assert (await client.get("/comparisons/nonexistent")).status == 404

        asyncio.run(_run())
