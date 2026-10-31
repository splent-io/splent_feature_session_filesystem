"""
Functional tests: the session store of a real product.

The unit tests prove the store in a small app. These prove the product the
feature is installed in got that store, and that its own session interface,
the one every request goes through, keeps a member signed in through a
flood of anonymous sessions.

The product's live session directory is never written to. The store is
swapped for one in a temporary directory, built from the product's own
settings.
"""

import os
import struct

import pytest
from flask import request
from flask_session.cachelib import CacheLibSessionInterface

from splent_framework.params import runtime

from splent_io.splent_feature_session_filesystem.cache import SessionFileCache

#: cachelib's own default, which signed everybody out in the rehearsal.
CACHELIB_THRESHOLD = 500


def isolated(test_app, directory, monkeypatch, threshold=None):
    """A store in *directory* built from the product's own settings.

    Sweeps and evictions run in the test's thread, so what is on disk is
    settled by the time the test looks.
    """
    config = test_app.config
    monkeypatch.setattr(SessionFileCache, "background", False)
    store = SessionFileCache(
        str(directory),
        threshold=config["SESSION_FILE_THRESHOLD"] if threshold is None else threshold,
        anonymous_timeout=config["SESSION_FILE_ANONYMOUS_LIFETIME"],
        cleanup_interval=config["SESSION_FILE_CLEANUP_INTERVAL"],
    )
    monkeypatch.setattr(test_app.session_interface, "cache", store)
    return store


@pytest.fixture
def isolated_store(test_app, tmp_path, monkeypatch):
    return isolated(test_app, tmp_path, monkeypatch)


def save(app, data):
    """Store a new session through the product's interface, return its id."""
    interface = app.session_interface
    with app.test_request_context("/"):
        session = interface.open_session(app, request)
        session.update(data)
        response = app.response_class()
        interface.save_session(app, session, response)
    cookie = response.headers["Set-Cookie"].split(";", 1)[0]
    return cookie.split("=", 1)[1]


def load(app, sid):
    """The session a browser presenting this id would get back."""
    cookie = f"{app.config['SESSION_COOKIE_NAME']}={sid}"
    with app.test_request_context("/", headers={"Cookie": cookie}):
        return dict(app.session_interface.open_session(app, request))


def test_the_product_keeps_sessions_in_this_features_store(test_app):
    interface = test_app.session_interface
    config = test_app.config

    assert isinstance(interface, CacheLibSessionInterface)
    assert isinstance(interface.cache, SessionFileCache)
    assert interface.cache is config["SESSION_CACHELIB"]
    assert interface.cache._path == config["SESSION_FILE_DIR"]
    assert interface.cache._threshold == config["SESSION_FILE_THRESHOLD"]
    # What the product's environment asks for, the feature's default when
    # it asks for nothing, and never cachelib's 500 by accident.
    raw = (os.getenv("SESSION_FILE_THRESHOLD") or "").strip()
    default = (
        test_app.extensions[runtime.PARAMS_KEY]
        .lookup("session_filesystem", "SESSION_FILE_THRESHOLD")
        .default
    )
    assert config["SESSION_FILE_THRESHOLD"] == (int(raw) if raw else default)
    if not raw:
        assert config["SESSION_FILE_THRESHOLD"] != CACHELIB_THRESHOLD


def test_six_hundred_anonymous_sessions_do_not_sign_a_member_out(
    test_app, isolated_store
):
    member = save(test_app, {"_user_id": "1", "_fresh": True})

    for n in range(600):
        save(test_app, {"csrf_token": f"token-{n}"})

    assert load(test_app, member).get("_user_id") == "1"


def test_a_full_store_gives_up_visitors_and_keeps_the_member(
    test_app, tmp_path, monkeypatch
):
    """The same flood against a store far too small for it, so the product's
    own session interface goes through eviction, visitors first."""
    if not test_app.config["SESSION_FILE_ANONYMOUS_LIFETIME"]:
        pytest.skip("the product gives visitors a member's lifetime")
    store = isolated(test_app, tmp_path, monkeypatch, threshold=100)
    member = save(test_app, {"_user_id": "1", "_fresh": True})

    for n in range(600):
        save(test_app, {"csrf_token": f"token-{n}"})

    assert load(test_app, member).get("_user_id") == "1"
    # Six hundred were written, so most visitors were evicted.
    assert store._file_count <= 101
    assert len(os.listdir(tmp_path)) <= 103


def expires_at(app, store, sid):
    """When the file of one session expires, as cachelib wrote it."""
    store_id = app.session_interface._get_store_id(sid)
    with open(store._get_filename(store_id), "rb") as handle:
        return struct.unpack("I", handle.read(4))[0]


def test_a_visitor_expires_before_a_member(test_app, isolated_store):
    """cachelib evicts in order of expiry, so this order is what makes a
    full store give up visitors first."""
    if not test_app.config["SESSION_FILE_ANONYMOUS_LIFETIME"]:
        pytest.skip("the product gives visitors a member's lifetime")
    visitor = save(test_app, {"csrf_token": "token"})
    member = save(test_app, {"_user_id": "1"})

    assert load(test_app, visitor) == {"csrf_token": "token"}
    assert expires_at(test_app, isolated_store, visitor) < expires_at(
        test_app, isolated_store, member
    )
