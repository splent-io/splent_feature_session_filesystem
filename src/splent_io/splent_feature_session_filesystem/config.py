"""Filesystem-backed session configuration.

[tool.splent.config_schema] in pyproject.toml declares the SESSION_FILE_*
settings, and the framework resolves each one into app.config, typed, right
after inject_config: the default, the product's [tool.splent.config], then
the environment. A value that is not a count stops the start, naming the
key. The store is built from them in init_feature (build_store), once they
are resolved and before the framework starts Flask-Session. What each
setting is for, and how to size it, is in the README.
"""

import atexit
import logging
import shutil
import tempfile

from splent_io.splent_feature_session_filesystem.cache import SessionFileCache

logger = logging.getLogger(__name__)

DEFAULT_DIR = "/tmp/flask_sessions"
# flask_wtf's own default for WTF_CSRF_TIME_LIMIT.
CSRF_TIME_LIMIT = 3_600

_sessions_of_test_apps = None


def sessions_of_test_apps():
    """The directory the test apps of this process keep sessions in, made
    on first use and removed when the process ends.

    A test app never writes where the product keeps its sessions. In
    development the server runs as root and the tests as the developer, in
    the same container: a directory made by the server fails the tests with
    PermissionError, and files of root in one left world writable hang them
    in cachelib's retry loop.
    """
    global _sessions_of_test_apps
    if _sessions_of_test_apps is None:
        _sessions_of_test_apps = tempfile.mkdtemp(prefix="splent-test-sessions-")
        atexit.register(shutil.rmtree, _sessions_of_test_apps, True)
    return _sessions_of_test_apps


def inject_config(app):
    """Where sessions are kept. The store itself is build_store's."""
    app.config.update(
        {
            # Flask-Session's "filesystem" type is deprecated, and builds
            # its own cache with no way to change how it evicts. The
            # cachelib type takes the store as it is given.
            "SESSION_TYPE": "cachelib",
            "SESSION_PERMANENT": False,
        }
    )


def build_store(app):
    """Put the session store in app.config, built from the SESSION_FILE_*
    values the framework resolved."""
    directory = str(app.config.get("SESSION_FILE_DIR") or "").strip() or DEFAULT_DIR
    if app.config.get("TESTING"):
        directory = sessions_of_test_apps()
    threshold = app.config["SESSION_FILE_THRESHOLD"]
    anonymous = app.config["SESSION_FILE_ANONYMOUS_LIFETIME"]
    interval = app.config["SESSION_FILE_CLEANUP_INTERVAL"]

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

    app.config["SESSION_FILE_DIR"] = directory
    app.config["SESSION_CACHELIB"] = SessionFileCache(
        directory,
        threshold=threshold,
        anonymous_timeout=anonymous,
        cleanup_interval=interval,
    )
