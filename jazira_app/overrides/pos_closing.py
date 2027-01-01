"""Bitta smenada bir nechta kassir: yakuniy yopilishga HAMMA cheklar kiradi.

Muammo: ERPNext smenani yopishda faqat smenani OCHGAN foydalanuvchining
cheklarini oladi (`get_pos_invoices ... owner = user`) va boshqa kassirning
chekini rad etadi. Ikkala kassa bitta smenada ishlaganda ikkinchi kassirning
savdosi yopilishga ham, buxgalteriyaga (konsolidatsiya) ham tushmasdi.

Bu yerda smenaning barcha cheklari yig'iladi. ERPNext va ury kodi o'zgarmaydi.

Smenani istalgan kassa ochadi, lekin faqat asosiysi (Kassa 1) yopadi (`close_shift`):
u har bir kassadagi naqdni kiritadi, server har kassa bo'yicha kutilgan summani
hisoblab solishtiradi.
"""

import json
from contextlib import contextmanager

import frappe
from erpnext.accounts.doctype.pos_closing_entry.pos_closing_entry import (
    POSClosingEntry,
    make_closing_entry_from_opening,
)
from frappe import _
from frappe.utils import cint, flt, get_datetime, now_datetime, nowdate
from ury.ury.doctype.sub_pos_closing.sub_pos_closing import SubPOSClosing

#: Mode of Payment.type bo'sh/noto'g'ri bo'lsa naqdni nomidan topish uchun.
_CASH_NAME_HINTS = ("cash", "naqd", "наличн", "нахт", "нақд")

SHIFT_CLOSED = "KASSA YOPIQ. Savdo qilish uchun avval kassani oching."


def cash_modes(modes) -> set:
    """Berilgan to'lov turlaridan naqd bo'lganlari (`Mode of Payment.type == Cash`)."""
    modes = [m for m in modes if m]
    if not modes:
        return set()
    cash = set(frappe.get_all(
        "Mode of Payment", filters={"name": ["in", modes], "type": "Cash"}, pluck="name"))
    return cash or {m for m in modes if any(h in m.lower() for h in _CASH_NAME_HINTS)}


def assert_shift_open(pos_profile: str):
    """Smena yopiq bo'lsa savdo yo'q.

    Qator umumiy (S) qulf bilan o'qiladi: to'lov ketayotganda smena yopilib,
    chek hech qaysi yopilishga kirmay qolmasin (yopish X qulf oladi).
    """
    if pos_profile and not frappe.db.sql(
            """select name from `tabPOS Opening Entry`
               where pos_profile=%s and status='Open' and docstatus=1 lock in share mode""", pos_profile):
        frappe.throw(_(SHIFT_CLOSED), title=_("Kassa yopiq"))


def is_multiple_cashier(pos_profile: str) -> bool:
    return bool(cint(frappe.db.get_value("POS Profile", pos_profile, "custom_enable_multiple_cashier")))


def _foreign_users(opening) -> set:
    """Shu profilda O'ZINING alohida ochiq smenasi bor kassirlar — cheklari o'sha yerda yopiladi."""
    return set(frappe.get_all(
        "POS Opening Entry",
        filters={"pos_profile": opening.pos_profile, "docstatus": 1, "status": "Open",
                 "name": ["!=", opening.name], "user": ["!=", opening.user]},
        pluck="user"))


def shift_owners(opening) -> list:
    """Smenada ishlagan foydalanuvchilar (smenani ochgan kassir har doim birinchi)."""
    start = get_datetime(opening.period_start_date)
    rows = frappe.get_all(
        "POS Invoice",
        filters={"docstatus": 1, "pos_profile": opening.pos_profile,
                 "consolidated_invoice": ["in", ["", None]],
                 "posting_date": [">=", start.date()]},
        fields=["owner", "posting_date", "posting_time"])
    owners = {r.owner for r in rows if get_datetime(f"{r.posting_date} {r.posting_time}") >= start}
    owners |= set(_helper_openings(opening))   # savdosiz, lekin boshlang'ich puli bor kassa
    return [opening.user, *sorted(owners - {opening.user} - _foreign_users(opening))]


def sub_closings(opening) -> dict:
    """{kassir: Sub POS Closing} — shu smena bo'yicha tasdiqlanganlari."""
    return {r.user: r.name for r in frappe.get_all(
        "Sub POS Closing", filters={"pos_opening_entry": opening.name, "docstatus": 1},
        fields=["name", "user"])}


