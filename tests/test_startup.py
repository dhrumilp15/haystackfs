import asyncio
from unittest.mock import AsyncMock

import discord

from python import bot_secrets
from python.bot import HaystackBot, database_path
from python.persistence.pagination_store import PaginationStore
from python.search.discord_searcher import DiscordSearcher


def test_startup_registers_commands_with_no_metrics_or_log_directory(tmp_path, monkeypatch):
    async def run():
        instance = HaystackBot(command_prefix="fs!", intents=discord.Intents.default())
        instance.search_client = DiscordSearcher()
        instance.pagination_store = PaginationStore(database_path())
        register = AsyncMock(side_effect=lambda **kwargs: instance.tree.get_commands(**kwargs))
        monkeypatch.setattr(instance.tree, "sync", register)
        await instance.pagination_store.init()
        try:
            async with instance:
                await instance.setup_hook()
                register.assert_awaited_once_with(guild=None)
                commands = {command.name: command for command in instance.tree.get_commands()}
                assert set(commands) == {"search", "help", "export", "delete"}
                assert "exact" in [param.name for param in commands["search"].parameters]
        finally:
            await instance.pagination_store.close()

    import python.bot as bot_module

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HAYSTACK_DB_PATH", str(tmp_path / "state" / "pagination.sqlite3"))
    monkeypatch.delenv("HAYSTACK_SYNC_COMMANDS", raising=False)
    monkeypatch.setattr(bot_module, "DB_NAME", "production")
    asyncio.run(run())
    assert not (tmp_path / "logs").exists()


def test_production_token_does_not_require_testing_token(monkeypatch):
    monkeypatch.setattr(bot_secrets, "DB_NAME", "production")
    monkeypatch.setattr(bot_secrets, "DISCORD_TOKEN", "production-token")
    monkeypatch.setattr(bot_secrets, "TEST_DISCORD_TOKEN", None)
    assert bot_secrets.bot_token() == "production-token"
