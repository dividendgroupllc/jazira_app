"""Oshxona ekrani (KDS) — server tomoni.

Oqim:
  Kassa zakazni yo'nalishlarga bo'ladi va har biriga ticket (UUID) yaratadi.
  Ticket LAN orqali to'g'ridan-to'g'ri oshxona monoblokiga boradi va shu yerga
  (`push`) ham yoziladi. Oshxona voqealari (yetib keldi / boshlandi / tayyor)
  ham shu `push` orqali keladi.

Vaqt:
  Qurilmalar kompyuter soatiga tayanmaydi. Ular `server_time` orqali server
  soati bilan o'z monotonik soati orasidagi farqni o'lchaydi va voqea vaqtini
  server vaqtida (epoch ms) yuboradi. Bu yerda faqat sanity-tekshiruv qilinadi.

Idempotentlik:
  Ticket va voqealar UUID bilan keladi. Qayta yuborish yoki ikki yo'l (kassa va
  oshxona) bilan kelish dublikat yaratmaydi.
"""

import math
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import frappe
from frappe import _
from frappe.utils import cint, flt, get_system_timezone, now_datetime

EVENTS = ("created", "delivered", "started", "ready", "cancelled", "item_started", "item_ready")
_ITEM_STATUS = {"item_started": "Tayyorlanmoqda", "item_ready": "Tayyor"}
_EVENT_FIELD = {
    "created": "ordered_at",
    "delivered": "delivered_at",
    "started": "started_at",
    "ready": "ready_at",
    "cancelled": "cancelled_at",
}
# Qurilma vaqti server vaqtidan shuncha oldinda bo'lsa — ishonchsiz deb qabul qilinadi
_MAX_FUTURE_MS = 5 * 60 * 1000
# Shundan eski voqealar (oflayn navbatda uzoq qolgan) ham qabul qilinadi
_MAX_PAST_MS = 14 * 24 * 3600 * 1000
_MAX_BATCH = 500


# ── Yordamchilar ────────────────────────────────────────────────────

def _server_ms() -> int:
    return int(time.time() * 1000)


def _dt_to_ms(dt) -> int:
    """Frappe Datetime (tizim vaqt zonasida, naive) → epoch ms."""
    if not dt:
        return 0
    dt = frappe.utils.get_datetime(dt)
    tz = ZoneInfo(get_system_timezone() or "UTC")
    return int(dt.replace(tzinfo=tz).timestamp() * 1000)


def _ms_to_dt(ms: int) -> datetime:
    """Epoch ms → tizim vaqt zonasidagi (naive) datetime — Frappe Datetime formati."""
    tz = ZoneInfo(get_system_timezone() or "UTC")
    return datetime.fromtimestamp(ms / 1000.0, tz).replace(tzinfo=None)


def _loads(value, default):
    if value in (None, ""):
        return default
    if isinstance(value, str):
        try:
            return frappe.parse_json(value)
        except Exception:
            return default
    return value


def _assert_allowed():
    if not frappe.has_permission("POS Invoice", "create"):
        frappe.throw(_("Oshxona ma'lumotlarini yozishga ruxsat yo'q"), frappe.PermissionError)


def _touch_device(device: str, app_version: str = ""):
    if not device or not frappe.db.exists("Jazira POS Device", device):
        return
    values = {"last_seen": now_datetime(), "last_ip": frappe.local.request_ip or ""}
    if app_version:
        values["app_version"] = app_version[:40]
    frappe.db.set_value("Jazira POS Device", device, values, update_modified=False)


# ── Tayyorlash vaqti ────────────────────────────────────────────────

DEFAULT_PREP_MINUTES = 10


def _unit_prep_minutes(unit: str) -> int:
    if not unit or not frappe.get_meta("URY Production Unit").has_field("custom_prep_minutes"):
        return DEFAULT_PREP_MINUTES
    return cint(frappe.db.get_value("URY Production Unit", unit, "custom_prep_minutes")) \
        or DEFAULT_PREP_MINUTES