def _give_back_change(closing):
    """Qaytim kassadan chiqib ketgan — kutilgan naqddan ayiriladi.

    ERPNext buni faqat brauzer formasida (pos_closing_entry.js) qiladi, server
    hisobida esa mijoz bergan pul to'liq kutilardi.
    """
    names = [t.pos_invoice for t in closing.pos_transactions]
    if not names:
        return
    given = {r.name: flt(r.change_amount) for r in frappe.get_all(
        # Pulsiz chek vozvratida ERPNext "qaytim" yozib qo'yadi, lekin kassadan pul chiqmagan
        "POS Invoice", filters={"name": ["in", names], "change_amount": [">", 0], "is_return": 0},
        fields=["name", "change_amount"])}
    if not given:
        return
    rows = {p.mode_of_payment: p for p in closing.payment_reconciliation}
    cash = cash_modes(rows)
    paid_with = {}
    for p in frappe.get_all("Sales Invoice Payment", order_by="idx",
                            filters={"parenttype": "POS Invoice", "parent": ["in", list(given)],
                                     "mode_of_payment": ["in", list(cash)], "amount": [">", 0]},
                            fields=["parent", "mode_of_payment"]):
        paid_with.setdefault(p.parent, p.mode_of_payment)
    default = next((m for m in rows if m in cash), None)
    for invoice, change in given.items():
        row = rows.get(paid_with.get(invoice) or default)
        if row:
            row.expected_amount = flt(row.expected_amount) - change


def build_closing(opening, owners=None, with_opening_amounts: bool = True):
    """ERPNext yopilish hujjati, lekin berilgan (yoki barcha) kassirlar cheklari bilan."""
    owners = shift_owners(opening) if owners is None else list(owners)
    base = {"name": opening.name, "period_start_date": opening.period_start_date,
            "pos_profile": opening.pos_profile, "company": opening.company}
    closing = make_closing_entry_from_opening(frappe._dict(
        base, user=owners[0] if owners else "",
        balance_details=opening.balance_details if with_opening_amounts else [
            frappe._dict(mode_of_payment=d.mode_of_payment, opening_amount=0)
            for d in opening.balance_details]))
    closing.user = opening.user

    pays = {p.mode_of_payment: p for p in closing.payment_reconciliation}
    taxes = {(t.account_head, flt(t.rate)): t for t in closing.taxes}
    for owner in owners[1:]:
        part = make_closing_entry_from_opening(frappe._dict(base, user=owner, balance_details=[]))
        for field in ("grand_total", "net_total", "total_quantity"):
            closing.set(field, flt(closing.get(field)) + flt(part.get(field)))
        for t in part.pos_transactions:
            closing.append("pos_transactions", {
                "pos_invoice": t.pos_invoice, "posting_date": t.posting_date,
                "grand_total": t.grand_total, "customer": t.customer})
        for p in part.payment_reconciliation:
            if p.mode_of_payment in pays:
                row = pays[p.mode_of_payment]
                row.expected_amount = flt(row.expected_amount) + flt(p.expected_amount)
            else:
                pays[p.mode_of_payment] = closing.append("payment_reconciliation", {
                    "mode_of_payment": p.mode_of_payment, "opening_amount": 0,
                    "expected_amount": p.expected_amount})
        for t in part.taxes:
            key = (t.account_head, flt(t.rate))
            if key in taxes:
                taxes[key].amount = flt(taxes[key].amount) + flt(t.amount)
            else:
                taxes[key] = closing.append("taxes", {
                    "account_head": t.account_head, "rate": t.rate, "amount": t.amount})
    _give_back_change(closing)

    for user, amounts in _helper_openings(opening).items():
        if user not in owners:
            continue
        for mode, amount in amounts.items():
            if mode in pays:
                pays[mode].opening_amount = flt(pays[mode].opening_amount) + flt(amount)
                pays[mode].expected_amount = flt(pays[mode].expected_amount) + flt(amount)
    return closing


# ── Yordamchi kassaning boshlang'ich puli ───────────────────────────
OPENING_FIELD = "custom_register_opening"
OPENED_BY = "custom_opened_by"


def ensure_custom_fields():
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

    create_custom_fields({"POS Opening Entry": [{
        "fieldname": OPENED_BY, "label": "Kassani ochgan", "fieldtype": "Link", "options": "User",
        "insert_after": "user", "read_only": 1, "no_copy": 1, "in_list_view": 1,
        "in_standard_filter": 1}, {
        "fieldname": OPENING_FIELD, "label": "Yordamchi kassalar boshlang'ich puli",
        "fieldtype": "Small Text", "insert_after": "balance_details",
        "read_only": 1, "hidden": 1, "no_copy": 1}]}, update=True)


