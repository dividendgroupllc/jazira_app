"""Jazira Desktop POS (PyQt6) uchun server metodlari.

POS mijozi bu metodlarni `ury.ury_pos.api.<metod>` yo'li bilan chaqiradi, lekin
upstream `ury` da ular yo'q (HTTP 417 "has no attribute"). Ular
`hooks.override_whitelisted_methods` orqali shu faylga yo'naltiriladi
(`frappe/handler.py` override'ni `get_attr` dan OLDIN qo'llaydi, shuning uchun
upstream'da mavjud bo'lmagan nomni ham yo'naltirish mumkin).

Bu fayl `ozturkapp` ga BOG'LIQ EMAS.

YANGI METOD QO'SHSANGIZ — `hooks.py` dagi `DESKTOP_POS_METHODS` ro'yxatiga ham
qo'shing va `bench --site <sayt> clear-cache` qiling.
"""

import json

import frappe
from frappe import _
from frappe.utils import add_to_date, cint, flt, get_datetime, now_datetime, nowdate

from jazira_app.overrides import pos_closing as shift

ORDER_TYPES = ("Dine In", "Take Away", "Delivery", "Phone In", "Aggregators")

DEFAULT_PRINTER_DRIVER = "ESC/POS"
DEFAULT_PRINTER_WIDTH = 80
DEFAULT_PRINTER_CODEPAGE = "CP1251"

#: Buyurtmani bekor qilish / stolni bo'shatish huquqi yo'q rollar.
RESTRICTED_ROLES = ("Ofitsant", "Waiter")


# ── Ichki yordamchilar ──────────────────────────────────────────────

def _get_branch() -> str:
    """Joriy foydalanuvchi filiali: URY User -> POS Profile User -> yagona filial.

    Upstream `getBranch()` `URY User` bo'lmasa darhol throw qiladi
    (Administrator va menejerlar uchun ishlamaydi).
    """
    user = frappe.session.user

    branch = frappe.db.get_value("URY User", {"user": user, "parenttype": "Branch"}, "parent")

    if not branch:
        profile = frappe.db.get_value(
            "POS Profile User", {"user": user, "parenttype": "POS Profile"}, "parent"
        )
        if profile:
            branch = frappe.db.get_value("POS Profile", profile, "branch")

    if not branch:
        branches = frappe.get_all("Branch", pluck="name", limit=2)
        if len(branches) == 1:
            branch = branches[0]

    if not branch:
        frappe.throw(
            _(
                "Foydalanuvchi '{0}' hech qanday filialga biriktirilmagan. "
                "Branch → URY User jadvaliga qo'shing."
            ).format(user),
            title=_("Filial topilmadi"),
        )
    return branch


def _get_pos_profile_name(branch: str = None) -> str:
    branch = branch or _get_branch()
    profile = frappe.db.exists("POS Profile", {"branch": branch, "disabled": 0}) or frappe.db.exists(
        "POS Profile", {"branch": branch}
    )
    if not profile:
        frappe.throw(_("'{0}' filiali uchun POS Profile topilmadi").format(branch))
    return profile


def _get_user_room() -> str:
    return (
        frappe.db.get_value(
            "URY User", {"user": frappe.session.user, "parenttype": "Branch"}, "room"
        )
        or ""
    )


def _open_opening_entry(profile: str, room: str = ""):
    """Filial uchun ochiq POS Opening Entry: avval o'zi ochgan, keyin shu xonadagi."""
    base = {"status": "Open", "docstatus": 1, "pos_profile": profile}

    own = frappe.db.get_value("POS Opening Entry", dict(base, user=frappe.session.user), "name")
    if own:
        return own

    if room:
        shared = frappe.db.sql(
            """
            SELECT DISTINCT poe.name
            FROM `tabPOS Opening Entry` poe
            INNER JOIN `tabMultiple Rooms` mr ON mr.parent = poe.name
            WHERE poe.status = 'Open' AND poe.docstatus = 1
              AND poe.pos_profile = %s AND mr.room = %s
            ORDER BY poe.creation DESC
            LIMIT 1
            """,
            (profile, room),
            as_dict=True,
        )
        if shared:
            return shared[0].name

    return frappe.db.get_value("POS Opening Entry", base, "name")


def _assert_not_restricted(role: str, action: str):
    """Ofitsant rolidagi xodimga taqiqlangan amallarni bloklash."""
    if (role or "").strip() in RESTRICTED_ROLES:
        frappe.throw(_("{0} uchun ruxsat yo'q: {1}").format(role, action))


