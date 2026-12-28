"""Main entrypoint and weekly snapshot scheduler for the jade.mp Requiem Discord bot."""

from __future__ import annotations

from datetime import date, datetime, timezone
import logging

import discord
from discord import app_commands
from discord.ext import commands, tasks

from src.cogs.clan import RosterFetcher, send_ephemeral_error
from src.config import BotConfig, load_config
from src.database import ClanDatabase, SnapshotRecord
from src.scraper import (
    Member,
    UCPClient,
    UCPFetchError,
    UCPSessionExpiredError,
    parse_clan_members,
)

logger = logging.getLogger(__name__)


def _snapshot_utc_date(snapshot: SnapshotRecord | None) -> date | None:
    if snapshot is None:
        return None
    try:
        dt = datetime.fromisoformat(snapshot.created_at)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.date()


def determine_due_snapshot_type(
    now_utc: datetime,
    config: BotConfig,
    last_start: SnapshotRecord | None,
    last_end: SnapshotRecord | None,
) -> str | None:
    """Return ``'start'`` or ``'end'`` if a scheduled weekly snapshot is due right now.

    Idempotent per UTC calendar date: if a snapshot of that type has already
    been recorded on ``now_utc.date()``, returns ``None``.
    """
    if not config.weekly_schedule_enabled:
        return None

    current = (
        now_utc.replace(tzinfo=timezone.utc)
        if now_utc.tzinfo is None
        else now_utc.astimezone(timezone.utc)
    )
    today = current.date()

    if (
        current.weekday() == config.weekly_start_day
        and current.hour == config.weekly_start_hour
        and _snapshot_utc_date(last_start) != today
    ):
        return "start"

    if (
        current.weekday() == config.weekly_end_day
        and current.hour == config.weekly_end_hour
        and _snapshot_utc_date(last_end) != today
    ):
        return "end"

    return None


def build_cookie_expired_embed(reason: str) -> discord.Embed:
    """Build a staff alert embed when the UCP session cookie expires."""
    return discord.Embed(
        title="Staff Alert: UCP Session Cookie Expired",
        description=(
            f"{reason}\n\n"
            "**Action required:** Refresh `UCP_SESSION_COOKIE` in `.env` and restart the bot.\n"
            "Until refreshed, staff can still record snapshots via `/import-text`."
        ),
        color=discord.Color.red(),
    )


def build_scheduled_snapshot_embed(
    snapshot: SnapshotRecord,
    total_deposited: int,
) -> discord.Embed:
    """Build a confirmation embed for an automated weekly snapshot."""
    embed = discord.Embed(
        title=f"Scheduled Weekly Snapshot #{snapshot.id} Saved",
        color=discord.Color.green(),
    )
    embed.add_field(name="Type", value=f"`{snapshot.period_type}`", inline=True)
    embed.add_field(name="Members", value=str(snapshot.member_count), inline=True)
    embed.add_field(name="Total Clan Deposits", value=f"`${total_deposited:,}`", inline=True)
    embed.set_footer(text=f"UTC {snapshot.created_at}")
    return embed


