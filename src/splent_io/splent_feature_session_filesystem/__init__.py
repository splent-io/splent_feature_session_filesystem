from splent_framework.blueprints.base_blueprint import BaseBlueprint

session_filesystem_bp = BaseBlueprint(
    "session_filesystem", __name__, template_folder="templates"
)


def init_feature(app):
    from splent_io.splent_feature_session_filesystem.config import build_store

    # Here, not in inject_config: the framework resolves SESSION_FILE_* right
    # after inject_config, and the store is built from what it resolved. The
    # framework starts Flask-Session once every feature has loaded.
    build_store(app)


def inject_context_vars(app):
    return {}
