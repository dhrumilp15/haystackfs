import logging

from .bot_secrets import ERROR_CHANNEL_ID
from .discord_utils import increment_command_count
from .messages import ERROR_SUPPORT_MESSAGE

logger = logging.getLogger(__name__)


class QueryException(Exception):
    pass


class CommandHandler:
    def __init__(self, interaction, bot, command_type: str):
        self.interaction = interaction
        self.bot = bot
        self.command_type = command_type

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if exc_type is not None:
            if not isinstance(exc_val, Exception):
                return False
            progress = self.interaction.extras.get("search_progress")
            edit_reply = progress.edit if progress is not None else self.interaction.edit_original_response
            if isinstance(exc_val, QueryException):
                await edit_reply(content=str(exc_val), embed=None, view=None)
                return True
            logger.error("/%s failed", self.command_type, exc_info=(exc_type, exc_val, exc_tb))
            await edit_reply(content=ERROR_SUPPORT_MESSAGE, embed=None, view=None)
            channel = self.bot.get_channel(ERROR_CHANNEL_ID) if ERROR_CHANNEL_ID else None
            if channel is not None:
                try:
                    await channel.send(f"/{self.command_type} failed. See the bot logs for details.")
                except Exception:
                    logger.warning("Could not send the Discord error notification", exc_info=True)
            return True
        await increment_command_count(self.bot, self.command_type)
