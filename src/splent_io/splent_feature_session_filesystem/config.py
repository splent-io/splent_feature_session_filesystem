"""Filesystem-backed session configuration.

Every value has a working default, so the feature needs no .env entry to
run. What each setting is for, and how to size it, is in the README.
"""

import logging
import os

from splent_io.splent_feature_session_filesystem.cache import SessionFileCache

logger = logging.getLogger(__name__)

DEFAULT_DIR = "/tmp/flask_sessions"
# Enough for a busy product. Even at a 4 KB disk block per file a full
# store stays under half a gigabyte, and visitors' sessions go first. A
# full store is evicted in one scan per ten thousand new sessions, outside
# any request.
DEFAULT_THRESHOLD = 100_000
# A day. Longer than the hour a CSRF token is good for, short enough that a
# crawler's visits are gone by tomorrow.
DEFAULT_ANONYMOUS_LIFETIME = 86_400
DEFAULT_CLEANUP_INTERVAL = 3_600
# flask_wtf's own default for WTF_CSRF_TIME_LIMIT.
CSRF_TIME_LIMIT = 3_600


def _count(name: str, raw: str | None, default: int) -> int:
    """A whole number of at least zero, read from the environment.

    A line left blank in an .env means the default. Anything else that is
    not a count is refused by name, because a session store that quietly
    fell back would hide the typo until people started getting signed out.
    """
    raw = (raw or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        raise ValueError(f"{name} must be a whole number, 0 or more, not {raw!r}")
    return value


def inject_config(app):
    directory = (os.getenv("SESSION_FILE_DIR") or "").strip() or DEFAULT_DIR
    # Each variable is named twice so feature:release finds every os.getenv
    # it reads and lists it in the contract.
    threshold = _count(
        "SESSION_FILE_THRESHOLD",
        os.getenv("SESSION_FILE_THRESHOLD"),
        DEFAULT_THRESHOLD,
    )
    anonymous = _count(
        "SESSION_FILE_ANONYMOUS_LIFETIME",
        os.getenv("SESSION_FILE_ANONYMOUS_LIFETIME"),
        DEFAULT_ANONYMOUS_LIFETIME,
    )
    interval = _count(
        "SESSION_FILE_CLEANUP_INTERVAL",
        os.getenv("SESSION_FILE_CLEANUP_INTERVAL"),
        DEFAULT_CLEANUP_INTERVAL,
    )

    csrf_limit = app.config.get("WTF_CSRF_TIME_LIMIT", CSRF_TIME_LIMIT)
    if anonymous and isinstance(csrf_limit, int) and anonymous < csrf_limit:
        # The token outlives the session that holds it, so a visitor who
        # takes longer than that over a form gets "The CSRF session token
        # is missing".
        logger.warning(
            "SESSION_FILE_ANONYMOUS_LIFETIME is %s seconds, shorter than "
            "WTF_CSRF_TIME_LIMIT (%s). A visitor slower than that over a "
            "form loses its CSRF token. Set it to %s or more.",
            anonymous,
            csrf_limit,
            csrf_limit,
        )

    app.config.update(
        {
            # Flask-Session's "filesystem" type is deprecated, and builds
            # its own cache with no way to change how it evicts. The
            # cachelib type takes the store as it is given.
            "SESSION_TYPE": "cachelib",
            "SESSION_CACHELIB": SessionFileCache(
                directory,
                threshold=threshold,
                anonymous_timeout=anonymous,
                cleanup_interval=interval,
            ),
            "SESSION_PERMANENT": False,
            # Kept in the config, though Flask-Session no longer reads them,
            # so console and config listings show what the store runs with.
            "SESSION_FILE_DIR": directory,
            "SESSION_FILE_THRESHOLD": threshold,
            "SESSION_FILE_ANONYMOUS_LIFETIME": anonymous,
            "SESSION_FILE_CLEANUP_INTERVAL": interval,
        }
    )
