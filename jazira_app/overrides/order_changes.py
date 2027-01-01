"""Chekdagi taomni almashtirish va qaytarish (vozvrat) — kassadagi "Tarix" va "To'lov kutilmoqda".

Qoida:
  * Oshpazga ketgan taom — faqat oshpaz AYNAN SHU taomni boshlamagan bo'lsa ("Yangi").
  * Oshpazga biriktirilmagan guruh (tayyor ichimliklar) — har doim.

To'langan chek o'zgartirilmaydi. Vozvrat — ERPNext qaytarish cheki
(`is_return`), almashtirish — qaytarish cheki + yangi taomga alohida chek.
Shunda pul, sklad va smena yopilishi o'zi to'g'ri chiqadi.

To'lanmagan zakaz (`change_unpaid`) hali oshxonaga ketmagan — uning o'zi tahrirlanadi.

`request_id` — kassa yaratgan UUID: aloqa uzilib so'rov qayta kelsa, pul
ikkinchi marta qaytarilmaydi.
"""

import uuid

import frappe
from erpnext.controllers.sales_and_purchase_return import make_return_doc
from frappe import _
from frappe.utils import cint, flt, get_datetime, nowdate, nowtime

from jazira_app.kitchen import api as kitchen
from jazira_app.overrides.pos_closing import assert_shift_open, cash_modes
from ury.ury.doctype.ury_order import ury_order as upstream

EXCHANGE_OF = "custom_exchange_of"
NEW, CANCELLED = "Yangi", "Bekor qilingan"
NO_KITCHEN, UNKNOWN = "Oshxonaga bormaydi", "Noma'lum"


def ensure_custom_fields():
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

    create_custom_fields({"POS Invoice": [{
        "fieldname": EXCHANGE_OF, "label": "Almashtirilgan chek", "fieldtype": "Link",
        "options": "POS Invoice", "insert_after": "return_against", "read_only": 1, "no_copy": 1,
        "depends_on": f"eval:doc.{EXCHANGE_OF}"}]}, update=True)


# ── O'qish ──────────────────────────────────────────────────────────
def _kitchen_routes(pos_profile: str) -> dict:
    """{mahsulot guruhi: yo'nalish} — filialda ekrani bor oshpazlar bo'yicha."""
    branch = frappe.db.get_value("POS Profile", pos_profile, "branch")
    units = frappe.get_all("Jazira POS Device", pluck="production_unit", filters={
        "enabled": 1, "device_type": "Oshxona", "branch": branch, "production_unit": ["is", "set"]})
    return {r.item_group: r.parent for r in frappe.get_all(
        "URY Production Item Groups", fields=["item_group", "parent"],
        filters={"parent": ["in", units or ["-"]], "parenttype": "URY Production Unit"})}


def _tickets(inv) -> list:
    """Chekning bekor qilinmagan oshxona kartalari, taomlari bilan."""
    fields = ["name", "status", "production_unit", "ticket_number", "order_type", "table",
              "cashier", "comment", "order_ref", "ordered_at"]
    rows = frappe.get_all("Jazira Kitchen Ticket", fields=fields, order_by="creation asc",
                          filters={"invoice": inv.name, "status": ["!=", CANCELLED]})
    if inv.get("custom_client_ref"):
        rows += frappe.get_all("Jazira Kitchen Ticket", fields=fields, order_by="creation asc", filters={
            "order_ref": inv.custom_client_ref, "invoice": ["is", "not set"],
            "status": ["!=", CANCELLED]})
    for t in rows:
        t["items"] = frappe.get_all(
            "Jazira Kitchen Ticket Item", order_by="idx asc",
            filters={"parent": t.name, "parenttype": "Jazira Kitchen Ticket"},
            fields=["item_code", "item_name", "qty", "comment", "status", "idx"])
        for i in t["items"]:
            i["status"] = kitchen.item_status(t.status, i)
    return rows


def _returns(invoice: str) -> list:
    return frappe.get_all("POS Invoice", order_by="creation asc", filters={
        "is_return": 1, "return_against": invoice, "docstatus": 1},
        fields=["name", "grand_total", "rounded_total", "custom_client_ref"])


