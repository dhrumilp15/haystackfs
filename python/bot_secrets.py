"""Environment settings for Discord and optional metrics."""

import os

from dotenv import load_dotenv

load_dotenv()


def optional_id(name: str) -> int | None:
    value = os.getenv(name)
    return int(value) if value else None


DB_NAME = os.getenv("DB_NAME") or "production"
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
TEST_DISCORD_TOKEN = os.getenv("TEST_DISCORD_TOKEN")
GUILD_ID = optional_id("GUILD_ID")
ERROR_CHANNEL_ID = optional_id("ERROR_CHANNEL_ID")

METRICS_CHANNEL_MAP = {
    mode: {
        command: optional_id(f"{prefix}{command.upper()}_METRICS_CHANNEL_ID")
        for command in ("search", "export", "delete")
    } | {"server_count": optional_id(f"{prefix}SERVER_COUNT_CHANNEL_ID")}
    for mode, prefix in (("testing", "TEST_"), ("production", ""))
}


def bot_token() -> str:
    if DB_NAME not in METRICS_CHANNEL_MAP:
        raise ValueError("DB_NAME must be production or testing.")
    token, variable = (
        (TEST_DISCORD_TOKEN, "TEST_DISCORD_TOKEN")
        if DB_NAME == "testing"
        else (DISCORD_TOKEN, "DISCORD_TOKEN")
    )
    if not token:
        raise ValueError(f"Set {variable} to your Discord bot token.")
    return token