def _helper_openings(opening) -> dict:
    """{kassir: {to'lov turi: summa}} — `balance_details` ga kirmagan kassalar puli."""
    try:
        return json.loads(opening.get(OPENING_FIELD) or "{}")
    except ValueError:
        return {}


def remember_helper_opening(opening_name: str, user: str, balance_details: list):
    """Ikkinchi kassa ochiq smenaga qo'shilganda uning boshlang'ich puli yo'qolmasin."""
    opening = frappe.get_doc("POS Opening Entry", opening_name)
    saved = _helper_openings(opening)
    entered_at_opening = user == opening.user and opening.get(OPENED_BY) in (None, "", user)
    if entered_at_opening or user in saved or not is_multiple_cashier(opening.pos_profile):
        return
    saved[user] = {r["mode_of_payment"]: flt(r.get("opening_amount"))
                   for r in balance_details if (r or {}).get("mode_of_payment")}
    opening.db_set(OPENING_FIELD, json.dumps(saved, ensure_ascii=False), update_modified=False)


# ── Smenani ochish (faqat Kassa 1) ────────────────────────────────
def profile_registers(pos_profile: str, single_user: str, skip=()) -> list:
    """Profildagi kassalar, asosiysi birinchi: `[{user, label, name, main}]`."""
    users = [single_user]
    if is_multiple_cashier(pos_profile):
        rows = frappe.get_doc("POS Profile", pos_profile).applicable_for_users
        main = next((r.user for r in rows if cint(r.get("custom_main_cashier"))), single_user)
        users = [main, *(r.user for r in rows if r.user != main and r.user not in skip)]
    return [{"user": u, "main": i == 1, "label": f"Kassa {i}" if len(users) > 1 else "Kassa",
             "name": frappe.db.get_value("User", u, "full_name") or u}
            for i, u in enumerate(users, 1)]


def opening_form(pos_profile: str) -> dict:
    """Kassa ochish oynasi: har bir kassaning boshlang'ich naqdini so'rash uchun."""
    modes = [p.mode_of_payment for p in frappe.get_doc("POS Profile", pos_profile).payments]
    cash = cash_modes(modes)
    return {"registers": profile_registers(pos_profile, frappe.session.user),
            "cash_mode": next((m for m in modes if m in cash), "")}


def lock_profile(pos_profile: str):
    """Ikki kassa bir vaqtda "ochish"ni bossa ham bitta smena ochilsin."""
    frappe.db.rollback()
    frappe.db.sql("select name from `tabPOS Profile` where name=%s for update", pos_profile)


def submit_opening(doc, register_cash: list):
    """Smenani ochish: Kassa 1 ochadi, smena hamma kassalarga bitta.

    `user` — asosiy kassir (ury shuni talab qiladi), haqiqatan ochgan
    foydalanuvchi esa `custom_opened_by` da.
    """
    assert_main_register(doc.pos_profile, _("Kassani faqat Kassa 1 (asosiy kassa) ochadi. "
                                            "U ochilgach, bu kassa ham o'zi ochiladi."))
    me = frappe.session.user
    regs = profile_registers(doc.pos_profile, me)
    main = regs[0]["user"]
    doc.set(OPENED_BY, me)
    doc.user = main
    if len(regs) > 1:
        cash = cash_modes([d.mode_of_payment for d in doc.balance_details])
        row = next((d for d in doc.balance_details if d.mode_of_payment in cash), None)
        counted = {str(r.get("user")): flt(r.get("cash")) for r in register_cash if isinstance(r, dict)}
        helpers = {}
        if counted and row:
            row.opening_amount = counted.get(main, 0)
            helpers = {r["user"]: {row.mode_of_payment: counted.get(r["user"], 0)} for r in regs[1:]}
            helpers[main] = {}      # hammasi kiritildi — keyin qo'shilgan kassa takrorlamasin
        doc.set(OPENING_FIELD, json.dumps(helpers, ensure_ascii=False) if helpers else None)
    with _acting_as(main):
        doc.insert(ignore_permissions=True)
        doc.submit()


# ── Smenani yopish (faqat Kassa 1) ──────────────────────────────────
UNSENT_KEY = "jazira_pos_unsent_sales"
UNSENT_FRESH_SEC = 60


