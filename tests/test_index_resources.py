from types import SimpleNamespace

from python.search import index_resources


def test_index_pauses_for_disk_and_memory_pressure(tmp_path, monkeypatch):
    disk = SimpleNamespace(free=512 * index_resources.MIB)
    memory = 256
    monkeypatch.setattr(index_resources.shutil, "disk_usage", lambda path: disk)
    monkeypatch.setattr(index_resources, "_memory_available_mib", lambda: memory)
    resources = index_resources.IndexResources(tmp_path / "attachments.sqlite3")

    assert not resources.can_write()
    assert not resources.can_backfill()

    disk.free = 2_048 * index_resources.MIB
    memory = 64
    assert resources.can_write()
    assert not resources.can_backfill()

    memory = 256
    assert resources.can_backfill()
