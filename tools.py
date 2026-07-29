"""The tools the model is allowed to call.

Each tool is a plain Python function against the real SQLite calendar.
`SCHEMAS` is the OpenAI-style declaration sent to the model; `dispatch`
runs the call and returns a JSON-serialisable dict.

Nothing here does intent matching on the caller's words. The model decides
which function to call and with what arguments; these functions only
validate and execute.
"""

import datetime

from calendar_db import NotFound, SlotConflict

# --------------------------------------------------------------------------
# argument coercion -- the model is told to send ISO dates, but callers say
# "tomorrow" and models occasionally pass it straight through. Accept both.
# --------------------------------------------------------------------------

_RELATIVE = {"today": 0, "tomorrow": 1, "aujourd'hui": 0, "demain": 1}


def parse_date(value, today=None):
    today = today or datetime.date.today()
    if not value:
        raise ValueError("A date is required, formatted YYYY-MM-DD.")
    raw = str(value).strip().lower()
    if raw in _RELATIVE:
        return (today + datetime.timedelta(days=_RELATIVE[raw])).isoformat()
    try:
        return datetime.datetime.strptime(raw, "%Y-%m-%d").date().isoformat()
    except ValueError:
        raise ValueError("Could not read '%s' as a date. Use YYYY-MM-DD." % value)


def parse_time(value):
    if not value:
        raise ValueError("A time is required, formatted HH:MM (24h).")
    raw = str(value).strip().lower().replace("h", ":").rstrip(":")
    for fmt in ("%H:%M", "%I:%M %p", "%I %p", "%H"):
        try:
            return datetime.datetime.strptime(raw, fmt).time().strftime("%H:%M")
        except ValueError:
            continue
    raise ValueError("Could not read '%s' as a time. Use HH:MM in 24h." % value)


def resolve_service(config, value):
    """Match a service by id, exact name, or substring. Never guess silently."""
    if not value:
        raise ValueError("A service is required.")
    raw = str(value).strip().lower()
    services = config["services"]
    for s in services:
        if s["id"].lower() == raw or s["name"].lower() == raw:
            return s
    hits = [s for s in services if raw in s["name"].lower() or raw in s["id"].lower()]
    if len(hits) == 1:
        return hits[0]
    names = ", ".join("%s (%s)" % (s["name"], s["id"]) for s in services)
    raise ValueError("Unknown service '%s'. Offered services: %s" % (value, names))


def _validate_phone(phone):
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) < 9:
        raise ValueError(
            "That phone number has only %d digits, which is too short. "
            "Read it back to the caller and confirm it." % len(digits)
        )
    return str(phone).strip()


# --------------------------------------------------------------------------
# tool implementations
# --------------------------------------------------------------------------


def check_availability(db, config, date=None, service=None, **_):
    slot_date = parse_date(date)
    svc = resolve_service(config, service)
    if not db.is_open_day(slot_date):
        return {
            "ok": True,
            "date": slot_date,
            "open": False,
            "available_times": [],
            "note": "The business is closed that day.",
        }
    times = db.open_start_times(slot_date, svc["duration_min"])
    return {
        "ok": True,
        "date": slot_date,
        "open": True,
        "service": svc["name"],
        "duration_min": svc["duration_min"],
        "available_times": times,
        "note": (
            "No free slot of %d minutes left that day."
            % svc["duration_min"]
        )
        if not times
        else "Offer at most 3 of these times, do not read the whole list.",
    }


def book_appointment(db, config, name=None, phone=None, service=None, date=None,
                     time=None, **_):
    if not name or not str(name).strip():
        raise ValueError("A name is required.")
    phone = _validate_phone(phone)
    svc = resolve_service(config, service)
    slot_date = parse_date(date)
    slot_time = parse_time(time)
    try:
        booking = db.create_booking(str(name).strip(), phone, svc, slot_date, slot_time)
    except SlotConflict as exc:
        alternatives = db.open_start_times(slot_date, svc["duration_min"])
        return {
            "ok": False,
            "error": "slot_unavailable",
            "detail": str(exc),
            "available_times": alternatives[:5],
        }
    return {"ok": True, "booking": _public(booking)}


def find_booking(db, config, phone=None, name=None, **_):
    if not phone and not name:
        raise ValueError("Provide the phone number, or the name, to look up a booking.")
    rows = db.find_bookings(phone=phone, name=name)
    return {
        "ok": True,
        "count": len(rows),
        "bookings": [_public(r) for r in rows],
        "note": "No active booking found."
        if not rows
        else "If more than one, ask the caller which one they mean.",
    }


