"""Kassa yopilganda Telegram guruhga hisobot.

Har bir kassa alohida: naqd pul qancha bo'lishi kerak edi, qancha bilan yopildi va shu
kassadagi xarajatlar (standart mijozdan BOSHQA mijozga — ishchi, mehmonga — berilgan
ovqat, ism va summa). Oxirida jami va savdo to'lov turlari bo'yicha. Kassirlarning
boshqa xarajatlari bu yerga kirmaydi.

Bot tokeni va guruh "Kassa Bot" sahifasida. O'chirilgan bo'lsa hech narsa ketmaydi.
Yopilish xabarni kutmaydi: u fon ishida ketadi, internet bo'lmasa keyinroq qayta uriniladi.
"""

import html
import textwrap

import frappe
from frappe import _
from frappe.utils import add_to_date, flt, format_datetime, now_datetime

from jazira_app.jazira_app.doctype.kassa_bot import kassa_bot
from jazira_app.overrides.pos_closing import cash_modes, is_multiple_cashier, profile_registers

STATUS_FIELD = "custom_telegram_status"
WAITING, SENT = "Kutilmoqda", "Yuborildi"
RETRY_HOURS = 24
MAX_LEN = 4000      # Telegram chegarasi 4096
WIDTH = 28          # jadval kengligi: telefonda ham bir qatorga sig'adi


def ensure_custom_fields():
    from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

    create_custom_fields({
        "POS Closing Entry": [{
            "fieldname": STATUS_FIELD, "label": "Telegram hisoboti", "fieldtype": "Data",
            "insert_after": "status", "read_only": 1, "no_copy": 1, "allow_on_submit": 1}],
    }, update=True)


def money(value) -> str:
    value = flt(value, 2)
    text = f"{abs(value):,.2f}".replace(",", " ").removesuffix(".00")
    return ("−" if value < 0 else "") + text


# ── Yuborish ────────────────────────────────────────────────────────
def on_submit(doc, method=None):
    try:
        if kassa_bot.is_ready():
            doc.db_set(STATUS_FIELD, WAITING, update_modified=False)
            _enqueue(doc.name)
    except Exception:      # hisobot kassani yopishga xalaqit bermasin
        frappe.log_error(title="Kassa yopilishi: Telegram hisoboti")


def _enqueue(name: str):
    frappe.enqueue("jazira_app.overrides.closing_report.send", queue="short", closing=name,
                   enqueue_after_commit=True, job_id=f"closing-telegram-{name}", deduplicate=True)


def retry():
    """Internet bo'lmagani uchun ketmagan hisobotlar (scheduler)."""
    for name in frappe.get_all("POS Closing Entry", pluck="name", filters={
            "docstatus": 1, STATUS_FIELD: WAITING,
            "creation": [">", add_to_date(now_datetime(), hours=-RETRY_HOURS)]}):
        _enqueue(name)


def send(closing: str):
    doc = frappe.get_doc("POS Closing Entry", closing)
    if doc.docstatus != 1 or doc.get(STATUS_FIELD) != WAITING or not kassa_bot.is_ready():
        return
    for part in split(build(closing)):
        error = kassa_bot.send(part)
        if error:
            frappe.log_error(title="Kassa hisoboti Telegram'ga ketmadi", message=f"{closing}: {error}")
            return
    doc.db_set(STATUS_FIELD, SENT, update_modified=False)


def split(text: str) -> list:
    """Uzun hisobot qatorlar bo'yicha bir necha xabarga bo'linadi, <pre> yarmida qolmaydi."""
    parts, now, table = [], "", False
    for line in text.split("\n"):
        if now and len(now) + 1 + len(line) > MAX_LEN:
            parts.append(now + ("</pre>" if table else ""))
            now = ("<pre>" if table else "") + line
        else:
            now = f"{now}\n{line}" if now else line
        table = now.rfind("<pre>") > now.rfind("</pre>")
    return [*parts, now]


# ── Matn ────────────────────────────────────────────────────────────
def build(closing: str) -> str:
    """Har bir kassa alohida bo'limda: kassir o'z puli va o'z xarajatiga javob beradi."""
    doc = frappe.get_doc("POS Closing Entry", closing)
    who = frappe.db.get_value("User", doc.user, "full_name") or doc.user
    registers = _registers(doc, _expenses(doc))
    spent = sum(r.spent for r in registers)
    lines = [
        f"🔒 <b>KASSA YOPILDI · {_escape(doc.company)}</b>",
        f"{format_datetime(doc.period_start_date, 'dd.MM.yyyy HH:mm')} – "
        f"{format_datetime(doc.period_end_date, 'dd.MM.yyyy HH:mm')}",
        f"Yopdi: {_escape(who)}"]
    for r in registers:
        title = f"💵 <b>{_escape(r.label.upper())}</b>" + (f" · {_escape(r.cashier)}" if r.cashier else "")
        people = [row for name, amount in r.people.items() if flt(amount, 2) for row in _row(f"  {name}", amount)]
        lines += ["", title, _table(
            _row("Bo'lishi kerak", r.expected) + _row("Yopildi", r.counted)
            + (["Xarajatlar", *people] if people else [])), _difference(r.counted + r.spent - r.expected)]
    if len(registers) > 1:
        expected, counted = sum(r.expected for r in registers), sum(r.counted for r in registers)
        lines += ["", "📊 <b>JAMI</b>", _table(
            _row("Bo'lishi kerak", expected) + _row("Yopildi", counted)
            + (_row("Xarajatlar", spent) if flt(spent, 2) else [])), _difference(counted + spent - expected)]
    paid = [row for p in doc.payment_reconciliation if flt(p.expected_amount) != flt(p.opening_amount)
            for row in _row(p.mode_of_payment, flt(p.expected_amount) - flt(p.opening_amount))]
    lines += ["", "🧾 <b>SAVDO</b>", _table(
        paid + (_row("Xarajatlar", spent) if flt(spent, 2) else []) + _row("Jami", doc.grand_total))]
    return "\n".join(lines)