def is_main_register(pos_profile: str) -> bool:
    """Bir nechta kassali profilda smenani faqat asosiy kassa ochadi va yopadi."""
    me = frappe.session.user
    return profile_registers(pos_profile, me)[0]["user"] == me


def assert_main_register(pos_profile: str, message: str):
    if not is_main_register(pos_profile):
        frappe.throw(message, title=_("Faqat Kassa 1"))


def assert_can_close(pos_profile: str):
    assert_main_register(pos_profile, _("Kassani faqat Kassa 1 (asosiy kassa) yopa oladi"))


def report_unsent(count):
    """Kassa serverga yetmagan sotuvlari sonini smena holati bilan birga aytib turadi."""
    frappe.cache.hset(UNSENT_KEY, frappe.session.user, {
        "count": cint(count), "at": now_datetime().isoformat()})


def assert_nothing_unsent(regs: list):
    """Boshqa kassada yuborilmagan sotuv bo'lsa, u smena hisobiga kirmay qolardi.

    Aloqasi uzilgan kassa yopishni to'smaydi: uning sotuvi keyingi smenaga yoziladi.
    """
    for reg in regs:
        if reg["user"] == frappe.session.user:
            continue
        seen = frappe.cache.hget(UNSENT_KEY, reg["user"]) or {}
        if cint(seen.get("count")) and (
                now_datetime() - get_datetime(seen["at"])).total_seconds() < UNSENT_FRESH_SEC:
            frappe.throw(_("{0} da serverga yuborilmagan {1} ta sotuv bor. Avval o'sha kassada "
                           "\"Offline\" navbatini tekshiring.").format(reg["label"], seen["count"]),
                         title=_("Yuborilmagan sotuvlar"))


def registers(opening) -> list:
    """Smenadagi kassalar va har biriga tegishli chek egalari (`owners`)."""
    owners = shift_owners(opening)
    regs = profile_registers(opening.pos_profile, opening.user, skip=_foreign_users(opening))
    helpers = [r["user"] for r in regs[1:]]
    for reg in regs:
        reg["owners"] = [o for o in owners if o not in helpers] if reg["main"] else [reg["user"]]
    return regs


def register_closing(opening, reg):
    """Bitta kassaning kutilgan summalari va uning naqd qatori."""
    part = build_closing(opening, owners=reg["owners"], with_opening_amounts=reg["main"])
    cash = cash_modes([p.mode_of_payment for p in part.payment_reconciliation])
    row = next((p for p in part.payment_reconciliation if p.mode_of_payment in cash), None)
    if not row:
        frappe.throw(_("'{0}' smenasida naqd to'lov turi yo'q").format(opening.name))
    return part, row


def _lock_opening(name: str):
    """Ikki kassa bir vaqtda yopmasin; yopilayotganda yangi to'lov ham o'tmasin."""
    frappe.db.rollback()   # qulfdan keyingi o'qishlar eng so'nggi cheklarni ko'rsin
    frappe.db.sql("select name from `tabPOS Opening Entry` where name=%s for update", name)


@contextmanager
def _acting_as(user: str):
    """ury yakuniy hujjatni faqat asosiy kassir nomidan qabul qiladi.

    `frappe.set_user` sessiyani (sid, form_dict) ham almashtirib yuboradi.
    """
    me = frappe.session.user
    frappe.session.user = user
    try:
        yield
    finally:
        frappe.session.user = me


def _new_sub_closing(opening, reg, part, counted: dict):
    old = sub_closings(opening).get(reg["user"])
    if old:   # eski dastur bilan alohida yopilgan — endi naqd qaytadan sanaldi
        doc = frappe.get_doc("Sub POS Closing", old)
        doc.flags.ignore_permissions = doc.flags.ignore_links = True
        doc.cancel()
    sub = frappe.new_doc("Sub POS Closing")
    sub.update({
        "pos_opening_entry": opening.name, "pos_profile": opening.pos_profile,
        "company": opening.company, "user": reg["user"],
        "period_start_date": opening.period_start_date, "period_end_date": now_datetime(),
        "posting_date": nowdate(), "grand_total": flt(part.grand_total),
        "net_total": flt(part.net_total), "total_quantity": flt(part.total_quantity)})
    for inv in part.pos_transactions:
        sub.append("pos_transactions", {
            "pos_invoice": inv.pos_invoice, "posting_date": inv.posting_date,
            "customer": inv.customer, "grand_total": flt(inv.grand_total)})
    for p in part.payment_reconciliation:
        amount = counted.get(p.mode_of_payment, flt(p.expected_amount))
        sub.append("payment_reconciliation", {
            "mode_of_payment": p.mode_of_payment, "opening_amount": flt(p.opening_amount),
            "expected_amount": flt(p.expected_amount), "closing_amount": amount,
            "difference": amount - flt(p.expected_amount)})
    sub.flags.whole_shift = True
    sub.insert(ignore_permissions=True)
    sub.submit()
    return sub


