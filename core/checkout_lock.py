"""Bounded, reentrant exclusion for managed repository writers on POSIX hosts."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat
import threading
import time


class CheckoutLockClient:
    def __init__(self, git_directory, config):
        self.path = Path(git_directory) / "smelt-write.lock"
        self.config = config
        self._mutex = threading.RLock()
        self._local = threading.local()

    @contextmanager
    def hold(self):
        deadline = time.monotonic() + self.config.lock_timeout
        if not self._mutex.acquire(timeout=self.config.lock_timeout):
            raise TimeoutError("Repository writer lock is busy")
        descriptor = None
        try:
            depth = getattr(self._local, "depth", 0)
            if depth == 0:
                descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
                if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                    raise ValueError("Repository writer lock must be a regular file")
                while True:
                    try:
                        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("Repository writer lock is busy") from None
                        time.sleep(min(0.01, max(0, deadline - time.monotonic())))
            self._local.depth = depth + 1
            try:
                yield
            finally:
                self._local.depth = depth
        finally:
            if descriptor is not None:
                os.close(descriptor)
            self._mutex.release()
