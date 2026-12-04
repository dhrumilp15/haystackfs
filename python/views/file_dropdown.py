import discord

from ..search.search_models import SearchResults
from .file_embed import set_file_preview


class FileDropDown(discord.ui.Select):
    MAX_OPTIONS = 25

    def __init__(self, results: SearchResults, *, row_id: str):
        self.files = {
            f"{file.channel_id},{file.message_id},{file.objectId}": file
            for file in results.files[:self.MAX_OPTIONS]
        }
        super().__init__(
            placeholder="Choose a file to preview",
            options=[
                discord.SelectOption(label=file.filename[:100], value=value)
                for value, file in self.files.items()
            ],
            custom_id=f"hfs:dd:{row_id}",
        )

    async def callback(self, interaction: discord.Interaction):
        file = self.files.get(self.values[0])
        if file is None:
            await interaction.response.send_message("This selection expired. Choose a file from the current menu.",
                                                    ephemeral=True)
            return
        if interaction.message.embeds:
            embed = interaction.message.embeds[0].copy()
        else:
            embed = discord.Embed(title="Search results")
        set_file_preview(embed, file)
        await interaction.response.edit_message(embed=embed)
