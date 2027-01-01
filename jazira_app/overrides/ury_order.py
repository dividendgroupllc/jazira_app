"""`sync_order` / `make_invoice`: Desktop POS maydonlari va takrordan himoya.

Kassa `ticket_number`, `active_cashier`, `active_cashier_role`, `client_ref`
yuboradi, lekin upstream ury `sync_order` bularni qabul qilmaydi — Frappe
jimgina tashlab yuborardi: stiker raqami saqlanmas, aloqa uzilib qayta
yuborilgan zakaz esa IKKINCHI chek bo'lib yozilardi.

`client_ref` — kassa yaratgan UUID, `POS Invoice.custom_client_ref` (unique).
"""

import inspect

import frappe
from frappe import _
from frappe.utils import cint, flt

from jazira_app.overrides.pos_closing import assert_shift_open
from ury.ury.doctype.ury_order import ury_order as upstream

EXTRA_ARGS = ("ticket_number", "active_cashier", "active_cashier_role", "client_ref")


def _by_client_ref(client_ref: str):
    return client_ref and frappe.db.get_value("POS Invoice", {"custom_client_ref": client_ref}, "name")


@frappe.whitelist()
def sync_order(**kwargs):
    extras = {k: kwargs.pop(k, None) for k in EXTRA_ARGS}
    client_ref = str(extras["client_ref"] or "").strip()

    existing = _by_client_ref(client_ref)
    if existing:
        return frappe.get_doc("POS Invoice", existing).as_dict()

    assert_shift_open(kwargs.get("pos_profile"))
    kwargs["table"] = None      # stol rejimi yo'q: zakaz faqat stiker raqami bilan
    accepted = inspect.signature(upstream.sync_order).parameters
    result = upstream.sync_order(**{k: v for k, v in kwargs.items() if k in accepted})
    name = result.get("name") if isinstance(result, dict) else None
    if not name:
        return result

    values = {
        "custom_client_ref": client_ref,
        "custom_ticket_number": cint(extras["ticket_number"]),
        "custom_active_cashier": str(extras["active_cashier"] or "").strip(),
        "custom_active_cashier_role": str(extras["active_cashier_role"] or "").strip(),
    }
    values = {k: v for k, v in values.items() if v}
    if not values:
        return result
    try:
        frappe.db.set_value("POS Invoice", name, values, update_modified=False)
    except Exception as e:
        if not (isinstance(e, frappe.DuplicateEntryError) or frappe.db.is_duplicate_entry(e)):
            raise
        # Bir vaqtda kelgan ikkinchi so'rov: o'z chekimizni bekor qilib, birinchisini qaytaramiz
        frappe.db.rollback()
        winner = _by_client_ref(client_ref)
        if not winner:
            raise
        return frappe.get_doc("POS Invoice", winner).as_dict()
    result.update(values)
    return result


def _apply_discount(invoice: str, amount: float, percent: float) -> float:
    """Kassadagi chegirmani Draft chekka yozish. Qaytaradi: upstream uchun foiz.

    Kassir va mijoz ko'rgan summa — `amount` (so'mda). Foiz faqat aynan shu
    summani bersa saqlanadi; aks holda (masalan 48 505 ning 10 foizi) server
    tiyinli summa hisoblab, chek bilan to'lov farq qilib qolardi.
    Chekda avvaldan chegirma bo'lsa, yangisi uning ustiga qo'shiladi.
    """
    doc = frappe.get_doc("POS Invoice", invoice)
    old = flt(doc.discount_amount)
    if amount < 0 or amount > flt(doc.grand_total) + 0.01:
        frappe.throw(_("Chegirma ({0}) buyurtma summasidan ({1}) katta bo'lishi mumkin emas").format(
            amount, flt(doc.grand_total)))
    if percent and not old and flt(flt(doc.grand_total) * percent / 100, 2) == flt(amount, 2):
        doc.db_set("apply_discount_on", "Grand Total", update_modified=False)
        return percent
    doc.db_set({"apply_discount_on": "Grand Total", "additional_discount_percentage": 0,
                "discount_amount": old + amount}, update_modified=False)
    return 0


@frappe.whitelist()
def make_invoice(customer, payments, cashier, pos_profile, owner,
                 additionalDiscount=None, table=None, invoice=None,
                 discount_amount=None, discount_percent=None):
    """To'lov o'tgan, lekin javobi kassaga yetmagan bo'lsa — qayta so'rov xato bermaydi.

    `discount_amount` (so'm) va `discount_percent` — kassadagi chegirma; upstream
    faqat foizni biladi, summadagi chegirmani shu yerda qo'shamiz.
    """
    table_to_free = None
    if invoice:
        draft = frappe.db.get_value("POS Invoice", invoice, [
            "docstatus", "custom_cancelled", "restaurant_table"], as_dict=True)
        if not draft:
            frappe.throw(_("'{0}' zakazi topilmadi").format(invoice))
        if draft.docstatus == 1:
            return None
        if draft.docstatus == 2 or draft.custom_cancelled:
            frappe.throw(_("'{0}' zakazi bekor qilingan, to'lov olib bo'lmaydi").format(invoice))
        if draft.restaurant_table and not table:
            table_to_free = _detach_table(invoice, draft.restaurant_table)
    assert_shift_open(pos_profile)
    if invoice and flt(discount_amount):
        additionalDiscount = _apply_discount(invoice, flt(discount_amount), flt(discount_percent))
    result = upstream.make_invoice(
        customer=customer, payments=payments, cashier=cashier, pos_profile=pos_profile, owner=owner,
        additionalDiscount=additionalDiscount, table=table, invoice=invoice)
    _credit_register(invoice, pos_profile)
    if table_to_free:
        frappe.db.set_value("URY Table", table_to_free, "occupied", 0)
    return result


def _detach_table(invoice: str, table: str):
    """Avval stolga yozilgan zakazni stolsiz to'lash uchun.

    Upstream stolli zakazni `table` siz topolmaydi, `table` bilan esa chek
    chop etilishini talab qiladi — ikkala holda ham pul olingan, chek o'tmagan bo'lardi.
    Qaytaradi: to'lovdan keyin bo'shatiladigan stol (unda boshqa zakaz bo'lmasa).
    """
    frappe.db.set_value("POS Invoice", invoice, {
        "restaurant_table": None, "custom_merged_tables": None}, update_modified=False)
    busy = frappe.db.exists("POS Invoice", {
        "docstatus": 0, "custom_cancelled": 0, "restaurant_table": table})
    return None if busy else table


def _credit_register(invoice: str, pos_profile: str):
    """Chek pulni olgan kassaga yoziladi, zakazni saqlaganga emas.

    Kassa 1 saqlagan zakazning puli kassa 2 da olinsa, naqd kassa 2 tortmasida —
    smena yopilishida ham o'sha kassada kutilishi kerak.
    """
    me = frappe.session.user
    if invoice and frappe.db.exists("POS Profile User", {"parent": pos_profile, "user": me}):
        frappe.db.set_value("POS Invoice", invoice, {"owner": me, "cashier": me}, update_modified=False)