def _returned_qty(returns: list) -> dict:
    """{chek qatori: qaytarilgan soni}"""
    out = {}
    for r in frappe.get_all("POS Invoice Item", fields=["pos_invoice_item", "qty"], filters={
            "parent": ["in", [x.name for x in returns] or ["-"]], "parenttype": "POS Invoice"}):
        out[r.pos_invoice_item] = out.get(r.pos_invoice_item, 0) - flt(r.qty)
    return out


def _total(doc) -> float:
    return flt(doc.get("rounded_total")) or flt(doc.get("grand_total"))


def _blocked(inv) -> str:
    """Chekni umuman o'zgartirib bo'lmasa — sababi."""
    if inv.docstatus == 2 or cint(inv.get("custom_cancelled")):
        return _("Chek bekor qilingan")
    if inv.is_return:
        return _("Bu vozvrat cheki")
    if inv.docstatus == 0:
        return _("Zakaz hali to'lanmagan")
    start = frappe.db.get_value("POS Opening Entry", {
        "pos_profile": inv.pos_profile, "status": "Open", "docstatus": 1}, "min(period_start_date)")
    if not start:
        return _("Kassa yopiq")
    if inv.consolidated_invoice or get_datetime(f"{inv.posting_date} {inv.posting_time}") < get_datetime(start):
        return _("Chek yopilgan smenaga tegishli")
    return ""


def _editable(inv, tickets: list) -> bool:
    """To'lanmagan zakaz oshxonaga ketmaydi — karta bo'lsa, puli olingan (to'lovi yo'lda)."""
    return inv.docstatus == 0 and not cint(inv.get("custom_cancelled")) and not tickets


def _describe(inv) -> dict:
    """Chek, taomlar holati va ular bilan nima qilish mumkinligi."""
    blocked = _blocked(inv)
    tickets = _tickets(inv)
    editable = _editable(inv, tickets)
    returns = [] if inv.is_return else _returns(inv.name)
    returned = _returned_qty(returns)
    routes = _kitchen_routes(inv.pos_profile)
    by_item = {}
    for t in tickets:
        for i in t["items"]:
            if i.status != CANCELLED:
                by_item.setdefault(i.item_code, []).append((t, i))
    items = []
    for d in inv.items:
        left = flt(d.qty) - returned.get(d.name, 0)
        # Bir taom ikki qatorda bo'lsa — kartadagi qatorlar ham shu tartibda
        found = by_item.get(d.item_code) or []
        ticket, line = (found.pop(0) if len(found) > 1 else found[0]) if found and left > 0 else (None, None)
        if ticket:
            status = line.status
        elif left <= 0 and routes.get(d.item_group):
            status = CANCELLED
        else:
            status = UNKNOWN if routes.get(d.item_group) else NO_KITCHEN
        if blocked or left <= 0:
            why = ""
        elif status == UNKNOWN:
            why = _("Oshxona holati ma'lum emas")
        elif status not in (NEW, NO_KITCHEN):
            why = _("Oshpaz boshlagan") if status == "Tayyorlanmoqda" else _("Taom tayyor bo'lgan")
        else:
            why = ""
        items.append({
            "row": d.name, "item_code": d.item_code, "item_name": d.item_name,
            "qty": flt(d.qty), "left": max(left, 0), "rate": flt(d.rate), "amount": flt(d.amount),
            "status": status, "ticket": ticket.name if ticket else "",
            "line": line.idx if line else 0,
            "can_change": not blocked and left > 0 and not why, "why": why,
            "can_edit": editable})
    return {"items": items, "blocked": blocked, "returns": returns}


def _paid_share(inv) -> float:
    """Chegirmadan keyin 1 so'mlik taomga to'langan pul."""
    listed = sum(flt(d.amount) for d in inv.items)
    return _total(inv) / listed if listed else 0


def _is_free(inv) -> bool:
    """Pulsiz berilgan chek (ishchi, mehmon): vozvrat va almashtirishda ham pul yurmaydi."""
    return inv.docstatus == 1 and _total(inv) > 0 and not any(flt(p.amount) for p in inv.payments)


def _base_mode(inv) -> str:
    """Chek asosan qaysi turda to'langan."""
    rows = sorted(inv.payments, key=lambda p: -flt(p.amount))
    return rows[0].mode_of_payment if rows else ""


