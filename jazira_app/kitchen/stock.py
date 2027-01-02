"""Oshxona → sklad: retsept (BOM) bo'yicha avtomatik ishlab chiqarish.

Asosiy yo'l — oshpaz "Tayyor" bosganda:
    Ticketdagi har bir retseptli taom uchun Stock Entry (Manufacture):
    xom ashyo / yarim tayyor mahsulot skladdan chiqim, taom kirim.
    Keyin POS chek (update_stock=1) taomni mijozga chiqim qiladi.

Zaxira yo'l — smena yopilganda (POS Closing Entry):
    Oshxona ekraniga bormagan yoki ekrani yo'q filialdagi retseptli taomlar
    ham ishlab chiqariladi — xom ashyo hisobi baribir to'g'ri bo'ladi.

Qoidalar:
- Retsept bir darajada olinadi: pitsa retseptida xamir bo'lsa, tayyor xamir
  skladdan chiqim qilinadi (xamirning o'zi Production Entry bilan alohida
  ishlab chiqariladi). Un ikki marta kamaymaydi.
- Bir ticket bir marta ishlab chiqariladi (qator qulfi + holat).
- Hujjat sanasi — "Tayyor" bosilgan vaqt (server vaqtida).
- Tayyor bo'lgan zakazni bekor qilib bo'lmaydi (`before_cancel_pos_invoice`).
"""

from collections import OrderedDict
from contextlib import contextmanager

import frappe
from frappe import _
from frappe.utils import flt, get_datetime, now_datetime

STATUS_PENDING = "Kutilmoqda"
STATUS_DONE = "Bajarildi"
STATUS_SKIP = "Kerak emas"
STATUS_ERROR = "Xato"

_FINAL = (STATUS_DONE, STATUS_SKIP)


# ── Yordamchilar ────────────────────────────────────────────────────

@contextmanager
def _stock_flags():
    """Sklad minusga ketsa ham hujjat o'tsin (Stock Settings ham shunday)."""
    old_neg = getattr(frappe.flags, "allow_negative_stock", False)
    old_mute = getattr(frappe.flags, "mute_messages", False)
    try:
        frappe.flags.allow_negative_stock = True
        frappe.flags.mute_messages = True
        yield
    finally:
        frappe.flags.allow_negative_stock = old_neg
        frappe.flags.mute_messages = old_mute


def _default_bom(item_code: str) -> str:
    return frappe.db.get_value(
        "BOM", {"item": item_code, "is_default": 1, "is_active": 1, "docstatus": 1}, "name"
    ) or ""


def _company_warehouse(pos_profile: str, production_unit: str = "") -> tuple:
    company, warehouse = "", ""
    if pos_profile:
        company, warehouse = frappe.db.get_value(
            "POS Profile", pos_profile, ["company", "warehouse"]) or ("", "")
    if production_unit:
        unit_wh = frappe.db.get_value("URY Production Unit", production_unit, "warehouse")
        if unit_wh:
            warehouse = unit_wh
    return company or "", warehouse or ""


def _make_manufacture(item_code: str, qty: float, bom: str, company: str, warehouse: str,
                      posting, remarks: str) -> str:
    """Bitta taom uchun Manufacture Stock Entry (ERPNext: 1 ta tayyor mahsulot)."""
    from erpnext.manufacturing.doctype.bom.bom import get_bom_items_as_dict

    raw = get_bom_items_as_dict(bom=bom, company=company, qty=qty, fetch_exploded=0)
    if not raw:
        return ""

    posting = get_datetime(posting)
    se = frappe.new_doc("Stock Entry")
    se.stock_entry_type = "Manufacture"
    se.purpose = "Manufacture"
    se.company = company
    se.set_posting_time = 1
    se.posting_date = posting.date()
    se.posting_time = posting.strftime("%H:%M:%S")
    se.from_warehouse = warehouse
    se.to_warehouse = warehouse
    se.bom_no = bom
    se.use_multi_level_bom = 0
    se.fg_completed_qty = qty
    se.remarks = remarks

    for row in raw.values():
        if flt(row.get("qty"), 3) <= 0:
            continue          # juda kichik miqdor 0 ga yaxlitlansa ERPNext butun hujjatni rad etadi
        se.append("items", {
            "item_code": row["item_code"],
            "qty": row["qty"],
            "uom": row.get("stock_uom"),
            "stock_uom": row.get("stock_uom"),
            "conversion_factor": 1,
            "s_warehouse": warehouse,
            "allow_zero_valuation_rate": 1,
        })
    if not se.items:
        return ""

    se.append("items", {
        "item_code": item_code,
        "qty": qty,
        "uom": frappe.db.get_value("Item", item_code, "stock_uom") or "Nos",
        "conversion_factor": 1,
        "t_warehouse": warehouse,
        "is_finished_item": 1,
        "bom_no": bom,
        "allow_zero_valuation_rate": 1,
    })
    se.flags.ignore_permissions = True
    se.insert()
    se.submit()
    return se.name


