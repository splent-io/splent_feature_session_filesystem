"""The directory sessions are kept in, and what keeps it from filling up.

Flask-Session hands every session to a cachelib ``FileSystemCache``, one
file per session. Left at its defaults that cache signs people out. It holds
500 files and, once over, deletes the ones closest to expiry, which on a
quiet site are the members who signed in a while ago. Every anonymous visit
to a page with a form adds a file, because the CSRF token lives in the
session, so 500 visits to /login by crawlers or passers-by were enough to
sign everybody out during the marketplace's production rehearsal.

``SessionFileCache`` keeps cachelib's file format, so sessions written
before it survive the upgrade, and changes three things.

* The threshold is a setting, with a default sized for production.
* A session nobody signed in to expires sooner, after
  ``anonymous_timeout`` seconds instead of Flask's 31 days. It holds a CSRF
  token that is only good for an hour anyway. Because a full store evicts
  in order of expiry, it now gives up visitors before members.
* Expired sessions are swept every ``cleanup_interval`` seconds. cachelib
  only looks for them once it is over the threshold, so with a threshold
  high enough to be safe they would never go.

Housekeeping is done here, not by cachelib, because cachelib's costs grow
with the directory. Once over the threshold it scans the directory twice
on every write and evicts a single file, so each new visitor repeated both
scans, 12 seconds a request with a hundred thousand sessions. Its sweep
rewrites the count file once per file it deletes. And it counts every file
whenever a worker starts. Here a full store evicts in one scan down to a
tenth below the threshold, a sweep writes the count once, starting a worker
scans nothing, and both scans run in a thread of their own so no request
waits on them. The interval is kept in a stamp file in the directory, so
every worker of every container sharing it sweeps it once per interval
between them.

The only parts of cachelib relied on beyond its public API are the file
layout (a 4 byte expiry header before the pickle, ``_path``,
``_get_filename``, ``_fs_count_file``, ``_fs_transaction_suffix``), the
count (``_threshold``, ``_over_threshold``) and ``_prune``, the hook ``set``
calls before it writes. Tested with cachelib 0.14 and 0.17. A scan that
fails on a later release is logged and never fails a request.

Why the anonymous sessions are kept at all. flask_wtf has no stateless CSRF
mode, its token is checked against a value kept in the session, and
Flask-Session replaces the whole session interface, with no way to keep
some sessions in a signed cookie and others on disk. Skipping storage for
anonymous visitors would break every anonymous form, from login to contact.
Making their sessions short lived and first to go gets the same protection
for members without touching CSRF.
"""

import logging
import os
import struct
import threading
import time as _time
from datetime import timedelta

from cachelib.file import FileSystemCache

logger = logging.getLogger(__name__)

#: What Flask-Login leaves in the session of someone who signed in. A
#: session without it belongs to a visitor.
SIGNED_IN_KEY = "_user_id"


def time() -> float:
    """The clock. A function of its own so a test can move it."""
    return _time.time()


#: Kept in the session directory. Its modification time is when the last
#: sweep started. It ends like cachelib's own temporary files, so cachelib
#: never takes it for a session, nor counts or evicts it.
SWEEP_STAMP = "__splent_session_sweep"