def _escape(text: str) -> str:
    """Telegram &apos; ni tushunmaydi, shuning uchun frappe'ning escape_html'i yaramaydi."""
    return html.escape(text, quote=False)


def _row(label: str, value: float) -> list:
    """Nomi chapda, summa o'ngda. Uzun nom kesilmaydi, keyingi qatorlarga o'tadi."""
    amount = money(value)
    indent = len(label) - len(label.lstrip())
    rows = textwrap.wrap(label.strip(), WIDTH - indent) or [""]
    if indent + len(rows[-1]) + 1 + len(amount) > WIDTH:
        rows.append("")
    rows = [" " * indent + row for row in rows]
    rows[-1] = rows[-1].ljust(WIDTH - len(amount)) + amount
    return rows


def _table(rows: list) -> str:
    return "<pre>" + _escape("\n".join(rows)) + "</pre>"


def _difference(value: float) -> str:
    """Xarajat ayirilgandan keyin ortiqcha yoki kam chiqqan pul."""
    value = flt(value, 2)
    if not value:
        return "✅ Farq yo'q"
    return f"❌ Kam: <b>{money(-value)}</b>" if value < 0 else f"⚠️ Ortiqcha: <b>{money(value)}</b>"


def _registers(doc, expenses: dict) -> list:
    """Kassalar, asosiysi birinchi: label, cashier, expected, counted, people {ism: summa}, spent — naqd.

    ERPNext kutgan naqdga xarajat kirmaydi (to'lovi yo'q), "bo'lishi kerak" ga esa
    qo'shiladi: savdo 500, xarajat 50 → bo'lishi kerak 500, yopildi 450.
    """
    cash = cash_modes([p.mode_of_payment for p in doc.payment_reconciliation])
    names = {r["user"]: (r["label"], r["name"]) for r in profile_registers(doc.pos_profile, doc.user)}

    def total(rows):
        rows = [p for p in rows if p.mode_of_payment in cash]
        return sum(flt(p.expected_amount) for p in rows), sum(flt(p.closing_amount) for p in rows)

    def register(user, need, counted, own):
        people = {}
        for e in own:
            people[e.name] = people.get(e.name, 0) + e.amount
        spent = sum(people.values())
        label, cashier = names.get(user, (_("Kassa"), user))
        return frappe._dict(label=label, cashier=cashier, expected=need + spent, counted=counted,
                            people=people, spent=spent)

    need, counted = total(doc.payment_reconciliation)
    left, helpers = dict(expenses), []
    if is_multiple_cashier(doc.pos_profile):
        for name in frappe.get_all("Sub POS Closing", order_by="creation", pluck="name", filters={
                "pos_opening_entry": doc.pos_opening_entry, "docstatus": 1}):
            sub = frappe.get_doc("Sub POS Closing", name)
            sub_need, sub_counted = total(sub.payment_reconciliation)
            own = [left.pop(t.pos_invoice) for t in sub.pos_transactions if t.pos_invoice in left]
            helpers.append(register(sub.user, sub_need, sub_counted, own))
            need, counted = need - sub_need, counted - sub_counted
    return [register(doc.user, need, counted, left.values()), *helpers]


def _expenses(doc) -> dict:
    """{chek: (ism familiya, summa)} — standart mijozdan boshqalarga to'lovsiz berilgani."""
    default = frappe.db.get_value("POS Profile", doc.pos_profile, "customer")
    names = [t.pos_invoice for t in doc.pos_transactions]
    result = {}
    for i in frappe.get_all("POS Invoice", order_by="creation", filters={
            "name": ["in", names or [""]], "customer": ["!=", default or ""]},
            fields=["name", "customer", "customer_name", "grand_total", "rounded_total",
                    "change_amount", "paid_amount", "is_return"]):
        paid = flt(i.paid_amount) - (0 if i.is_return else flt(i.change_amount))
        amount = flt((flt(i.rounded_total) or flt(i.grand_total)) - paid, 2)
        if amount:
            result[i.name] = frappe._dict(name=i.customer_name or i.customer, amount=amount)
    return result