def _pending_filters(only_mine=0, mine_cashier_name="", order_type=None) -> dict:
    """Draft POS Invoice filtrlari.

    `getPendingOrders` va `getPendingOrderCounts` bir xil to'plamdan
    foydalanadi — aks holda ro'yxat va badge raqami mos kelmaydi.
    """
    filters = {"docstatus": 0, "branch": _get_branch(), "custom_cancelled": 0}
    if cint(only_mine) and mine_cashier_name:
        filters["custom_active_cashier"] = mine_cashier_name
    if order_type:
        filters["order_type"] = order_type
    return filters


def _free_table_doc(table: str) -> bool:
    """URY Table'ni bo'sh holatga o'tkazish. Stol topilmasa `False`."""
    if not table or not frappe.db.exists("URY Table", table):
        return False
    frappe.db.set_value("URY Table", table, "occupied", 0)
    frappe.publish_realtime("table_freed", {"table": table})
    return True


# ── Metodlar ────────────────────────────────────────────────────────

@frappe.whitelist()
def checkPosOpening(unsent=None):
    """Ochiq kassa smenasi bor-yo'qligi: `{"status": "open"|"closed", ...}`.

    `unsent` — shu kassada serverga yetmagan sotuvlar soni; `main_register` —
    shu kassa smenani ocha va yopa oladimi (faqat Kassa 1).
    """
    if unsent is not None:
        shift.report_unsent(unsent)
    branch = _get_branch()
    profile = _get_pos_profile_name(branch)

    entry = _open_opening_entry(profile, _get_user_room())
    if not entry or _sub_closed(entry):
        return {"status": "closed", "opening_entry": "", "pos_profile": profile,
                "main_register": shift.is_main_register(profile), **shift.opening_form(profile)}

    return {
        "status": "open",
        "opening_entry": entry,
        "pos_profile": profile,
        "company": frappe.db.get_value("POS Opening Entry", entry, "company"),
        "main_register": shift.is_main_register(profile),
    }


@frappe.whitelist()
def getPendingOrderCounts(only_mine=0, mine_cashier_name=""):
    """Draft buyurtmalar soni — umumiy ("all") va buyurtma turi bo'yicha."""
    filters = _pending_filters(only_mine, mine_cashier_name)

    counts = {ot: 0 for ot in ORDER_TYPES}
    counts["all"] = 0

    for row in frappe.get_all(
        "POS Invoice",
        filters=filters,
        fields=["order_type", "count(name) as cnt"],
        group_by="order_type",
    ):
        cnt = cint(row.get("cnt"))
        counts["all"] += cnt
        if row.get("order_type"):
            counts[row["order_type"]] = counts.get(row["order_type"], 0) + cnt

    return counts


@frappe.whitelist()
def getPendingOrders(only_mine=0, mine_cashier_name="", limit=100, limit_start=0, order_type=None):
    """To'lov kutayotgan (Draft) POS Invoice'lar — "To'lov kutilmoqda" paneli uchun."""
    rows = frappe.get_all(
        "POS Invoice",
        filters=_pending_filters(only_mine, mine_cashier_name, order_type),
        fields=[
            "name",
            "customer",
            "grand_total",
            "rounded_total",
            "order_type",
            "posting_date",
            "posting_time",
            "restaurant_table",
            "custom_restaurant_room as room",
            "custom_ticket_number",
            "custom_active_cashier",
            "custom_active_cashier_role",
            "custom_comments",
            "custom_ury_order_number",
            "owner",
            "modified",
        ],
        order_by="creation desc",
        limit_page_length=cint(limit) or 100,
        limit_start=cint(limit_start),
    )
    for r in rows:
        r["posting_date"] = str(r.get("posting_date") or "")
        r["posting_time"] = str(r.get("posting_time") or "")
    return rows