def _profile_modes(pos_profile: str) -> list:
    modes = [p.mode_of_payment for p in frappe.get_doc("POS Profile", pos_profile).payments]
    cash = cash_modes(modes)
    return [{"mode": m, "is_cash": m in cash} for m in modes]


def _check_user(inv):
    if not frappe.db.exists("POS Profile User", {"parent": inv.pos_profile, "user": frappe.session.user}):
        frappe.throw(_("Bu chekni ko'rishga ruxsatingiz yo'q"), frappe.PermissionError)


@frappe.whitelist()
def get_details(invoice: str):
    inv = frappe.get_doc("POS Invoice", invoice)
    _check_user(inv)
    data = _describe(inv)
    changes = []
    for r in data.pop("returns"):
        names = frappe.get_all("POS Invoice Item", filters={"parent": r.name}, order_by="idx asc",
                               fields=["item_name", "qty"])
        new = r.custom_client_ref and frappe.db.get_value(
            "POS Invoice", {"custom_client_ref": f"{r.custom_client_ref}-new"}, "name")
        changes.append({
            "name": r.name, "amount": -_total(r), "new_invoice": new or "",
            "items": [{"item_name": i.item_name, "qty": -flt(i.qty)} for i in names],
            "new_items": frappe.get_all("POS Invoice Item", filters={"parent": new}, order_by="idx asc",
                                        fields=["item_name", "qty"]) if new else []})
    return {
        "name": inv.name, "customer": inv.customer, "is_return": cint(inv.is_return),
        "docstatus": inv.docstatus, "ticket_number": cint(inv.get("custom_ticket_number")) or "",
        "order_type": inv.get("order_type") or "", "cashier": inv.get("custom_active_cashier") or "",
        "comment": inv.get("custom_comments") or "", "return_against": inv.return_against or "",
        "exchange_of": inv.get(EXCHANGE_OF) or "",
        "posting_date": str(inv.posting_date), "posting_time": str(inv.posting_time)[:8],
        "total": _total(inv), "discount": flt(inv.discount_amount), "share": _paid_share(inv),
        "payments": [{"mode": p.mode_of_payment, "amount": flt(p.amount)}
                     for p in inv.payments if flt(p.amount)],
        "free": _is_free(inv), "change_amount": flt(inv.change_amount), "base_mode": _base_mode(inv),
        "modes": _profile_modes(inv.pos_profile), "changes": changes, **data}


# ── Yozish ──────────────────────────────────────────────────────────
def _lock_invoice(invoice: str):
    """Ikki kassa bitta taomni ikki marta qaytarmasin. Keyingi o'qishlar yangi holatni ko'radi."""
    frappe.db.rollback()
    frappe.db.sql("select name from `tabPOS Invoice` where name=%s for update", invoice)


def _assert_not_started(ticket: str, line: int):
    """Oxirgi tekshiruv qulf ostida: shu lahzada oshpaz "Boshlash"ni bosgan bo'lishi mumkin."""
    row = frappe.db.sql("select status from `tabJazira Kitchen Ticket` where name=%s for update", ticket)
    item = frappe.db.sql("""select status, qty from `tabJazira Kitchen Ticket Item`
        where parent=%s and parenttype='Jazira Kitchen Ticket' and idx=%s for update""",
                         (ticket, line), as_dict=True)
    if not row or not item or kitchen.item_status(row[0][0], item[0]) != NEW:
        frappe.throw(_("Oshpaz bu taomni allaqachon boshlagan — almashtirib yoki qaytarib bo'lmaydi"),
                     title=_("Oshpaz boshlagan"))