def _aggregate(rows) -> "OrderedDict[str, float]":
    out = OrderedDict()
    for r in rows:
        code = (r.get("item_code") or "").strip()
        qty = flt(r.get("qty"))
        if code and qty > 0:
            out[code] = out.get(code, 0) + qty
    return out


def _ticket_invoice(ticket) -> str:
    if ticket.invoice:
        return ticket.invoice
    if ticket.order_ref:
        return frappe.db.get_value("POS Invoice", {"custom_client_ref": ticket.order_ref}, "name") or ""
    return ""


# ── Asosiy yo'l: "Tayyor" ───────────────────────────────────────────

def enqueue_ticket(ticket: str):
    """Ticket tayyor bo'ldi — ishlab chiqarishni fon jarayoniga qo'yish."""
    status = frappe.db.get_value("Jazira Kitchen Ticket", ticket, "stock_status")
    if status in _FINAL or status == STATUS_PENDING:
        return
    frappe.db.set_value("Jazira Kitchen Ticket", ticket,
                        {"stock_status": STATUS_PENDING, "stock_error": ""}, update_modified=False)
    frappe.enqueue(
        "jazira_app.kitchen.stock.manufacture_ticket",
        queue="short", ticket=ticket, enqueue_after_commit=True,
        job_id=f"kds-stock-{ticket}", deduplicate=True,
    )


def manufacture_ticket(ticket: str):
    """Ticketdagi retseptli taomlarni ishlab chiqarish (idempotent)."""
    # Qator qulfi: parallel ikki jarayon bir ticketni ikki marta ishlab chiqarmasin
    locked = frappe.db.sql(
        "select stock_status from `tabJazira Kitchen Ticket` where name=%s for update", ticket)
    if not locked or locked[0][0] in _FINAL:
        return

    doc = frappe.get_doc("Jazira Kitchen Ticket", ticket)
    if not doc.ready_at:
        frappe.db.set_value("Jazira Kitchen Ticket", ticket, "stock_status", "", update_modified=False)
        return

    invoice = _ticket_invoice(doc)
    if invoice:
        done_at = frappe.db.get_value("POS Invoice", invoice, "custom_kitchen_stock_at")
        if done_at and get_datetime(doc.creation) > get_datetime(done_at):
            # Smena yopilishida bu zakaz allaqachon ishlab chiqarilgan
            _finish(ticket, STATUS_SKIP, note=_("Smena yopilishida hisoblangan"))
            return

    company, warehouse = _company_warehouse(doc.pos_profile, doc.production_unit)
    items = _aggregate(doc.items)
    todo = [(code, qty, _default_bom(code)) for code, qty in items.items()]
    todo = [t for t in todo if t[2]]
    if not todo:
        _finish(ticket, STATUS_SKIP)
        return
    if not company or not warehouse:
        _finish(ticket, STATUS_ERROR,
                error=_("POS Profile yoki sklad topilmadi (pos_profile={0})").format(doc.pos_profile))
        return

    remarks = _("Oshxona: {0} · zakaz {1} · ticket {2}").format(
        doc.production_unit or "-", doc.ticket_number or "-", ticket)
    created = []
    try:
        with _stock_flags():
            for code, qty, bom in todo:
                name = _make_manufacture(code, qty, bom, company, warehouse, doc.ready_at, remarks)
                if name:
                    created.append(name)
    except Exception:
        frappe.db.rollback()
        error = frappe.get_traceback()
        frappe.log_error(error, f"KDS ishlab chiqarish: {ticket}")
        _finish(ticket, STATUS_ERROR, error=_short_error(error))
        frappe.db.commit()
        return

    _finish(ticket, STATUS_DONE if created else STATUS_SKIP, entries=created)


def _short_error(tb: str) -> str:
    lines = [l for l in (tb or "").strip().splitlines() if l.strip()]
    return (lines[-1] if lines else "Noma'lum xato")[:500]