def close_shift(opening_name: str, counted_cash: list):
    """Smenani hamma kassalari bilan yopish.

    `counted_cash`: `[{"user", "cash"}]` — har bir kassada sanalgan naqd.
    Qaytaradi: (POS Closing Entry, kassalar bo'yicha natija).
    """
    _lock_opening(opening_name)
    opening = frappe.get_doc("POS Opening Entry", opening_name)
    done = frappe.db.exists("POS Closing Entry", {
        "pos_opening_entry": opening_name, "docstatus": ["<", 2]})
    if done or opening.docstatus != 1:
        frappe.throw(_("Bu smena allaqachon yopilgan"), title=_("Kassa yopilgan"))

    assert_can_close(opening.pos_profile)
    regs = registers(opening)
    if frappe.session.user not in [r.user for r in frappe.get_doc(
            "POS Profile", opening.pos_profile).applicable_for_users] + [opening.user]:
        frappe.throw(_("Bu kassani yopishga ruxsatingiz yo'q"), frappe.PermissionError)
    multiple = is_multiple_cashier(opening.pos_profile)
    if multiple and len(regs) < 2:
        frappe.throw(_("'{0}' profilida ikkinchi kassir yo'q. POS Profile'dagi "
                       "'Enable Multiple Cashier' belgisini o'chiring.").format(opening.pos_profile))
    assert_nothing_unsent(regs)
    cash = {str(r.get("user")): flt(r.get("cash")) for r in counted_cash if isinstance(r, dict)}
    for reg in regs:
        if reg["user"] not in cash:
            frappe.throw(_("{0}: naqd pul summasi kiritilmagan").format(reg["label"]))
        if cash[reg["user"]] < 0:
            frappe.throw(_("{0}: naqd pul summasi manfiy bo'lmaydi").format(reg["label"]))
    waiting = frappe.db.count("POS Invoice", {
        "docstatus": 0, "pos_profile": opening.pos_profile, "custom_cancelled": 0})
    if waiting:
        frappe.throw(_("{0} ta to'lanmagan zakaz bor. Avval ularning to'lovini oling yoki "
                       "bekor qiling.").format(waiting), title=_("To'lanmagan zakazlar"))

    result, counted_main = [], {}
    for reg in regs:
        part, row = register_closing(opening, reg)
        counted = {row.mode_of_payment: cash[reg["user"]]}
        if reg["main"]:
            counted_main = {p.mode_of_payment: counted.get(p.mode_of_payment, flt(p.expected_amount))
                            for p in part.payment_reconciliation}
        else:
            _new_sub_closing(opening, reg, part, counted)
        result.append({
            "user": reg["user"], "label": reg["label"], "name": reg["name"], "main": reg["main"],
            "invoices": len(part.pos_transactions), "sales": flt(part.grand_total),
            "opening": flt(row.opening_amount), "expected": flt(row.expected_amount),
            "counted": cash[reg["user"]], "difference": cash[reg["user"]] - flt(row.expected_amount)})

    if opening.status != "Open":   # eski dastur yordamchi yopilganda smenani yopib qo'ygan
        frappe.db.set_value("POS Opening Entry", opening.name, "status", "Open")
    closing = build_closing(opening)
    closing.posting_date = nowdate()
    closing.period_end_date = now_datetime()
    for p in closing.payment_reconciliation:
        amount = counted_main.get(p.mode_of_payment, 0 if multiple else flt(p.expected_amount))
        if multiple:   # yordamchilarniki `_apply_sub_amounts` da qo'shiladi
            p.custom_closing_amount = amount
        else:
            p.closing_amount = amount
            p.difference = amount - flt(p.expected_amount)
    me = frappe.session.user
    with _acting_as(regs[0]["user"]):
        closing.insert(ignore_permissions=True)
        closing.submit()
    if me != regs[0]["user"]:
        closing.add_comment("Info", _("Smenani {0} yopdi").format(
            frappe.db.get_value("User", me, "full_name") or me))
    stop_sales(opening)
    return closing, result