@frappe.whitelist()
def getPendingOrderDetail(invoice):
    """Bitta Draft buyurtmaning to'liq tarkibi — to'lov oynasi uchun."""
    doc = frappe.get_doc("POS Invoice", invoice)
    if doc.docstatus != 0:
        frappe.throw(_("'{0}' allaqachon to'langan yoki bekor qilingan").format(invoice))

    return {
        "name": doc.name,
        "customer": doc.customer,
        "grand_total": flt(doc.grand_total),
        "rounded_total": flt(doc.rounded_total),
        "net_total": flt(doc.net_total),
        "order_type": doc.order_type,
        "restaurant_table": doc.get("restaurant_table") or "",
        "room": doc.get("custom_restaurant_room") or "",
        "custom_ticket_number": doc.get("custom_ticket_number") or "",
        "custom_comments": doc.get("custom_comments") or "",
        "custom_active_cashier": doc.get("custom_active_cashier") or "",
        "custom_active_cashier_role": doc.get("custom_active_cashier_role") or "",
        "posting_date": str(doc.posting_date or ""),
        "posting_time": str(doc.posting_time or ""),
        "items": [
            {
                "item_code": it.item_code,
                "item_name": it.item_name,
                "rate": flt(it.rate),
                "qty": flt(it.qty),
                "amount": flt(it.amount),
                "uom": it.uom,
            }
            for it in doc.items
        ],
    }


@frappe.whitelist()
def cancelPendingOrder(invoice, reason, cashier="", active_cashier="", active_cashier_role="Kassir"):
    """Draft buyurtmani bekor qilish va band stolni bo'shatish.

    Hujjat o'chirilmaydi — audit uchun `custom_cancelled` bayrog'i, sabab va
    bekor qilgan kassir yoziladi.
    """
    _assert_not_restricted(active_cashier_role, _("buyurtmani bekor qilish"))

    if not (reason or "").strip():
        frappe.throw(_("Bekor qilish sababi ko'rsatilishi shart"))

    doc = frappe.get_doc("POS Invoice", invoice)
    if doc.docstatus != 0:
        frappe.throw(_("Faqat to'lanmagan buyurtmani bekor qilish mumkin"))
    doc.check_permission("write")

    table = doc.get("restaurant_table")
    doc.db_set(
        {
            "custom_cancelled": 1,
            "cancel_reason": reason,
            "custom_cancel_by": active_cashier or cashier or frappe.session.user,
        },
        update_modified=True,
    )
    if table:
        _free_table_doc(table)

    frappe.publish_realtime("pending_order_cancelled", {"invoice": invoice, "table": table or ""})
    return {"status": "ok", "invoice": invoice}


@frappe.whitelist()
def get_pos_cashiers(pos_profile=None):
    """POS Profile kassirlari va PIN'lari (`POS Profile User.custom_pin`).

    PIN faqat shu profil kassirlariga beriladi: boshqa filial kassiri so'rasa bo'sh.

    Returns: `[{"name", "full_name", "user", "pin", "main_cashier"}]`
    """
    doc = frappe.get_doc("POS Profile", pos_profile or _get_pos_profile_name())
    trusted = frappe.session.user in {r.user for r in doc.applicable_for_users} or (
        "System Manager" in frappe.get_roles())

    cashiers = []
    for row in doc.applicable_for_users:
        full_name = frappe.db.get_value("User", row.user, "full_name") or row.user
        cashiers.append(
            {
                "name": full_name,
                "full_name": full_name,
                "user": row.user,
                "pin": (row.get("custom_pin") or "").strip() if trusted else "",
                "main_cashier": cint(row.get("custom_main_cashier")),
            }
        )
    return cashiers


def _printer_device_name(printer_settings) -> str:
    for row in printer_settings or []:
        if not row.printer:
            continue
        device = frappe.db.get_value("Network Printer Settings", row.printer, "printer_name")
        if device:
            return device
    return ""


@frappe.whitelist()
def get_printer_config(pos_profile=None):
    """Printer konfiguratsiyasi: mijoz cheki (POS Profile) + oshxona printerlari."""
    profile = pos_profile or _get_pos_profile_name()
    doc = frappe.get_doc("POS Profile", profile)

    customer_name = (doc.get("customer_qz_printer_name") or "").strip()
    customer_printer = {
        "name": customer_name,
        "driver": doc.get("customer_qz_printer_driver") or DEFAULT_PRINTER_DRIVER,
        "width_mm": cint(doc.get("customer_qz_printer_width")) or DEFAULT_PRINTER_WIDTH,
        "codepage": doc.get("customer_qz_printer_codepage") or DEFAULT_PRINTER_CODEPAGE,
    }

    units = []
    for unit_name in frappe.get_all(
        "URY Production Unit", filters={"pos_profile": profile}, pluck="name"
    ):
        unit = frappe.get_doc("URY Production Unit", unit_name)
        units.append(
            {
                "name": unit.production or unit.name,
                "printer_name": _printer_device_name(unit.printer_settings),
                "driver": DEFAULT_PRINTER_DRIVER,
                "width_mm": DEFAULT_PRINTER_WIDTH,
                "codepage": DEFAULT_PRINTER_CODEPAGE,
                "item_groups": [g.item_group for g in unit.item_groups if g.item_group],
            }
        )

    return {
        "print_enabled": bool(customer_name or any(u["printer_name"] for u in units)),
        "customer_printer": customer_printer,
        "production_units": units,
    }