def _prepare(invoice: str, row: str, qty: float, request_id: str):
    if len(str(request_id or "")) < 16:
        frappe.throw(_("request_id berilmagan"))
    _lock_invoice(invoice)
    inv = frappe.get_doc("POS Invoice", invoice)
    _check_user(inv)
    assert_shift_open(inv.pos_profile)
    data = _describe(inv)
    if data["blocked"]:
        frappe.throw(data["blocked"])
    item = next((i for i in data["items"] if i["row"] == row), None)
    if not item:
        frappe.throw(_("Bu taom chekda topilmadi"))
    if not item["can_change"]:
        frappe.throw(item["why"] or _("Bu taom allaqachon qaytarilgan"))
    if qty <= 0 or qty > item["left"]:
        frappe.throw(_("Soni noto'g'ri: ko'pi bilan {0} ta").format(frappe.format(item["left"], "Float")))
    if item["ticket"]:
        _assert_not_started(item["ticket"], item["line"])
    rest = sum(i["left"] * i["rate"] for i in data["items"]) - qty * item["rate"]
    if rest <= 0.001:    # oxirgi taom: yaxlitlash qoldig'i ham qaytsin
        refund = _total(inv) + sum(_total(r) for r in data["returns"])
    else:
        refund = flt(qty * item["rate"] * _paid_share(inv), 0)
    return inv, item, refund


def _done_before(request_id: str):
    """Shu so'rov avval bajarilgan bo'lsa — o'sha javob."""
    name = request_id and frappe.db.get_value("POS Invoice", {"custom_client_ref": request_id}, "name")
    if not name:
        return None
    return frappe.cache.get_value(f"jazira_order_change:{request_id}") or {
        "return_invoice": name, "repeated": True, "kitchen": {"cancel": [], "change": [], "create": []}}


def _finish(request_id: str, result: dict) -> dict:
    frappe.cache.set_value(f"jazira_order_change:{request_id}", result, expires_in_sec=24 * 3600)
    return result


def _set_payments(doc, amounts: dict, fallback: str):
    doc.set("payments", [])
    rows = {m: a for m, a in amounts.items() if m and flt(a)} or {fallback: 0}
    for mode, amount in rows.items():
        doc.append("payments", {"mode_of_payment": mode, "amount": amount})
    # Eski chekdan ko'chgan summa qolib ketsa ERPNext "to'lov ko'p" deb rad etadi
    doc.paid_amount = doc.base_paid_amount = sum(flt(a) for a in rows.values())


def _own(doc, request_id: str):
    """Yangi hujjat pulni bergan/olgan kassaga yoziladi, stol va eski belgilar ko'chmaydi."""
    me = frappe.session.user
    doc.update({
        "cashier": me, "custom_client_ref": request_id, "restaurant_table": None,
        "custom_merged_tables": None, "invoice_printed": 0, "custom_kitchen_stock_at": None,
        "custom_ury_order_number": None, "consolidated_invoice": "", "set_posting_time": 1,
        "posting_date": nowdate(), "posting_time": nowtime(), "due_date": nowdate(),
        "additional_discount_percentage": 0, "apply_discount_on": "Grand Total",
        "change_amount": 0, "base_change_amount": 0, "write_off_amount": 0,
        "payment_schedule": [], "status": None})


def _submit(doc, expected: float, what: str):
    doc.flags.ignore_permissions = True
    doc.insert()
    if abs(_total(doc) - expected) > 1:
        frappe.throw(_("{0}: summa mos kelmadi ({1} / {2})").format(what, _total(doc), expected))
    doc.reload()       # ury `creation` ni matn emas, vaqt deb kutadi
    doc.flags.ignore_permissions = True
    doc.submit()


def _return_invoice(inv, item: dict, qty: float, refund: float, payments: dict, request_id: str,
                    comment: str):
    doc = make_return_doc("POS Invoice", inv.name)
    rows = [d for d in doc.items if d.pos_invoice_item == item["row"]]
    for d in rows:
        d.qty = -qty
        d.stock_qty = -qty * (flt(d.conversion_factor) or 1)
    doc.set("items", rows)
    _own(doc, request_id)
    doc.discount_amount = -(qty * item["rate"] - refund)
    doc.custom_comments = comment
    _set_payments(doc, {m: -a for m, a in payments.items()}, _base_mode(inv))
    _submit(doc, -refund, _("Vozvrat"))
    return doc


def _new_row(inv, code: str, qty: float, rate: float, comment: str = "") -> dict:
    menu = frappe.db.get_value("URY Menu", {"branch": inv.branch}, "name")
    course = frappe.db.get_value("URY Menu Item", {"item": code, "parent": menu}, "course")
    return {
        "item_code": code, "item_name": frappe.db.get_value("Item", code, "item_name"), "qty": qty,
        "rate": rate, "price_list_rate": rate, "base_price_list_rate": rate, "comment": comment,
        "cost_center": inv.items[0].cost_center, **({"custom_course": course} if course else {})}