class SessionFileCache(FileSystemCache):
    """A ``FileSystemCache`` that is safe to hold sessions in production.

    :param cache_dir: where the session files go.
    :param threshold: how many sessions to keep before evicting, 0 for no
        limit at all.
    :param anonymous_timeout: seconds a visitor's session lives, 0 to give
        it the same lifetime as a member's.
    :param cleanup_interval: least seconds between two sweeps for expired
        sessions of the directory, 0 to sweep only when over the threshold.
    :param mode: the file mode, 0600 when not given.
    """

    #: Run sweeps and evictions in a thread of their own. Tests turn it off
    #: to count files right after a write.
    background = True

    def __init__(
        self,
        cache_dir: str,
        threshold: int,
        anonymous_timeout: int = 0,
        cleanup_interval: int = 0,
        mode: int | None = None,
    ):
        # Set before cachelib's constructor runs, because it already writes
        # through set() to record how many files there are.
        self.anonymous_timeout = anonymous_timeout
        self.cleanup_interval = cleanup_interval
        # The first write after the process starts looks at the stamp, so a
        # restart after a long downtime does not wait an interval to sweep.
        self._next_cleanup = 0.0
        self._maintenance = threading.Lock()
        self._worker: threading.Thread | None = None
        # A threshold of 0 keeps cachelib from counting every file as the
        # worker starts. The count file in the directory is shared, carries
        # over from the last run, and the next scan sets it right.
        super().__init__(cache_dir, threshold=0, mode=mode)
        self._threshold = threshold
        self._stamp = os.path.join(
            self._path, SWEEP_STAMP + self._fs_transaction_suffix
        )

    @property
    def low_water(self) -> int:
        """How many sessions a full store is evicted down to.

        A tenth below the threshold, so the scan that evicts is paid for by
        the next tenth of the threshold in new sessions, not by each one.
        """
        return self._threshold - max(1, self._threshold // 10)

    def timeout_for(self, value, timeout):
        """The lifetime one session is stored with, in seconds.

        A member keeps whatever Flask asked for. A visitor gets the shorter
        anonymous lifetime, never a longer one than Flask asked for.
        """
        if isinstance(timeout, timedelta):
            timeout = int(timeout.total_seconds())
        if timeout is None:
            timeout = self.default_timeout
        if (
            not self.anonymous_timeout
            or not isinstance(value, dict)
            or SIGNED_IN_KEY in value
        ):
            return timeout
        if timeout == 0 or timeout > self.anonymous_timeout:
            return self.anonymous_timeout
        return timeout

    def set(self, key, value, timeout=None, mgmt_element=False):
        if mgmt_element:
            # cachelib's own bookkeeping, the count of files.
            return super().set(key, value, timeout, mgmt_element=True)
        self._sweep_when_due()
        return super().set(key, value, self.timeout_for(value, timeout))

    def cleanup(self) -> None:
        """Delete every expired session and recount the ones left, now.

        Several workers share the directory and each keeps the count with a
        read and a write of its own, so the count drifts. Recounting here
        puts it right, since the threshold is only as good as the count.
        """
        self._scan(evict=False)

    def wait_for_maintenance(self, timeout: float | None = None) -> None:
        """Wait for a sweep or an eviction running in the background."""
        worker = self._worker
        if worker is not None:
            worker.join(timeout)

    def _prune(self) -> None:
        # Called by cachelib's set() before every new session is written.
        if self._over_threshold():
            self._maintain(evict=True)

    def _sweep_when_due(self) -> None:
        if not self.cleanup_interval:
            return
        now = time()
        if now < self._next_cleanup:
            return
        self._next_cleanup = now + self.cleanup_interval
        try:
            last = os.stat(self._stamp).st_mtime
        except FileNotFoundError:
            last = None
        except OSError:
            logger.warning("Could not read %s", self._stamp, exc_info=True)
            return
        if last is not None and now - last < self.cleanup_interval:
            # Another worker swept a moment ago.
            self._next_cleanup = last + self.cleanup_interval
            return
        try:
            with open(self._stamp, "a"):
                pass
            os.utime(self._stamp, (now, now))
        except OSError:
            logger.warning("Could not write %s", self._stamp, exc_info=True)
            return
        self._maintain(evict=False)

    def _maintain(self, evict: bool) -> None:
        """Scan the directory once, in the background unless turned off.

        A scan already running in this process covers this one too, so it
        is skipped rather than queued.
        """
        if not self._maintenance.acquire(blocking=False):
            return
        if not self.background:
            try:
                self._scan_safely(evict)
            finally:
                self._maintenance.release()
            return

        def run():
            try:
                self._scan_safely(evict)
            finally:
                self._maintenance.release()

        self._worker = threading.Thread(
            target=run, name="session-file-maintenance", daemon=True
        )
        self._worker.start()

    def _scan_safely(self, evict: bool) -> None:
        try:
            self._scan(evict)
        except Exception:
            # Whatever it was, a cachelib release that renamed something
            # included, the request that triggered the scan must not fail
            # with it. The next write over the threshold or the next
            # interval tries again.
            logger.warning("Could not tidy the session directory", exc_info=True)

    def _scan(self, evict: bool) -> None:
        """One pass over the directory.

        Expired sessions are deleted. If the rest is over the threshold, or
        the pass was started by a full store and the rest is over the low
        water mark, the sessions closest to expiry go until it is down to
        the mark. The count is written once, at the end.
        """
        now = time()
        count_file = os.path.basename(self._get_filename(self._fs_count_file))
        live = []
        with os.scandir(self._path) as entries:
            for entry in entries:
                name = entry.name
                if name == count_file or name.endswith(self._fs_transaction_suffix):
                    continue
                expires = self._expiry(entry.path)
                if expires is None:
                    continue
                if expires != 0 and expires < now:
                    self._remove(entry.path)
                else:
                    live.append((expires or float("inf"), entry.path))

        if self._threshold:
            keep = len(live)
            if keep > self._threshold or (evict and keep > self.low_water):
                keep = self.low_water
            live.sort()
            for _, path in live[: len(live) - keep]:
                self._remove(path)
            # Written once, and only by a store that counts. Writes by
            # other workers during the scan are lost from the count until
            # the next scan, which errs on the side of keeping sessions.
            self.set(self._fs_count_file, keep, mgmt_element=True)

    @staticmethod
    def _expiry(path: str) -> int | None:
        try:
            with open(path, "rb") as handle:
                return struct.unpack("I", handle.read(4))[0]
        except FileNotFoundError:
            return None
        except (OSError, struct.error):
            logger.warning("Could not read session file %s", path, exc_info=True)
            return None

    @staticmethod
    def _remove(path: str) -> None:
        try:
            os.remove(path)
        except FileNotFoundError:
            # Another worker got there first.
            pass
        except OSError:
            # Left for the next scan, which tries again.
            logger.warning("Could not delete session file %s", path, exc_info=True)