# ── Kassa smenasi: ochish / yopish ──────────────────────────────────

ORPHAN_TABLE_HOURS = 12

_cash_modes = shift.cash_modes


def _loads(value, default):
    """Desktop POS ba'zi argumentlarni `json.dumps` qilib (string), ba'zilarini
    list/dict holida yuboradi — ikkalasini ham qabul qilamiz."""
    if value is None or value == "":
        return default
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _assert_not_finalized(opening):
    """Smena yakuniy `POS Closing Entry` bilan yopilmaganini tekshirish.

    `status` mezon emas: ko'p kassirli rejimda `Sub POS Closing` submit
    bo'lishi bilan URY smenani `Closed` qiladi, asosiy kassir esa hali
    yakuniy hujjatni yopmagan bo'ladi.
    """
    finalized = frappe.db.exists(
        "POS Closing Entry", {"pos_opening_entry": opening.name, "docstatus": ["<", 2]}
    )
    if finalized:
        frappe.throw(
            _("'{0}' smenasi allaqachon '{1}' bilan yopilgan").format(opening.name, finalized)
        )
    if opening.docstatus != 1:
        frappe.throw(_("'{0}' smenasi tasdiqlanmagan").format(opening.name))


def _sub_closed(opening_name: str) -> bool:
    """Joriy (yordamchi) kassir shu smenada o'z kassasini yopganmi."""
    return bool(frappe.db.exists("Sub POS Closing", {
        "pos_opening_entry": opening_name, "user": frappe.session.user, "docstatus": 1}))


def _assert_new_app(opening):
    """Eski dastur (v1.0.0) faqat o'z kassasini sanaydi — ikki kassali smenani yopa olmaydi."""
    if shift.is_multiple_cashier(opening.pos_profile):
        frappe.throw(_("Kassani yopish uchun shu kompyuterdagi POS dasturini yangilang"),
                     title=_("Dastur eskirgan"))


def _z_report(opening, closing_name, end_date, total_sales, total_invoices, payments):
    """Desktop POS Z-hisobot cheki uchun ma'lumot."""
    cash_set = _cash_modes([p["mode_of_payment"] for p in payments])
    cash = next((p for p in payments if p["mode_of_payment"] in cash_set), None) or (
        payments[0] if payments else None
    )
    return {
        "pos_opening_entry": opening.name,
        "pos_closing_entry": closing_name,
        "period_start_date": str(opening.period_start_date or ""),
        "period_end_date": str(end_date or ""),
        "total_sales": flt(total_sales),
        "total_invoices": total_invoices,
        "expected_cash": flt(cash["expected_amount"]) if cash else 0.0,
        "actual_cash": flt(cash["closing_amount"]) if cash else 0.0,
        "cash_diff": flt(cash["difference"]) if cash else 0.0,
        "payments": payments,
    }


def _payment_rows(closing) -> list:
    return [
        {"mode_of_payment": p.mode_of_payment, "opening_amount": flt(p.opening_amount),
         "expected_amount": flt(p.expected_amount), "closing_amount": flt(p.closing_amount),
         "difference": flt(p.closing_amount) - flt(p.expected_amount)}
        for p in closing.payment_reconciliation
    ]