def _new_price(inv, code: str, old_code: str) -> float:
    if code == old_code:
        frappe.throw(_("Xuddi shu taom tanlandi"))
    if frappe.db.get_value("Item", code, "disabled") != 0:
        frappe.throw(_("Yangi taom topilmadi yoki o'chirilgan"))
    prices = frappe.get_all("Item Price", pluck="price_list_rate", limit=1, filters={
        "item_code": code, "price_list": inv.selling_price_list, "selling": 1})
    if not prices or not flt(prices[0]):
        frappe.throw(_("{0}: narxi topilmadi").format(code))
    return flt(prices[0])


def _new_invoice(inv, code: str, qty: float, rate: float, total: float, payments: dict,
                 request_id: str, comment: str):
    doc = frappe.copy_doc(inv)
    _own(doc, f"{request_id}-new")
    row = _new_row(inv, code, qty, rate, comment)
    doc.set("items", [])
    doc.append("items", row)
    doc.discount_amount = qty * rate - total
    doc.set(EXCHANGE_OF, inv.name)
    _set_payments(doc, payments, _base_mode(inv))
    _submit(doc, total, _("Yangi chek"))
    return doc


def _event(ticket: str, event: str, ms: int, note: str = ""):
    kitchen._insert_event({
        "event_id": uuid.uuid4().hex, "ticket_id": ticket, "event": event, "event_ms": ms,
        "time_source": "synced", "user": frappe.session.user, "note": note},
        kitchen._server_ms(), kitchen._ms_to_dt(kitchen._server_ms()))
    kitchen._recompute_ticket(ticket)


def _new_ticket(inv, unit: str, items: list, comment: str, ordered_ms: int, like=None) -> dict:
    like = like or frappe._dict()
    payload = {
        "ticket_id": uuid.uuid4().hex, "production_unit": unit, "invoice": inv.name,
        "order_ref": inv.custom_client_ref or "", "branch": inv.branch or "",
        "pos_profile": inv.pos_profile,
        "ticket_number": like.get("ticket_number") or str(inv.get("custom_ticket_number") or ""),
        "order_type": like.get("order_type") or inv.get("order_type") or "",
        "table": like.get("table") or "", "cashier": like.get("cashier") or "",
        "comment": comment, "ordered_ms": ordered_ms, "ordered_source": "synced",
        "items": [{"item_code": i["item_code"], "item_name": i["item_name"], "qty": flt(i["qty"]),
                   "comment": i.get("comment") or ""} for i in items]}
    kitchen._insert_ticket(payload, "")
    _event(payload["ticket_id"], "created", ordered_ms)
    return payload


def _reduce_line(ticket, line: int, qty: float, note: str) -> dict:
    """Boshlangan kartadan bitta taomni olib tashlash (yoki sonini kamaytirish) — qolganlariga tegilmaydi."""
    row = next(i for i in ticket["items"] if i.idx == line)
    row["qty"] = max(flt(row.qty) - qty, 0)
    if not row["qty"]:
        row["status"] = CANCELLED
    frappe.db.set_value("Jazira Kitchen Ticket Item", {
        "parent": ticket.name, "parenttype": "Jazira Kitchen Ticket", "idx": line},
        {"qty": row["qty"], **({} if row["qty"] else {"status": CANCELLED})}, update_modified=False)
    frappe.db.set_value("Jazira Kitchen Ticket", ticket.name, {
        "comment": " · ".join(filter(None, [ticket.comment, note])),
        "prep_minutes": kitchen.ticket_prep_minutes(ticket.production_unit, ticket["items"])})
    return {"ticket_id": ticket.name, "production_unit": ticket.production_unit or "",
            "line": line, "qty": row["qty"], "note": note}


