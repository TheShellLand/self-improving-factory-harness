"""Shared connection locks and exclusive consistent-capture exclusion."""
from contextlib import contextmanager
import fcntl
import math
import os
from pathlib import Path
import stat
import threading
import time


class DatabaseFenceConfig:
    def __init__(self, timeout=None):
        value = os.getenv("SMELT_DATABASE_LOCK_TIMEOUT", "10") if timeout is None else timeout
        if isinstance(value, bool):
            raise ValueError("Database lock timeout must be finite and positive")
        self.timeout = float(value)
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("Database lock timeout must be finite and positive")


class DatabaseFenceClient:
    _registry_lock = threading.Lock()
    _states = {}

    def __init__(self, database_path, config=None):
        self.database_path = Path(database_path).resolve()
        self.path = self.database_path.with_name(self.database_path.name + ".access.lock")
        self.config = config or DatabaseFenceConfig()
        with self._registry_lock:
            self._local = self._states.setdefault(str(self.database_path), threading.local())

    @contextmanager
    def _hold(self, exclusive):
        depth = getattr(self._local, "exclusive_depth", 0)
        if depth:
            if exclusive:
                self._local.exclusive_depth += 1
            try:
                yield
            finally:
                if exclusive:
                    self._local.exclusive_depth -= 1
            return
        if exclusive and getattr(self._local, "shared_depth", 0):
            raise RuntimeError("Close database connections before acquiring capture exclusion")
        descriptor = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("Database access fence must be a regular file")
            deadline = time.monotonic() + self.config.timeout
            while True:
                try:
                    fcntl.flock(descriptor, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Database capture exclusion is busy") from None
                    time.sleep(min(0.01, max(0, deadline - time.monotonic())))
            name = "exclusive_depth" if exclusive else "shared_depth"
            previous = getattr(self._local, name, 0)
            setattr(self._local, name, previous + 1)
            try:
                yield
            finally:
                setattr(self._local, name, previous)
        finally:
            os.close(descriptor)

    def shared(self):
        return self._hold(False)

    def exclusive(self):
        return self._hold(True)

    @property
    def exclusive_held(self):
        return getattr(self._local, "exclusive_depth", 0) > 0
