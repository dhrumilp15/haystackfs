"""Main Bot Controller."""
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from python.bot_secrets import bot_token, DB_NAME, GUILD_ID
import logging
import discord
import asyncio
from typing import Literal, Optional
from dateutil.relativedelta import relativedelta
from discord.ext import commands
from discord.ext.commands import Greedy, Context
from python.cogs.haystack_cog import setup as haystack_setup
from python.cogs.admin_cog import setup as admin_setup
from python.cogs.help_cog import setup as help_setup
from python.persistence.attachment_store import AttachmentStore
from python.persistence.pagination_store import PaginationStore
from python.search.discord_indexer import DiscordIndexer
from python.search.discord_searcher import DiscordSearcher
from python.search.index_resources import IndexResources
from python.search.indexed_searcher import IndexedDiscordSearcher
from python.search.search_models import SearchResults
from python.views.file_view import FileView


logger = logging.getLogger(__name__)
LEGACY_DB_PATH = Path("/var/lib/haystackfs/pagination.sqlite3")
DEFAULT_DB_PATH = Path.home() / ".local" / "share" / "haystackfs" / "pagination.sqlite3"
TTL_SECONDS = 24 * 3600
VACUUM_INTERVAL_SECONDS = 3600
DEFAULT_HISTORY_MONTHS = 6
INDEX_EVENTS = (
    "on_ready", "on_resumed", "on_disconnect", "on_message", "on_raw_message_edit",
    "on_raw_message_delete", "on_raw_bulk_message_delete", "on_guild_channel_update",
    "on_guild_role_update", "on_guild_channel_delete", "on_raw_thread_delete",
    "on_guild_remove", "on_guild_unavailable", "on_member_update", "on_thread_update",
    "on_thread_remove",
)


def database_path() -> str:
    default = LEGACY_DB_PATH if LEGACY_DB_PATH.is_file() else DEFAULT_DB_PATH
    return os.environ.get("HAYSTACK_DB_PATH") or str(default)


def recent_history_after_id(now: datetime) -> int:
    try:
        months = int(os.getenv("HAYSTACK_HISTORY_MONTHS", str(DEFAULT_HISTORY_MONTHS)))
        if months < 1:
            raise ValueError
    except ValueError:
        months = DEFAULT_HISTORY_MONTHS
        logger.warning("HAYSTACK_HISTORY_MONTHS must be a positive integer. Using %s months.", months)

    epoch = discord.utils.snowflake_time(0)
    if months > (now.year - epoch.year) * 12 + now.month - epoch.month:
        return 0
    cutoff = now - relativedelta(months=months)
    return discord.utils.time_snowflake(cutoff, high=True)


class HaystackBot(commands.Bot):
    attachment_store = None
    indexer = None
    index_monitor = None

    async def setup_hook(self):
        await self._setup_attachment_index()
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

    async def _setup_attachment_index(self):
        path = Path(self.pagination_store.path)
        path = path.with_name(f"{path.stem}-attachments.sqlite3")
        store = AttachmentStore(str(path))
        try:
            await store.init()
        except (sqlite3.Error, OSError):
            logger.exception("Could not open attachment index at %s. Using Discord history.", path)
            await store.close()
            return

        self.attachment_store = store
        resources = IndexResources(path)
        self.indexer = DiscordIndexer(
            self, store, recent_after_id=recent_history_after_id(datetime.now(timezone.utc)),
            can_backfill=resources.can_backfill, can_write=resources.can_write,
        )
        self.search_client = IndexedDiscordSearcher(store, self.indexer.coverage_token)
        for event in INDEX_EVENTS:
            self.add_listener(getattr(self.indexer, event), event)
        self.indexer.start()
        self.index_monitor = asyncio.create_task(resources.monitor(store), name="attachment-index-monitor")

    async def close(self):
        try:
            await super().close()
        finally:
            try:
                if self.indexer is not None:
                    for event in INDEX_EVENTS:
                        self.remove_listener(getattr(self.indexer, event), event)
                    await self.indexer.close()
                    self.indexer = None
            finally:
                if self.index_monitor is not None:
                    self.index_monitor.cancel()
                    await asyncio.gather(self.index_monitor, return_exceptions=True)
                    self.index_monitor = None
                if self.attachment_store is not None:
                    await self.attachment_store.close()
                    self.attachment_store = None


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
    rehydrated = 0
    async for row in store.stream_active(TTL_SECONDS):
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
    bot.search_client = DiscordSearcher()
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