def _finish(ticket: str, status: str, entries=None, error: str = "", note: str = ""):
    values = {"stock_status": status, "stock_error": error or note or ""}
    if entries is not None:
        values["stock_entries"] = "\n".join(entries)
    frappe.db.set_value("Jazira Kitchen Ticket", ticket, values, update_modified=False)


@frappe.whitelist()
def retry_stock(ticket: str):
    """ERPNext'dagi "Qayta urinish" tugmasi — xato bo'lgan ishlab chiqarishni qaytarish."""
    if not (frappe.has_permission("Stock Entry", "create")):
        frappe.throw(_("Stock Entry yaratishga ruxsat yo'q"), frappe.PermissionError)
    status = frappe.db.get_value("Jazira Kitchen Ticket", ticket, "stock_status")
    if status in _FINAL:
        return {"status": status}
    frappe.db.set_value("Jazira Kitchen Ticket", ticket,
                        {"stock_status": "", "stock_error": ""}, update_modified=False)
    manufacture_ticket(ticket)
    return {"status": frappe.db.get_value("Jazira Kitchen Ticket", ticket, "stock_status")}


# ── Zaxira yo'l: smena yopilishi ────────────────────────────────────

def on_pos_closing_submit(doc, method=None):
    frappe.enqueue(
        "jazira_app.kitchen.stock.manufacture_for_closing",
        queue="long", closing=doc.name, enqueue_after_commit=True,
        job_id=f"kds-closing-stock-{doc.name}", deduplicate=True,
    )


def manufacture_for_closing(closing: str):
    """Smenadagi oshxona "Tayyor" bosmagan retseptli taomlarni ishlab chiqarish.

    Har bir chek uchun: retseptli taomlar miqdoridan shu chekka bog'langan
    oshxona ticketlaridagi miqdor (holatidan qat'i nazar — tayyor bo'lganlari
    allaqachon, qolganlari "Tayyor" bosilganda ishlab chiqariladi) ayiriladi.
    Qolgani taom bo'yicha jamlanib, har taomga bitta hujjat yaratiladi.
    """
    cdoc = frappe.get_doc("POS Closing Entry", closing)
    if cdoc.docstatus != 1:
        return
    company, warehouse = _company_warehouse(cdoc.pos_profile)
    if not company or not warehouse:
        frappe.log_error(f"POS Profile/sklad topilmadi: {cdoc.pos_profile}", f"KDS smena: {closing}")
        return

    totals = OrderedDict()
    processed = []
    for ref in cdoc.pos_transactions:
        inv = ref.pos_invoice
        if not inv or ref.is_return:
            continue
        inv_doc = frappe.db.get_value(
            "POS Invoice", inv, ["docstatus", "custom_kitchen_stock_at", "custom_client_ref"], as_dict=True)
        if not inv_doc or inv_doc.docstatus != 1 or inv_doc.custom_kitchen_stock_at:
            continue
        sold = _aggregate(frappe.get_all(
            "POS Invoice Item", filters={"parent": inv, "parenttype": "POS Invoice"},
            fields=["item_code", "stock_qty as qty"]))
        ticket_filters = [["invoice", "=", inv]]
        names = frappe.get_all("Jazira Kitchen Ticket", filters=ticket_filters, pluck="name")
        if inv_doc.custom_client_ref:
            names += frappe.get_all("Jazira Kitchen Ticket",
                                    filters={"order_ref": inv_doc.custom_client_ref,
                                             "invoice": ["in", ["", None]]}, pluck="name")
        covered = _aggregate(frappe.get_all(
            "Jazira Kitchen Ticket Item",
            filters={"parent": ["in", names or ["-"]], "parenttype": "Jazira Kitchen Ticket"},
            fields=["item_code", "qty"])) if names else {}
        back = _returned(inv)      # tayyorlanmasdan qaytarilgan — xom ashyo sarflanmagan
        for code, qty in sold.items():
            rest = qty - covered.get(code, 0) - back.get(code, 0)
            if rest > 0:
                totals[code] = totals.get(code, 0) + rest
        processed.append(inv)

    posting = get_datetime(f"{cdoc.posting_date} {cdoc.posting_time or '23:59:59'}")
    remarks = _("Smena yopilishi {0}: oshxona ekranidan o'tmagan taomlar").format(closing)
    created = []
    try:
        with _stock_flags():
            for code, qty in totals.items():
                bom = _default_bom(code)
                if not bom:
                    continue
                name = _make_manufacture(code, qty, bom, company, warehouse, posting, remarks)
                if name:
                    created.append(name)
            stamp = now_datetime()
            for inv in processed:
                frappe.db.set_value("POS Invoice", inv, "custom_kitchen_stock_at", stamp,
                                    update_modified=False)
    except Exception:
        frappe.db.rollback()
        frappe.log_error(frappe.get_traceback(), f"KDS smena ishlab chiqarish: {closing}")
        return
    if created:
        cdoc.add_comment("Comment", _("Retsept bo'yicha ishlab chiqarildi: {0}").format(", ".join(created)))
    frappe.db.commit()
    return created


