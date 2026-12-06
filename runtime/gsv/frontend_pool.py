"""Process-local frontend resources shared explicitly by Runtime owners."""
from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from collections import OrderedDict

_revision_lock = threading.RLock()
_revisions: OrderedDict[tuple, str] = OrderedDict()


def content_revision(path: str | Path) -> str:
    root = Path(path)
    digest = hashlib.sha256()
    root = root.resolve()
    directory = root.is_dir()
    def probe():
        paths = sorted(item for item in root.rglob("*") if item.is_file()) if directory else [root]
        return tuple((str(item), s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino)
                     for item in paths for s in (item.stat(),))
    identity = probe()
    with _revision_lock:
        if identity in _revisions:
            _revisions.move_to_end(identity)
            return _revisions[identity]
        for name, *_ in identity:
            item = Path(name)
            digest.update(str(item.relative_to(root) if directory else item.name).encode("utf-8"))
            with item.open("rb") as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(block)
        if identity != probe():
            raise OSError("Frontend resource changed while computing its revision")
        value = digest.hexdigest()
        _revisions[identity] = value
        while len(_revisions) > 64:
            _revisions.popitem(last=False)
        return value


@dataclass
class _Entry:
    value: dict[str, Any]
    active: int = 0


class SharedFrontendPool:
    """Lease CNHubert/BERT/tokenizer/SV and PyTorch G2PW by content revision, device and dtype."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, ...], _Entry] = {}
        self._g2pw_entries: dict[tuple[str, ...], _Entry] = {}
        self._lock = threading.RLock()

    def acquire(self, *, cnhubert_path: str | Path, bert_path: str | Path, sv_path: str | Path, device: str, dtype: str, factory: Callable[[], dict[str, Any]]) -> tuple[tuple[str, ...], dict[str, Any]]:
        key = (
            content_revision(cnhubert_path),
            content_revision(bert_path),
            content_revision(sv_path),
            device,
            dtype,
        )
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                entry = _Entry(factory())
                self._entries[key] = entry
            entry.active += 1
            return key, entry.value

    def release(self, key: tuple[str, ...] | None) -> None:
        if key is None:
            return
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return
            entry.active -= 1
            if entry.active > 0:
                return
            self._entries.pop(key, None)
        for resource in entry.value.values():
            close = getattr(resource, "close", None)
            if callable(close):
                close()

    def acquire_g2pw(
        self,
        *,
        g2pw_dir: str | Path,
        bert_path: str | Path,
        device: str,
        dtype: str,
        factory: Callable[[], Any],
    ) -> tuple[tuple[str, ...], Any]:
        """按 (g2pw_revision, bert_revision, device, dtype) 懒加载并多模型复用 PyTorch G2PW。"""
        key = (
            "g2pw",
            content_revision(g2pw_dir),
            content_revision(bert_path),
            device,
            dtype,
        )
        with self._lock:
            entry = self._g2pw_entries.get(key)
            if entry is None:
                entry = _Entry({"g2pw": factory()})
                self._g2pw_entries[key] = entry
            entry.active += 1
            return key, entry.value["g2pw"]

    def release_g2pw(self, key: tuple[str, ...] | None) -> None:
        if key is None:
            return
        with self._lock:
            entry = self._g2pw_entries.get(key)
            if entry is None:
                return
            entry.active -= 1
            if entry.active > 0:
                return
            self._g2pw_entries.pop(key, None)
        for resource in entry.value.values():
            close = getattr(resource, "close", None)
            if callable(close):
                close()
