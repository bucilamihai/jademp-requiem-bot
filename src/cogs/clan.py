"""Staff-only slash commands for Requiem clan tracking."""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Sequence
import html as html_lib
import io
import logging

import discord
from discord import app_commands
from discord.ext import commands

from src.config import BotConfig
from src.database import ClanDatabase, RankRule, SnapshotRecord
from src.logic import (
    DiscordUserRecord,
    RankUpCandidate,
    SnapshotDeltaReport,
    SyncSummary,
    calculate_snapshot_delta,
    find_eligible_rankups,
    match_members_to_discord,
)
from src.scraper import (
    Member,
    UCPClient,
    UCPFetchError,
    UCPSessionExpiredError,
    parse_clan_members,
    parse_roster_input,
)

logger = logging.getLogger(__name__)

RosterFetcher = Callable[[], Awaitable[list[Member]]]

PERIOD_CHOICES: list[app_commands.Choice[str]] = [
    app_commands.Choice(name="start", value="start"),
    app_commands.Choice(name="end", value="end"),
    app_commands.Choice(name="manual", value="manual"),
]


class StaffAccessError(app_commands.CheckFailure):
    """Raised when an interaction fails staff channel or role verification."""


def check_staff_access(
    channel_id: int | None,
    role_ids: Iterable[int],
    role_names: Iterable[str],
    config: BotConfig,
) -> tuple[bool, str | None]:
    """Verify whether a caller is allowed to execute staff-only commands.

    Returns ``(True, None)`` when authorized, or ``(False, reason)`` otherwise.
    """
    if not config.allowed_staff_channels:
        return (
            False,
            "Access denied: no staff channels are configured (`ALLOWED_STAFF_CHANNELS`).",
        )

    if channel_id is None or channel_id not in config.allowed_staff_channels:
        return (
            False,
            "Access denied: this command can only be used in an authorized staff channel.",
        )

    caller_role_ids = set(role_ids)
    caller_role_names_lower = {name.casefold() for name in role_names}

    has_role_id = bool(caller_role_ids & config.staff_role_ids)
    has_role_name = bool(caller_role_names_lower & config.staff_role_names_lower)

    if not (has_role_id or has_role_name):
        allowed_labels = ", ".join(sorted(config.staff_role_names)) or "configured staff role"
        return (
            False,
            f"Access denied: you need one of the required staff roles ({allowed_labels}).",
        )

    return True, None


def staff_only() -> Callable[[app_commands.Command], app_commands.Command]:
    """App-command check enforcing staff channel and Leader/Co-leader role."""

    async def predicate(interaction: discord.Interaction) -> bool:
        config: BotConfig = interaction.client.config  # type: ignore[attr-defined]
        user = interaction.user

        if not isinstance(user, discord.Member):
            roles = getattr(user, "roles", None)
            if roles is None:
                raise StaffAccessError(
                    "Access denied: this command must be run inside a server staff channel."
                )
            role_ids = [r.id for r in roles]
            role_names = [r.name for r in roles]
        else:
            role_ids = [r.id for r in user.roles]
            role_names = [r.name for r in user.roles]

        allowed, reason = check_staff_access(
            interaction.channel_id,
            role_ids,
            role_names,
            config,
        )
        if not allowed:
            raise StaffAccessError(reason or "Access denied.")
        return True

    return app_commands.check(predicate)


async def send_ephemeral_error(
    interaction: discord.Interaction,
    message: str,
) -> None:
    """Safely send an ephemeral error message regardless of response state."""
    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)


