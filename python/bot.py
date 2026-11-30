"""Main Bot Controller."""
import json
import os
from pathlib import Path
from python.bot_secrets import bot_token, DB_NAME, GUILD_ID
import logging
import discord
import asyncio
from typing import Literal, Optional
from discord.ext import commands
from discord.ext.commands import Greedy, Context
from python.cogs.haystack_cog import setup as haystack_setup
from python.cogs.admin_cog import setup as admin_setup
from python.cogs.help_cog import setup as help_setup
from python.persistence.pagination_store import PaginationStore
from python.search.discord_searcher import DiscordSearcher
from python.search.search_models import SearchResults
from python.views.file_view import FileView


logger = logging.getLogger(__name__)
LEGACY_DB_PATH = Path("/var/lib/haystackfs/pagination.sqlite3")
DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "haystackfs" / "pagination.sqlite3"
TTL_SECONDS = 24 * 3600
VACUUM_INTERVAL_SECONDS = 3600


def database_path() -> str:
    default = LEGACY_DB_PATH if LEGACY_DB_PATH.is_file() else DEFAULT_DB_PATH
    return os.environ.get("HAYSTACK_DB_PATH") or str(default)


class HaystackBot(commands.Bot):
    async def setup_hook(self):
        await self.add_cog(haystack_setup(self, self.search_client))
        await self.add_cog(admin_setup(self))
        await self.add_cog(help_setup(self))
        await _rehydrate_views(self, self.pagination_store)

        if os.getenv("HAYSTACK_SYNC_COMMANDS", "1") != "0":
            guild = discord.Object(id=GUILD_ID) if DB_NAME == "testing" and GUILD_ID else None
            if guild is not None:
                self.tree.copy_global_to(guild=guild)
            synced = await self.tree.sync(guild=guild)
            logger.info("Registered %d slash commands (%s)", len(synced), guild or "global")


intents = discord.Intents.default()
intents.message_content = True
bot = HaystackBot(command_prefix="fs!", intents=intents)


# umbra's sync command. TYSM!!! <3
@bot.command()
@commands.guild_only()
@commands.is_owner()
async def sync(ctx: Context, guilds: Greedy[discord.Object], spec: Optional[Literal["~", "*", "^"]] = None) -> None:
    if not guilds:
        if spec == "~":
            synced = await ctx.bot.tree.sync(guild=ctx.guild)
        elif spec == "*":
            ctx.bot.tree.copy_global_to(guild=ctx.guild)
            synced = await ctx.bot.tree.sync(guild=ctx.guild)
        elif spec == "^":
            ctx.bot.tree.clear_commands(guild=ctx.guild)
            await ctx.bot.tree.sync(guild=ctx.guild)
            synced = []
        else:
            synced = await ctx.bot.tree.sync()

        await ctx.send(f"Synced {len(synced)} commands {'globally' if spec is None else 'to the current guild.'}")
        return

    ret = 0
    for guild in guilds:
        try:
            await ctx.bot.tree.sync(guild=guild)
        except discord.HTTPException:
            pass
        else:
            ret += 1

    await ctx.send(f"Synced the tree to {ret}/{len(guilds)}.")


async def _vacuum_loop(store: PaginationStore):
    while True:
        try:
            n = await store.vacuum_old(TTL_SECONDS)
            if n:
                logger.info("Deleted %d expired pagination rows", n)
        except Exception:
            logger.exception("Failed to delete expired pagination rows")
        await asyncio.sleep(VACUUM_INTERVAL_SECONDS)


async def _rehydrate_views(bot: commands.Bot, store: PaginationStore):
    """Re-register persistent FileViews for every active row at startup."""
    rows = await store.iter_active(TTL_SECONDS)
    rehydrated = 0
    for row in rows:
        try:
            pages = json.loads(row["pages_json"])
            current_results = SearchResults.from_dict(pages[str(row["current_page"])])
            view = FileView(
                current_results,
                row_id=row["row_id"],
                current_page=row["current_page"],
                last_page=row["last_page"],
            )
            bot.add_view(view, message_id=row["message_id"])
            rehydrated += 1
        except Exception:
            logger.exception("Failed to restore pagination row %s", row["row_id"])
    logger.info("Restored %d pagination views", rehydrated)


async def main():
    token = bot_token()
    bot.search_client = DiscordSearcher(
        message_budget=int(os.getenv("HAYSTACK_SEARCH_MESSAGE_LIMIT", "1000")),
        timeout_seconds=float(os.getenv("HAYSTACK_SEARCH_TIMEOUT_SECONDS", "20")),
    )
    bot.pagination_store = PaginationStore(database_path())
    vacuum_task = None
    try:
        await bot.pagination_store.init()
        async with bot:
            vacuum_task = asyncio.create_task(_vacuum_loop(bot.pagination_store))
            await bot.start(token)
    finally:
        if vacuum_task is not None:
            vacuum_task.cancel()
            await asyncio.gather(vacuum_task, return_exceptions=True)
        await bot.pagination_store.close()


if __name__ == "__main__":
    import sys

    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stdout,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        asyncio.run(main())
    except (ValueError, discord.LoginFailure) as exc:
        raise SystemExit(str(exc)) from None
    except KeyboardInterrupt:
        pass