@frappe.whitelist()
def createPosOpening(pos_profile, company, balance_details, register_cash=None):
    """Kassa smenasini ochish — POS Opening Entry yaratib submit qilish.

    Faqat Kassa 1 ochadi, smena hamma kassalarda ochiladi. `register_cash`
    (`[{"user", "cash"}]`) — har bir kassaning boshlang'ich naqdi.

    `balance_details`: `[{"mode_of_payment", "opening_amount"}]` (JSON yoki list).
    Smena allaqachon ochiq bo'lsa, dublikat yaratilmaydi.
    """
    shift.lock_profile(pos_profile)
    branch = _get_branch()
    room = _get_user_room()

    existing = _open_opening_entry(pos_profile, room)
    if existing and _sub_closed(existing):
        frappe.throw(
            _("Siz bu smenada kassani yopgansiz. Asosiy kassir smenani yakunlagach yangisi ochiladi."),
            title=_("Kassa yopilgan"),
        )
    if existing:
        shift.remember_helper_opening(existing, frappe.session.user, _loads(balance_details, []))
        return {"name": existing, "status": "open", "already_open": True}

    doc = frappe.new_doc("POS Opening Entry")
    doc.period_start_date = now_datetime()
    doc.posting_date = nowdate()
    doc.pos_profile = pos_profile
    doc.company = company
    doc.branch = branch
    if room:
        doc.custom_room = room
        doc.append("custom_rooms", {"room": room})
    restaurant = frappe.db.get_value("POS Profile", pos_profile, "restaurant")
    if restaurant:
        doc.restaurant = restaurant

    for row in _loads(balance_details, []):
        mode = (row or {}).get("mode_of_payment")
        if mode:
            doc.append(
                "balance_details",
                {"mode_of_payment": mode, "opening_amount": flt(row.get("opening_amount"))},
            )
    if not doc.balance_details:
        frappe.throw(_("Kamida bitta to'lov turi ko'rsatilishi kerak"))

    shift.submit_opening(doc, _loads(register_cash, []))
    return {"name": doc.name, "status": "open"}


@frappe.whitelist()
def getPosClosingData(pos_opening_entry, all_registers=0):
    """Kassa yopish oynasi uchun kutilayotgan summalar (ERPNext standart hisobi).

    Har bir qatorda `is_cash` bor — Desktop POS kassir kiritgan naqd summani
    to'g'ri to'lov turiga yozishi uchun (naqd turi nomi «Нахт ...» bo'lishi mumkin).
    """
    opening = frappe.get_doc("POS Opening Entry", pos_opening_entry)
    _assert_not_finalized(opening)
    shift.assert_can_close(opening.pos_profile)
    if cint(all_registers):
        # Kutilgan summa bu yerda berilmaydi: kassir avval sanaydi, farqni
        # yopilgandan keyin ko'radi.
        regs = shift.registers(opening)
        shift.assert_nothing_unsent(regs)
        return {
            "pos_opening_entry": pos_opening_entry,
            "period_start_date": str(opening.period_start_date or ""),
            "total_invoices": len(shift.build_closing(opening).pos_transactions),
            "registers": [{k: r[k] for k in ("user", "label", "name", "main")} for r in regs],
        }
    _assert_new_app(opening)
    closing = shift.build_closing(opening)

    rows = closing.get("payment_reconciliation") or []
    cash_set = _cash_modes([p.mode_of_payment for p in rows])
    return {
        "pos_opening_entry": pos_opening_entry,
        "pos_profile": opening.pos_profile,
        "company": opening.company,
        "period_start_date": str(opening.period_start_date or ""),
        "total_invoices": len(closing.get("pos_transactions") or []),
        "grand_total": flt(closing.grand_total),
        "net_total": flt(closing.net_total),
        "total_quantity": flt(closing.total_quantity),
        "reconciliation": [
            {
                "mode_of_payment": p.mode_of_payment,
                "opening_amount": flt(p.opening_amount),
                "expected_amount": flt(p.expected_amount),
                "is_cash": p.mode_of_payment in cash_set,
            }
            for p in rows
        ],
    }


