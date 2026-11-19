"""
Unit tests for the filesystem session store.

The production rehearsal of the marketplace signed every user out after
560 anonymous visits to /login. Each visit wrote a session file to hold its
CSRF token, cachelib keeps 500 files by default, and once over that it
deletes the files closest to expiry, which were the signed-in ones.

These tests rebuild that situation in a small Flask app wired exactly as a
product is: Flask-Session, CSRFProtect and this feature's configuration,
resolved by the framework as at boot.
Sessions live in a temporary directory, so nothing outside the test is
touched.
"""

import logging
import os
import re
import threading
import tomllib
from pathlib import Path

import pytest
from cachelib.file import FileSystemCache
from flask import Flask, render_template_string, session
from flask_session import Session
from flask_wtf.csrf import CSRFProtect
from splent_framework.params import runtime
from splent_framework.params.schema import read_pyproject

from splent_io.splent_feature_session_filesystem import cache as cache_module
from splent_io.splent_feature_session_filesystem.cache import SessionFileCache
from splent_io.splent_feature_session_filesystem import init_feature
from splent_io.splent_feature_session_filesystem.config import inject_config

PYPROJECT = Path(__file__).resolve().parents[5] / "pyproject.toml"

FORM = '<form method="post"><input name="csrf_token" value="{{ csrf_token() }}"></form>'
TOKEN = re.compile(r'name="csrf_token" value="([^"]+)"')

SETTINGS = (
    "SESSION_FILE_DIR",
    "SESSION_FILE_THRESHOLD",
    "SESSION_FILE_ANONYMOUS_LIFETIME",
    "SESSION_FILE_CLEANUP_INTERVAL",
)


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    """Settings come from the environment, so start every test without any."""
    for name in SETTINGS:
        # setenv first so whatever a test sets is undone afterwards.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


@pytest.fixture
def ticking_clock(monkeypatch):
    """A clock that moves one second every time anybody reads it.

    cachelib stores expiry in whole seconds and evicts in order of expiry,
    so in a fast test the member and the first visitors would share a
    timestamp and the order between them would be left to os.listdir. A
    clock that always moves gives every write its own second, as a real
    site with visitors arriving over hours does.
    """
    now = [1_000_000.0]

    def tick():
        now[0] += 1
        return now[0]

    monkeypatch.setattr(cache_module, "time", tick)
    monkeypatch.setattr("cachelib.file.time", tick)


@pytest.fixture
def inline_maintenance(monkeypatch):
    """Run sweeps and evictions in the thread that triggered them.

    In production they run in a thread of their own, so no request waits on
    a scan of the directory. A test that counts files right after the last
    request needs them finished by then.
    """
    monkeypatch.setattr(SessionFileCache, "background", False)


class Scans:
    """Counts the times anyone lists a directory, and from which thread."""

    def __init__(self, monkeypatch):
        self.threads = []
        for name in ("listdir", "scandir"):
            original = getattr(os, name)
            monkeypatch.setattr(os, name, self._spy(original))

    def _spy(self, original):
        def spy(*args, **kwargs):
            self.threads.append(threading.current_thread())
            return original(*args, **kwargs)

        return spy

    @property
    def count(self):
        return len(self.threads)


def configure_store(app, **product):
    """What the feature loader does: inject_config, the framework resolving
    the SESSION_FILE_* values (``product`` those the product's
    [tool.splent.config] decides), then init_feature."""
    if not PYPROJECT.is_file():
        pytest.skip("an installed package ships no pyproject.toml")
    declared = read_pyproject(
        "splent_feature_session_filesystem", tomllib.loads(PYPROJECT.read_text())
    )
    registry = runtime.ParamRegistry(product)
    registry.add(declared)
    app.extensions[runtime.PARAMS_KEY] = registry
    inject_config(app)
    runtime.resolve_feature(app, "splent_io.splent_feature_session_filesystem")
    init_feature(app)