def _change_kitchen(inv, item: dict, qty: float, note: str, new=None) -> dict:
    """Hech narsasi boshlanmagan karta bekor qilinib, qolgan taomlari yangi karta bo'lib chiqadi.
    Boshlangan kartadan esa faqat shu taom olinadi — oshpazning ishi yo'qolmasin.
    Yangi taom har doim alohida karta. `new`: (yangi chek, taom kodi).
    """
    now = kitchen._server_ms()
    tickets = _tickets(inv)
    old = next((t for t in tickets if t.name == item["ticket"]), None)
    out = {"cancel": [], "change": [], "create": []}
    if old and any(i.status not in (NEW, CANCELLED) for i in old["items"]):
        out["change"].append(_reduce_line(old, item["line"], qty, note))
    elif old:
        _event(old.name, "cancelled", now, note)
        out["cancel"].append({"ticket_id": old.name, "production_unit": old.production_unit or ""})
        left, rest = qty, []
        for i in old["items"]:
            take = min(left, flt(i.qty)) if i.idx == item["line"] else 0
            left -= take
            if flt(i.qty) - take > 0:
                rest.append({**i, "qty": flt(i.qty) - take})
        if rest:
            out["create"].append(_new_ticket(
                inv, old.production_unit, rest, " · ".join(filter(None, [old.comment, note])),
                kitchen._dt_to_ms(old.ordered_at) or now, old))
    if new:
        doc, code = new
        row = doc.items[0]
        unit = _kitchen_routes(inv.pos_profile).get(row.item_group)
        if unit:
            out["create"].append(_new_ticket(
                doc, unit, [{"item_code": code, "item_name": row.item_name, "qty": row.qty}],
                note, now, old or (tickets[0] if tickets else None)))
    return out


def _check_mode(inv, mode: str):
    if mode not in [m["mode"] for m in _profile_modes(inv.pos_profile)]:
        frappe.throw(_("To'lov turini tanlang"))


def _check_expected(expected, actual: float):
    if expected not in (None, "") and abs(flt(expected) - actual) > 1:
        frappe.throw(_("Summa o'zgargan: {0} so'm. Kassada \"Sinxronlash\"ni bosib, qaytadan urinib ko'ring.")
                     .format(frappe.format(actual, "Int")), title=_("Narx yangilangan"))


@frappe.whitelist(methods=["POST"])
def return_item(invoice: str, row: str, qty, mode_of_payment: str, request_id: str, expected=None):
    """Vozvrat: taom chekdan qaytariladi, puli `mode_of_payment` bilan beriladi."""
    done = _done_before(request_id)
    if done:
        return done
    qty = flt(qty)
    inv, item, refund = _prepare(invoice, row, qty, request_id)
    _check_mode(inv, mode_of_payment)
    _check_expected(expected, refund)
    note = _("VOZVRAT: {0}").format(item["item_name"])
    money = 0 if _is_free(inv) else refund
    doc = _return_invoice(inv, item, qty, refund, {mode_of_payment: money}, request_id, note)
    return _finish(request_id, {
        "return_invoice": doc.name, "new_invoice": "", "refund": money,
        "kitchen": _change_kitchen(inv, item, qty, note)})


@frappe.whitelist(methods=["POST"])
def exchange_item(invoice: str, row: str, qty, new_item: str, mode_of_payment: str, request_id: str,
                  expected=None):
    """Almashtirish. Farq (`difference`) musbat bo'lsa mijoz qo'shib to'laydi, manfiy bo'lsa qaytadi."""
    done = _done_before(request_id)
    if done:
        return done
    qty = flt(qty)
    inv, item, old_sum = _prepare(invoice, row, qty, request_id)
    rate = _new_price(inv, new_item, item["item_code"])
    new_sum = flt(qty * rate * _paid_share(inv), 0)
    diff = new_sum - old_sum
    _check_expected(expected, diff)
    base = _base_mode(inv)
    # Farqi yo'q qismi eski to'lov turida qoladi — kassadan faqat farq o'tadi
    back, paid = {base: min(old_sum, new_sum)}, {base: min(old_sum, new_sum)}
    if diff:
        _check_mode(inv, mode_of_payment)
        side = paid if diff > 0 else back
        side[mode_of_payment] = side.get(mode_of_payment, 0) + abs(diff)
    if _is_free(inv):
        back, paid, diff = {}, {}, 0

    new_name = frappe.db.get_value("Item", new_item, "item_name")
    note = _("ALMASHTIRILDI: {0} → {1}").format(item["item_name"], new_name)
    ret = _return_invoice(inv, item, qty, old_sum, back, request_id, note)
    new = _new_invoice(inv, new_item, qty, rate, new_sum, paid, request_id, "")
    return _finish(request_id, {
        "return_invoice": ret.name, "new_invoice": new.name, "difference": diff,
        "refund": max(-diff, 0), "kitchen": _change_kitchen(inv, item, qty, note, (new, new_item))})