@frappe.whitelist()
def createPosClosing(pos_opening_entry, payment_reconciliation=None, counted_cash=None):
    """Kassani yopish — POS Closing Entry yaratib submit qilish.

    `counted_cash` (`[{"user", "cash"}]`): Kassa 1 butun smenani yopadi, natijada
    `registers` har kassaning kutilgan/sanalgan/farq summasi. `payment_reconciliation`
    — eski dastur (v1.0.0), faqat bitta kassali profilda.

    Returns: `{"name", "status", "z_report_data": {...}}`
    """
    if counted_cash is not None:
        closing, registers = shift.close_shift(pos_opening_entry, _loads(counted_cash, []))
        opening = frappe.get_doc("POS Opening Entry", pos_opening_entry)
        report = _z_report(opening, closing.name, closing.period_end_date, closing.grand_total,
                           len(closing.pos_transactions), _payment_rows(closing))
        report["registers"] = registers
        report["closed_by"] = frappe.db.get_value("User", frappe.session.user, "full_name")
        return {"name": closing.name, "status": "closed", "z_report_data": report}

    opening = frappe.get_doc("POS Opening Entry", pos_opening_entry)
    _assert_not_finalized(opening)
    shift.assert_can_close(opening.pos_profile)
    _assert_new_app(opening)

    entered = {
        r.get("mode_of_payment"): flt(r.get("closing_amount"))
        for r in _loads(payment_reconciliation, [])
        if isinstance(r, dict) and r.get("mode_of_payment")
    }

    closing = shift.build_closing(opening)
    closing.posting_date = nowdate()
    closing.period_end_date = now_datetime()
    for row in closing.payment_reconciliation:
        amount = entered.get(row.mode_of_payment, flt(row.expected_amount))
        row.closing_amount = amount
        row.difference = amount - flt(row.expected_amount)

    closing.insert(ignore_permissions=True)
    closing.submit()
    shift.stop_sales(opening)

    payments = _payment_rows(closing)
    return {
        "name": closing.name,
        "status": "closed",
        "z_report_data": _z_report(opening, closing.name, closing.period_end_date,
                                   closing.grand_total,
                                   len(closing.get("pos_transactions") or []), payments),
    }


@frappe.whitelist()
def cleanupOrphanTables():
    """Egasiz band stollarni bo'shatish: `occupied=1`, unga bog'langan Draft chek
    yo'q va oxirgi o'zgarishdan `ORPHAN_TABLE_HOURS` soat o'tgan.

    Returns: `{"freed_count": int, "tables": [str]}`
    """
    branch = _get_branch()
    occupied = frappe.get_all(
        "URY Table", filters={"branch": branch, "occupied": 1}, fields=["name", "modified"]
    )
    if not occupied:
        return {"freed_count": 0, "tables": []}

    busy = set(
        frappe.get_all(
            "POS Invoice",
            filters={"docstatus": 0, "custom_cancelled": 0, "branch": branch,
                     "restaurant_table": ["is", "set"]},
            pluck="restaurant_table",
        )
    )
    cutoff = get_datetime(add_to_date(now_datetime(), hours=-ORPHAN_TABLE_HOURS))
    freed = [
        t.name for t in occupied
        if t.name not in busy and get_datetime(t.modified) <= cutoff and _free_table_doc(t.name)
    ]
    return {"freed_count": len(freed), "tables": freed}


# ── Stollar va xonalar ──────────────────────────────────────────────

@frappe.whitelist()
def getTables(branch=None):
    """Filialdagi stollar (Desktop POS stol tanlash oynasi)."""
    return frappe.get_all(
        "URY Table",
        filters={"branch": branch or _get_branch()},
        fields=["name", "restaurant_room", "no_of_seats", "minimum_seating",
                "occupied", "is_take_away", "table_shape", "branch"],
        order_by="restaurant_room asc, name asc",
    )


@frappe.whitelist()
def getRoomsForBranch(branch=None):
    """Filialdagi xonalar."""
    return frappe.get_all(
        "URY Room",
        filters={"branch": branch or _get_branch()},
        fields=["name", "branch", "room_type"],
        order_by="name asc",
    )


@frappe.whitelist()
def freeTable(table, reason, active_cashier="", active_cashier_role="Kassir"):
    """Stolni qo'lda bo'shatish. Stolda to'lanmagan chek bo'lsa — ruxsat yo'q."""
    _assert_not_restricted(active_cashier_role, _("stolni bo'shatish"))

    if not (reason or "").strip():
        frappe.throw(_("Stolni bo'shatish sababi ko'rsatilishi shart"))

    pending = frappe.db.count(
        "POS Invoice", {"restaurant_table": table, "docstatus": 0, "custom_cancelled": 0}
    )
    if pending:
        frappe.throw(
            _("'{0}' stolida {1} ta to'lanmagan buyurtma bor — avval ularni hal qiling").format(
                table, pending
            )
        )
    if not _free_table_doc(table):
        frappe.throw(_("'{0}' stoli topilmadi").format(table))

    frappe.logger("jazira_desktop_pos").info(
        "Stol bo'shatildi: %s | kassir=%s | sabab=%s",
        table, active_cashier or frappe.session.user, reason,
    )
    return {"status": "ok", "table": table}