def format_delta_report_text(
    start_snapshot: SnapshotRecord,
    end_snapshot: SnapshotRecord,
    report: SnapshotDeltaReport,
) -> str:
    """Format a complete member-by-member deposit delta report for file attachment."""
    lines = [
        f"Requiem Clan Report: Snapshot #{start_snapshot.id} ({start_snapshot.period_type}, {start_snapshot.created_at})",
        f"                  -> Snapshot #{end_snapshot.id} ({end_snapshot.period_type}, {end_snapshot.created_at})",
        f"Members reported: {len(report.entries)} | Left: {len(report.left_members)} | Ignored: {len(report.ignored_igns)}",
        f"Total deposited delta: ${report.total_delta_deposited:,}",
        "",
        f"{'#':>3}  {'IGN':<22}  {'Rank':>6}  {'Days':>4}  {'Delta':>14}  {'Total':>14}  {'Status'}",
        "-" * 80,
    ]
    for idx, entry in enumerate(report.entries, start=1):
        rank_label = (
            f"{entry.previous_rank}->{entry.rank}"
            if entry.rank_changed and entry.previous_rank is not None
            else str(entry.rank)
        )
        delta_sign = "+" if entry.delta_deposited >= 0 else "-"
        delta_str = f"{delta_sign}${abs(entry.delta_deposited):,}"
        total_str = f"${entry.end_deposited:,}"
        status = "NEW" if entry.is_new else ("RANK UP" if entry.rank_changed else "")
        lines.append(
            f"{idx:3d}  {entry.ign:<22}  {rank_label:>6}  {entry.days:4d}  "
            f"{delta_str:>14}  {total_str:>14}  {status}"
        )

    if report.left_members:
        lines.append("")
        lines.append("Left / Removed Members:")
        for member in report.left_members:
            lines.append(
                f"  - {member.ign} (Rank {member.rank}, {member.days}d, ${member.total_deposited:,})"
            )

    if report.ignored_igns:
        lines.append("")
        lines.append("Ignored Accounts: " + ", ".join(report.ignored_igns))

    return "\n".join(lines)


