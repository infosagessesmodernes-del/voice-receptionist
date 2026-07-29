"""SQLite booking calendar.

Real slots, real conflict detection, real book / reschedule / cancel.
The uniqueness of a taken slot is enforced by the database itself
(booking_slots.slot_id is the PRIMARY KEY), not by application logic --
so a double-book cannot slip through a race between two callers.

Python 3.9, stdlib only.
"""

import os
import random
import sqlite3
import string
from datetime import date, datetime, timedelta

WEEKDAYS = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS slots (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    slot_date  TEXT NOT NULL,
    slot_time  TEXT NOT NULL,
    UNIQUE (slot_date, slot_time)
);

CREATE TABLE IF NOT EXISTS bookings (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ref          TEXT NOT NULL UNIQUE,
    name         TEXT NOT NULL,
    phone        TEXT NOT NULL,
    phone_key    TEXT NOT NULL,
    service_id   TEXT NOT NULL,
    service_name TEXT NOT NULL,
    slot_date    TEXT NOT NULL,
    slot_time    TEXT NOT NULL,
    duration_min INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'booked',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bookings_phone ON bookings (phone_key);

-- slot_id is the PRIMARY KEY: one active booking per slot, enforced by SQLite.
CREATE TABLE IF NOT EXISTS booking_slots (
    slot_id    INTEGER PRIMARY KEY,
    booking_id INTEGER NOT NULL,
    FOREIGN KEY (slot_id) REFERENCES slots (id),
    FOREIGN KEY (booking_id) REFERENCES bookings (id)
);

CREATE TABLE IF NOT EXISTS messages (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    phone      TEXT NOT NULL,
    reason     TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class SlotConflict(Exception):
    """Raised when a requested slot is not free."""


class NotFound(Exception):
    """Raised when a booking cannot be located."""


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------


def normalize_phone(raw):
    """Keep digits only, compare on the last 9.

    Callers say phone numbers in many shapes ("oh six...", "+33 6 12...").
    Speech-to-text makes that worse. We match on the trailing 9 digits so
    +33612345678 and 0612345678 resolve to the same person.
    """
    digits = "".join(ch for ch in str(raw) if ch.isdigit())
    return digits[-9:] if len(digits) >= 9 else digits


def _hhmm_to_min(hhmm):
    hh, mm = hhmm.split(":")
    return int(hh) * 60 + int(mm)


def _min_to_hhmm(total):
    return "%02d:%02d" % (total // 60, total % 60)


def _new_ref():
    return "NW-" + "".join(random.choice(string.digits) for _ in range(5))


def _now_iso():
    return datetime.now().replace(microsecond=0).isoformat(" ")


# --------------------------------------------------------------------------
# database
# --------------------------------------------------------------------------


class CalendarDB(object):
    def __init__(self, path, config):
        self.path = path
        self.config = config
        self.slot_minutes = int(config.get("slot_minutes", 30))
        self.horizon_days = int(config.get("booking_horizon_days", 14))
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        self.seed_slots()

    def close(self):
        self._conn.close()

    # ---------------- slot grid ----------------

    def seed_slots(self, today=None):
        """Generate the slot grid from opening hours for the booking horizon.

        Idempotent: UNIQUE(slot_date, slot_time) + INSERT OR IGNORE.
        """
        today = today or date.today()
        hours = self.config.get("opening_hours", {})
        rows = []
        for offset in range(self.horizon_days):
            day = today + timedelta(days=offset)
            window = hours.get(WEEKDAYS[day.weekday()])
            if not window:
                continue  # closed
            start, end = _hhmm_to_min(window[0]), _hhmm_to_min(window[1])
            t = start
            while t + self.slot_minutes <= end:
                rows.append((day.isoformat(), _min_to_hhmm(t)))
                t += self.slot_minutes
        with self._conn:
            self._conn.executemany(
                "INSERT OR IGNORE INTO slots (slot_date, slot_time) VALUES (?, ?)",
                rows,
            )
        return len(rows)

    def _slots_for(self, slot_date, start_time, duration_min):
        """Return the consecutive slot rows a booking of this length needs.

        Returns None if the grid does not contain a contiguous run
        (e.g. the service would run past closing time).
        """
        needed = int((duration_min + self.slot_minutes - 1) // self.slot_minutes)
        start = _hhmm_to_min(start_time)
        wanted = [_min_to_hhmm(start + i * self.slot_minutes) for i in range(needed)]
        found = []
        for t in wanted:
            row = self._conn.execute(
                "SELECT id, slot_date, slot_time FROM slots"
                " WHERE slot_date = ? AND slot_time = ?",
                (slot_date, t),
            ).fetchone()
            if row is None:
                return None
            found.append(row)
        return found

    def _taken_slot_ids(self, slot_date):
        rows = self._conn.execute(
            "SELECT bs.slot_id FROM booking_slots bs"
            " JOIN slots s ON s.id = bs.slot_id"
            " WHERE s.slot_date = ?",
            (slot_date,),
        ).fetchall()
        return set(r["slot_id"] for r in rows)

    def open_start_times(self, slot_date, duration_min, now=None):
        """Start times on slot_date where duration_min fits with nothing booked."""
        now = now or datetime.now()
        taken = self._taken_slot_ids(slot_date)
        grid = self._conn.execute(
            "SELECT id, slot_time FROM slots WHERE slot_date = ? ORDER BY slot_time",
            (slot_date,),
        ).fetchall()
        out = []
        for row in grid:
            run = self._slots_for(slot_date, row["slot_time"], duration_min)
            if run is None:
                continue
            if any(s["id"] in taken for s in run):
                continue
            starts_at = datetime.strptime(
                slot_date + " " + row["slot_time"], "%Y-%m-%d %H:%M"
            )
            if starts_at <= now:
                continue  # never offer a slot in the past
            out.append(row["slot_time"])
        return out

    def is_open_day(self, slot_date):
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM slots WHERE slot_date = ?", (slot_date,)
        ).fetchone()
        return row["n"] > 0

    # ---------------- bookings ----------------

    def create_booking(self, name, phone, service, slot_date, slot_time):
        run = self._slots_for(slot_date, slot_time, service["duration_min"])
        if run is None:
            raise SlotConflict(
                "%s at %s is not on the schedule for %s (closed, or the service "
                "would run past closing time)."
                % (service["name"], slot_time, slot_date)
            )
        ref = _new_ref()
        now = _now_iso()
        try:
            with self._conn:
                cur = self._conn.execute(
                    "INSERT INTO bookings (ref, name, phone, phone_key, service_id,"
                    " service_name, slot_date, slot_time, duration_min, status,"
                    " created_at, updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?, 'booked', ?, ?)",
                    (
                        ref,
                        name,
                        phone,
                        normalize_phone(phone),
                        service["id"],
                        service["name"],
                        slot_date,
                        slot_time,
                        service["duration_min"],
                        now,
                        now,
                    ),
                )
                booking_id = cur.lastrowid
                # The PRIMARY KEY on slot_id is what refuses the double-book.
                self._conn.executemany(
                    "INSERT INTO booking_slots (slot_id, booking_id) VALUES (?, ?)",
                    [(s["id"], booking_id) for s in run],
                )
        except sqlite3.IntegrityError:
            raise SlotConflict(
                "%s on %s is already taken." % (slot_time, slot_date)
            )
        return self.get_booking(ref)

    def get_booking(self, ref):
        row = self._conn.execute(
            "SELECT * FROM bookings WHERE ref = ?", (ref,)
        ).fetchone()
        if row is None:
            raise NotFound("No booking with reference %s." % ref)
        return dict(row)

    def find_bookings(self, phone=None, name=None, status="booked"):
        sql = "SELECT * FROM bookings WHERE status = ?"
        args = [status]
        if phone:
            sql += " AND phone_key = ?"
            args.append(normalize_phone(phone))
        if name:
            sql += " AND LOWER(name) LIKE ?"
            args.append("%" + name.strip().lower() + "%")
        sql += " ORDER BY slot_date, slot_time"
        return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def reschedule(self, ref, new_date, new_time):
        booking = self.get_booking(ref)
        if booking["status"] != "booked":
            raise NotFound("Booking %s is %s, nothing to reschedule." % (ref, booking["status"]))
        service = {
            "id": booking["service_id"],
            "name": booking["service_name"],
            "duration_min": booking["duration_min"],
        }
        run = self._slots_for(new_date, new_time, service["duration_min"])
        if run is None:
            raise SlotConflict(
                "%s at %s is not on the schedule for %s."
                % (service["name"], new_time, new_date)
            )
        try:
            with self._conn:
                # Free the old slots first, then claim the new ones. If the new
                # ones are taken, the IntegrityError rolls the whole thing back
                # and the original booking survives untouched.
                self._conn.execute(
                    "DELETE FROM booking_slots WHERE booking_id = ?", (booking["id"],)
                )
                self._conn.executemany(
                    "INSERT INTO booking_slots (slot_id, booking_id) VALUES (?, ?)",
                    [(s["id"], booking["id"]) for s in run],
                )
                self._conn.execute(
                    "UPDATE bookings SET slot_date = ?, slot_time = ?, updated_at = ?"
                    " WHERE id = ?",
                    (new_date, new_time, _now_iso(), booking["id"]),
                )
        except sqlite3.IntegrityError:
            raise SlotConflict("%s on %s is already taken." % (new_time, new_date))
        return self.get_booking(ref)

    def cancel(self, ref):
        booking = self.get_booking(ref)
        if booking["status"] == "cancelled":
            return booking
        with self._conn:
            self._conn.execute(
                "DELETE FROM booking_slots WHERE booking_id = ?", (booking["id"],)
            )
            self._conn.execute(
                "UPDATE bookings SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (_now_iso(), booking["id"]),
            )
        return self.get_booking(ref)

    # ---------------- messages ----------------

    def save_message(self, name, phone, reason):
        with self._conn:
            cur = self._conn.execute(
                "INSERT INTO messages (name, phone, reason, created_at)"
                " VALUES (?,?,?,?)",
                (name, phone, reason, _now_iso()),
            )
        row = self._conn.execute(
            "SELECT * FROM messages WHERE id = ?", (cur.lastrowid,)
        ).fetchone()
        return dict(row)

    def list_messages(self):
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM messages ORDER BY id DESC"
            ).fetchall()
        ]


def open_db(config, path=None):
    path = path or os.path.join(os.path.dirname(os.path.abspath(__file__)), "clinic.db")
    return CalendarDB(path, config)
