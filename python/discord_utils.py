import logging
import re

import discord
from discord.ext.commands import Bot

from .bot_secrets import DB_NAME, METRICS_CHANNEL_MAP

logger = logging.getLogger(__name__)


async def increment_command_count(bot: Bot, command_type: str, value: int = None):
    channel_id = METRICS_CHANNEL_MAP.get(DB_NAME, {}).get(command_type)
    channel = bot.get_channel(channel_id) if channel_id else None
    if channel is None:
        return
    match = re.fullmatch(r"(.*?):\s*(\d+)", channel.name)
    if match is None:
        logger.warning("Metrics channel %s must use the name format 'label: count'", channel_id)
        return
    label, count = match.groups()
    if value is None:
        value = int(count) + 1
    try:
        await channel.edit(name=f"{label}: {value}")
    except discord.HTTPException:
        logger.warning("Could not update metrics channel %s", channel_id, exc_info=True)