def stop_sales(opening):
    """Savdoni hamma kassada to'xtatish (kassalar smena holatini o'zi so'rab turadi).

    Chek 10 tadan ko'p bo'lsa ERPNext smenani fon ishida, keyinroq yopadi —
    shu oraliqda ikkinchi kassa sotaverardi.
    """
    frappe.db.set_value("POS Opening Entry", opening.name, "status", "Closed")


class JaziraSubPOSClosing(SubPOSClosing):
    """ury tekshiruvi ikki joyda xato: bekor qilingan (`custom_cancelled`) zakazni
    ham ochiq deb hisoblaydi va cheklarni smena bo'yicha emas, kun bo'yicha yig'adi."""

    def validate(self):
        if frappe.db.count("POS Invoice", {
                "docstatus": 0, "pos_profile": self.pos_profile, "cashier": self.user,
                "custom_cancelled": 0}):
            frappe.throw(_("Avval to'lanmagan zakazlarning to'lovini oling yoki bekor qiling"),
                         title=_("To'lanmagan zakazlar"))
        self.period_end_date = self.period_end_date or now_datetime()
        self.posting_time = get_datetime(self.period_end_date).strftime("%H:%M:%S")
        if not self.flags.whole_shift and frappe.db.exists("POS Profile User", {
                "parent": self.pos_profile, "user": frappe.session.user, "custom_main_cashier": 1}):
            frappe.throw(_("Asosiy kassir yordamchi kassani alohida yopa olmaydi"))

    def on_submit(self):
        # Smena ochiq qoladi: uni faqat yakuniy POS Closing Entry yopadi
        frappe.db.set_value("POS Opening Entry", self.pos_opening_entry,
                            "custom_sub_pos_close_entry", self.name)

    def on_cancel(self):
        frappe.db.set_value("POS Opening Entry", self.pos_opening_entry,
                            "custom_sub_pos_close_entry", None)


class JaziraPOSClosingEntry(POSClosingEntry):
    def validate_pos_invoices(self):
        """ERPNext tekshiruvi, faqat "chek egasi = smena egasi" sharti yumshatilgan."""
        opening = frappe.get_doc("POS Opening Entry", self.pos_opening_entry)
        foreign = _foreign_users(opening)
        errors = []
        for d in self.pos_transactions:
            inv = frappe.db.get_value(
                "POS Invoice", d.pos_invoice,
                ["consolidated_invoice", "pos_profile", "docstatus", "owner"], as_dict=True)
            if not inv:
                errors.append(_("Row #{}: {}").format(d.idx, _("POS Invoice topilmadi")))
                continue
            if inv.consolidated_invoice:
                errors.append(_("Row #{}: {}").format(d.idx, _("POS Invoice is already consolidated")))
                continue
            if inv.pos_profile != self.pos_profile:
                errors.append(_("Row #{}: {}").format(
                    d.idx, _("POS Profile doesn't match {}").format(frappe.bold(self.pos_profile))))
            if inv.docstatus != 1:
                errors.append(_("Row #{}: {}").format(d.idx, _("POS Invoice is not submitted")))
            if inv.owner != self.user and inv.owner in foreign:
                errors.append(_("Row #{}: {}").format(
                    d.idx, _("Chek {0} ning alohida smenasiga tegishli").format(frappe.bold(inv.owner))))
        if errors:
            frappe.throw(errors, title=_("Invalid POS Invoices"), as_list=True)

    # ury'ning validate hook'i filialni ajratmasdan BITTA sub summani oladi.
    # before_save / before_submit undan keyin ishlaydi — to'g'ri summa shu yerda.
    def before_save(self):
        self._apply_sub_amounts()

    def before_submit(self):
        self._apply_sub_amounts()

    def _apply_sub_amounts(self):
        if not is_multiple_cashier(self.pos_profile):
            return
        names = frappe.get_all("Sub POS Closing", pluck="name",
                               filters={"pos_opening_entry": self.pos_opening_entry, "docstatus": 1})
        if not names:
            return
        sub = {}
        for r in frappe.get_all("Sub POS Closing Payment", filters={"parent": ["in", names]},
                                fields=["mode_of_payment", "closing_amount"]):
            sub[r.mode_of_payment] = sub.get(r.mode_of_payment, 0) + flt(r.closing_amount)
        for row in self.payment_reconciliation:
            row.closing_amount = flt(row.get("custom_closing_amount")) + sub.get(row.mode_of_payment, 0)
            row.difference = row.closing_amount - flt(row.expected_amount)
