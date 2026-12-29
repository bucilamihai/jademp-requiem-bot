"""Staff-only (Rank 6-7) slash commands for Requiem HTML clan reports and deposit diffs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
import io
import logging

import discord
from discord import app_commands
from discord.ext import commands

from src.config import BotConfig
from src.database import ClanDatabase, ComparisonRecord, SnapshotRecord
from src.logic import SnapshotDeltaReport, calculate_snapshot_delta
from src.scraper import Member, parse_clan_members
from src.web import render_comparison_html, render_report_html

logger = logging.getLogger(__name__)


class StaffAccessError(app_commands.CheckFailure):
    """Raised when an interaction fails staff channel/category or role verification."""


def _iso_to_unix(iso_str: str) -> int:
    try:
        dt = datetime.fromisoformat(iso_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return int(datetime.now(timezone.utc).timestamp())


def check_staff_access(
    channel_id: int | None,
    role_ids: Iterable[int],
    role_names: Iterable[str],
    config: BotConfig,
    *,
    category_id: int | None = None,
) -> tuple[bool, str | None]:
    """Verify whether a caller is allowed to execute staff-only commands.

    Access requires BOTH:
    1. Channel is in ``ALLOWED_STAFF_CHANNELS`` OR its category is in
       ``ALLOWED_STAFF_CATEGORIES``.
    2. Caller holds a role matching ``STAFF_ROLE_IDS`` or ``STAFF_ROLE_NAMES``
       (Rank 6-7 / Leader / Co-leader).
    """
    if not config.allowed_staff_channels and not config.allowed_staff_categories:
        return (
            False,
            "Access denied: configure `ALLOWED_STAFF_CATEGORIES` or `ALLOWED_STAFF_CHANNELS` in `.env`.",
        )

    channel_ok = channel_id is not None and channel_id in config.allowed_staff_channels
    category_ok = (
        category_id is not None and category_id in config.allowed_staff_categories
    )
    if not (channel_ok or category_ok):
        return (
            False,
            "Access denied: this command can only be used inside the authorized Rank 6-7 staff category/channels.",
        )

    caller_role_ids = set(role_ids)
    caller_role_names_lower = {name.casefold() for name in role_names}

    has_role_id = bool(caller_role_ids & config.staff_role_ids)
    has_role_name = bool(caller_role_names_lower & config.staff_role_names_lower)

    if not (has_role_id or has_role_name):
        allowed_labels = (
            ", ".join(sorted(config.staff_role_names)) or "configured Rank 6-7 staff role"
        )
        return (
            False,
            f"Access denied: you need one of the required staff roles ({allowed_labels}).",
        )

    return True, None


def _resolve_category_id(channel: object) -> int | None:
    cat_id = getattr(channel, "category_id", None)
    if isinstance(cat_id, int):
        return cat_id
    parent = getattr(channel, "parent", None)
    parent_cat_id = getattr(parent, "category_id", None)
    return parent_cat_id if isinstance(parent_cat_id, int) else None


def staff_only() -> Callable[[app_commands.Command], app_commands.Command]:
    """App-command check enforcing Rank 6-7 staff category/channel and role."""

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

        category_id = _resolve_category_id(getattr(interaction, "channel", None))
        allowed, reason = check_staff_access(
            interaction.channel_id,
            role_ids,
            role_names,
            config,
            category_id=category_id,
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


def _build_link_view(label: str, url: str | None) -> discord.ui.View | None:
    if not url:
        return None
    view = discord.ui.View()
    view.add_item(
        discord.ui.Button(
            label=label,
            style=discord.ButtonStyle.link,
            url=url,
        )
    )
    return view


def build_report_embed(
    snapshot: SnapshotRecord,
    members: list[Member],
    *,
    report_url: str | None = None,
) -> discord.Embed:
    """Build a structured Discord post embed for a single clan HTML report."""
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

    unix_ts = _iso_to_unix(snapshot.created_at)
    creator_value = (
        f"<@{snapshot.created_by_id}> ({snapshot.created_by_name})"
        if snapshot.created_by_id is not None and snapshot.created_by_name
        else (
            f"<@{snapshot.created_by_id}>"
            if snapshot.created_by_id is not None
            else (snapshot.created_by_name or "Staff")
        )
    )

    title = f"Requiem Clan Report — {snapshot.report_code}"
    if snapshot.note:
        title = f"{title} ({snapshot.note})"

    description_lines = [
        f"**Date:** <t:{unix_ts}:F> (<t:{unix_ts}:R>)",
        f"**Created by:** {creator_value}",
    ]
    if report_url:
        description_lines.append(f"**Full HTML Report:** [Open formatted table]({report_url})")

    embed = discord.Embed(
        title=title[:256],
        description="\n".join(description_lines),
        color=discord.Color.blurple(),
    )
    embed.add_field(name="Report Code", value=f"`{snapshot.report_code}`", inline=True)
    embed.add_field(name="Members", value=f"**{len(members)}**", inline=True)
    embed.add_field(name="Total Deposited", value=f"**`${total_deposited:,}`**", inline=True)
    if rank_breakdown:
        embed.add_field(name="Rank Breakdown", value=rank_breakdown, inline=False)
    if top_lines:
        embed.add_field(name="Top 5 Total Depositors", value="\n".join(top_lines), inline=False)

    embed.set_footer(
        text=f"Code: {snapshot.report_code} • Compare with /compare {snapshot.report_code} <other_code>"
    )
    return embed


def build_comparison_embed(
    comparison: ComparisonRecord,
    start_snap: SnapshotRecord,
    end_snap: SnapshotRecord,
    delta_report: SnapshotDeltaReport,
    *,
    comparison_url: str | None = None,
) -> discord.Embed:
    """Build a structured Discord post embed comparing two clan reports."""
    unix_ts = _iso_to_unix(comparison.created_at)
    start_unix = _iso_to_unix(start_snap.created_at)
    end_unix = _iso_to_unix(end_snap.created_at)

    creator_value = (
        f"<@{comparison.created_by_id}> ({comparison.created_by_name})"
        if comparison.created_by_id is not None and comparison.created_by_name
        else (
            f"<@{comparison.created_by_id}>"
            if comparison.created_by_id is not None
            else (comparison.created_by_name or "Staff")
        )
    )

    positive_count = sum(1 for e in delta_report.entries if e.delta_deposited > 0)
    zero_count = sum(1 for e in delta_report.entries if e.delta_deposited == 0)
    new_count = sum(1 for e in delta_report.entries if e.is_new)

    top_lines = [
        f"`{idx:2d}.` **{entry.ign}** — "
        f"`{'+' if entry.delta_deposited >= 0 else '-'}${abs(entry.delta_deposited):,}`"
        + (" `[NEW]`" if entry.is_new else "")
        for idx, entry in enumerate(delta_report.entries[:10], start=1)
    ]

    title = f"Weekly Deposit Comparison — {comparison.comparison_code}"
    if comparison.note:
        title = f"{title} ({comparison.note})"

    description_lines = [
        f"**Period:** `{start_snap.report_code}` (<t:{start_unix}:d>) → `{end_snap.report_code}` (<t:{end_unix}:d>)",
        f"**Generated:** <t:{unix_ts}:F> by {creator_value}",
    ]
    if comparison_url:
        description_lines.append(
            f"**Full HTML Comparison:** [Open filterable diff table]({comparison_url})"
        )

    total_sign = "+" if delta_report.total_delta_deposited >= 0 else "-"
    embed = discord.Embed(
        title=title[:256],
        description="\n".join(description_lines),
        color=discord.Color.green(),
    )
    embed.add_field(
        name="Total Deposited Difference",
        value=f"**`{total_sign}${abs(delta_report.total_delta_deposited):,}`**",
        inline=True,
    )
    embed.add_field(
        name="Activity",
        value=f"Deposited > $0: **{positive_count}**\n$0 Deposited: **{zero_count}**",
        inline=True,
    )
    embed.add_field(
        name="Roster Changes",
        value=(
            f"Reported: **{len(delta_report.entries)}**\n"
            f"New: **+{new_count}** · Left: **-{len(delta_report.left_members)}**"
            + (f" · Ignored: **{len(delta_report.ignored_igns)}**" if delta_report.ignored_igns else "")
        ),
        inline=True,
    )
    embed.add_field(
        name="Top 10 Weekly Contributors",
        value="\n".join(top_lines) if top_lines else "No members in comparison.",
        inline=False,
    )
    embed.set_footer(
        text=f"{comparison.comparison_code} • {start_snap.report_code} → {end_snap.report_code}"
    )
    return embed


class ClanCog(commands.Cog):
    """Cog exposing focused Rank 6-7 slash commands for HTML clan reports and comparisons."""

    def __init__(
        self,
        bot: commands.Bot,
        db: ClanDatabase,
        config: BotConfig,
    ) -> None:
        self.bot = bot
        self.db = db
        self.config = config

    async def _resolve_output_channel(
        self,
        interaction: discord.Interaction,
    ) -> object | None:
        target_id = self.config.report_output_channel_id
        if target_id is None:
            return interaction.channel

        channel = self.bot.get_channel(target_id)
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(target_id)
            except Exception:
                logger.exception("Failed to fetch REPORT_OUTPUT_CHANNEL_ID=%s", target_id)
                return None
        return channel

    async def _publish_post(
        self,
        target_channel: object,
        *,
        post_title: str,
        embed: discord.Embed,
        view: discord.ui.View | None = None,
        file: discord.File | None = None,
    ) -> str | None:
        """Publish a formatted post to either a ForumChannel or a TextChannel/Thread.

        Returns the published message/thread jump URL if available.
        """
        kwargs: dict[str, object] = {"embed": embed}
        if view is not None:
            kwargs["view"] = view
        if file is not None:
            kwargs["file"] = file

        create_thread = getattr(target_channel, "create_thread", None)
        is_forum = isinstance(target_channel, discord.ForumChannel) or (
            callable(create_thread) and not hasattr(target_channel, "send")
        )
        if is_forum and callable(create_thread):
            created = await create_thread(name=post_title[:100], **kwargs)
            thread_obj = getattr(created, "thread", created)
            return getattr(thread_obj, "jump_url", None)

        send_fn = getattr(target_channel, "send", None)
        if not callable(send_fn):
            raise RuntimeError("Configured REPORT_OUTPUT_CHANNEL_ID cannot receive posts.")

        sent = await send_fn(**kwargs)
        return getattr(sent, "jump_url", None)

    @app_commands.command(
        name="report",
        description="Upload a saved UCP clan HTML file to publish a formatted weekly report.",
    )
    @app_commands.describe(
        file="Saved HTML file from https://ucp.jade.mp/clans/48 (Save As -> Webpage, Complete -> upload only the .html file).",
        label="Optional short label for this report (e.g. 'Week 1 Start' or '29 Dec').",
    )
    @staff_only()
    async def report(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        label: str | None = None,
    ) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)

        try:
            raw_bytes = await file.read()
            html_text = raw_bytes.decode("utf-8", errors="replace")
        except Exception as exc:
            await interaction.followup.send(
                f"Failed to read uploaded file `{file.filename}`: {exc}",
                ephemeral=True,
            )
            return

        members = parse_clan_members(html_text)
        if not members:
            spa_hint = ""
            if "<ucp-root" in html_text.lower():
                spa_hint = (
                    "\n\n**Tip:** It looks like this page was saved as *Webpage, HTML Only* "
                    "(which saves an empty Angular shell). On `ucp.jade.mp/clans/48`, press "
                    "`Ctrl+S`, choose **Webpage, Complete**, and upload only the `.html` file."
                )
            await interaction.followup.send(
                f"Could not find any clan member rows in `{file.filename}`.{spa_hint}",
                ephemeral=True,
            )
            return

        target_channel = await self._resolve_output_channel(interaction)
        if target_channel is None:
            await interaction.followup.send(
                "Could not access `REPORT_OUTPUT_CHANNEL_ID`. Verify the channel ID and bot permissions.",
                ephemeral=True,
            )
            return

        clean_label = (label or "").strip()
        snapshot = self.db.create_snapshot(
            "report",
            members,
            note=clean_label,
            created_by_id=interaction.user.id,
            created_by_name=interaction.user.display_name,
        )

        report_url = self.config.build_report_url(snapshot.web_token)
        embed = build_report_embed(snapshot, members, report_url=report_url)
        view = _build_link_view("Open Full HTML Report", report_url)

        # If no PUBLIC_BASE_URL is configured yet, attach the standalone HTML file as fallback.
        attachment_file: discord.File | None = None
        if not report_url:
            rendered_html = render_report_html(snapshot, members)
            attachment_file = discord.File(
                fp=io.BytesIO(rendered_html.encode("utf-8")),
                filename=f"{snapshot.report_code}.html",
            )

        post_title = (
            f"{snapshot.report_code} — {clean_label}"
            if clean_label
            else f"{snapshot.report_code} — Requiem Clan Report ({len(members)} members)"
        )
        try:
            jump_url = await self._publish_post(
                target_channel,
                post_title=post_title,
                embed=embed,
                view=view,
                file=attachment_file,
            )
        except Exception as exc:
            logger.exception("Failed to publish report post")
            await interaction.followup.send(
                f"Saved report `{snapshot.report_code}` ({len(members)} members), "
                f"but failed to post to the report channel: `{exc}`",
                ephemeral=True,
            )
            return

        confirmation = (
            f"Report **`{snapshot.report_code}`** created (**{len(members)}** members) and posted!"
        )
        if jump_url:
            confirmation += f"\nPost: {jump_url}"
        if report_url:
            confirmation += f"\nHTML Link: {report_url}"
        await interaction.followup.send(confirmation, ephemeral=True)

    @app_commands.command(
        name="compare",
        description="Compute deposited money differences between two saved reports by code/ID.",
    )
    @app_commands.describe(
        start_report="Starting report code or ID (e.g. RPT-0001 or 1).",
        end_report="Ending report code or ID (e.g. RPT-0002 or 2).",
        label="Optional short label (e.g. 'Week 52 Summary').",
    )
    @staff_only()
    async def compare(
        self,
        interaction: discord.Interaction,
        start_report: str,
        end_report: str,
        label: str | None = None,
    ) -> None:
        start_snap = self.db.resolve_snapshot(start_report)
        if start_snap is None:
            await send_ephemeral_error(
                interaction,
                f"Start report `{start_report}` was not found. Use `/reports` to see valid report codes.",
            )
            return

        end_snap = self.db.resolve_snapshot(end_report)
        if end_snap is None:
            await send_ephemeral_error(
                interaction,
                f"End report `{end_report}` was not found. Use `/reports` to see valid report codes.",
            )
            return

        if start_snap.id == end_snap.id:
            await send_ephemeral_error(
                interaction,
                f"Cannot compare `{start_snap.report_code}` with itself. Pick two different reports.",
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)

        target_channel = await self._resolve_output_channel(interaction)
        if target_channel is None:
            await interaction.followup.send(
                "Could not access `REPORT_OUTPUT_CHANNEL_ID`. Verify the channel ID and bot permissions.",
                ephemeral=True,
            )
            return

        start_members = self.db.get_snapshot_members(start_snap.id)
        end_members = self.db.get_snapshot_members(end_snap.id)
        overrides = self.db.list_member_overrides()
        delta_report = calculate_snapshot_delta(start_members, end_members, overrides)

        clean_label = (label or "").strip()
        comparison = self.db.create_comparison(
            start_snap.id,
            end_snap.id,
            created_by_id=interaction.user.id,
            created_by_name=interaction.user.display_name,
            note=clean_label,
        )

        comparison_url = self.config.build_comparison_url(comparison.web_token)
        embed = build_comparison_embed(
            comparison,
            start_snap,
            end_snap,
            delta_report,
            comparison_url=comparison_url,
        )
        view = _build_link_view("Open Full HTML Comparison", comparison_url)

        attachment_file: discord.File | None = None
        if not comparison_url:
            rendered_html = render_comparison_html(
                comparison,
                start_snap,
                end_snap,
                delta_report,
            )
            attachment_file = discord.File(
                fp=io.BytesIO(rendered_html.encode("utf-8")),
                filename=f"{comparison.comparison_code}_{start_snap.report_code}_to_{end_snap.report_code}.html",
            )

        post_title = (
            f"{comparison.comparison_code} — {clean_label}"
            if clean_label
            else f"{comparison.comparison_code} — {start_snap.report_code} → {end_snap.report_code}"
        )
        try:
            jump_url = await self._publish_post(
                target_channel,
                post_title=post_title,
                embed=embed,
                view=view,
                file=attachment_file,
            )
        except Exception as exc:
            logger.exception("Failed to publish comparison post")
            await interaction.followup.send(
                f"Created comparison `{comparison.comparison_code}`, "
                f"but failed to post to the report channel: `{exc}`",
                ephemeral=True,
            )
            return

        confirmation = (
            f"Comparison **`{comparison.comparison_code}`** "
            f"(`{start_snap.report_code}` → `{end_snap.report_code}`) posted!"
        )
        if jump_url:
            confirmation += f"\nPost: {jump_url}"
        if comparison_url:
            confirmation += f"\nHTML Link: {comparison_url}"
        await interaction.followup.send(confirmation, ephemeral=True)

    @app_commands.command(
        name="reports",
        description="List recent saved clan reports and their codes for /compare.",
    )
    @app_commands.describe(limit="How many recent reports to display (1-25, default 10).")
    @staff_only()
    async def reports(
        self,
        interaction: discord.Interaction,
        limit: app_commands.Range[int, 1, 25] = 10,
    ) -> None:
        recent = self.db.list_snapshots(limit=limit)
        if not recent:
            await send_ephemeral_error(
                interaction,
                "No reports saved yet. Upload a saved clan `.html` file with `/report`.",
            )
            return

        lines: list[str] = []
        for snap in recent:
            unix_ts = _iso_to_unix(snap.created_at)
            author = snap.created_by_name or "Staff"
            label_part = f" — *{snap.note}*" if snap.note else ""
            url = self.config.build_report_url(snap.web_token)
            link_part = f" · [HTML]({url})" if url else ""
            lines.append(
                f"- **`{snap.report_code}`**{label_part} — **{snap.member_count}** members · "
                f"<t:{unix_ts}:f> by **{author}**{link_part}"
            )

        embed = discord.Embed(
            title=f"Saved Clan Reports (Latest {len(recent)})",
            description="\n".join(lines),
            color=discord.Color.blurple(),
        )
        embed.set_footer(
            text="Use /compare start_report:<code1> end_report:<code2> to compute deposit differences."
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @app_commands.command(
        name="ignore-member",
        description="Exclude or re-include an IGN (e.g. clan bot/alt) in comparison reports.",
    )
    @app_commands.describe(
        ign="In-game player name.",
        ignored="True to exclude this IGN from /compare reports, False to include it again.",
    )
    @staff_only()
    async def ignore_member(
        self,
        interaction: discord.Interaction,
        ign: str,
        ignored: bool,
    ) -> None:
        try:
            record = self.db.upsert_member_override(ign, ignored_in_reports=ignored)
        except ValueError as exc:
            await send_ephemeral_error(interaction, str(exc))
            return

        status = "excluded from" if record.ignored_in_reports else "included in"
        await interaction.response.send_message(
            f"**{record.ign}** is now **{status}** comparison reports.",
            ephemeral=True,
        )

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
        )
    )
