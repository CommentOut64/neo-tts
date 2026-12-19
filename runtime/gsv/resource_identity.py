"""Process-local content identities; unchanged files are read only once."""

from __future__ import annotations

import hashlib
import threading
from collections import OrderedDict
from pathlib import Path

_lock = threading.RLock()
_digests: OrderedDict[tuple, str] = OrderedDict()


def file_revision(path: str | Path) -> str:
    file = Path(path).resolve()
    stat = file.stat()
    probe = (str(file), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)
    # Serialize first reads too: concurrent warmup/request callers share hashing.
    with _lock:
        cached = _digests.get(probe)
        if cached is not None:
            _digests.move_to_end(probe)
            return cached
        digest = hashlib.sha256()
        with file.open("rb") as handle:
            for block in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(block)
        # Never publish a digest if the file changed while being read.
        after = file.stat()
        if (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
            after.st_ino,
        ):
            raise OSError("Model resource changed while computing its revision")
        value = digest.hexdigest()
        _digests[probe] = value
        while len(_digests) > 256:
            _digests.popitem(last=False)
        return value
