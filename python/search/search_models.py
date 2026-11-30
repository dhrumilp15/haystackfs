from dataclasses import asdict, dataclass
from typing import List
from ..models.query import Query
from thefuzz import fuzz


@dataclass
class SearchResult:
    objectId: int
    author_id: int
    content: str
    filename: str
    content_type: str
    filetype: str
    channel_id: int
    message_id: int
    url: str
    jump_url: str
    created_at: str

    @staticmethod
    def from_discord_attachment(message, file) -> 'SearchResult':
        if '.' in file.filename:
            filetype = file.filename[file.filename.rindex('.') + 1:]
        else:
            filetype = "unknown"
        return SearchResult(
            objectId=file.id,
            author_id=message.author.id,
            content=message.content,
            filename=file.filename,
            content_type=file.content_type,
            filetype=filetype,
            channel_id=message.channel.id,
            message_id=message.id,
            url=file.url,
            jump_url=message.jump_url,
            created_at=message.created_at.isoformat()
        )

    def match_query(self, query: Query, thresh):
        if query.filename:
            filename = self.filename.casefold()
            term = query.filename.casefold()
            if query.exact:
                if filename != term:
                    return False
            elif fuzz.partial_ratio(term, filename) < thresh:
                return False
        if query.content:
            content = self.content.casefold()
            term = query.content.casefold()
            if query.exact:
                if term not in content:
                    return False
            elif fuzz.partial_ratio(term, content) < thresh:
                return False
        if query.custom_filetype:
            extension = query.custom_filetype.strip().lstrip(".").casefold()
            if extension != self.filetype.casefold():
                return False
        if query.author and self.author_id != query.author.id:
            return False
        if query.channel and self.channel_id != query.channel.id:
            return False
        if query.filetype:
            value = query.filetype
            if value == "image":
                return self.is_image()
            if value == "audio":
                return self.is_audio()
            if value == "archive":
                return self.is_archive()
            return ((self.filetype != "unknown" and value in self.filetype.casefold())
                    or (self.content_type is not None and value in self.content_type))
        return True

    def is_image(self):
        if self.content_type and "image" in self.content_type:
            return True
        return self.filetype.casefold() in {'jpg', 'jpeg', 'gif', 'png'}

    def is_audio(self):
        if self.content_type and "audio" in self.content_type:
            return True
        return self.filetype.casefold() in {'wav', 'mp3'}

    def is_archive(self):
        return self.filetype.casefold() in {"rar", "zip"}

    @classmethod
    def from_dict(cls, d: dict) -> 'SearchResult':
        return cls(**d)


@dataclass
class SearchResults:
    files: List[SearchResult] = None
    message: str = ""
    channel_cursors: dict = None

    @staticmethod
    def from_discord_message(message) -> 'SearchResults':
        files: List[SearchResult] = []
        for attachment in message.attachments:
            files.append(SearchResult.from_discord_attachment(message, attachment))
        return SearchResults(files=files)

    def to_dict(self) -> dict:
        return {
            "files": [asdict(f) for f in (self.files or [])],
            "message": self.message,
        }

    @classmethod
    def from_dict(cls, d: dict) -> 'SearchResults':
        return cls(
            files=[SearchResult.from_dict(f) for f in (d["files"] or [])],
            message=d.get("message", ""),
        )
