"""Main entrypoint for the jade.mp Requiem Discord bot and built-in HTML report server."""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from src.cogs.clan import send_ephemeral_error
from src.config import BotConfig, load_config
from src.database import ClanDatabase
from src.web import ReportWebServer

logger = logging.getLogger(__name__)


class RequiemBot(commands.Bot):
    """Discord bot managing Rank 6-7 HTML clan reports, deposit diffs, and hosted HTML links."""

    def __init__(
        self,
        config: BotConfig,
        db: ClanDatabase | None = None,
        *,
        web_server: ReportWebServer | None = None,
    ) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)

        self.config = config
        self.db = db if db is not None else ClanDatabase(config.database_path)
        self.web_server = (
            web_server
            if web_server is not None
            else (
                ReportWebServer(
                    self.db,
                    host=config.web_host,
                    port=config.web_port,
                )
                if config.web_server_enabled
                else None
            )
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

    async def setup_hook(self) -> None:
        """Start the built-in HTML report server, load cogs, and sync slash commands."""
        if self.web_server is not None:
            await self.web_server.start()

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
        if self.web_server is not None:
            await self.web_server.stop()
        try:
            await super().close()
        finally:
            self.db.close()


def create_bot(
    config: BotConfig | None = None,
    db: ClanDatabase | None = None,
) -> RequiemBot:
    """Factory function to construct a configured `RequiemBot` instance."""
    resolved_config = config if config is not None else load_config()
    return RequiemBot(resolved_config, db=db)


def main() -> int:
    """Run the Discord bot and built-in HTML report web server."""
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
