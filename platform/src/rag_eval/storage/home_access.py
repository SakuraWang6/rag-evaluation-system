"""Keep a controlled store out of ordinary product services and commands.

The marker prevents accidental mounts. The deployment must also isolate the
service account, directory permissions and Worker filesystem. A process with
raw filesystem access can read the files without using the platform.
"""

from __future__ import annotations

import hmac
import os
from pathlib import Path
from threading import Lock
from weakref import finalize

from rag_eval.storage.atomic import atomic_write_bytes

if os.name == "posix":
    import fcntl

_MARKER = ".rag-eval-managed-v1"


class ManagedHomeError(PermissionError):
    def __init__(self) -> None:
        super().__init__("controlled storage requires a dedicated managed service")


def _tag(secret: str | None) -> bytes:
    if not secret or not secret.strip() or len(secret.encode()) < 32:
        raise ManagedHomeError
    return hmac.digest(secret.encode(), b"rag-eval/managed-home/v1", "sha256")


def _marked(directory: Path) -> bool:
    marker = directory / _MARKER
    return marker.exists() or marker.is_symlink()


def check_store_link(path: Path) -> None:
    """An alternate public home must not alias a controlled catalog."""
    if path.is_symlink():
        target = path.resolve()
        if _marked(target) or any(_marked(parent) for parent in target.parents):
            raise ManagedHomeError


class HomeAccess:
    """A standalone service holds a shared mount until its stores are released."""

    def __init__(self, home: Path, secret: str | None) -> None:
        self._home = home.resolve()
        self._marker = self._home / _MARKER
        self._public = False
        self._lock = Lock()
        if any(_marked(parent) for parent in self._home.parents):
            raise ManagedHomeError
        self._home.mkdir(exist_ok=True, parents=True)
        # Managed execution requires POSIX flock. Use the directory itself so
        # two spellings of the same path cannot acquire independent locks.
        if os.name == "posix":
            self._fd = os.open(self._home, os.O_RDONLY | os.O_DIRECTORY)
            self._release = finalize(self, os.close, self._fd)
            try:
                fcntl.flock(self._fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                self._release()
                raise ManagedHomeError from None
        self._managed = _marked(self._home)
        if self._managed:
            self._verify(secret)
        elif (self._home / "managed").exists():
            # Missing marker on a previously populated store is not an
            # invitation to rebind it with a different key.
            raise ManagedHomeError

    def _verify(self, secret: str | None) -> None:
        expected = _tag(secret)
        if (
            self._marker.is_symlink()
            or not self._marker.is_file()
            or not hmac.compare_digest(self._marker.read_bytes(), expected)
        ):
            raise ManagedHomeError

    def standalone(self) -> None:
        with self._lock:
            if self._managed or _marked(self._home):
                raise ManagedHomeError
            self._public = True

    def require_managed(self) -> None:
        with self._lock:
            if (
                not self._managed
                or not self._marker.is_file()
                or self._marker.is_symlink()
            ):
                raise ManagedHomeError

    def protect(self, secret: str) -> None:
        """Validate restarts or convert a dedicated, unused standalone home."""
        with self._lock:
            if self._public or os.name != "posix":
                raise ManagedHomeError
            if self._managed:
                self._verify(secret)
                return
            tag = _tag(secret)
            try:
                fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if _marked(self._home):
                    self._verify(secret)
                else:
                    atomic_write_bytes(self._marker, tag)
                self._managed = True
            except BlockingIOError:
                raise ManagedHomeError from None
            finally:
                fcntl.flock(self._fd, fcntl.LOCK_SH)
