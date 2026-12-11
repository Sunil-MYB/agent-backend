"""Private object/local storage adapter for demonstration screenshots and generated PDFs."""
from __future__ import annotations

import os
from abc import ABC, abstractmethod
from pathlib import Path


class StorageError(RuntimeError):
    """Raised when reading or writing private report/screenshot artifacts fails."""


class StorageBackend(ABC):
    @abstractmethod
    def save_bytes(self, key: str, data: bytes) -> str:
        """Persist bytes at `key` and return the canonical storage key."""

    @abstractmethod
    def read_bytes(self, key: str) -> bytes:
        """Read bytes stored at `key`."""

    @abstractmethod
    def exists(self, key: str) -> bool:
        """Return True when `key` exists in storage."""

    @abstractmethod
    def delete(self, key: str) -> None:
        """Remove `key` from storage if present."""


class LocalStorageBackend(StorageBackend):
    def __init__(self, root: Path | str | None = None) -> None:
        default_root = Path(__file__).resolve().parent.parent / "storage"
        self.root = Path(root or os.getenv("STORAGE_ROOT") or default_root).resolve()

    def _safe_path(self, key: str) -> Path:
        cleaned = (key or "").strip().lstrip("/\\")
        if not cleaned or ".." in Path(cleaned).parts:
            raise StorageError("Invalid storage key")
        target = (self.root / cleaned).resolve()
        if not target.is_relative_to(self.root):
            raise StorageError("Storage path escapes configured root")
        return target

    def save_bytes(self, key: str, data: bytes) -> str:
        path = self._safe_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_bytes(data)
        tmp.replace(path)
        return Path(key.strip().lstrip("/\\")).as_posix()

    def read_bytes(self, key: str) -> bytes:
        path = self._safe_path(key)
        if not path.is_file():
            raise FileNotFoundError(key)
        return path.read_bytes()

    def exists(self, key: str) -> bool:
        try:
            return self._safe_path(key).is_file()
        except StorageError:
            return False

    def delete(self, key: str) -> None:
        path = self._safe_path(key)
        if path.exists():
            path.unlink()


def get_storage() -> StorageBackend:
    """Return configured storage adapter (local development storage or future object store)."""
    backend = (os.getenv("STORAGE_BACKEND") or "local").strip().lower()
    if backend == "local":
        return LocalStorageBackend()
    raise StorageError(f"Unsupported STORAGE_BACKEND: {backend}")
