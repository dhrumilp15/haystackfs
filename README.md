# Haystackfs

Haystackfs is a Discord bot that finds attachments by filename, extension, or the text of the message that contains them. It searches readable Discord history, including files sent before the bot was installed.

[Add the public bot to your server](https://discord.com/api/oauth2/authorize?client_id=837345172105723985&permissions=2147593280&scope=bot%20applications.commands), or follow the [self-hosting guide](docs/SELF_HOSTING_GUIDE.md) to run it from source or with Docker.

![Search demo in Discord](docs/haystackfs_demo.gif)

## Commands

- `/search` finds attachments and shows a preview when available. The bot edits its search message when it finds the first 25 matches or finishes scanning. Use **Next Page** to continue looking for more matches.
- `/export` creates a Python download script for one page of matching attachments.
- `/delete` deletes messages containing matching attachments from one search page in channels where you have **Manage Messages**.
- `/help` lists commands and their options.

Use `filename`, `filetype`, `custom_filetype`, `author`, `channel`, `content`, `after`, or `before` to narrow a search. Use `exact:True` for whole filenames or literal phrases in message text, ignoring case. For example, `filename:report.pdf exact:True` finds exactly that filename, and `custom_filetype:.STO` finds attachments with that extension. Results can be sent to your DMs with `dm:True`.

[Report an issue](https://github.com/dhrumilp15/haystackfs/issues) or [join the community](https://discord.gg/rp8aZSjevn).
