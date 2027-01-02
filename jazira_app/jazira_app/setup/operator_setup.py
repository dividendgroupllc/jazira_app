# -*- coding: utf-8 -*-
# Copyright (c) 2026, Jazira App
# License: MIT

"""POS operatori: menyu, narx, taom kartochkasi va mijozlarni kiritadi.

Rol va ruxsatlar har migrate oxirida tekshiriladi: yo'qolgani qaytadan
yaratiladi, borlari (ERPNext'da qo'lda o'zgartirilgan bo'lsa ham) tegilmaydi.
Workspace — `workspace/smart_operator/smart_operator.json`.

O'chirish (delete) huquqi ataylab yo'q. Kassa, ombor, retsept va sozlamalarga
ruxsat berilmaydi. Foydalanuvchilar ERPNext'da yaratiladi (parol kodda turmaydi).
"""

import frappe
from frappe.permissions import add_permission, update_permission_property

ROLE = "Jazira Operator"
WORKSPACE = "Smart Operator"

READ = ("read", "report")
EDIT = ("read", "report", "write", "create")

PERMISSIONS = {
	"Item": EDIT,
	"URY Menu": ("read", "report", "write"),
	"URY Menu Course": EDIT,
	# Menyu saqlanganda ury narxlar ro'yxatini shu foydalanuvchi nomidan yangilaydi
	"Item Price": ("read", "report", "create"),
	"Price List": ("read", "report", "write"),
	"Customer": EDIT,
	"POS Invoice": READ,
	# Formalardagi tanlash ro'yxatlari uchun
	"Item Group": READ,
	"UOM": READ,
	"Customer Group": READ,
	"Territory": READ,
}


def ensure_operator_role():
	if not frappe.db.exists("Role", ROLE):
		frappe.get_doc({"doctype": "Role", "role_name": ROLE, "desk_access": 1}).insert(ignore_permissions=True)

	for doctype, rights in PERMISSIONS.items():
		if not frappe.db.exists("DocType", doctype):
			continue
		if frappe.db.exists("Custom DocPerm", {"parent": doctype, "role": ROLE, "permlevel": 0}):
			continue
		add_permission(doctype, ROLE, 0)
		for right in rights:
			update_permission_property(doctype, ROLE, 0, right, 1)

	_open_workspace_after_login()


def _open_workspace_after_login():
	if not frappe.db.exists("Workspace", WORKSPACE):
		return
	for user in frappe.get_all("Has Role", {"role": ROLE, "parenttype": "User"}, pluck="parent"):
		if user != "Administrator" and not frappe.db.get_value("User", user, "default_workspace"):
			frappe.db.set_value("User", user, "default_workspace", WORKSPACE)
			frappe.clear_cache(user=user)