def build_app(session_dir, configure=None):
    """A product in miniature: a login form and a page only members see."""
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "test"
    if configure is None:
        os.environ["SESSION_FILE_DIR"] = str(session_dir)
        configure_store(app)
    else:
        configure(app)
    # After the store: a test app keeps its sessions in a directory of its
    # own, and these tests count the files in SESSION_DIR.
    app.config["TESTING"] = True
    Session(app)
    CSRFProtect(app)

    @app.get("/login")
    def login_form():
        return render_template_string(FORM)

    @app.post("/login")
    def login():
        # What Flask-Login's login_user leaves in the session.
        session["_user_id"] = "1"
        return "signed in"

    @app.get("/account")
    def account():
        return session.get("_user_id") or ("signed out", 302)

    return app


def sign_in(app):
    member = app.test_client()
    page = member.get("/login").get_data(as_text=True)
    token = TOKEN.search(page).group(1)
    assert member.post("/login", data={"csrf_token": token}).status_code == 200
    assert member.get("/account").get_data(as_text=True) == "1"
    return member


def visit_anonymously(app, times):
    for _ in range(times):
        # A new client each time, a crawler or a passer-by with no cookie.
        assert app.test_client().get("/login").status_code == 200


def session_files(session_dir):
    """The sessions on disk, leaving out cachelib's own bookkeeping.

    Asked of cachelib, because what its count file is called depends on the
    hash its version uses, md5 before 0.15 and sha256 since.
    """
    # threshold=0 so this reader writes no count file of its own.
    reader = FileSystemCache(str(session_dir), threshold=0)
    return [name for name in os.listdir(session_dir) if not reader._is_mgmt(name)]


def test_six_hundred_anonymous_visits_do_not_sign_a_member_out(tmp_path, ticking_clock):
    app = build_app(tmp_path)
    member = sign_in(app)

    visit_anonymously(app, 600)

    assert member.get("/account").get_data(as_text=True) == "1"
    # The CSRF token of every visit was kept, so the files are all there.
    assert len(session_files(tmp_path)) >= 600


def test_the_old_wiring_signs_the_member_out(tmp_path, ticking_clock):
    """Control. The store cachelib builds by default loses the member.

    Without this the test above could pass for a reason that has nothing to
    do with the fix, such as anonymous visits not being stored at all.
    """

    def cachelib_defaults(app):
        app.config.update(
            SESSION_TYPE="cachelib",
            SESSION_CACHELIB=FileSystemCache(str(tmp_path), threshold=500),
        )

    app = build_app(tmp_path, configure=cachelib_defaults)
    member = sign_in(app)

    visit_anonymously(app, 600)

    assert member.get("/account").status_code == 302


def test_a_full_store_evicts_anonymous_sessions_before_members(
    tmp_path, monkeypatch, ticking_clock, inline_maintenance
):
    """Even a store at its threshold keeps the member.

    Anonymous sessions expire long before a member's, and cachelib evicts in
    order of expiry, so a flood of form visits pushes out other visitors and
    never someone who signed in.
    """
    monkeypatch.setenv("SESSION_FILE_THRESHOLD", "50")
    app = build_app(tmp_path)
    member = sign_in(app)

    visit_anonymously(app, 120)

    assert member.get("/account").get_data(as_text=True) == "1"
    assert len(session_files(tmp_path)) <= 51


def test_an_anonymous_form_still_passes_its_csrf_check(tmp_path):
    app = build_app(tmp_path)
    visitor = app.test_client()
    page = visitor.get("/login").get_data(as_text=True)
    token = TOKEN.search(page).group(1)

    assert visitor.post("/login", data={"csrf_token": token}).status_code == 200
    assert visitor.post("/login", data={"csrf_token": "forged"}).status_code == 400


def test_defaults_suit_production(tmp_path):
    app = Flask(__name__)
    os.environ["SESSION_FILE_DIR"] = str(tmp_path)
    configure_store(app)

    store = app.config["SESSION_CACHELIB"]
    assert app.config["SESSION_TYPE"] == "cachelib"
    assert app.config["SESSION_FILE_THRESHOLD"] == 100_000
    assert store._threshold == 100_000
    assert store._path == str(tmp_path)
    assert app.config["SESSION_FILE_ANONYMOUS_LIFETIME"] == 86_400
    assert app.config["SESSION_FILE_CLEANUP_INTERVAL"] == 3_600


