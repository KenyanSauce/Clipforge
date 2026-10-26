"""Cross-process advisory lock, used so only ONE posting pass can run at a time.

The dashboard, a scheduled ``once`` run, a manual ``post`` and CI can all try to
publish at the same moment. Without a lock two of them read the same state and
post the same clip twice. The lock is a lock *file* (flock on POSIX, msvcrt on
Windows) keyed to the data directory, so it works across processes and machines
sharing that directory. Stale files are harmless: the OS drops the lock when the
process exits.
"""
import os
from pathlib import Path


class LockBusy(RuntimeError):
    """Raised by ``with FileLock(...)`` when another run already holds it."""


class FileLock:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._fh = None

    def acquire(self) -> bool:
        """Try to take the lock; False when another run holds it."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                self._fh.seek(0)
                msvcrt.locking(self._fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        finally:
            self._fh.close()
            self._fh = None

    def __enter__(self) -> "FileLock":
        if not self.acquire():
            raise LockBusy(f"another run holds {self.path.name}")
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def posting_lock(cfg: dict) -> FileLock:
    """The lock guarding a posting pass for this data directory."""
    return FileLock(Path(cfg["_paths"]["data"]) / "posting.lock")
