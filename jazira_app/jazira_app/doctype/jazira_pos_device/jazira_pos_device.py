import secrets

import frappe
from frappe import _
from frappe.model.document import Document


class JaziraPOSDevice(Document):
    def validate(self):
        if self.ip_address:
            self.ip_address = self.ip_address.strip()
            parts = self.ip_address.split(".")
            if len(parts) != 4 or not all(p.isdigit() and 0 <= int(p) <= 255 for p in parts):
                frappe.throw(_("IP manzil noto'g'ri: {0}").format(self.ip_address))
        if self.port and not (1024 <= int(self.port) <= 65535):
            frappe.throw(_("Port 1024..65535 oralig'ida bo'lishi kerak"))
        if self.device_type == "Oshxona" and not self.production_unit:
            frappe.throw(_("Oshxona qurilmasi uchun yo'nalish (Production Unit) majburiy"))
        if not self.get_password("device_token", raise_exception=False):
            self.device_token = secrets.token_urlsafe(24)
