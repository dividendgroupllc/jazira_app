"""POS Opening Entry: ikkinchi kassaning boshlang'ich puli (smena yopilishida kutilgan naqdga kiradi)."""

from jazira_app.overrides.pos_closing import ensure_custom_fields


def execute():
    ensure_custom_fields()