def reschedule_appointment(db, config, reference=None, new_date=None, new_time=None,
                           **_):
    if not reference:
        raise ValueError("A booking reference is required. Call find_booking first.")
    slot_date = parse_date(new_date)
    slot_time = parse_time(new_time)
    try:
        booking = db.reschedule(str(reference).strip().upper(), slot_date, slot_time)
    except NotFound as exc:
        return {"ok": False, "error": "not_found", "detail": str(exc)}
    except SlotConflict as exc:
        existing = db.get_booking(str(reference).strip().upper())
        return {
            "ok": False,
            "error": "slot_unavailable",
            "detail": str(exc),
            "available_times": db.open_start_times(
                slot_date, existing["duration_min"]
            )[:5],
        }
    return {"ok": True, "booking": _public(booking)}


def cancel_appointment(db, config, reference=None, **_):
    if not reference:
        raise ValueError("A booking reference is required. Call find_booking first.")
    try:
        booking = db.cancel(str(reference).strip().upper())
    except NotFound as exc:
        return {"ok": False, "error": "not_found", "detail": str(exc)}
    return {"ok": True, "booking": _public(booking)}


def take_message(db, config, name=None, phone=None, reason=None, **_):
    if not name or not reason:
        raise ValueError("A name and the reason for the message are required.")
    msg = db.save_message(str(name).strip(), str(phone or "not given").strip(),
                          str(reason).strip())
    return {
        "ok": True,
        "message": msg,
        "note": "Message saved for staff. Tell the caller someone will call back.",
    }


def _public(row):
    return {
        "reference": row["ref"],
        "name": row["name"],
        "phone": row["phone"],
        "service": row["service_name"],
        "date": row["slot_date"],
        "time": row["slot_time"],
        "duration_min": row["duration_min"],
        "status": row["status"],
    }


# --------------------------------------------------------------------------
# declarations sent to the model (OpenAI tools shape)
# --------------------------------------------------------------------------

IMPL = {
    "check_availability": check_availability,
    "book_appointment": book_appointment,
    "find_booking": find_booking,
    "reschedule_appointment": reschedule_appointment,
    "cancel_appointment": cancel_appointment,
    "take_message": take_message,
}

SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "check_availability",
            "description": (
                "List free start times for a service on a given date. Call this "
                "before offering any time to the caller. Never invent times."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {
                        "type": "string",
                        "description": "Date as YYYY-MM-DD.",
                    },
                    "service": {
                        "type": "string",
                        "description": "Service id or name.",
                    },
                },
                "required": ["date", "service"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "book_appointment",
            "description": (
                "Create an appointment. Only call this after you have read the "
                "name, phone, service, date and time back to the caller and they "
                "confirmed. Returns ok:false if the slot was taken."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Caller's full name."},
                    "phone": {
                        "type": "string",
                        "description": "Caller's phone number, digits.",
                    },
                    "service": {"type": "string", "description": "Service id or name."},
                    "date": {"type": "string", "description": "Date as YYYY-MM-DD."},
                    "time": {"type": "string", "description": "Start time as HH:MM 24h."},
                },
                "required": ["name", "phone", "service", "date", "time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_booking",
            "description": (
                "Look up an existing booking by phone number or name. Call this "
                "before rescheduling or cancelling, to get the reference."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "phone": {"type": "string", "description": "Phone number."},
                    "name": {"type": "string", "description": "Caller's name."},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reschedule_appointment",
            "description": (
                "Move an existing booking to a new date and time. Requires the "
                "reference from find_booking. Check availability first."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "Booking reference, e.g. NW-12345.",
                    },
                    "new_date": {"type": "string", "description": "Date as YYYY-MM-DD."},
                    "new_time": {"type": "string", "description": "Time as HH:MM 24h."},
                },
                "required": ["reference", "new_date", "new_time"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_appointment",
            "description": (
                "Cancel an existing booking. Requires the reference from "
                "find_booking. Confirm with the caller before calling this."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reference": {
                        "type": "string",
                        "description": "Booking reference, e.g. NW-12345.",
                    }
                },
                "required": ["reference"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "take_message",
            "description": (
                "Save a message for staff. Use when you cannot help: medical "
                "advice, complaints, refunds, anything outside booking and the "
                "business facts you were given."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Caller's name."},
                    "phone": {"type": "string", "description": "Callback number."},
                    "reason": {
                        "type": "string",
                        "description": "What the caller wants, in one or two sentences.",
                    },
                },
                "required": ["name", "reason"],
            },
        },
    },
]


def dispatch(db, config, name, args):
    """Run a tool call. Errors come back as data, so the model can recover."""
    fn = IMPL.get(name)
    if fn is None:
        return {"ok": False, "error": "unknown_tool", "detail": name}
    if not isinstance(args, dict):
        return {"ok": False, "error": "bad_arguments", "detail": repr(args)}
    try:
        return fn(db, config, **args)
    except ValueError as exc:
        return {"ok": False, "error": "invalid_arguments", "detail": str(exc)}
    except Exception as exc:  # never let a tool crash the call
        return {"ok": False, "error": "tool_failed", "detail": str(exc)}