def ticket_prep_minutes(unit: str, items) -> int:
    """Kartadagi taymer: oshpazning bitta taomga vaqti × zakazdagi taomlar soni.

    Oshxona ekrani (`prep_minutes_for`) ham shunday hisoblaydi.
    """
    return math.ceil(max(sum(flt(i.get("qty")) for i in items or []), 1) * _unit_prep_minutes(unit))


def _unit_cooks(unit: str) -> list:
    if not unit or not frappe.db.table_exists("Jazira Production Unit Cook"):
        return []
    rows = frappe.get_all(
        "Jazira Production Unit Cook",
        filters={"parent": unit, "parenttype": "URY Production Unit", "enabled": 1},
        fields=["user", "full_name", "pin"], order_by="idx asc",
    )
    return [{"user": r.user, "full_name": r.full_name or r.user, "pin": (r.pin or "").strip()}
            for r in rows if (r.pin or "").strip()]


def validate_production_unit(doc, method=None):
    """URY Production Unit: oshpaz PIN'lari 4 xonali va yo'nalish ichida takrorlanmas."""
    seen = {}
    for row in doc.get("custom_cooks") or []:
        pin = (row.pin or "").strip()
        if not (len(pin) == 4 and pin.isdigit()):
            frappe.throw(_("Oshpazlar, {0}-qator: PIN 4 xonali raqam bo'lishi kerak").format(row.idx))
        if pin in seen:
            frappe.throw(_("Oshpazlar: {0}- va {1}-qatorlarda PIN bir xil").format(seen[pin], row.idx))
        seen[pin] = row.idx
        row.pin = pin
    if cint(doc.get("custom_prep_minutes")) < 0:
        frappe.throw(_("Tayyorlash vaqti manfiy bo'lishi mumkin emas"))


# ── Vaqt ────────────────────────────────────────────────────────────

@frappe.whitelist()
def server_time(device: str = "", app_version: str = ""):
    """Server soati (epoch ms). Qurilmalar monotonik soat farqini shundan hisoblaydi."""
    _touch_device(device, app_version)
    return {"server_ms": _server_ms()}


# ── Qurilmalar ──────────────────────────────────────────────────────

def _branch_for(pos_profile: str) -> str:
    if pos_profile:
        branch = frappe.db.get_value("POS Profile", pos_profile, "branch")
        if branch:
            return branch
    return ""


@frappe.whitelist()
def get_devices(pos_profile: str = "", device: str = ""):
    """Filialdagi KDS qurilmalari + yo'nalishlarning mahsulot guruhlari.

    Kassa bu ro'yxatni saqlab qo'yadi: internet bo'lmasa ham zakazni qaysi
    yo'nalishga va qaysi IP'ga yuborishni biladi.

    `self` — so'rov yuborgan qurilma: `device` nomi bo'yicha, bo'lmasa
    so'rov IP'si statik IP bilan mos kelgani bo'yicha aniqlanadi.
    """
    _assert_allowed()
    branch = _branch_for(pos_profile)
    if not branch and device:
        branch = frappe.db.get_value("Jazira POS Device", device, "branch") or ""
    if not branch and frappe.local.request_ip:
        # Oshxona monoblokida POS Profile yo'q — filial statik IP bo'yicha
        branch = frappe.db.get_value(
            "Jazira POS Device", {"ip_address": frappe.local.request_ip, "enabled": 1}, "branch") or ""

    filters = {"enabled": 1}
    if branch:
        filters["branch"] = branch
    rows = frappe.get_all(
        "Jazira POS Device",
        filters=filters,
        fields=["name", "device_type", "branch", "pos_profile", "production_unit",
                "ip_address", "port"],
        order_by="device_type asc, name asc",
    )

    unit_groups = {}
    for unit in {r.production_unit for r in rows if r.production_unit}:
        unit_groups[unit] = frappe.get_all(
            "URY Production Item Groups",
            filters={"parent": unit, "parenttype": "URY Production Unit"},
            pluck="item_group",
        )

    request_ip = frappe.local.request_ip or ""
    self_name = device if device and any(r.name == device for r in rows) else ""
    if not self_name and request_ip:
        self_name = next((r.name for r in rows if r.ip_address == request_ip), "")

    devices = []
    for r in rows:
        doc = frappe.get_doc("Jazira POS Device", r.name)
        devices.append({
            "name": r.name,
            "device_type": r.device_type,
            "branch": r.branch,
            "pos_profile": r.pos_profile or "",
            "production_unit": r.production_unit or "",
            "item_groups": unit_groups.get(r.production_unit, []),
            "ip_address": r.ip_address or "",
            "port": cint(r.port) or 8765,
            "token": doc.get_password("device_token", raise_exception=False) or "",
            "prep_minutes": _unit_prep_minutes(r.production_unit) if r.production_unit else 0,
            # PIN'lar faqat oshxona qurilmasining o'ziga beriladi
            "cooks": _unit_cooks(r.production_unit)
                     if (r.name == self_name and r.device_type == "Oshxona") else [],
        })
    _touch_device(self_name)
    return {"branch": branch, "self": self_name, "devices": devices, "server_ms": _server_ms()}


