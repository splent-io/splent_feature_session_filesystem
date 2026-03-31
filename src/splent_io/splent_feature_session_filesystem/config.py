"""Filesystem-backed session configuration."""

import os


def inject_config(app):
    app.config.update(
        {
            "SESSION_TYPE": "filesystem",
            "SESSION_PERMANENT": False,
            "SESSION_FILE_DIR": os.getenv("SESSION_FILE_DIR", "/tmp/flask_sessions"),
        }
    )
