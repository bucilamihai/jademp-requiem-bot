"""Main entrypoint for the jade.mp Requiem Discord bot."""

from __future__ import annotations

import logging
import sys

import discord
from discord import app_commands
from discord.ext import commands

from src.cogs.clan import RosterFetcher, send_ephemeral_error
from src.config import BotConfig, load_config
from src.database import ClanDatabase

logger = logging.getLogger(__name__)


class RequiemBot(commands.Bot):
    """Discord bot managing Requiem clan snapshots, reports, and rank-ups."""

    def __init__(
        self,
        config: BotConfig,
        db: ClanDatabase | None = None,
        *,
        roster_fetcher: RosterFetcher | None = None,
    ) -> None:
        intents = discord.Intents.default()
        intents.members = True  # Server Members Intent required for /sync-members

        super().__init__(command_prefix="!", intents=intents)
        self.config = config
        self.db = db if db is not None else ClanDatabase(config.database_path)
        self.roster_fetcher = roster_fetcher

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

    async def setup_hook(self) -> None:
        """Load cogs and sync slash commands with Discord."""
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

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (id=%s)", self.user, getattr(self.user, "id", None))

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            self.db.close()


def create_bot(
    config: BotConfig | None = None,
    db: ClanDatabase | None = None,
    *,
    roster_fetcher: RosterFetcher | None = None,
) -> RequiemBot:
    """Factory function to construct a configured `RequiemBot` instance."""
    resolved_config = config if config is not None else load_config()
    return RequiemBot(resolved_config, db=db, roster_fetcher=roster_fetcher)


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
    bot.run(config.discord_token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
