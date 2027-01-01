"""Kassa Bot — kassa yopilganda hisobot yuboradigan Telegram bot sozlamasi (bitta sahifa)."""

import re

import frappe
import requests
from frappe import _
from frappe.model.document import Document

API_URL = "https://api.telegram.org/bot{token}/sendMessage"
TIMEOUT = 20


class KassaBot(Document):
    def validate(self):
        self.group_id = (self.group_id or "").strip()
        token = (self.bot_token or "").strip()
        if token and not self.is_dummy_password(token):
            self.bot_token = token
            if not re.fullmatch(r"\d+:[\w-]{30,}", token):
                frappe.throw(_("Token noto'g'ri. @BotFather bergan tokenni to'liq ko'chiring."))
        if self.group_id and not re.fullmatch(r"-?\d+", self.group_id):
            frappe.throw(_("Guruh ID faqat raqam bo'ladi, masalan -1001234567890."))
        if self.enabled and not (token and self.group_id):
            frappe.throw(_("Bot yoqilgan bo'lsa, token va guruh ID kerak."))


def _settings() -> tuple:
    doc = frappe.get_doc("Kassa Bot")
    return doc.enabled, doc.get_password("bot_token", raise_exception=False) or "", doc.group_id or ""


def is_ready() -> bool:
    return all(_settings())


def send(text: str) -> str:
    """Guruhga xabar. Qaytaradi: "" — yuborildi, aks holda sababi (token hech qachon chiqmaydi)."""
    _enabled, token, group = _settings()
    if not (token and group):
        return _("Token yoki guruh ID kiritilmagan.")
    try:
        data = _post(token, group, text)
        moved = (data.get("parameters") or {}).get("migrate_to_chat_id")
        if moved:       # guruh superguruhga aylangan: Telegram unga yangi ID beradi
            frappe.db.set_single_value("Kassa Bot", "group_id", str(moved))
            data = _post(token, moved, text)
    except Exception:   # xato matnida token bor havola bo'ladi, shuning uchun u yozilmaydi
        return _("Telegram'ga ulanib bo'lmadi. Serverda internet borligini tekshiring.")
    if data.get("ok"):
        return ""
    code, reason = data.get("error_code"), data.get("description") or ""
    if code in (401, 404):
        return _("Token noto'g'ri yoki bekor qilingan.")
    if code == 403 or "chat not found" in reason:
        return _("Guruh topilmadi. Bot guruhga qo'shilganini va guruh ID'ni tekshiring.")
    return _("Telegram xabarni qabul qilmadi: {0}").format(reason)


def _post(token: str, group, text: str) -> dict:
    return requests.post(API_URL.format(token=token), timeout=TIMEOUT, json={
        "chat_id": group, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}).json()


@frappe.whitelist(methods=["POST"])
def send_test():
    frappe.has_permission("Kassa Bot", "write", throw=True)
    error = send("✅ <b>Kassa Bot ulandi</b>\nKassa yopilganda hisobot shu guruhga keladi.")
    if error:
        frappe.throw(error, title=_("Xabar yuborilmadi"))
