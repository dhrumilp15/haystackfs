"""Round-trip tests for Query.to_json / from_json.

The critical invariant: __post_init__ shifts `after` and `before` to date
boundaries, and from_json must NOT re-run __post_init__ or the cursor will
drift on every restart. These tests pin that behavior.
"""
import json
from datetime import datetime

from python.models.query import Query


class _FakeBot:
    """Stand-in for discord.Client.get_user / get_channel."""

    def get_user(self, _id):
        return None

    def get_channel(self, _id):
        return None


def test_roundtrip_dates_are_idempotent():
    q = Query(after="2026-04-01", before="2026-04-05")
    blob = q.to_json()

    rehydrated = Query.from_json(blob, bot=_FakeBot())
    assert rehydrated.after == q.after
    assert rehydrated.before == q.before

    # Critical: a SECOND round-trip must not drift the cursor.
    rehydrated2 = Query.from_json(rehydrated.to_json(), bot=_FakeBot())
    assert rehydrated2.after == q.after
    assert rehydrated2.before == q.before


def test_roundtrip_after_does_not_drift_backwards():
    """Regression test for the __post_init__ drift bug.

    `__post_init__` truncates `after` to date components and subtracts 1us,
    so re-running it on the already-shifted value would shift it back another
    full day. from_json bypasses __post_init__ to prevent this.
    """
    q = Query(after="2026-04-01")
    # First post_init: 2026-04-01 -> 2026-03-31 23:59:59.999999
    assert q.after == datetime(2026, 3, 31, 23, 59, 59, 999999)

    rehydrated = Query.from_json(q.to_json(), bot=_FakeBot())
    assert rehydrated.after == datetime(2026, 3, 31, 23, 59, 59, 999999)


def test_roundtrip_preserves_simple_fields():
    q = Query(
        filename="report.pdf",
        filetype="image",
        custom_filetype="png",
        content="quarterly results",
        exact=True,
        dm=True,
    )
    rehydrated = Query.from_json(q.to_json(), bot=_FakeBot())
    assert rehydrated.filename == "report.pdf"
    assert rehydrated.filetype == "image"
    assert rehydrated.custom_filetype == "png"
    assert rehydrated.content == "quarterly results"
    assert rehydrated.dm is True
    assert rehydrated.exact is True
    assert rehydrated.author is None
    assert rehydrated.channel is None


def test_roundtrip_channel_date_map():
    q = Query()
    q.channel_date_map = {
        12345: datetime(2026, 4, 1, 12, 0, 0),
        67890: datetime(2026, 4, 2, 8, 30, 0),
    }
    rehydrated = Query.from_json(q.to_json(), bot=_FakeBot())
    assert rehydrated.channel_date_map == q.channel_date_map


def test_roundtrip_empty_query():
    q = Query()
    rehydrated = Query.from_json(q.to_json(), bot=_FakeBot())
    assert rehydrated.filename is None
    assert rehydrated.after is None
    assert rehydrated.before is None
    assert rehydrated.channel_date_map is None
    assert rehydrated.dm is False


def test_legacy_cursor_keys_are_restored_as_channel_ids():
    legacy = json.dumps({"channel_date_map": {"12345": "2026-04-01T12:00:00+00:00"}})
    restored = Query.from_json(legacy, bot=_FakeBot())
    assert list(restored.channel_date_map) == [12345]
    assert restored.channel_cursors is None
    assert restored.exact is False


def test_attachment_cursor_roundtrip():
    query = Query()
    query.channel_cursors = {12345: (67890, 20), 23456: None}
    restored = Query.from_json(query.to_json(), bot=_FakeBot())
    assert restored.channel_cursors == query.channel_cursors
