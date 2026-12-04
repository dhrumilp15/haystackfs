"""Monitor resource headroom for attachment indexing."""

import asyncio
import logging
import shutil
import sys
from pathlib import Path

try:
    import resource
except ImportError:
    resource = None

logger = logging.getLogger(__name__)
MIB = 1024**2
CGROUP_ROOT = Path("/sys/fs/cgroup")


def _memory_available_mib():
    if not sys.platform.startswith("linux"):
        return None

    try:
        with Path("/proc/meminfo").open() as info:
            for line in info:
                if line.startswith("MemAvailable:"):
                    available = int(line.split()[1]) * 1024
                    break
            else:
                return None
    except (OSError, ValueError):
        return None

    # Respect a systemd or container limit as well as host memory pressure.
    try:
        group = next(
            line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines()
            if line.startswith("0::")
        )
        directory = CGROUP_ROOT / group.lstrip("/")
        if not directory.exists():
            directory = CGROUP_ROOT  # The mount may be rooted in the container's cgroup.
        for cgroup in (directory, *directory.parents):
            if cgroup != CGROUP_ROOT and CGROUP_ROOT not in cgroup.parents:
                break
            limit = cgroup / "memory.max"
            if not limit.is_file():
                continue
            limit_value = limit.read_text().strip()
            if limit_value == "max":
                continue
            usage = int((cgroup / "memory.current").read_text())
            stats = dict(line.split() for line in (cgroup / "memory.stat").read_text().splitlines())
            reclaimable = int(stats.get("inactive_file", 0))
            available = min(available, int(limit_value) - usage + reclaimable)
    except (OSError, ValueError, StopIteration):
        pass  # The system may use cgroup v1 or restrict access to its counters.
    return max(0, available) // MIB


class IndexResources:
    def __init__(self, path, *, min_disk_mib=1024, min_memory_mib=128):
        self.path = Path(path)
        self.min_disk_mib = min_disk_mib
        self.min_memory_mib = min_memory_mib
        self._disk_blocked = False
        self._memory_blocked = False

    def _disk_available_mib(self):
        try:
            return shutil.disk_usage(self.path.parent).free // MIB
        except OSError:
            return None

    def can_write(self):
        available = self._disk_available_mib()
        blocked = available is None or available < self.min_disk_mib
        if blocked != self._disk_blocked:
            self._disk_blocked = blocked
            if blocked:
                logger.warning("Attachment index writes paused (free disk MiB=%s, minimum=%s)",
                               available, self.min_disk_mib)
            else:
                logger.info("Attachment index disk headroom restored (free disk MiB=%s)", available)
        return not blocked

    def can_backfill(self):
        can_write = self.can_write()
        available = _memory_available_mib()
        blocked = available is not None and available < self.min_memory_mib
        if blocked != self._memory_blocked:
            self._memory_blocked = blocked
            if blocked:
                logger.warning("Attachment backfill paused (available RAM MiB=%s, minimum=%s)",
                               available, self.min_memory_mib)
            else:
                logger.info("Attachment backfill RAM headroom restored (available RAM MiB=%s)", available)
        return can_write and not blocked

    async def monitor(self, store):
        while True:
            try:
                db_bytes, wal_bytes = store.disk_usage()
            except OSError:
                logger.warning("Could not measure attachment index disk usage", exc_info=True)
            else:
                peak_rss_mib = None
                if resource is not None:
                    usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
                    peak_rss_mib = round(usage / (MIB if sys.platform == "darwin" else 1024), 1)
                logger.info(
                    "Attachment index resources: db_mib=%.1f wal_mib=%.1f free_disk_mib=%s "
                    "available_ram_mib=%s peak_process_rss_mib=%s",
                    db_bytes / MIB, wal_bytes / MIB, self._disk_available_mib(),
                    _memory_available_mib(), peak_rss_mib,
                )
            await asyncio.sleep(60)
