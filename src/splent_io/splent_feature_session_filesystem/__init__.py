from splent_framework.blueprints.base_blueprint import BaseBlueprint

session_filesystem_bp = BaseBlueprint(
    "session_filesystem", __name__, template_folder="templates"
)


def init_feature(app):
    from splent_io.splent_feature_session_filesystem.config import inject_config

    inject_config(app)


def inject_context_vars(app):
    return {}
