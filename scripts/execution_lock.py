"""Acquire one nonblocking Windows byte-range lock for pipeline executions."""

import errno
import os
from pathlib import Path
import stat

try:
    import msvcrt
except ImportError:
    msvcrt = None


LOCK_FILE = Path(__file__).resolve().parent.parent / 'data' / 'private' / 'locks' / 'pipeline.lock'


class LockError(RuntimeError):
    """The fixed lock could not be established safely."""


class LockBusy(LockError):
    """Another process holds the shared pipeline lock."""


def _unsafe(path):
    """Identify symbolic links and Windows junctions without following them."""
    return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())


def _check_path():
    """Reject redirected directories and unsafe existing lock files."""
    parent = LOCK_FILE.parent
    for path in (parent.parent.parent, parent.parent, parent, LOCK_FILE):
        if _unsafe(path):
            raise LockError('Pipeline lock unavailable.')
    if LOCK_FILE.exists():
        info = LOCK_FILE.stat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise LockError('Pipeline lock unavailable.')


class ExecutionLock:
    """Hold a fixed byte-range lock until the handle is closed."""

    def __init__(self):
        """Initialize without opening a file or accessing private data."""
        self.fd = None

    def __enter__(self):
        """Open and validate the lock file, then acquire its first byte without waiting."""
        if msvcrt is None:
            raise LockError('Pipeline lock unavailable.')
        try:
            _check_path()
            LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
            _check_path()
            flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOINHERIT', 0)
            self.fd = os.open(LOCK_FILE, flags, 0o600)
            opened = os.fstat(self.fd)
            _check_path()
            if (not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                    or not os.path.samestat(opened, LOCK_FILE.stat())):
                raise LockError('Pipeline lock unavailable.')
            os.lseek(self.fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(self.fd, msvcrt.LK_NBLCK, 1)
            except OSError as error:
                # Prefer the Windows locking-violation code; CRT _locking may
                # expose only EACCES for an LK_NBLCK conflict.
                winerror = getattr(error, 'winerror', None)
                if winerror == 33 or (winerror is None and error.errno == errno.EACCES):
                    raise LockBusy('Pipeline execution already in progress.') from None
                raise
            return self
        except BaseException as error:
            if self.fd is not None:
                try:
                    os.close(self.fd)
                finally:
                    self.fd = None
            if isinstance(error, (LockError, KeyboardInterrupt, SystemExit)):
                raise
            raise LockError('Pipeline lock unavailable.') from None

    def __exit__(self, exception_type, exception, traceback):
        """Release the byte and close its handle, without removing the lock file."""
        fd, self.fd = self.fd, None
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)