class RequiemBot(commands.Bot):
    """Discord bot managing Requiem clan snapshots, reports, rank-ups, and weekly schedule."""

    def __init__(
        self,
        config: BotConfig,
        db: ClanDatabase | None = None,
        *,
        roster_fetcher: RosterFetcher | None = None,
        ucp_client: UCPClient | None = None,
    ) -> None:
        intents = discord.Intents.default()
        intents.members = True  # Server Members Intent required for /sync-members

        super().__init__(command_prefix="!", intents=intents)
        self.config = config
        self.db = db if db is not None else ClanDatabase(config.database_path)
        self.roster_fetcher = roster_fetcher
        self.ucp_client = ucp_client or UCPClient(
            config.ucp_clan_url,
            session_cookie=config.ucp_session_cookie,
            api_url=config.ucp_api_url,
            cache_ttl_seconds=config.ucp_cache_ttl_seconds,
        )

        @self.tree.error
        async def on_app_command_error(
            interaction: discord.Interaction,
            error: app_commands.AppCommandError,
        ) -> None:
            if isinstance(error, app_commands.CheckFailure):
                await send_ephemeral_error(interaction, str(error))
                return
            logger.exception("Unhandled app command error", exc_info=error)
            await send_ephemeral_error(
                interaction,
                "An unexpected error occurred while executing this command.",
            )

    async def fetch_roster(self, *, force_refresh: bool = False) -> list[Member]:
        """Fetch current clan members using the configured live or fixture source."""
        if self.roster_fetcher is not None:
            return await self.roster_fetcher()
        if self.config.ucp_source == "fixture":
            fixture_path = self.config.ucp_fixture_path
            if not fixture_path.is_file():
                raise FileNotFoundError(f"UCP fixture file not found: {fixture_path}")
            return parse_clan_members(fixture_path.read_text(encoding="utf-8"))
        return await self.ucp_client.fetch_members(force_refresh=force_refresh)

    async def send_staff_alert(
        self,
        *,
        content: str | None = None,
        embed: discord.Embed | None = None,
    ) -> bool:
        """Send an automated notification or alert to the configured staff channel."""
        channel_id = self.config.resolved_alert_channel_id
        if channel_id is None:
            logger.warning("Cannot send staff alert: no staff channel configured.")
            return False

        channel = self.get_channel(channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(channel_id)
            except Exception:
                logger.exception("Failed to fetch staff alert channel %s", channel_id)
                return False

        send_fn = getattr(channel, "send", None)
        if send_fn is None:
            logger.warning("Staff alert channel %s does not support send()", channel_id)
            return False

        try:
            kwargs: dict[str, object] = {}
            if content is not None:
                kwargs["content"] = content
            if embed is not None:
                kwargs["embed"] = embed
            await send_fn(**kwargs)
            return True
        except Exception:
            logger.exception("Failed to send message to staff alert channel %s", channel_id)
            return False

    async def run_scheduled_snapshot(
        self,
        period_type: str,
        *,
        now: datetime | None = None,
    ) -> SnapshotRecord | None:
        """Execute a scheduled start/end snapshot with graceful staff alerting on errors."""
        try:
            members = await self.fetch_roster(force_refresh=True)
        except UCPSessionExpiredError as exc:
            logger.warning("Scheduled %s snapshot failed (cookie expired): %s", period_type, exc)
            await self.send_staff_alert(embed=build_cookie_expired_embed(str(exc)))
            return None
        except UCPFetchError as exc:
            logger.error("Scheduled %s snapshot failed (fetch error): %s", period_type, exc)
            await self.send_staff_alert(
                embed=discord.Embed(
                    title=f"Staff Alert: Scheduled `{period_type}` Snapshot Failed",
                    description=(
                        f"{exc}\n\n"
                        "Use `/makesnapshot` to retry manually or `/import-text` as a fallback."
                    ),
                    color=discord.Color.orange(),
                )
            )
            return None
        except Exception as exc:
            logger.exception("Unexpected error during scheduled %s snapshot", period_type)
            await self.send_staff_alert(
                embed=discord.Embed(
                    title=f"Staff Alert: Scheduled `{period_type}` Snapshot Error",
                    description=f"Unexpected error: `{exc}`",
                    color=discord.Color.orange(),
                )
            )
            return None

        if not members:
            await self.send_staff_alert(
                embed=discord.Embed(
                    title=f"Staff Alert: Scheduled `{period_type}` Snapshot Empty",
                    description="No clan members were parsed from UCP; snapshot was skipped.",
                    color=discord.Color.orange(),
                )
            )
            return None

        snapshot = self.db.create_snapshot(
            period_type,
            members,
            created_at=now,
            note="scheduled:weekly",
        )
        total_deposited = sum(m.total_deposited for m in members)
        await self.send_staff_alert(
            embed=build_scheduled_snapshot_embed(snapshot, total_deposited)
        )
        return snapshot

    async def check_weekly_schedule(
        self,
        *,
        now: datetime | None = None,
    ) -> SnapshotRecord | None:
        """Check whether a weekly start or end snapshot is due and execute it once."""
        current = now if now is not None else datetime.now(timezone.utc)
        last_start = self.db.get_latest_snapshot("start")
        last_end = self.db.get_latest_snapshot("end")
        due_type = determine_due_snapshot_type(current, self.config, last_start, last_end)
        if due_type is None:
            return None
        return await self.run_scheduled_snapshot(due_type, now=current)

    @tasks.loop(minutes=15)
    async def weekly_snapshot_task(self) -> None:
        """Background loop checking for scheduled weekly start/end snapshots."""
        await self.check_weekly_schedule()

    @weekly_snapshot_task.before_loop
    async def _before_weekly_snapshot_task(self) -> None:
        await self.wait_until_ready()

    async def setup_hook(self) -> None:
        """Load cogs, sync slash commands, and start the weekly scheduler."""
        await self.load_extension("src.cogs.clan")

        if self.config.guild_id is not None:
            guild = discord.Object(id=self.config.guild_id)
            self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            logger.info(
                "Synced %d slash command(s) to guild %s",
                len(synced),
                self.config.guild_id,
            )
        else:
            synced = await self.tree.sync()
            logger.info("Synced %d global slash command(s)", len(synced))

        if self.config.weekly_schedule_enabled and not self.weekly_snapshot_task.is_running():
            self.weekly_snapshot_task.start()
            logger.info(
                "Started weekly snapshot scheduler (start=%d@%02d:00 UTC, end=%d@%02d:00 UTC)",
                self.config.weekly_start_day,
                self.config.weekly_start_hour,
                self.config.weekly_end_day,
                self.config.weekly_end_hour,
            )

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (id=%s)", self.user, getattr(self.user, "id", None))

    async def close(self) -> None:
        if self.weekly_snapshot_task.is_running():
            self.weekly_snapshot_task.cancel()
        try:
            await super().close()
        finally:
            self.db.close()


def create_bot(
    config: BotConfig | None = None,
    db: ClanDatabase | None = None,
    *,
    roster_fetcher: RosterFetcher | None = None,
    ucp_client: UCPClient | None = None,
) -> RequiemBot:
    """Factory function to construct a configured `RequiemBot` instance."""
    resolved_config = config if config is not None else load_config()
    return RequiemBot(
        resolved_config,
        db=db,
        roster_fetcher=roster_fetcher,
        ucp_client=ucp_client,
    )


def main() -> int:
    """Run the Discord bot using configuration from `.env`."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    try:
        config = load_config(require_token=True)
    except ValueError as exc:
        logger.error("Configuration error: %s", exc)
        return 1

    bot = create_bot(config=config)
    bot.run(config.discord_token, log_handler=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
