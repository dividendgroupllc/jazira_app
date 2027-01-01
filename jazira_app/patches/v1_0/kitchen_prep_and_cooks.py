"""Oshxona ekrani: tayyorlash vaqti va oshpazlar.

- URY Production Unit: tayyorlash vaqti (daqiqa) + oshpazlar jadvali (PIN bilan)
- POS Invoice: smena yopilishida retsept bo'yicha ishlab chiqarilgan vaqt
  (oshxona "Tayyor" bosmagan taomlar uchun zaxira yo'l — ikki marta
  ishlab chiqarmaslik uchun belgi)
"""

from frappe.custom.doctype.custom_field.custom_field import create_custom_fields


def execute():
    create_custom_fields({
        "URY Production Unit": [
            {"fieldname": "custom_kds_section", "fieldtype": "Section Break",
             "label": "Oshxona ekrani", "insert_after": "order_type"},
            {"fieldname": "custom_prep_minutes", "fieldtype": "Int",
             "label": "Tayyorlash vaqti (daqiqa)", "default": "10",
             "insert_after": "custom_kds_section",
             "description": "Bitta taom uchun. Zakazdagi taomlar soniga o'zi ko'paytiriladi."},
            {"fieldname": "custom_cooks", "fieldtype": "Table",
             "label": "Oshpazlar", "options": "Jazira Production Unit Cook",
             "insert_after": "custom_prep_minutes"},
        ],
        "POS Invoice": [
            {"fieldname": "custom_kitchen_stock_at", "fieldtype": "Datetime",
             "label": "Ishlab chiqarish (smena yopilishi)", "read_only": 1, "hidden": 1,
             "allow_on_submit": 1, "no_copy": 1, "insert_after": "custom_client_ref"},
        ],
    }, update=True)