@frappe.whitelist(methods=["POST"])
def change_unpaid(invoice: str, row: str, qty, request_id: str, new_item: str = "", expected=None):
    """To'lanmagan zakaz: taomni olib tashlash yoki (`new_item`) almashtirish. Pul harakati yo'q."""
    if len(str(request_id or "")) < 16:
        frappe.throw(_("request_id berilmagan"))
    done = frappe.cache.get_value(f"jazira_order_change:{request_id}")
    if done:
        return done
    qty = flt(qty)
    _lock_invoice(invoice)
    inv = frappe.get_doc("POS Invoice", invoice)
    _check_user(inv)
    assert_shift_open(inv.pos_profile)
    if inv.docstatus == 1:
        frappe.throw(_("Zakaz allaqachon to'langan. Uni \"Tarix\"dan o'zgartiring"))
    if inv.docstatus == 2 or cint(inv.get("custom_cancelled")):
        frappe.throw(_("Zakaz bekor qilingan"))
    if not _editable(inv, _tickets(inv)):
        frappe.throw(_("Zakaz oshxonaga ketgan, uni o'zgartirib bo'lmaydi"))
    line = next((d for d in inv.items if d.name == row), None)
    if not line:
        frappe.throw(_("Bu taom zakazda topilmadi"))
    if qty <= 0 or qty > flt(line.qty):
        frappe.throw(_("Soni noto'g'ri: ko'pi bilan {0} ta").format(frappe.format(line.qty, "Float")))
    past = [{"item_code": d.item_code, "item_name": d.item_name, "qty": d.qty, "comments": ""} for d in inv.items]
    note = f"{line.item_name} × {qty:g}"
    if new_item:
        rate = _new_price(inv, new_item, line.item_code)
        same = next((d for d in inv.items if d.item_code == new_item and flt(d.rate) == rate), None)
        if same:
            same.qty = flt(same.qty) + qty
        else:
            inv.append("items", _new_row(inv, new_item, qty, rate))
        note = _("Almashtirildi: {0} → {1}").format(note, frappe.db.get_value("Item", new_item, "item_name"))
    else:
        note = _("Olib tashlandi: {0}").format(note)
    line.qty = flt(line.qty) - qty
    if line.qty <= 0:
        inv.remove(line)
    if not inv.items:
        frappe.throw(_("Bu zakazdagi oxirgi taom. Uni olib tashlash uchun zakazni bekor qiling"))
    for i, d in enumerate(inv.items, 1):
        d.idx = i
    inv.flags.ignore_permissions = True
    inv.save()
    _check_expected(expected, _total(inv))
    inv.add_comment("Info", note)          # kim nimani o'zgartirgani ERP'da qolsin
    try:
        upstream.kot_execute(inv.name, inv.customer, None, [
            {"item": d.item_code, "item_name": d.item_name, "qty": d.qty, "comment": d.get("comment") or ""}
            for d in inv.items], past, inv.get("custom_comments"))
    except Exception:
        frappe.log_error(title="KOT Error", message=frappe.get_traceback())
    return _finish(request_id, {"total": _total(inv), "kitchen": {"cancel": [], "change": [], "create": []}})


def assert_can_cancel(invoice: str):
    """Vozvrati bor chek bekor qilinsa, pul ikki marta qaytgan bo'lib chiqardi."""
    if frappe.db.get_value("POS Invoice", invoice, "is_return"):
        frappe.throw(_("Vozvrat chekini bekor qilib bo'lmaydi"))
    if _returns(invoice):
        frappe.throw(_("Bu chekda vozvrat yoki almashtirish bor. Uni to'liq bekor qilib bo'lmaydi — "
                       "qolgan taomlarni ham bittalab qaytaring."), title=_("Bekor qilib bo'lmaydi"))
