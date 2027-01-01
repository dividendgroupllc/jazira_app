"""POS Profile: tezkor tovarlar uchun alohida maydon (`custom_quick_items_json`).

Avvalgi `custom_quick_items` nomi ury fixture'idagi jadval (POS Quick Item) bilan
to'qnashardi: serverda ustun yo'q, `getPosProfile` esa xato berib, kassa
sinxronlashmasdi.
"""

import frappe

from jazira_app.patches.v1_0 import desktop_pos_fields


def execute():
    desktop_pos_fields.execute()
    # Eski matnli maydon ishlatilgan saytda saqlangan tugmalar yo'qolmasin
    if frappe.db.has_column("POS Profile", "custom_quick_items"):
        frappe.db.sql("""update `tabPOS Profile` set custom_quick_items_json = custom_quick_items
                         where ifnull(custom_quick_items_json, '') = ''
                           and ifnull(custom_quick_items, '') != ''""")
