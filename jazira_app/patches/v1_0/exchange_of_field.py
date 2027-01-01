"""POS Invoice: almashtirilgan taom cheki qaysi chekdan kelib chiqqani."""

from jazira_app.overrides.order_changes import ensure_custom_fields


def execute():
    ensure_custom_fields()
