from splent_framework.blueprints.base_blueprint import BaseBlueprint

session_filesystem_bp = BaseBlueprint(
    "session_filesystem", __name__, template_folder="templates"
)


def init_feature(app):
    # Nothing to do here. The feature loader calls config.inject_config
    # before init_feature, in dev and in prod, and calling it again would
    # build a second session store.
    pass


def inject_context_vars(app):
    return {}