def _returned(invoice: str) -> dict:
    names = frappe.get_all("POS Invoice", pluck="name", filters={
        "is_return": 1, "return_against": invoice, "docstatus": 1})
    return _aggregate({"item_code": r.item_code, "qty": -flt(r.qty)} for r in frappe.get_all(
        "POS Invoice Item", filters={"parent": ["in", names], "parenttype": "POS Invoice"},
        fields=["item_code", "stock_qty as qty"])) if names else {}


# ── Tayyor zakazni bekor qilish taqiqlanadi ─────────────────────────

def ready_units(invoice: str = "", order_ref: str = "") -> list:
    """Zakazning oshxonada tayyor bo'lgan (kamida bitta taomi) yo'nalishlari."""
    units = set()
    for field, value in (("invoice", invoice), ("order_ref", order_ref)):
        if value:
            for r in frappe.get_all("Jazira Kitchen Ticket", limit=20,
                                    filters={field: value, "status": ["!=", "Bekor qilingan"]},
                                    fields=["name", "status", "production_unit"]):
                if r.status == "Tayyor" or frappe.db.exists(
                        "Jazira Kitchen Ticket Item", {"parent": r.name, "status": "Tayyor"}):
                    units.add(r.production_unit or "oshxona")
    return sorted(units)


@frappe.whitelist()
def order_kitchen_status(invoice: str = "", order_ref: str = ""):
    """Kassa bekor qilishdan oldin so'raydi: zakaz oshxonada tayyor bo'lganmi."""
    if not frappe.has_permission("POS Invoice", "read"):
        frappe.throw(_("Ruxsat yo'q"), frappe.PermissionError)
    if invoice and not order_ref:
        order_ref = frappe.db.get_value("POS Invoice", invoice, "custom_client_ref") or ""
    units = ready_units(invoice, order_ref)
    return {"ready": bool(units), "units": units}


@frappe.whitelist()
def cancel_order(invoice_id, reason):
    """Kassir chekni bekor qiladi — menejer tasdig'isiz, darhol.

    To'langan chek ERPNext'da Cancel qilinadi va smena savdosiga kirmaydi.
    To'lanmagan zakazga `custom_cancelled` belgisi qo'yiladi.
    """
    from jazira_app.overrides import order_changes
    from jazira_app.overrides.desktop_pos import cancelPendingOrder
    from jazira_app.overrides.pos_closing import assert_shift_open

    reason = (reason or "").strip()[:140] or _("Sabab ko'rsatilmagan")
    order_changes._lock_invoice(invoice_id)
    doc = frappe.get_doc("POS Invoice", invoice_id)
    order_changes._check_user(doc)
    if doc.docstatus == 2 or doc.get("custom_cancelled"):
        return {"status": "AlreadyCancelled"}

    before_cancel_pos_invoice(doc)
    if doc.docstatus == 0:
        cancelPendingOrder(invoice_id, reason)
        return {"status": "Cancelled"}

    assert_shift_open(doc.pos_profile)
    blocked = order_changes._blocked(doc)
    if blocked:
        frappe.throw(blocked, title=_("Bekor qilib bo'lmaydi"))
    doc.db_set({"cancel_reason": reason, "custom_cancel_by": frappe.session.user})
    doc.cancel()
    return {"status": "Cancelled"}


def before_cancel_pos_invoice(doc, method=None):
    from jazira_app.overrides.order_changes import assert_can_cancel

    assert_can_cancel(doc.get("name"))
    ready = ready_units(doc.get("name"), doc.get("custom_client_ref") or "")
    if ready:
        units = ", ".join(ready)
        frappe.throw(
            _("Bu zakaz oshxonada tayyorlangan ({0}) — tayyor zakazni bekor qilib bo'lmaydi.").format(units),
            title=_("Bekor qilib bo'lmaydi"),
        )