def test_the_store_follows_what_the_framework_resolved(tmp_path, monkeypatch):
    """Built in init_feature, after the framework resolved the values: a
    docker/.env merged before the product changed its threshold still says
    the default, and the product's value is the one the store keeps."""
    monkeypatch.setenv("SESSION_FILE_DIR", str(tmp_path))
    monkeypatch.setenv("SESSION_FILE_THRESHOLD", "100000")
    app = Flask(__name__)

    configure_store(app, SESSION_FILE_THRESHOLD=2500)

    assert app.config["SESSION_FILE_THRESHOLD"] == 2500
    assert app.config["SESSION_CACHELIB"]._threshold == 2500


def test_a_visitor_lifetime_shorter_than_a_csrf_token_is_warned_about(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setenv("SESSION_FILE_DIR", str(tmp_path))
    monkeypatch.setenv("SESSION_FILE_ANONYMOUS_LIFETIME", "600")
    app = Flask(__name__)
    app.config["WTF_CSRF_TIME_LIMIT"] = 3600

    with caplog.at_level(logging.WARNING):
        configure_store(app)

    assert "SESSION_FILE_ANONYMOUS_LIFETIME" in caplog.text
    assert "WTF_CSRF_TIME_LIMIT" in caplog.text


def test_the_default_visitor_lifetime_outlives_a_csrf_token(tmp_path, caplog):
    os.environ["SESSION_FILE_DIR"] = str(tmp_path)
    app = Flask(__name__)
    app.config["WTF_CSRF_TIME_LIMIT"] = 3600

    with caplog.at_level(logging.WARNING):
        configure_store(app)

    assert "SESSION_FILE_ANONYMOUS_LIFETIME" not in caplog.text


def test_settings_come_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_FILE_DIR", str(tmp_path))
    monkeypatch.setenv("SESSION_FILE_THRESHOLD", "2500")
    monkeypatch.setenv("SESSION_FILE_ANONYMOUS_LIFETIME", "7200")
    monkeypatch.setenv("SESSION_FILE_CLEANUP_INTERVAL", "0")
    app = Flask(__name__)
    configure_store(app)

    store = app.config["SESSION_CACHELIB"]
    assert store._threshold == 2500
    assert store.anonymous_timeout == 7200
    assert store.cleanup_interval == 0


def test_a_blank_setting_means_the_default(tmp_path, monkeypatch):
    monkeypatch.setenv("SESSION_FILE_DIR", str(tmp_path))
    monkeypatch.setenv("SESSION_FILE_THRESHOLD", " ")
    app = Flask(__name__)
    configure_store(app)

    assert app.config["SESSION_FILE_THRESHOLD"] == 100_000


@pytest.mark.parametrize("raw", ["many", "-1", "1.5"])
def test_a_setting_that_is_not_a_count_is_refused_by_name(tmp_path, monkeypatch, raw):
    monkeypatch.setenv("SESSION_FILE_DIR", str(tmp_path))
    monkeypatch.setenv("SESSION_FILE_THRESHOLD", raw)

    with pytest.raises(ValueError, match="SESSION_FILE_THRESHOLD"):
        configure_store(Flask(__name__))


class TestLifetimes:
    def test_an_anonymous_session_gets_the_short_lifetime(self, tmp_path):
        store = SessionFileCache(str(tmp_path), threshold=0, anonymous_timeout=60)

        assert store.timeout_for({"csrf_token": "x"}, 2_678_400) == 60

    def test_a_member_keeps_the_lifetime_flask_asked_for(self, tmp_path):
        store = SessionFileCache(str(tmp_path), threshold=0, anonymous_timeout=60)

        assert store.timeout_for({"_user_id": "1"}, 2_678_400) == 2_678_400

    def test_a_shorter_lifetime_is_never_stretched(self, tmp_path):
        store = SessionFileCache(str(tmp_path), threshold=0, anonymous_timeout=60)

        assert store.timeout_for({"csrf_token": "x"}, 30) == 30

    def test_a_session_that_never_expires_still_gets_the_short_lifetime(self, tmp_path):
        store = SessionFileCache(str(tmp_path), threshold=0, anonymous_timeout=60)

        assert store.timeout_for({"csrf_token": "x"}, 0) == 60

    def test_zero_turns_the_short_lifetime_off(self, tmp_path):
        store = SessionFileCache(str(tmp_path), threshold=0, anonymous_timeout=0)

        assert store.timeout_for({"csrf_token": "x"}, 2_678_400) == 2_678_400


class TestCleanup:
    """Expired sessions go even when the store is far below its threshold.

    cachelib on its own only looks for expired files once it is over the
    threshold, so with a threshold high enough to be safe they would pile
    up for ever.
    """

    @pytest.fixture(autouse=True)
    def inline(self, inline_maintenance):
        pass

    def clock(self, monkeypatch, now):
        monkeypatch.setattr(cache_module, "time", lambda: now)
        monkeypatch.setattr("cachelib.file.time", lambda: now)

    def test_expired_sessions_are_removed_and_live_ones_kept(
        self, tmp_path, monkeypatch
    ):
        self.clock(monkeypatch, 1_000_000)
        store = SessionFileCache(
            str(tmp_path),
            threshold=100_000,
            anonymous_timeout=60,
            cleanup_interval=3600,
        )
        for n in range(20):
            store.set(f"session:anon{n}", {"csrf_token": "x"}, timeout=2_678_400)
        store.set("session:member", {"_user_id": "1"}, timeout=2_678_400)

        self.clock(monkeypatch, 1_000_000 + 3601)
        store.set("session:newcomer", {"csrf_token": "y"}, timeout=2_678_400)

        assert sorted(session_files(tmp_path)) == sorted(
            [
                store._get_filename(k).rsplit(os.sep, 1)[1]
                for k in ("session:member", "session:newcomer")
            ]
        )
        assert store.get("session:member") == {"_user_id": "1"}
        # The count cachelib keeps for its threshold agrees with the disk.
        assert store._file_count == 2

    def test_cleanup_runs_at_most_once_per_interval(self, tmp_path, monkeypatch):
        self.clock(monkeypatch, 1_000_000)
        store = SessionFileCache(
            str(tmp_path),
            threshold=100_000,
            anonymous_timeout=60,
            cleanup_interval=3600,
        )
        store.set("session:first", {"csrf_token": "x"}, timeout=2_678_400)

        # Expired, but the interval has not passed, so nobody scans for it.
        self.clock(monkeypatch, 1_000_000 + 120)
        store.set("session:second", {"csrf_token": "y"}, timeout=2_678_400)
        assert len(session_files(tmp_path)) == 2

        self.clock(monkeypatch, 1_000_000 + 3601)
        store.set("session:third", {"csrf_token": "z"}, timeout=2_678_400)
        assert len(session_files(tmp_path)) == 1

    def test_zero_interval_leaves_cleanup_to_cachelib(self, tmp_path, monkeypatch):
        self.clock(monkeypatch, 1_000_000)
        store = SessionFileCache(
            str(tmp_path), threshold=100_000, anonymous_timeout=60, cleanup_interval=0
        )
        store.set("session:first", {"csrf_token": "x"}, timeout=2_678_400)

        self.clock(monkeypatch, 1_000_000 + 10 * 3600)
        store.set("session:second", {"csrf_token": "y"}, timeout=2_678_400)

        assert len(session_files(tmp_path)) == 2

    def test_cleanup_works_without_a_threshold(self, tmp_path, monkeypatch):
        self.clock(monkeypatch, 1_000_000)
        store = SessionFileCache(
            str(tmp_path), threshold=0, anonymous_timeout=60, cleanup_interval=3600
        )
        store.set("session:first", {"csrf_token": "x"}, timeout=2_678_400)

        self.clock(monkeypatch, 1_000_000 + 3601)
        store.cleanup()

        assert session_files(tmp_path) == []

    def test_a_sweep_writes_the_count_once(self, tmp_path, monkeypatch):
        """However many sessions expired. cachelib's own sweep rewrites the
        count file for every file it deletes, which took 15 seconds for
        20000 expired sessions."""
        self.clock(monkeypatch, 1_000_000)
        store = SessionFileCache(str(tmp_path), threshold=100_000, anonymous_timeout=60)
        for n in range(300):
            store.set(f"session:anon{n}", {"csrf_token": "x"}, timeout=2_678_400)
        store.set("session:member", {"_user_id": "1"}, timeout=2_678_400)

        writes = []
        original = cache_module.FileSystemCache.set

        def counting_set(cache, key, value, timeout=None, mgmt_element=False):
            writes.append(key)
            return original(cache, key, value, timeout, mgmt_element)

        monkeypatch.setattr(cache_module.FileSystemCache, "set", counting_set)
        self.clock(monkeypatch, 1_000_000 + 3601)
        store.cleanup()

        assert writes == [store._fs_count_file]
        assert store._file_count == 1
        assert len(session_files(tmp_path)) == 1

    def test_workers_sharing_a_directory_sweep_once_per_interval(
        self, tmp_path, monkeypatch
    ):
        """Every worker of every container sees the same directory, so the
        interval holds for the directory, not for each worker. A deploy that
        starts eight workers does not scan it eight times."""
        self.clock(monkeypatch, 1_000_000)
        first = SessionFileCache(
            str(tmp_path), threshold=100_000, cleanup_interval=3600
        )
        first.set("session:a", {"csrf_token": "x"}, timeout=60)

        self.clock(monkeypatch, 1_000_000 + 120)
        second = SessionFileCache(
            str(tmp_path), threshold=100_000, cleanup_interval=3600
        )
        scans = Scans(monkeypatch)
        second.set("session:b", {"csrf_token": "y"}, timeout=60)

        assert scans.count == 0
        # Expired, and kept until the directory's next sweep is due.
        assert len(session_files(tmp_path)) == 2

    def test_a_failed_sweep_never_fails_the_request(
        self, tmp_path, monkeypatch, caplog
    ):
        """Whatever goes wrong, a cachelib release that renamed something
        included. The sweep is retried next interval."""
        self.clock(monkeypatch, 1_000_000)
        store = SessionFileCache(
            str(tmp_path), threshold=100_000, cleanup_interval=3600
        )

        def broken(*args, **kwargs):
            raise AttributeError("renamed in a later cachelib")

        monkeypatch.setattr(store, "_scan", broken)
        with caplog.at_level(logging.WARNING):
            assert store.set("session:a", {"csrf_token": "x"}) is True

        assert "Could not" in caplog.text
        assert store.get("session:a") == {"csrf_token": "x"}

    def test_starting_a_worker_does_not_scan_the_directory(self, tmp_path, monkeypatch):
        """cachelib counts every file when it starts. With a hundred thousand
        sessions that held up every worker of every deploy."""
        scans = Scans(monkeypatch)

        SessionFileCache(str(tmp_path), threshold=100_000, cleanup_interval=3600)

        assert scans.count == 0


class TestBackground:
    def test_the_sweep_runs_outside_the_request(self, tmp_path, monkeypatch):
        monkeypatch.setattr(cache_module, "time", lambda: 1_000_000)
        monkeypatch.setattr("cachelib.file.time", lambda: 1_000_000)
        store = SessionFileCache(
            str(tmp_path), threshold=100_000, cleanup_interval=3600
        )
        scans = Scans(monkeypatch)

        store.set("session:a", {"csrf_token": "x"})
        store.wait_for_maintenance()

        assert scans.count >= 1
        assert threading.current_thread() not in scans.threads

    def test_a_full_store_is_pruned_outside_the_request(self, tmp_path, monkeypatch):
        store = SessionFileCache(str(tmp_path), threshold=20, cleanup_interval=0)
        scans = Scans(monkeypatch)

        for n in range(40):
            store.set(f"session:{n}", {"csrf_token": "x"})
        store.wait_for_maintenance()

        assert scans.count >= 1
        assert threading.current_thread() not in scans.threads
        assert len(session_files(tmp_path)) < 40


class TestPrune:
    """A store at its threshold evicts in one scan, down to a mark below it.

    cachelib scans the directory twice on every write once it is over the
    threshold and evicts a single file, so each new visitor repeated both
    scans. With a hundred thousand sessions that was 12 seconds a request.
    """

    @pytest.fixture(autouse=True)
    def inline(self, inline_maintenance):
        pass

    def test_a_full_store_scans_once_per_tenth_of_its_threshold(
        self, tmp_path, monkeypatch, ticking_clock
    ):
        store = SessionFileCache(str(tmp_path), threshold=100, cleanup_interval=0)
        for n in range(100):
            store.set(f"session:{n}", {"csrf_token": "x"}, timeout=86_400)
        scans = Scans(monkeypatch)

        for n in range(100, 1100):
            store.set(f"session:{n}", {"csrf_token": "x"}, timeout=86_400)

        # A thousand writes over the threshold, one scan per ten of them.
        assert scans.count <= 1000 // 10
        assert len(session_files(tmp_path)) <= 101

    def test_eviction_goes_down_to_the_low_water_mark(self, tmp_path, ticking_clock):
        store = SessionFileCache(str(tmp_path), threshold=100, cleanup_interval=0)
        for n in range(102):
            store.set(f"session:{n}", {"csrf_token": "x"}, timeout=86_400)

        # The 102nd write found 101 and evicted down to 90, then wrote itself.
        assert len(session_files(tmp_path)) == 91
        assert store._file_count == 91

    def test_eviction_takes_the_sessions_closest_to_expiry(
        self, tmp_path, ticking_clock
    ):
        store = SessionFileCache(
            str(tmp_path), threshold=10, anonymous_timeout=3600, cleanup_interval=0
        )
        store.set("session:member", {"_user_id": "1"}, timeout=2_678_400)
        for n in range(30):
            store.set(f"session:anon{n}", {"csrf_token": "x"}, timeout=2_678_400)

        assert store.get("session:member") == {"_user_id": "1"}
        # The newest visitor is still there, the oldest went first.
        assert store.get("session:anon29") == {"csrf_token": "x"}
        assert store.get("session:anon0") is None

    def test_expired_sessions_go_before_any_live_one(self, tmp_path, monkeypatch):
        now = [1_000_000]
        monkeypatch.setattr(cache_module, "time", lambda: now[0])
        monkeypatch.setattr("cachelib.file.time", lambda: now[0])
        store = SessionFileCache(str(tmp_path), threshold=10, cleanup_interval=0)
        for n in range(5):
            store.set(f"session:old{n}", {"csrf_token": "x"}, timeout=60)
        for n in range(6):
            store.set(f"session:live{n}", {"csrf_token": "x"}, timeout=86_400)

        now[0] += 120
        store.set("session:newcomer", {"csrf_token": "y"}, timeout=86_400)

        assert len(session_files(tmp_path)) == 7
        assert all(store.get(f"session:live{n}") for n in range(6))


def test_a_test_app_keeps_sessions_out_of_the_products_directory(tmp_path, monkeypatch):
    """The development server, running as root, makes the product's
    directory: a test app writing there failed or hung."""
    product_dir = tmp_path / "product_sessions"
    monkeypatch.setenv("SESSION_FILE_DIR", str(product_dir))
    app = Flask(__name__)
    app.config["TESTING"] = True

    configure_store(app)

    directory = app.config["SESSION_FILE_DIR"]
    assert directory != str(product_dir)
    assert os.path.isdir(directory) and os.access(directory, os.W_OK)
    assert app.config["SESSION_CACHELIB"]._path == directory
    assert not product_dir.exists()


def test_test_apps_of_one_process_share_their_directory(monkeypatch):
    from splent_io.splent_feature_session_filesystem.config import (
        sessions_of_test_apps,
    )

    assert sessions_of_test_apps() == sessions_of_test_apps()
