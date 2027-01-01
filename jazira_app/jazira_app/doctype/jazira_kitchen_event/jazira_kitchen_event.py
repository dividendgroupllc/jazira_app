import frappe
from frappe import _
from frappe.model.document import Document


class JaziraKitchenEvent(Document):
    """Faqat qo'shiladigan jurnal: yozuvni o'zgartirish yoki o'chirish taqiqlangan."""

    def validate(self):
        if not self.is_new():
            frappe.throw(_("Oshxona jurnali yozuvini o'zgartirib bo'lmaydi"))

    def on_trash(self):
        if not frappe.flags.in_test and frappe.session.user != "Administrator":
            frappe.throw(_("Oshxona jurnali yozuvini o'chirib bo'lmaydi"))