# ── Push: ticket va voqealar ────────────────────────────────────────

def _resolve_invoice(order_ref: str) -> str:
    if not order_ref:
        return ""
    return frappe.db.get_value("POS Invoice", {"custom_client_ref": order_ref}, "name") or ""


def _insert_ticket(t: dict, device: str) -> bool:
    ticket_id = str(t.get("ticket_id") or "").strip()
    if not ticket_id:
        return False
    if frappe.db.exists("Jazira Kitchen Ticket", ticket_id):
        # Kech bog'lanish: invoice keyinroq paydo bo'lishi mumkin (oflayn to'lov)
        if t.get("invoice") or t.get("order_ref"):
            current = frappe.db.get_value("Jazira Kitchen Ticket", ticket_id, "invoice")
            if not current:
                inv = t.get("invoice") or _resolve_invoice(t.get("order_ref"))
                if inv and frappe.db.exists("POS Invoice", inv):
                    frappe.db.set_value("Jazira Kitchen Ticket", ticket_id, "invoice", inv,
                                        update_modified=False)
        return True

    unit = t.get("production_unit") or ""
    if unit and not frappe.db.exists("URY Production Unit", unit):
        unit = ""
    pos_profile = t.get("pos_profile") or ""
    if pos_profile and not frappe.db.exists("POS Profile", pos_profile):
        pos_profile = ""
    invoice = t.get("invoice") or _resolve_invoice(t.get("order_ref"))
    if invoice and not frappe.db.exists("POS Invoice", invoice):
        invoice = ""
    source = t.get("source_device") or ""
    if source and not frappe.db.exists("Jazira POS Device", source):
        source = ""

    doc = frappe.get_doc({
        "doctype": "Jazira Kitchen Ticket",
        "ticket_id": ticket_id,
        "status": "Yangi",
        "production_unit": unit,
        "prep_minutes": ticket_prep_minutes(unit, t.get("items")),
        "ticket_number": str(t.get("ticket_number") or "")[:60],
        "invoice": invoice,
        "order_ref": str(t.get("order_ref") or "")[:140],
        "branch": t.get("branch") or _branch_for(pos_profile) or None,
        "pos_profile": pos_profile or None,
        "order_type": str(t.get("order_type") or "")[:60],
        "table": str(t.get("table") or "")[:140],
        "cashier": str(t.get("cashier") or "")[:140],
        "source_device": source or None,
        "comment": str(t.get("comment") or ""),
        "items": [
            {
                "item_code": str(i.get("item_code") or "")[:140],
                "item_name": str(i.get("item_name") or "")[:140],
                "qty": flt(i.get("qty")),
                "comment": str(i.get("comment") or ""),
            }
            for i in (t.get("items") or [])
        ],
    })
    doc.flags.ignore_permissions = True
    doc.insert()
    return True