# ── Menyu: tezkor tovarlar, tartib ──────────────────────────────────

#: `custom_quick_items` EMAS: u nomni ury fixture'i jadval (POS Quick Item) qilib
#: yaratadi va har migrate'da qaytaradi — bazada bunday ustun bo'lmaydi.
QUICK_ITEMS_FIELD = "custom_quick_items_json"


def _quick_slots(value) -> int:
    return max(3, min(cint(value) or 3, 4))


def _get_menu_for_profile(pos_profile: str) -> str:
    """POS Profile → filial → (yoqilgan) URY Menu."""
    branch = frappe.db.get_value("POS Profile", pos_profile, "branch")
    if not branch:
        return ""
    return (
        frappe.db.get_value("URY Menu", {"branch": branch, "enabled": 1}, "name")
        or frappe.db.get_value("URY Menu", {"branch": branch}, "name")
        or ""
    )


@frappe.whitelist()
def save_pos_quick_items(pos_profile, items, slots_count=3):
    """Tezkor sotuv slotlarini `POS Profile.custom_quick_items_json` ga saqlash.

    POS `[{"item_code", "slot_idx"}]` yuboradi (faqat to'ldirilgan slotlar);
    server `{slot_idx: item_code}` ko'rinishida saqlaydi.
    """
    slots = _quick_slots(slots_count)
    mapping = {}
    for pos, row in enumerate(_loads(items, []), start=1):
        if isinstance(row, str):
            code, idx = row, pos
        elif isinstance(row, dict):
            code = row.get("item_code") or row.get("item")
            idx = cint(row.get("slot_idx") or pos)
        else:
            continue
        if code and 1 <= idx <= slots:
            mapping[str(idx)] = code

    frappe.db.set_value(
        "POS Profile",
        pos_profile,
        {QUICK_ITEMS_FIELD: json.dumps(mapping, ensure_ascii=False),
         "custom_quick_slots_count": slots},
        update_modified=True,
    )
    return {"status": "ok", "saved_count": len(mapping), "slots_count": slots}


def _quick_items_for_pos(pos_profile: str, slots: int) -> list:
    """Saqlangan tezkor tovarlar → POS kutgan slot massivi (`None` = bo'sh slot)."""
    raw = _loads(frappe.db.get_value("POS Profile", pos_profile, QUICK_ITEMS_FIELD), {})
    if isinstance(raw, list):  # eski format — oddiy ro'yxat
        raw = {str(i): v for i, v in enumerate(raw, start=1) if isinstance(v, str)}
    if not isinstance(raw, dict):
        return [None] * slots

    currency = frappe.db.get_value("POS Profile", pos_profile, "currency") or "UZS"
    menu = _get_menu_for_profile(pos_profile)
    result = []
    for idx in range(1, slots + 1):
        code = raw.get(str(idx))
        item_name = code and frappe.db.get_value("Item", code, "item_name")
        if not item_name:
            result.append(None)
            continue
        rate = menu and frappe.db.get_value("URY Menu Item", {"parent": menu, "item": code}, "rate")
        result.append({"item_code": code, "item_name": item_name,
                       "price": flt(rate), "currency": currency})
    return result


@frappe.whitelist()
def getMenuCourses():
    """Kategoriyalar `custom_serving_priority` tartibida.

    Upstream faqat `name`/`label` ni tartibsiz qaytaradi — POS'da saqlangan
    kategoriya tartibi qayta yuklanganda yo'qolardi. Javob upstream'ning
    ustqurilmasi (Vue POS uchun ham mos).
    """
    rows = frappe.get_all(
        "URY Menu Course",
        fields=["name", "custom_serving_priority", "custom_indicate_in_kds"],
        order_by="custom_serving_priority asc, name asc",
    )
    return [
        {"name": r.name, "label": _(r.name), "priority": cint(r.custom_serving_priority),
         "indicate_in_kds": cint(r.custom_indicate_in_kds)}
        for r in rows
    ]


@frappe.whitelist()
def saveMenuCourseOrder(orders):
    """Kategoriyalar tartibi → `URY Menu Course.custom_serving_priority`.

    `orders`: `[{"name", "priority"}]` yoki `[name, ...]` (tartib = priority).
    """
    updated = 0
    for idx, row in enumerate(_loads(orders, []), start=1):
        if isinstance(row, str):
            course, priority = row, idx
        elif isinstance(row, dict):
            course = row.get("name") or row.get("course")
            priority = cint(row.get("priority") or idx)
        else:
            continue
        if course and frappe.db.exists("URY Menu Course", course):
            frappe.db.set_value("URY Menu Course", course, "custom_serving_priority",
                                priority, update_modified=True)
            updated += 1
    return {"status": "ok", "updated": updated}


