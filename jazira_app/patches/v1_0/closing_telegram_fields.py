"""POS Closing Entry'da Telegram hisoboti yuborilgan-yuborilmagani."""

from jazira_app.overrides.closing_report import ensure_custom_fields


def execute():
    ensure_custom_fields()