def format_snapshot_html(
    snapshot: SnapshotRecord,
    members: Sequence[Member],
) -> str:
    """Render a self-contained, searchable HTML report for a single snapshot."""
    sorted_members = sorted(
        members,
        key=lambda m: (-m.rank, -m.total_deposited, m.ign.casefold()),
    )
    total_deposited = sum(m.total_deposited for m in sorted_members)
    rank_counts = Counter(m.rank for m in sorted_members)
    rank_summary = " &middot; ".join(
        f"R{rank}: {count}" for rank, count in sorted(rank_counts.items(), reverse=True)
    )

    rows_html: list[str] = []
    for idx, member in enumerate(sorted_members, start=1):
        escaped_ign = html_lib.escape(member.ign)
        rows_html.append(
            f"<tr>"
            f"<td data-sort='{idx}'>{idx}</td>"
            f"<td class='ign' data-sort='{html_lib.escape(member.ign.casefold())}'>{escaped_ign}</td>"
            f"<td data-sort='{member.rank}'><span class='badge r{member.rank}'>Rank {member.rank}</span></td>"
            f"<td class='num' data-sort='{member.days}'>{member.days}</td>"
            f"<td class='num money' data-sort='{member.total_deposited}'>${member.total_deposited:,}</td>"
            f"</tr>"
        )

    note_block = (
        f"<div class='meta-item'><span>Note</span><strong>{html_lib.escape(snapshot.note)}</strong></div>"
        if snapshot.note
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Requiem Snapshot #{snapshot.id}</title>
<style>
  :root {{
    --bg: #0f1117;
    --card: #181b24;
    --border: #2a2f3d;
    --text: #e6e8ef;
    --muted: #9aa3b2;
    --accent: #5865f2;
    --green: #3ba55d;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 24px;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  }}
  .container {{ max-width: 960px; margin: 0 auto; }}
  h1 {{ margin: 0 0 6px; font-size: 1.6rem; }}
  .subtitle {{ color: var(--muted); margin-bottom: 20px; font-size: 0.92rem; }}
  .cards {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
    gap: 12px;
    margin-bottom: 18px;
  }}
  .meta-item {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 12px 14px;
  }}
  .meta-item span {{
    display: block;
    font-size: 0.78rem;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.04em;
    margin-bottom: 4px;
  }}
  .meta-item strong {{ font-size: 1.05rem; }}
  .controls {{
    display: flex;
    gap: 12px;
    align-items: center;
    margin-bottom: 14px;
    flex-wrap: wrap;
  }}
  #search {{
    flex: 1;
    min-width: 220px;
    padding: 10px 12px;
    border-radius: 8px;
    border: 1px solid var(--border);
    background: var(--card);
    color: var(--text);
    font-size: 0.95rem;
  }}
  .table-wrap {{
    background: var(--card);
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow-x: auto;
  }}
  table {{ width: 100%; border-collapse: collapse; font-size: 0.94rem; }}
  th, td {{ padding: 10px 14px; text-align: left; border-bottom: 1px solid var(--border); }}
  th {{
    background: #131620;
    color: var(--muted);
    font-weight: 600;
    cursor: pointer;
    user-select: none;
    white-space: nowrap;
  }}
  th:hover {{ color: var(--text); }}
  tr:last-child td {{ border-bottom: none; }}
  tr:hover td {{ background: rgba(88, 101, 242, 0.08); }}
  .num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  .money {{ color: #6ee7b7; font-weight: 600; }}
  .ign {{ font-weight: 600; }}
  .badge {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.8rem;
    font-weight: 600;
    background: #2b3040;
  }}
  .badge.r7 {{ background: #7c2d12; color: #fed7aa; }}
  .badge.r6 {{ background: #4c1d95; color: #ddd6fe; }}
  .badge.r5, .badge.r4, .badge.r3 {{ background: #1e3a8a; color: #bfdbfe; }}
  .badge.r2 {{ background: #064e3b; color: #a7f3d0; }}
</style>
</head>
<body>
<div class="container">
  <h1>Requiem Clan Snapshot #{snapshot.id}</h1>
  <div class="subtitle">UTC {html_lib.escape(snapshot.created_at)} &middot; {rank_summary or 'No members'}</div>
  <div class="cards">
    <div class="meta-item"><span>Type</span><strong>{html_lib.escape(snapshot.period_type)}</strong></div>
    <div class="meta-item"><span>Members</span><strong>{len(sorted_members)}</strong></div>
    <div class="meta-item"><span>Total Deposited</span><strong>${total_deposited:,}</strong></div>
    {note_block}
  </div>
  <div class="controls">
    <input id="search" type="search" placeholder="Filter by player IGN..." oninput="filterRows()">
  </div>
  <div class="table-wrap">
    <table id="roster">
      <thead>
        <tr>
          <th onclick="sortTable(0, true)">#</th>
          <th onclick="sortTable(1, false)">Player (IGN)</th>
          <th onclick="sortTable(2, true)">Rank</th>
          <th class="num" onclick="sortTable(3, true)">Days</th>
          <th class="num" onclick="sortTable(4, true)">Deposited</th>
        </tr>
      </thead>
      <tbody>
        {"".join(rows_html)}
      </tbody>
    </table>
  </div>
</div>
<script>
let sortDir = {{}};
function filterRows() {{
  const q = document.getElementById('search').value.trim().toLowerCase();
  const rows = document.querySelectorAll('#roster tbody tr');
  rows.forEach(r => {{
    const ign = r.children[1].textContent.toLowerCase();
    r.style.display = ign.includes(q) ? '' : 'none';
  }});
}}
function sortTable(col, numeric) {{
  const tbody = document.querySelector('#roster tbody');
  const rows = Array.from(tbody.querySelectorAll('tr'));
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


def format_rules_lines(rules: Sequence[RankRule]) -> str:
    """Format configured rank rules as a readable bullet list."""
    if not rules:
        return "No rank rules configured yet. Use `/config-rank` to add one."
    return "\n".join(
        f"- **Rank {rule.target_rank}**: {rule.min_days} days & `${rule.min_deposited:,}` deposited"
        for rule in rules
    )


def format_rankups_lines(candidates: Sequence[RankUpCandidate]) -> str:
    """Format eligible rank-up candidates for a Discord embed."""
    if not candidates:
        return "No clan members currently meet the requirements for their next rank."

    lines: list[str] = []
    for candidate in candidates:
        mention = f" (<@{candidate.discord_id}>)" if candidate.discord_id else ""
        lines.append(
            f"- **{candidate.member.ign}**{mention}: "
            f"Rank {candidate.current_rank} → **{candidate.target_rank}** "
            f"({candidate.member.days}/{candidate.required_days}d, "
            f"`${candidate.member.total_deposited:,}` / `${candidate.required_deposited:,}`)"
        )
    return "\n".join(lines)


def format_sync_lines(summary: SyncSummary) -> tuple[str, str]:
    """Return (stats_text, unmatched_text) for `/sync-members` embeds."""
    by_method: dict[str, int] = {}
    for item in summary.matched:
        method = item.matched_via or "unknown"
        by_method[method] = by_method.get(method, 0) + 1

    stats = (
        f"**Matched:** {len(summary.matched)} "
        f"(override: {by_method.get('override', 0)}, "
        f"normalized: {by_method.get('normalized', 0)}, "
        f"relaxed: {by_method.get('relaxed', 0)})\n"
        f"**Unmatched Clan IGNs:** {len(summary.unmatched_clan_members)}\n"
        f"**Ignored Accounts:** {len(summary.ignored_members)}"
    )

    if not summary.unmatched_clan_members:
        unmatched = "All non-ignored clan members were matched to a Discord account."
    else:
        shown = summary.unmatched_clan_members[:25]
        unmatched = ", ".join(f"`{m.ign}`" for m in shown)
        remaining = len(summary.unmatched_clan_members) - len(shown)
        if remaining > 0:
            unmatched += f" … and {remaining} more"

    return stats, unmatched


class ClanCog(commands.Cog):
    """Cog exposing Requiem clan management slash commands."""

    def __init__(
        self,
        bot: commands.Bot,
        db: ClanDatabase,
        config: BotConfig,
        *,
        roster_fetcher: RosterFetcher | None = None,
        ucp_client: UCPClient | None = None,
    ) -> None:
        self.bot = bot
        self.db = db
        self.config = config
        self._roster_fetcher = roster_fetcher
        self.ucp_client = ucp_client or UCPClient(
            config.ucp_clan_url,
            session_cookie=config.ucp_session_cookie,
            api_url=config.ucp_api_url,
            cache_ttl_seconds=config.ucp_cache_ttl_seconds,
        )

    async def _load_fixture_roster(self) -> list[Member]:
        """Read clan roster from the local sanitized HTML fixture."""
        fixture_path = self.config.ucp_fixture_path
        if not fixture_path.is_file():
            raise FileNotFoundError(f"UCP fixture file not found: {fixture_path}")
        html = fixture_path.read_text(encoding="utf-8")
        return parse_clan_members(html)

    async def fetch_roster(self, *, force_refresh: bool = False) -> list[Member]:
        """Fetch the current clan member roster from live UCP, fixture, or custom fetcher."""
        if self._roster_fetcher is not None:
            return await self._roster_fetcher()
        if self.config.ucp_source == "fixture":
            return await self._load_fixture_roster()
        return await self.ucp_client.fetch_members(force_refresh=force_refresh)

    def _resolve_report_snapshots(
        self,
        start_id: int | None,
        end_id: int | None,
    ) -> tuple[SnapshotRecord | None, SnapshotRecord | None, str | None]:
        """Resolve start and end snapshots for `/raport`."""
        if start_id is not None and end_id is not None:
            start_snap = self.db.get_snapshot(start_id)
            end_snap = self.db.get_snapshot(end_id)
            if start_snap is None:
                return None, None, f"Start snapshot `#{start_id}` was not found."
            if end_snap is None:
                return None, None, f"End snapshot `#{end_id}` was not found."
            return start_snap, end_snap, None

        if start_id is not None:
            start_snap = self.db.get_snapshot(start_id)
            if start_snap is None:
                return None, None, f"Start snapshot `#{start_id}` was not found."
            end_snap = self.db.get_latest_snapshot("end") or self.db.get_latest_snapshot()
            if end_snap is None or end_snap.id == start_snap.id:
                return None, None, "No newer snapshot available to compare against."
            return start_snap, end_snap, None

        if end_id is not None:
            end_snap = self.db.get_snapshot(end_id)
            if end_snap is None:
                return None, None, f"End snapshot `#{end_id}` was not found."
            start_snap = self.db.get_latest_snapshot("start")
            if start_snap is None or start_snap.id == end_snap.id:
                recent = [s for s in self.db.list_snapshots(limit=10) if s.id < end_snap.id]
                start_snap = recent[0] if recent else None
            if start_snap is None:
                return None, None, "No earlier snapshot found to compare against."
            return start_snap, end_snap, None

        # Neither ID provided: prefer latest start + latest end (if end came after start).
        latest_start = self.db.get_latest_snapshot("start")
        latest_end = self.db.get_latest_snapshot("end")
        if latest_start is not None and latest_end is not None and latest_end.id > latest_start.id:
            return latest_start, latest_end, None

        recent = self.db.list_snapshots(limit=2)
        if len(recent) < 2:
            return (
                None,
                None,
                "At least two snapshots are required to generate a report. Run `/makesnapshot` first.",
            )
        return recent[1], recent[0], None

    @app_commands.command(
        name="makesnapshot",
        description="Capture and save a clan roster snapshot.",
    )
    @app_commands.describe(
        type="Snapshot period type (start, end, or manual).",
        force_refresh="Bypass the 5-minute UCP cache and fetch fresh live data.",
    )
    @app_commands.choices(type=PERIOD_CHOICES)
    @staff_only()
    async def makesnapshot(
        self,
        interaction: discord.Interaction,
        type: app_commands.Choice[str] | None = None,
        force_refresh: bool = False,
    ) -> None:
        period_type = type.value if type is not None else "manual"
        await interaction.response.defer(thinking=True)

        try:
            members = await self.fetch_roster(force_refresh=force_refresh)
        except UCPSessionExpiredError as exc:
            logger.warning("UCP session expired during /makesnapshot: %s", exc)
            alert = discord.Embed(
                title="UCP Session Expired",
                description=(
                    f"{exc}\n\n"
                    "Update `UCP_SESSION_COOKIE` in `.env` and restart the bot, "
                    "or use `/import-text` as a temporary manual fallback."
                ),
                color=discord.Color.red(),
            )
            await interaction.followup.send(embed=alert)
            return
        except UCPFetchError as exc:
            logger.error("UCP fetch failed during /makesnapshot: %s", exc)
            alert = discord.Embed(
                title="UCP Fetch Failed",
                description=(
                    f"{exc}\n\n"
                    "You can retry shortly or use `/import-text` to import the roster manually."
                ),
                color=discord.Color.orange(),
            )
            await interaction.followup.send(embed=alert)
            return
        except Exception as exc:
            logger.exception("Failed to fetch clan roster for /makesnapshot")
            await interaction.followup.send(
                f"Failed to fetch clan roster: {exc}",
                ephemeral=True,
            )
            return

        if not members:
            await interaction.followup.send(
                "No clan members were parsed from the roster source.",
                ephemeral=True,
            )
            return

        snapshot = self.db.create_snapshot(period_type, members, note="slash:/makesnapshot")
        total_deposited = sum(m.total_deposited for m in members)

        embed = discord.Embed(
            title=f"Snapshot #{snapshot.id} Saved",
            color=discord.Color.green(),
        )
        embed.add_field(name="Type", value=f"`{snapshot.period_type}`", inline=True)
        embed.add_field(name="Members", value=str(snapshot.member_count), inline=True)
        embed.add_field(name="Total Clan Deposits", value=f"`${total_deposited:,}`", inline=True)
        embed.set_footer(text=f"UTC {snapshot.created_at}")

        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name="snapshots",
        description="List saved snapshots or export a snapshot's roster as a formatted HTML file.",
    )
    @app_commands.describe(
        snapshot_id="Snapshot ID to inspect (attaches a formatted HTML roster file).",
        latest="Set True to inspect the most recent snapshot directly.",
    )
    @staff_only()
    async def snapshots(
        self,
        interaction: discord.Interaction,
        snapshot_id: int | None = None,
        latest: bool = False,
    ) -> None:
        if snapshot_id is None and not latest:
            recent = self.db.list_snapshots(limit=15)
            if not recent:
                await send_ephemeral_error(
                    interaction,
                    "No snapshots saved yet. Run `/makesnapshot` first.",
                )
                return

            lines = [
                f"- **`#{snap.id}`** (`{snap.period_type}`) — **{snap.member_count}** members · `{snap.created_at[:19].replace('T', ' ')} UTC`"
                for snap in recent
            ]
            embed = discord.Embed(
                title=f"Saved Snapshots (Latest {len(recent)})",
                description="\n".join(lines),
                color=discord.Color.blurple(),
            )
            embed.set_footer(
                text="Use /snapshots snapshot_id:<id> or /snapshots latest:True to open the formatted HTML table."
            )
            await interaction.response.send_message(embed=embed)
            return

        snapshot = (
            self.db.get_snapshot(snapshot_id)
            if snapshot_id is not None
            else self.db.get_latest_snapshot()
        )
        if snapshot is None:
            msg = (
                f"Snapshot `#{snapshot_id}` was not found."
                if snapshot_id is not None
                else "No snapshots saved yet. Run `/makesnapshot` first."
            )
            await send_ephemeral_error(interaction, msg)
            return

        members = self.db.get_snapshot_members(snapshot.id)
        total_deposited = sum(m.total_deposited for m in members)
        rank_counts = Counter(m.rank for m in members)
        rank_breakdown = " · ".join(
            f"R{rank}: **{count}**"
            for rank, count in sorted(rank_counts.items(), reverse=True)
        )
        top_members = sorted(
            members,
            key=lambda m: (-m.total_deposited, -m.rank, m.ign.casefold()),
        )[:5]
        top_lines = [
            f"`{idx}.` **{m.ign}** (R{m.rank}, {m.days}d) — `${m.total_deposited:,}`"
            for idx, m in enumerate(top_members, start=1)
        ]

        embed = discord.Embed(
            title=f"Snapshot #{snapshot.id} Roster",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="Type", value=f"`{snapshot.period_type}`", inline=True)
        embed.add_field(name="Members", value=str(len(members)), inline=True)
        embed.add_field(name="Total Deposited", value=f"`${total_deposited:,}`", inline=True)
        if rank_breakdown:
            embed.add_field(name="Ranks", value=rank_breakdown, inline=False)
        if top_lines:
            embed.add_field(name="Top 5 Depositors", value="\n".join(top_lines), inline=False)
        embed.set_footer(
            text=f"UTC {snapshot.created_at} • Open the attached HTML file for the full searchable table"
        )

        html_content = format_snapshot_html(snapshot, members)
        html_file = discord.File(
            fp=io.BytesIO(html_content.encode("utf-8")),
            filename=f"snapshot_{snapshot.id}.html",
        )
        await interaction.response.send_message(embed=embed, file=html_file)

    @app_commands.command(
        name="raport",
        description="Compare two snapshots and generate a deposit delta report.",
    )
    @app_commands.describe(
        start_id="Starting snapshot ID (optional; defaults to latest start/previous snapshot).",
        end_id="Ending snapshot ID (optional; defaults to latest end/newest snapshot).",
    )
    @staff_only()
    async def raport(
        self,
        interaction: discord.Interaction,
        start_id: int | None = None,
        end_id: int | None = None,
    ) -> None:
        start_snap, end_snap, error = self._resolve_report_snapshots(start_id, end_id)
        if error or start_snap is None or end_snap is None:
            await send_ephemeral_error(interaction, error or "Unable to resolve snapshots.")
            return

        start_members = self.db.get_snapshot_members(start_snap.id)
        end_members = self.db.get_snapshot_members(end_snap.id)
        overrides = self.db.list_member_overrides()
        report = calculate_snapshot_delta(start_members, end_members, overrides)

        new_count = sum(1 for entry in report.entries if entry.is_new)
        top_lines = [
            f"`{idx:2d}.` **{entry.ign}** — "
            f"`{'+' if entry.delta_deposited >= 0 else '-'}${abs(entry.delta_deposited):,}`"
            + (" `[NEW]`" if entry.is_new else "")
            for idx, entry in enumerate(report.entries[:10], start=1)
        ]

        embed = discord.Embed(
            title=f"Clan Deposit Report (#{start_snap.id} → #{end_snap.id})",
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Period",
            value=f"Start: `#{start_snap.id}` ({start_snap.period_type})\nEnd: `#{end_snap.id}` ({end_snap.period_type})",
            inline=True,
        )
        embed.add_field(
            name="Summary",
            value=(
                f"Members: **{len(report.entries)}** (New: **{new_count}**)\n"
                f"Left: **{len(report.left_members)}** | Ignored: **{len(report.ignored_igns)}**\n"
                f"Total Delta: **`${report.total_delta_deposited:,}`**"
            ),
            inline=True,
        )
        embed.add_field(
            name="Top Contributors",
            value="\n".join(top_lines) if top_lines else "No members in report.",
            inline=False,
        )

        report_text = format_delta_report_text(start_snap, end_snap, report)
        report_file = discord.File(
            fp=io.BytesIO(report_text.encode("utf-8")),
            filename=f"raport_{start_snap.id}_to_{end_snap.id}.txt",
        )
        await interaction.response.send_message(embed=embed, file=report_file)

    @app_commands.command(
        name="sync-members",
        description="Match clan IGNs to Discord server members.",
    )
    @app_commands.describe(
        save_matches="Save newly matched IGN -> Discord ID mappings into member overrides.",
    )
    @staff_only()
    async def sync_members(
        self,
        interaction: discord.Interaction,
        save_matches: bool = False,
    ) -> None:
        guild = interaction.guild
        if guild is None:
            await send_ephemeral_error(
                interaction, "This command can only be used inside a Discord server."
            )
            return

        await interaction.response.defer(thinking=True)

        latest = self.db.get_latest_snapshot()
        if latest is not None:
            clan_members = self.db.get_snapshot_members(latest.id)
            source_label = f"Snapshot #{latest.id}"
        else:
            try:
                clan_members = await self.fetch_roster()
            except Exception as exc:
                await interaction.followup.send(
                    f"No snapshots saved and live/fixture fetch failed: {exc}",
                    ephemeral=True,
                )
                return
            source_label = "Current roster"

        discord_users = [
            DiscordUserRecord(
                discord_id=member.id,
                username=member.name,
                display_name=member.display_name,
                global_name=getattr(member, "global_name", None),
            )
            for member in guild.members
            if not member.bot
        ]
        overrides = self.db.list_member_overrides()
        summary = match_members_to_discord(clan_members, discord_users, overrides)

        saved_count = 0
        if save_matches:
            for item in summary.matched:
                if item.discord_id is not None and item.matched_via != "override":
                    self.db.upsert_member_override(
                        item.member.ign,
                        discord_id=item.discord_id,
                    )
                    saved_count += 1

        stats_text, unmatched_text = format_sync_lines(summary)
        embed = discord.Embed(
            title="Clan ↔ Discord Member Sync",
            description=f"Source: **{source_label}** ({len(clan_members)} clan members vs {len(discord_users)} server members)",
            color=discord.Color.teal(),
        )
        embed.add_field(name="Results", value=stats_text, inline=False)
        embed.add_field(name="Unmatched Clan IGNs", value=unmatched_text, inline=False)
        if save_matches:
            embed.set_footer(text=f"Saved {saved_count} newly matched overrides to database.")

        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name="rankups",
        description="List clan members eligible for a rank promotion.",
    )
    @app_commands.describe(
        snapshot_id="Optional snapshot ID to evaluate (defaults to latest snapshot)."
    )
    @staff_only()
    async def rankups(
        self,
        interaction: discord.Interaction,
        snapshot_id: int | None = None,
    ) -> None:
        rules = self.db.list_rank_rules()
        if not rules:
            await send_ephemeral_error(
                interaction,
                "No rank rules are configured yet. Use `/config-rank` first.",
            )
            return

        snapshot = (
            self.db.get_snapshot(snapshot_id)
            if snapshot_id is not None
            else self.db.get_latest_snapshot()
        )
        if snapshot is None:
            msg = (
                f"Snapshot `#{snapshot_id}` was not found."
                if snapshot_id is not None
                else "No snapshots found yet. Run `/makesnapshot` first."
            )
            await send_ephemeral_error(interaction, msg)
            return

        members = self.db.get_snapshot_members(snapshot.id)
        overrides = self.db.list_member_overrides()
        candidates = find_eligible_rankups(members, rules, overrides)

        body = format_rankups_lines(candidates)
        if len(body) > 3900:
            body = body[:3850] + "\n… *(truncated)*"

        embed = discord.Embed(
            title=f"Rank-Up Eligibility (Snapshot #{snapshot.id})",
            description=body,
            color=discord.Color.gold() if candidates else discord.Color.light_grey(),
        )
        embed.set_footer(
            text=f"{len(candidates)} eligible member(s) | {len(rules)} rank rule(s) active"
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(
        name="config-rank",
        description="Configure minimum days and deposited money required for a target rank.",
    )
    @app_commands.describe(
        rank="Target rank being promoted to (must be >= 2).",
        min_days="Minimum whole days in clan required.",
        min_deposited="Minimum total dollar amount deposited required.",
    )
    @staff_only()
    async def config_rank(
        self,
        interaction: discord.Interaction,
        rank: app_commands.Range[int, 2, 7],
        min_days: app_commands.Range[int, 0, 10000],
        min_deposited: app_commands.Range[int, 0, 10_000_000_000],
    ) -> None:
        try:
            rule = self.db.set_rank_rule(
                target_rank=rank,
                min_days=min_days,
                min_deposited=min_deposited,
            )
        except ValueError as exc:
            await send_ephemeral_error(interaction, str(exc))
            return

        all_rules = self.db.list_rank_rules()
        embed = discord.Embed(
            title=f"Rank {rule.target_rank} Rule Updated",
            description=(
                f"Promotion to **Rank {rule.target_rank}** now requires "
                f"**{rule.min_days} days** and **`${rule.min_deposited:,}`** deposited."
            ),
            color=discord.Color.blue(),
        )
        embed.add_field(
            name="All Active Rank Rules",
            value=format_rules_lines(all_rules),
            inline=False,
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(
        name="import-text",
        description="Manually import a clan roster from pasted HTML/text or an uploaded file.",
    )
    @app_commands.describe(
        type="Snapshot period type (default: manual).",
        content="Pasted UCP HTML or plain-text table rows (tab/pipe/semicolon separated).",
        file="Optional .html or .txt file attachment containing the clan roster.",
    )
    @app_commands.choices(type=PERIOD_CHOICES)
    @staff_only()
    async def import_text(
        self,
        interaction: discord.Interaction,
        type: app_commands.Choice[str] | None = None,
        content: str | None = None,
        file: discord.Attachment | None = None,
    ) -> None:
        if not content and file is None:
            await send_ephemeral_error(
                interaction,
                "Provide either `content` (pasted HTML/text) or a `file` attachment.",
            )
            return

        await interaction.response.defer(thinking=True)

        raw_text = content or ""
        if file is not None:
            try:
                raw_bytes = await file.read()
                raw_text = raw_bytes.decode("utf-8", errors="replace")
            except Exception as exc:
                await interaction.followup.send(
                    f"Failed to read uploaded attachment: {exc}",
                    ephemeral=True,
                )
                return

        members = parse_roster_input(raw_text)
        if not members:
            await interaction.followup.send(
                "Could not parse any clan members from the provided HTML or text.",
                ephemeral=True,
            )
            return

        period_type = type.value if type is not None else "manual"
        snapshot = self.db.create_snapshot(
            period_type,
            members,
            note="slash:/import-text",
        )
        embed = discord.Embed(
            title=f"Imported Snapshot #{snapshot.id}",
            description=f"Parsed and saved **{snapshot.member_count}** clan members.",
            color=discord.Color.green(),
        )
        embed.add_field(name="Type", value=f"`{snapshot.period_type}`", inline=True)
        embed.add_field(
            name="Source",
            value=file.filename if file is not None else "Pasted text",
            inline=True,
        )
        await interaction.followup.send(embed=embed)

    @app_commands.command(
        name="member-override",
        description="Set a manual Discord mapping or ignore flag for a clan IGN.",
    )
    @app_commands.describe(
        ign="In-game player name.",
        discord_user="Optional Discord member to bind to this IGN.",
        ignored="Whether to exclude this IGN from reports and rank-ups.",
    )
    @staff_only()
    async def member_override(
        self,
        interaction: discord.Interaction,
        ign: str,
        discord_user: discord.Member | None = None,
        ignored: bool | None = None,
    ) -> None:
        if discord_user is None and ignored is None:
            await send_ephemeral_error(
                interaction,
                "Specify at least one of `discord_user` or `ignored`.",
            )
            return

        kwargs: dict[str, object] = {}
        if discord_user is not None:
            kwargs["discord_id"] = discord_user.id
        if ignored is not None:
            kwargs["ignored_in_reports"] = ignored

        try:
            record = self.db.upsert_member_override(ign, **kwargs)  # type: ignore[arg-type]
        except ValueError as exc:
            await send_ephemeral_error(interaction, str(exc))
            return

        discord_label = f"<@{record.discord_id}>" if record.discord_id else "Not set"
        embed = discord.Embed(
            title=f"Member Override Updated: {record.ign}",
            color=discord.Color.blue(),
        )
        embed.add_field(name="Discord Account", value=discord_label, inline=True)
        embed.add_field(
            name="Ignored in Reports",
            value="Yes" if record.ignored_in_reports else "No",
            inline=True,
        )
        await interaction.response.send_message(embed=embed)

    async def cog_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        """Handle staff guard failures and unexpected errors with ephemeral responses."""
        if isinstance(error, app_commands.CheckFailure):
            await send_ephemeral_error(interaction, str(error))
            return

        logger.exception("Unhandled error in ClanCog command", exc_info=error)
        await send_ephemeral_error(
            interaction,
            "An unexpected error occurred while executing this command.",
        )


async def setup(bot: commands.Bot) -> None:
    """Extension entrypoint used by `bot.load_extension('src.cogs.clan')`."""
    await bot.add_cog(
        ClanCog(
            bot,
            bot.db,  # type: ignore[attr-defined]
            bot.config,  # type: ignore[attr-defined]
            roster_fetcher=getattr(bot, "roster_fetcher", None),
            ucp_client=getattr(bot, "ucp_client", None),
        )
    )
