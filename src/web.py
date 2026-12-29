"""Formatted HTML report rendering and lightweight aiohttp web server."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timezone
import html as html_lib
import logging

from aiohttp import web

from src.database import ClanDatabase, ComparisonRecord, SnapshotRecord
from src.logic import SnapshotDeltaReport, calculate_snapshot_delta
from src.scraper import Member

logger = logging.getLogger(__name__)


def _format_utc_display(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%d %b %Y, %H:%M UTC")
    except ValueError:
        return iso_str


_SHARED_CSS = """
  :root {
    --bg: #0f1117;
    --card: #181b24;
    --card-alt: #131620;
    --border: #2a2f3d;
    --text: #e6e8ef;
    --muted: #9aa3b2;
    --accent: #5865f2;
    --green: #34d399;
    --red: #f87171;
    --amber: #fbbf24;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    padding: 24px 16px 48px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }
  .container { max-width: 1080px; margin: 0 auto; }
  header { margin-bottom: 20px; }
  h1 { margin: 0 0 6px; font-size: 1.65rem; display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .code-pill {
    font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
    font-size: 0.9rem;
    padding: 3px 10px;
    border-radius: 8px;
    background: rgba(88, 101, 242, 0.2);
    border: 1px solid rgba(88, 101, 242, 0.45);
    color: #c7d2fe;
  }
  .subtitle { color: var(--muted); font-size: 0.92rem; line-height: 1.5; }
  .cards {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
    gap: 12px;
    margin-bottom: 18px;
  }
  .meta-item {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
  }
  .meta-item span {
    display: block;
    font-size: 0.76rem;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.05em;
    margin-bottom: 4px;
  }
  .meta-item strong { font-size: 1.08rem; }
  .controls {
    display: flex;
    gap: 10px;
    align-items: center;
    margin-bottom: 14px;
    flex-wrap: wrap;
  }
  #search {
    flex: 1;
    min-width: 220px;
    padding: 10px 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--card);
    color: var(--text);
    font-size: 0.95rem;
  }
  .filter-group { display: flex; gap: 6px; flex-wrap: wrap; }
  .filter-btn {
    padding: 8px 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--card);
    color: var(--muted);
    cursor: pointer;
    font-size: 0.85rem;
    font-weight: 600;
  }
  .filter-btn.active, .filter-btn:hover {
    border-color: var(--accent);
    color: var(--text);
    background: rgba(88, 101, 242, 0.18);
  }
  .table-wrap {
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow-x: auto;
  }
  table { width: 100%; border-collapse: collapse; font-size: 0.93rem; }
  th, td { padding: 10px 14px; text-align: left; border-bottom: 1px solid var(--border); white-space: nowrap; }
  th {
    background: var(--card-alt);
    color: var(--muted);
    font-weight: 600;
    cursor: pointer;
    user-select: none;
  }
  th:hover { color: var(--text); }
  tr:last-child td { border-bottom: none; }
  tr:hover td { background: rgba(88, 101, 242, 0.08); }
  .num { text-align: right; font-variant-numeric: tabular-nums; }
  .money { color: var(--green); font-weight: 600; }
  .money-zero { color: var(--muted); }
  .money-neg { color: var(--red); font-weight: 600; }
  .ign { font-weight: 600; }
  .badge {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 600;
    background: #2b3040;
    color: #d1d5db;
  }
  .badge.r7 { background: #7c2d12; color: #fed7aa; }
  .badge.r6 { background: #4c1d95; color: #ddd6fe; }
  .badge.r5, .badge.r4, .badge.r3 { background: #1e3a8a; color: #bfdbfe; }
  .badge.r2 { background: #064e3b; color: #a7f3d0; }
  .badge.new { background: #14532d; color: #86efac; }
  .badge.rankup { background: #713f12; color: #fde68a; }
  .section {
    margin-top: 22px;
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px;
  }
  .section h2 { margin: 0 0 10px; font-size: 1.05rem; }
  .section ul { margin: 0; padding-left: 18px; color: var(--muted); line-height: 1.7; }
  .empty-row { text-align: center; color: var(--muted); padding: 20px; }
"""


def render_report_html(
    snapshot: SnapshotRecord,
    members: Sequence[Member],
) -> str:
    """Render a standalone, searchable, sortable HTML page for a single clan report."""
    sorted_members = sorted(
        members,
        key=lambda m: (-m.rank, -m.total_deposited, m.ign.casefold()),
    )
    total_deposited = sum(m.total_deposited for m in sorted_members)
    rank_counts = Counter(m.rank for m in sorted_members)
    rank_summary = " &middot; ".join(
        f"R{rank}: {count}" for rank, count in sorted(rank_counts.items(), reverse=True)
    )
    creator_label = snapshot.created_by_name or "Staff"
    date_label = _format_utc_display(snapshot.created_at)

    rows_html: list[str] = []
    for idx, member in enumerate(sorted_members, start=1):
        escaped_ign = html_lib.escape(member.ign)
        money_cls = "money" if member.total_deposited > 0 else "money-zero"
        rows_html.append(
            f"<tr data-rank='{member.rank}'>"
            f"<td data-sort='{idx}'>{idx}</td>"
            f"<td class='ign' data-sort='{html_lib.escape(member.ign.casefold())}'>{escaped_ign}</td>"
            f"<td data-sort='{member.rank}'><span class='badge r{member.rank}'>Rank {member.rank}</span></td>"
            f"<td class='num' data-sort='{member.days}'>{member.days}</td>"
            f"<td class='num {money_cls}' data-sort='{member.total_deposited}'>${member.total_deposited:,}</td>"
            f"</tr>"
        )

    note_card = (
        f"<div class='meta-item'><span>Label</span><strong>{html_lib.escape(snapshot.note)}</strong></div>"
        if snapshot.note
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Requiem Clan Report {html_lib.escape(snapshot.report_code)}</title>
<style>{_SHARED_CSS}</style>
</head>
<body>
<div class="container">
  <header>
    <h1>Requiem Clan Report <span class="code-pill">{html_lib.escape(snapshot.report_code)}</span></h1>
    <div class="subtitle">
      Created on <strong>{html_lib.escape(date_label)}</strong> by <strong>{html_lib.escape(creator_label)}</strong>
      &middot; {rank_summary or 'No members'}
    </div>
  </header>

  <div class="cards">
    <div class="meta-item"><span>Report Code</span><strong>{html_lib.escape(snapshot.report_code)}</strong></div>
    <div class="meta-item"><span>Members</span><strong>{len(sorted_members)}</strong></div>
    <div class="meta-item"><span>Total Deposited</span><strong class="money">${total_deposited:,}</strong></div>
    <div class="meta-item"><span>Created By</span><strong>{html_lib.escape(creator_label)}</strong></div>
    {note_card}
  </div>

  <div class="controls">
    <input id="search" type="search" placeholder="Search player IGN..." oninput="filterRows()">
  </div>

  <div class="table-wrap">
    <table id="roster">
      <thead>
        <tr>
          <th onclick="sortTable(0, true)">#</th>
          <th onclick="sortTable(1, false)">Player (IGN)</th>
          <th onclick="sortTable(2, true)">Rank</th>
          <th class="num" onclick="sortTable(3, true)">Days</th>
          <th class="num" onclick="sortTable(4, true)">Total Deposited</th>
        </tr>
      </thead>
      <tbody>
        {"".join(rows_html) or "<tr><td colspan='5' class='empty-row'>No members in report.</td></tr>"}
      </tbody>
    </table>
  </div>
</div>
<script>
let sortDir = {{}};
function filterRows() {{
  const q = document.getElementById('search').value.trim().toLowerCase();
  document.querySelectorAll('#roster tbody tr').forEach(r => {{
    if (!r.children[1]) return;
    const ign = r.children[1].textContent.toLowerCase();
    r.style.display = ign.includes(q) ? '' : 'none';
  }});
}}
function sortTable(col, numeric) {{
  const tbody = document.querySelector('#roster tbody');
  const rows = Array.from(tbody.querySelectorAll('tr')).filter(r => r.children.length > 1);
  sortDir[col] = !sortDir[col];
  const asc = sortDir[col];
  rows.sort((a, b) => {{
    const av = a.children[col].getAttribute('data-sort') || '';
    const bv = b.children[col].getAttribute('data-sort') || '';
    if (numeric) return asc ? Number(av) - Number(bv) : Number(bv) - Number(av);
    return asc ? av.localeCompare(bv) : bv.localeCompare(av);
  }});
  rows.forEach(r => tbody.appendChild(r));
}}
</script>
</body>
</html>
"""


def render_comparison_html(
    comparison: ComparisonRecord,
    start_snapshot: SnapshotRecord,
    end_snapshot: SnapshotRecord,
    report: SnapshotDeltaReport,
) -> str:
    """Render a standalone, filterable HTML page comparing two clan reports."""
    creator_label = comparison.created_by_name or "Staff"
    created_date = _format_utc_display(comparison.created_at)
    start_date = _format_utc_display(start_snapshot.created_at)
    end_date = _format_utc_display(end_snapshot.created_at)

    positive_count = sum(1 for e in report.entries if e.delta_deposited > 0)
    zero_count = sum(1 for e in report.entries if e.delta_deposited == 0)
    new_count = sum(1 for e in report.entries if e.is_new)

    rows_html: list[str] = []
    for idx, entry in enumerate(report.entries, start=1):
        escaped_ign = html_lib.escape(entry.ign)
        rank_label = (
            f"R{entry.previous_rank} &rarr; R{entry.rank}"
            if entry.rank_changed and entry.previous_rank is not None
            else f"Rank {entry.rank}"
        )
        start_str = (
            "&mdash;" if entry.start_deposited is None else f"${entry.start_deposited:,}"
        )
        start_sort = -1 if entry.start_deposited is None else entry.start_deposited

        if entry.delta_deposited > 0:
            delta_cls = "money"
            delta_str = f"+${entry.delta_deposited:,}"
        elif entry.delta_deposited < 0:
            delta_cls = "money-neg"
            delta_str = f"-${abs(entry.delta_deposited):,}"
        else:
            delta_cls = "money-zero"
            delta_str = "$0"

        badges: list[str] = []
        if entry.is_new:
            badges.append("<span class='badge new'>NEW</span>")
        if entry.rank_changed:
            badges.append("<span class='badge rankup'>RANK UP</span>")
        status_html = " ".join(badges)

        rows_html.append(
            f"<tr data-delta='{entry.delta_deposited}' data-new='{1 if entry.is_new else 0}' data-rankup='{1 if entry.rank_changed else 0}'>"
            f"<td data-sort='{idx}'>{idx}</td>"
            f"<td class='ign' data-sort='{html_lib.escape(entry.ign.casefold())}'>{escaped_ign}</td>"
            f"<td data-sort='{entry.rank}'><span class='badge r{entry.rank}'>{rank_label}</span></td>"
            f"<td class='num' data-sort='{entry.days}'>{entry.days}</td>"
            f"<td class='num money-zero' data-sort='{start_sort}'>{start_str}</td>"
            f"<td class='num' data-sort='{entry.end_deposited}'>${entry.end_deposited:,}</td>"
            f"<td class='num {delta_cls}' data-sort='{entry.delta_deposited}'>{delta_str}</td>"
            f"<td>{status_html}</td>"
            f"</tr>"
        )

    left_section = ""
    if report.left_members:
        left_items = "".join(
            f"<li><strong>{html_lib.escape(m.ign)}</strong> (Rank {m.rank}, {m.days}d, ${m.total_deposited:,})</li>"
            for m in report.left_members
        )
        left_section = (
            f"<div class='section'><h2>Left / Removed Members ({len(report.left_members)})</h2>"
            f"<ul>{left_items}</ul></div>"
        )

    ignored_section = ""
    if report.ignored_igns:
        ignored_list = ", ".join(html_lib.escape(ign) for ign in report.ignored_igns)
        ignored_section = (
            f"<div class='section'><h2>Ignored Accounts ({len(report.ignored_igns)})</h2>"
            f"<p class='subtitle'>{ignored_list}</p></div>"
        )

    total_sign = "+" if report.total_delta_deposited >= 0 else "-"
    total_cls = "money" if report.total_delta_deposited >= 0 else "money-neg"
    note_card = (
        f"<div class='meta-item'><span>Label</span><strong>{html_lib.escape(comparison.note)}</strong></div>"
        if comparison.note
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Requiem Comparison {html_lib.escape(comparison.comparison_code)}</title>
<style>{_SHARED_CSS}</style>
</head>
<body>
<div class="container">
  <header>
    <h1>
      Weekly Deposit Comparison
      <span class="code-pill">{html_lib.escape(comparison.comparison_code)}</span>
    </h1>
    <div class="subtitle">
      Comparing <strong>{html_lib.escape(start_snapshot.report_code)}</strong> ({html_lib.escape(start_date)})
      &rarr; <strong>{html_lib.escape(end_snapshot.report_code)}</strong> ({html_lib.escape(end_date)})<br>
      Generated on <strong>{html_lib.escape(created_date)}</strong> by <strong>{html_lib.escape(creator_label)}</strong>
    </div>
  </header>

  <div class="cards">
    <div class="meta-item"><span>Total Deposited Delta</span><strong class="{total_cls}">{total_sign}${abs(report.total_delta_deposited):,}</strong></div>
    <div class="meta-item"><span>Members Reported</span><strong>{len(report.entries)}</strong></div>
    <div class="meta-item"><span>Deposited &gt; $0</span><strong class="money">{positive_count}</strong></div>
    <div class="meta-item"><span>$0 Deposited</span><strong>{zero_count}</strong></div>
    <div class="meta-item"><span>New / Left</span><strong>+{new_count} / -{len(report.left_members)}</strong></div>
    {note_card}
  </div>

  <div class="controls">
    <input id="search" type="search" placeholder="Search player IGN..." oninput="applyFilters()">
    <div class="filter-group">
      <button class="filter-btn active" onclick="setFilter('all', this)">All ({len(report.entries)})</button>
      <button class="filter-btn" onclick="setFilter('positive', this)">Deposited &gt; $0 ({positive_count})</button>
      <button class="filter-btn" onclick="setFilter('zero', this)">$0 Deposited ({zero_count})</button>
      <button class="filter-btn" onclick="setFilter('new', this)">New ({new_count})</button>
    </div>
  </div>

  <div class="table-wrap">
    <table id="roster">
      <thead>
        <tr>
          <th onclick="sortTable(0, true)">#</th>
          <th onclick="sortTable(1, false)">Player (IGN)</th>
          <th onclick="sortTable(2, true)">Rank</th>
          <th class="num" onclick="sortTable(3, true)">Days</th>
          <th class="num" onclick="sortTable(4, true)">Start</th>
          <th class="num" onclick="sortTable(5, true)">End</th>
          <th class="num" onclick="sortTable(6, true)">Difference</th>
          <th>Status</th>
        </tr>
      </thead>
      <tbody>
        {"".join(rows_html) or "<tr><td colspan='8' class='empty-row'>No members to compare.</td></tr>"}
      </tbody>
    </table>
  </div>

  {left_section}
  {ignored_section}
</div>
<script>
let sortDir = {{}};
let activeFilter = 'all';
function setFilter(mode, btn) {{
  activeFilter = mode;
  document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
  applyFilters();
}}
function applyFilters() {{
  const q = document.getElementById('search').value.trim().toLowerCase();
  document.querySelectorAll('#roster tbody tr').forEach(r => {{
    if (!r.children[1]) return;
    const ign = r.children[1].textContent.toLowerCase();
    const delta = Number(r.getAttribute('data-delta') || 0);
    const isNew = r.getAttribute('data-new') === '1';
    let matchFilter = true;
    if (activeFilter === 'positive') matchFilter = delta > 0;
    else if (activeFilter === 'zero') matchFilter = delta === 0;
    else if (activeFilter === 'new') matchFilter = isNew;
    r.style.display = (ign.includes(q) && matchFilter) ? '' : 'none';
  }});
}}
function sortTable(col, numeric) {{
  const tbody = document.querySelector('#roster tbody');
  const rows = Array.from(tbody.querySelectorAll('tr')).filter(r => r.children.length > 1);
  sortDir[col] = !sortDir[col];
  const asc = sortDir[col];
  rows.sort((a, b) => {{
    const av = a.children[col].getAttribute('data-sort') || '';
    const bv = b.children[col].getAttribute('data-sort') || '';
    if (numeric) return asc ? Number(av) - Number(bv) : Number(bv) - Number(av);
    return asc ? av.localeCompare(bv) : bv.localeCompare(av);
  }});
  rows.forEach(r => tbody.appendChild(r));
}}
</script>
</body>
</html>
"""


def _not_found_html(title: str) -> str:
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        f"<title>{html_lib.escape(title)}</title><style>{_SHARED_CSS}</style></head>"
        "<body><div class='container'><div class='section'>"
        f"<h1>{html_lib.escape(title)}</h1>"
        "<p class='subtitle'>This report link does not exist or has been removed.</p>"
        "</div></div></body></html>"
    )


def create_web_app(db: ClanDatabase) -> web.Application:
    """Create the aiohttp web application serving formatted clan HTML reports."""
    app = web.Application()

    async def health(_request: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    async def view_report(request: web.Request) -> web.Response:
        token = request.match_info["token"]
        snapshot = db.get_snapshot_by_token(token)
        if snapshot is None:
            return web.Response(
                text=_not_found_html("Report Not Found"),
                status=404,
                content_type="text/html",
            )
        members = db.get_snapshot_members(snapshot.id)
        return web.Response(
            text=render_report_html(snapshot, members),
            status=200,
            content_type="text/html",
        )

    async def view_comparison(request: web.Request) -> web.Response:
        token = request.match_info["token"]
        comparison = db.get_comparison_by_token(token)
        if comparison is None:
            return web.Response(
                text=_not_found_html("Comparison Not Found"),
                status=404,
                content_type="text/html",
            )
        start_snap = db.get_snapshot(comparison.start_snapshot_id)
        end_snap = db.get_snapshot(comparison.end_snapshot_id)
        if start_snap is None or end_snap is None:
            return web.Response(
                text=_not_found_html("Comparison Source Missing"),
                status=404,
                content_type="text/html",
            )
        delta_report = calculate_snapshot_delta(
            db.get_snapshot_members(start_snap.id),
            db.get_snapshot_members(end_snap.id),
            db.list_member_overrides(),
        )
        return web.Response(
            text=render_comparison_html(comparison, start_snap, end_snap, delta_report),
            status=200,
            content_type="text/html",
        )

    app.router.add_get("/health", health)
    app.router.add_get("/reports/{token}", view_report)
    app.router.add_get("/comparisons/{token}", view_comparison)
    return app


class ReportWebServer:
    """Async lifecycle wrapper running the aiohttp HTML report server."""

    def __init__(
        self,
        db: ClanDatabase,
        *,
        host: str = "0.0.0.0",
        port: int = 8080,
    ) -> None:
        self.db = db
        self.host = host
        self.port = port
        self._app = create_web_app(db)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    @property
    def app(self) -> web.Application:
        return self._app

    async def start(self) -> None:
        if self._runner is not None:
            return
        self._runner = web.AppRunner(self._app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.host, self.port)
        await self._site.start()
        logger.info("Report web server listening on http://%s:%d", self.host, self.port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
            self._site = None
