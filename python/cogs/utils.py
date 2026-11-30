import discord

from python.models.query import Query
from ..exceptions import CommandHandler


def give_signature(real_func):
    async def command_function(
        haystack_obj,
        interaction: discord.Interaction,
        *,
        filename: str = None,
        filetype: str = None,
        custom_filetype: str = None,
        author: discord.User = None,
        channel: discord.TextChannel = None,
        content: str = None,
        after: str = None,
        before: str = None,
        dm: bool = False,
        exact: bool = False,
    ):
        await interaction.response.defer(ephemeral=dm or real_func.__name__ == "slash_delete")
        async with CommandHandler(interaction, haystack_obj.bot, real_func.__name__.removeprefix("slash_")):
            query = Query(
                filename=filename,
                filetype=filetype,
                custom_filetype=custom_filetype,
                author=author,
                channel=channel,
                content=content,
                after=after,
                before=before,
                dm=dm,
                exact=exact,
            )
            return await real_func(self=haystack_obj, interaction=interaction, query=query)

    command_function.__qualname__ = real_func.__qualname__
    return command_function
