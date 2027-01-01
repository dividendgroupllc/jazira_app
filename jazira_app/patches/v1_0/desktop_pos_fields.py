"""Desktop POS server maydonlari.

Ular dastlab qo'lda (Customize Form orqali) yaratilgan edi: toza serverga
o'rnatilganda bo'lmasdi va kassa sinxronlasha olmasdi. Bor maydonga tegilmaydi.
"""

import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

FIELDS = {'POS Invoice': [{'fieldname': 'custom_active_cashier',
                  'label': 'Faol Kassir',
                  'fieldtype': 'Data',
                  'insert_after': 'cashier',
                  'description': 'Chekni kim amalga oshirdi (POS kassiri ismi)',
                  'read_only': 1,
                  'in_list_view': 1,
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_cancel_by',
                  'label': "Bekor So'ragan Foydalanuvchi",
                  'fieldtype': 'Data',
                  'insert_after': 'custom_cancel_requested',
                  'read_only': 1,
                  'no_copy': 1,
                  'allow_on_submit': 1,
                  'print_hide': 1},
                 {'fieldname': 'custom_client_ref',
                  'label': 'Client Ref (UUID)',
                  'fieldtype': 'Data',
                  'insert_after': 'custom_active_cashier',
                  'description': 'Idempotency key — Desktop POS UUID. Server bir xil UUID bilan '
                                 "keladigan sync_order so'rovlarini bitta POS Invoice ga ulaydi "
                                 '(duplikat oldini olish).',
                  'read_only': 1,
                  'hidden': 1,
                  'no_copy': 1,
                  'unique': 1,
                  'print_hide': 1},
                 {'fieldname': 'custom_ticket_number',
                  'label': 'Stiker raqami',
                  'fieldtype': 'Int',
                  'insert_after': 'custom_active_cashier',
                  'description': 'Mijozga beriladigan stiker raqami.'},
                 {'fieldname': 'custom_active_cashier_role',
                  'label': 'Aktiv foydalanuvchi roli',
                  'fieldtype': 'Data',
                  'insert_after': 'custom_client_ref',
                  'description': 'Zakazni urgan foydalanuvchining roli: Kassir yoki Ofitsant',
                  'read_only': 1,
                  'no_copy': 1},
                 {'fieldname': 'custom_cancelled',
                  'label': 'Bekor qilingan (Draft)',
                  'fieldtype': 'Check',
                  'insert_after': 'custom_active_cashier_role',
                  'default': '0',
                  'description': "Draft (to'lanmagan) invoice bekor qilinganini bildiradi. KPI "
                                 'hisoboti uchun cashier saqlanib qoladi.',
                  'read_only': 1,
                  'no_copy': 1,
                  'print_hide': 1}],
 'POS Profile': [{'fieldname': 'custom_desktop_pos_section',
                  'label': 'URY Desktop POS Sozlamalari',
                  'fieldtype': 'Section Break',
                  'insert_after': 'custom_edit_order_type',
                  'collapsible': 1},
                 {'fieldname': 'custom_show_comment',
                  'label': "Izoh maydonini ko'rsatish",
                  'fieldtype': 'Check',
                  'insert_after': 'custom_desktop_pos_section',
                  'default': '1',
                  'description': "Buyurtma oynasida 'Izoh' input maydonini ko'rsatish",
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_show_ticket',
                  'label': "Stiker/Ticket raqamini ko'rsatish",
                  'fieldtype': 'Check',
                  'insert_after': 'custom_show_comment',
                  'default': '1',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_show_customer',
                  'label': "Mijoz tanlashni ko'rsatish",
                  'fieldtype': 'Check',
                  'insert_after': 'custom_show_ticket',
                  'default': '1',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_show_history',
                  'label': "Tranzaksiya tarixini ko'rsatish",
                  'fieldtype': 'Check',
                  'insert_after': 'custom_show_customer',
                  'default': '1',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_show_shifts',
                  'label': "Kassa tarixi panelini ko'rsatish",
                  'fieldtype': 'Check',
                  'insert_after': 'custom_show_history',
                  'default': '1',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_desktop_pos_col1',
                  'fieldtype': 'Column Break',
                  'insert_after': 'custom_show_shifts'},
                 {'fieldname': 'custom_order_type_dine_in',
                  'label': 'Buyurtma turi: Shu yerda',
                  'fieldtype': 'Check',
                  'insert_after': 'custom_desktop_pos_col1',
                  'default': '1',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_order_type_take_away',
                  'label': 'Buyurtma turi: Saboy',
                  'fieldtype': 'Check',
                  'insert_after': 'custom_order_type_dine_in',
                  'default': '1',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_order_type_delivery',
                  'label': 'Buyurtma turi: Dastavka',
                  'fieldtype': 'Check',
                  'insert_after': 'custom_order_type_take_away',
                  'default': '0',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_order_type_delivery_saboy',
                  'label': 'Buyurtma turi: Dastavka Saboy',
                  'fieldtype': 'Check',
                  'insert_after': 'custom_order_type_delivery',
                  'default': '0',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_order_number_type',
                  'label': 'Buyurtma raqami turi',
                  'fieldtype': 'Select',
                  'options': 'Stiker',
                  'insert_after': 'custom_order_type_delivery_saboy',
                  'default': 'Stiker',
                  'description': 'Stiker — mijozga beriladigan raqam.',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_desktop_pos_col2',
                  'fieldtype': 'Column Break',
                  'insert_after': 'custom_order_number_type'},
                 {'fieldname': 'custom_item_columns',
                  'label': 'Mahsulot ustunlar soni (0=avto, 2-6)',
                  'fieldtype': 'Int',
                  'insert_after': 'custom_desktop_pos_col2',
                  'default': '0',
                  'description': '0 qolsa ekran kengligiga qarab avtomatik hisoblanadi',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_company_brand_name',
                  'label': 'POS Brand Name',
                  'fieldtype': 'Data',
                  'insert_after': 'custom_item_columns',
                  'description': "Desktop POS sarlavhasida ko'rsatiladigan brend nomi (masalan: "
                                 "JAZIRA, SMART, SHOXIDA). Bo'sh bo'lsa Company nomi ishlatiladi.",
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_receipt_footer',
                  'label': 'Chek pastki matni',
                  'fieldtype': 'Small Text',
                  'insert_after': 'custom_company_brand_name',
                  'description': 'Har bir chekda eng pastda chiqadigan matn',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_quick_slots_count',
                  'label': 'Tezkor sotuv slotlari soni',
                  'fieldtype': 'Int',
                  'insert_after': 'custom_company_brand_name',
                  'default': '3',
                  'description': 'Desktop POS yuqori qatoridagi tezkor itemlar uchun slot soni (3 '
                                 "yoki 4). Maks 4 ga cheklangan — chunki cart panel kichik bo'lib "
                                 'qoladi.',
                  'allow_on_submit': 1},
                 {'fieldname': 'custom_quick_items_json',
                  'label': 'Tezkor sotuv tovarlari (JSON)',
                  'fieldtype': 'Small Text',
                  'insert_after': 'custom_quick_slots_count',
                  'description': "Desktop POS tezkor tugmalari — item kodlari JSON ro'yxati"}],
 'POS Profile User': [{'fieldname': 'custom_pin',
                       'label': 'Desktop POS PIN',
                       'fieldtype': 'Data',
                       'insert_after': 'custom_main_cashier',
                       'description': 'Desktop POS kirish uchun 4 xonali PIN'}]}


def missing_fields() -> dict:
    found = {}
    for doctype, fields in FIELDS.items():
        absent = [f for f in fields if not frappe.get_meta(doctype).has_field(f["fieldname"])]
        if absent:
            found[doctype] = absent
    return found


def execute():
    absent = missing_fields()
    if absent:
        create_custom_fields(absent, update=False)
    _sticker_only()


def _sticker_only():
    """Stol rejimi yo'q — profilda uni tanlab ham bo'lmasin."""
    field = frappe.db.get_value(
        "Custom Field", {"dt": "POS Profile", "fieldname": "custom_order_number_type"}, "name")
    if field:
        frappe.db.set_value("Custom Field", field, "options", "Stiker")
        frappe.clear_cache(doctype="POS Profile")
    frappe.db.sql("update `tabPOS Profile` set custom_order_number_type='Stiker' "
                  "where ifnull(custom_order_number_type,'') != 'Stiker'")