def _insert_event(e: dict, now_ms: int, received_at: datetime) -> str:
    """Voqeani jurnalga yozish. Qaytaradi: ticket nomi (yangi yozilgan bo'lsa)."""
    event_id = str(e.get("event_id") or "").strip()
    ticket = str(e.get("ticket_id") or "").strip()
    event = e.get("event")
    if not event_id or not ticket or event not in EVENTS:
        return ""
    if frappe.db.exists("Jazira Kitchen Event", event_id):
        return ""
    if not frappe.db.exists("Jazira Kitchen Ticket", ticket):
        return ""        # ticket hali kelmagan — qurilma keyinroq qayta yuboradi

    ms = cint(e.get("event_ms"))
    source = e.get("time_source") if e.get("time_source") in ("synced", "estimated") else "estimated"
    note = ""
    if not ms or ms > now_ms + _MAX_FUTURE_MS or ms < now_ms - _MAX_PAST_MS:
        note = f"Qurilma vaqti ishonchsiz ({ms}) — qabul qilingan vaqt yozildi"
        ms, source = now_ms, "server"

    doc = frappe.get_doc({
        "doctype": "Jazira Kitchen Event",
        "event_id": event_id,
        "ticket": ticket,
        "event": event,
        "item_idx": cint(e.get("item_idx")),
        "event_time": _ms_to_dt(ms),
        "time_source": source,
        "device": str(e.get("device") or "")[:140],
        "user": str(e.get("user") or "")[:140],
        "received_at": received_at,
        "note": (note + (" " + str(e.get("note")) if e.get("note") else "")).strip(),
    })
    doc.flags.ignore_permissions = True
    doc.insert()
    return ticket


def item_status(ticket_status: str, item) -> str:
    """Taomning holati. Qatorda yozilmagan bo'lsa (eski dastur) — zakazniki."""
    if flt(item.get("qty")) <= 0 or item.get("status") == "Bekor qilingan":
        return "Bekor qilingan"
    if ticket_status in ("Tayyor", "Bekor qilingan"):
        return ticket_status
    return item.get("status") or ticket_status


def _recompute_items(ticket: str, events: list):
    """Oshpaz taomlarni alohida boshlagan bo'lsa — har bir qatorning holati."""
    done = {}
    for ev in events:
        status = _ITEM_STATUS.get(ev.event)
        if status and done.get(ev.item_idx) != "Tayyor":
            done[ev.item_idx] = status
    if not done:
        return
    separate = any(ev.event == "item_started" for ev in events)
    for row in frappe.get_all("Jazira Kitchen Ticket Item", fields=["name", "idx", "status"],
                              filters={"parent": ticket, "parenttype": "Jazira Kitchen Ticket"}):
        status = done.get(row.idx) or ("Yangi" if separate else "")
        if row.status != "Bekor qilingan" and status and row.status != status:
            frappe.db.set_value("Jazira Kitchen Ticket Item", row.name, "status", status,
                                update_modified=False)


def _seconds(a, b):
    if not a or not b:
        return 0
    delta = (b - a).total_seconds()
    return int(delta) if delta >= 0 else 0


def _recompute_ticket(ticket: str):
    """Ticket xulosasini jurnaldan qayta hisoblash (voqealar tartibiga bog'liq emas)."""
    events = frappe.get_all(
        "Jazira Kitchen Event",
        filters={"ticket": ticket},
        fields=["event", "event_time", "time_source", "user", "item_idx"],
        order_by="event_time asc",
    )
    _recompute_items(ticket, events)
    values = {f: None for f in _EVENT_FIELD.values()}
    cook = ""
    estimated = 0
    for ev in events:
        field = _EVENT_FIELD.get(ev.event)
        if field and values[field] is None:          # eng birinchi voqea
            values[field] = ev.event_time
        if ev.event in ("started", "ready") and ev.user and not cook:
            cook = ev.user
        if ev.time_source != "synced":
            estimated = 1

    # Tayyor bo'lgan zakaz bekor qilinmaydi: "tayyor" voqeasi bo'lsa — taom
    # tayyorlangan (xom ashyo sarflangan), holat "Tayyor" qoladi
    if values["ready_at"]:
        status = "Tayyor"
    elif values["cancelled_at"]:
        status = "Bekor qilingan"
    elif values["started_at"]:
        status = "Tayyorlanmoqda"
    else:
        status = "Yangi"

    arrived = values["delivered_at"] or values["ordered_at"]
    values.update({
        "status": status,
        "cook": cook,
        "time_estimated": estimated,
        "wait_seconds": _seconds(arrived, values["started_at"]),
        "prep_seconds": _seconds(values["started_at"], values["ready_at"]),
        "total_seconds": _seconds(values["ordered_at"], values["ready_at"]),
    })
    frappe.db.set_value("Jazira Kitchen Ticket", ticket, values, update_modified=True)


