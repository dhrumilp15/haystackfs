from ..search.attachment_urls import attachment_embed_url
from .haystack_embed import HaystackEmbed


def set_file_preview(embed, file):
    embed.clear_fields()
    embed.add_field(name=file.filename[:256], value=file.jump_url, inline=False)
    embed.set_image(url=attachment_embed_url(file.url) if file.is_image() else None)


def render_search_page(embed, results, page):
    count = len(results.files or [])
    embed.title = f"Found {count} {'file' if count == 1 else 'files'}"
    embed.description = results.message or None
    embed.clear_fields()
    embed.set_image(url=None)
    if count:
        set_file_preview(embed, results.files[0])
    footer = (embed.footer.text or "").partition("Delivered")[2]
    embed.set_footer(text=f"Page {page}" + (f", Delivered{footer}" if footer else ""),
                     icon_url=embed.footer.icon_url)
    return embed


class FileEmbed(HaystackEmbed):
    def __init__(self, results, name: str, avatar_url: str):
        super().__init__(title="Search results", name=name, avatar_url=avatar_url)
        render_search_page(self, results, 1)