@frappe.whitelist()
def saveMenuItemOrder(pos_profile, items):
    """Tovarlar tartibi → `URY Menu Item.idx` (profil filialining menyusida).

    `items`: `[{"item", "idx"}]` yoki `[item_code, ...]`.
    """
    menu = _get_menu_for_profile(pos_profile)
    if not menu:
        frappe.throw(_("'{0}' uchun URY Menu topilmadi").format(pos_profile))

    order_map = {}
    for pos, row in enumerate(_loads(items, []), start=1):
        if isinstance(row, str):
            order_map[row] = pos
        elif isinstance(row, dict):
            code = row.get("item") or row.get("item_code")
            if code:
                order_map[code] = cint(row.get("idx") or pos)
    if not order_map:
        return {"status": "ok", "updated": 0, "menu": menu}

    updated = 0
    for child in frappe.get_all(
        "URY Menu Item", filters={"parent": menu, "parenttype": "URY Menu"},
        fields=["name", "item"],
    ):
        if child.item in order_map:
            frappe.db.set_value("URY Menu Item", child.name, "idx", order_map[child.item])
            updated += 1
    return {"status": "ok", "updated": updated, "menu": menu}


# ── POS Profile — Desktop POS uchun boyitilgan javob ────────────────

@frappe.whitelist()
def getPosProfile():
    """Upstream `getPosProfile` + Desktop POS `_sync_pos_profile` kutadigan maydonlar
    (to'lov turlari, brend, chek matni, tezkor tovarlar, ko'rinish bayroqlari,
    buyurtma turlari, kassirlar).

    Upstream `URY User` bo'lmagan foydalanuvchida throw qiladi — u holda
    asosiy maydonlar shu fayldagi filial aniqlash orqali to'ldiriladi.
    """
    from ury.ury_pos import api as _ury_api

    try:
        data = dict(_ury_api.getPosProfile() or {})
    except frappe.ValidationError:
        frappe.clear_last_message()
        branch = _get_branch()
        profile = _get_pos_profile_name(branch)
        data = {"pos_profile": profile, "branch": branch,
                "company": frappe.db.get_value("POS Profile", profile, "company"),
                "cashier": frappe.session.user}

    profile_name = data.get("pos_profile")
    if not profile_name:
        return data

    doc = frappe.get_doc("POS Profile", profile_name)
    slots = _quick_slots(doc.get("custom_quick_slots_count"))
    data.update(
        {
            "currency": doc.currency,
            "default_customer": doc.customer or "",
            "payment_methods": [p.mode_of_payment for p in doc.payments if p.mode_of_payment],
            "brand_name": doc.get("custom_company_brand_name") or doc.company or "",
            "receipt_footer": doc.get("custom_receipt_footer") or "",
            "order_number_type": "Stiker",      # stol rejimi yo'q
            "item_columns": cint(doc.get("custom_item_columns")),
            "quick_slots_count": slots,
            "quick_items": _quick_items_for_pos(profile_name, slots),
            "show_comment": cint(doc.get("custom_show_comment")),
            "show_ticket": cint(doc.get("custom_show_ticket")),
            "show_customer": cint(doc.get("custom_show_customer")),
            # "Enable Discount": to'lov oynasida chegirma. Shu kalit kelmasa (eski
            # server) kassa chegirmani ko'rsatmaydi — server uni qabul qila olmaydi
            "allow_discount": cint(doc.get("custom_enable_discount")),
            "show_history": cint(doc.get("custom_show_history")),
            "show_shifts": cint(doc.get("custom_show_shifts")),
            "order_type_dine_in": cint(doc.get("custom_order_type_dine_in")),
            "order_type_take_away": cint(doc.get("custom_order_type_take_away")),
            "order_type_delivery": cint(doc.get("custom_order_type_delivery")),
            "order_type_delivery_saboy": cint(doc.get("custom_order_type_delivery_saboy")),
            "daily_pos_close": cint(doc.get("custom_daily_pos_close")),
            "cashiers": get_pos_cashiers(profile_name),
        }
    )
    return data