@frappe.whitelist(methods=["POST"])
def push(tickets=None, events=None, device: str = "", app_version: str = ""):
    """Ticketlar va voqealarni qabul qilish (idempotent).

    Qaytaradi: qabul qilingan (yoki allaqachon bor) ticket/voqea ID'lari —
    qurilma faqat shularni "yuborildi" deb belgilaydi, qolganini qayta yuboradi.
    """
    _assert_allowed()
    tickets = _loads(tickets, [])[:_MAX_BATCH]
    events = _loads(events, [])[:_MAX_BATCH]
    now_ms = _server_ms()
    received_at = _ms_to_dt(now_ms)

    accepted_tickets, accepted_events, touched = [], [], set()
    for t in tickets:
        try:
            if _insert_ticket(t, device):
                accepted_tickets.append(t.get("ticket_id"))
        except frappe.DuplicateEntryError:
            accepted_tickets.append(t.get("ticket_id"))
        except Exception:
            frappe.log_error(frappe.get_traceback(), "KDS push: ticket")

    for e in events:
        event_id = e.get("event_id")
        try:
            if event_id and frappe.db.exists("Jazira Kitchen Event", event_id):
                accepted_events.append(event_id)       # avval qabul qilingan
                continue
            ticket = _insert_event(e, now_ms, received_at)
            if ticket:
                accepted_events.append(event_id)
                touched.add(ticket)
        except frappe.DuplicateEntryError:
            accepted_events.append(event_id)           # parallel so'rov allaqachon yozgan
        except Exception:
            frappe.log_error(frappe.get_traceback(), "KDS push: event")

    from jazira_app.kitchen import stock

    for ticket in touched:
        _recompute_ticket(ticket)
        if frappe.db.get_value("Jazira Kitchen Ticket", ticket, "ready_at"):
            try:
                stock.enqueue_ticket(ticket)
            except Exception:
                frappe.log_error(frappe.get_traceback(), f"KDS: ishlab chiqarishni navbatga qo'yish {ticket}")

    _touch_device(device, app_version)
    return {
        "accepted_tickets": accepted_tickets,
        "accepted_events": accepted_events,
        "server_ms": _server_ms(),
    }


# ── Oshxona ekrani tiklanishi ───────────────────────────────────────

@frappe.whitelist()
def open_tickets(production_unit: str, hours: int = 16):
    """Yo'nalishning yakunlanmagan (va yaqinda tayyor bo'lgan) ticketlari.

    Oshxona monobloki qayta yoqilganda lokal bazasi bilan birga shu ro'yxatdan
    tiklanadi.
    """
    _assert_allowed()
    since = frappe.utils.add_to_date(now_datetime(), hours=-cint(hours or 16))
    rows = frappe.get_all(
        "Jazira Kitchen Ticket",
        filters={"production_unit": production_unit, "creation": [">=", since],
                 "status": ["!=", "Bekor qilingan"]},
        fields=["name", "ticket_id", "status", "ticket_number", "order_type", "table",
                "cashier", "comment", "invoice", "order_ref", "ordered_at", "started_at",
                "ready_at", "cook", "prep_minutes"],
        order_by="creation asc",
        limit_page_length=500,
    )
    for r in rows:
        r["ordered_ms"] = _dt_to_ms(r.ordered_at)
        r["started_ms"] = _dt_to_ms(r.started_at) or None
        r["ready_ms"] = _dt_to_ms(r.ready_at) or None
        r["items"] = frappe.get_all(
            "Jazira Kitchen Ticket Item",
            filters={"parent": r.name, "parenttype": "Jazira Kitchen Ticket"},
            fields=["item_code", "item_name", "qty", "comment", "status"],
            order_by="idx asc",
        )
        for i in r["items"]:
            i["status"] = item_status(r.status, i)
    return {"tickets": rows, "server_ms": _server_ms()}
