#!/usr/bin/env python3
"""Prove the booking backend works:  python3 selftest.py

Runs against a throwaway database. No API key needed, no network. Two parts:

  1. the calendar and tools: book, refuse a double-book, reschedule,
     roll back a failed reschedule, cancel, take a message.
  2. the tool-calling loop, with the HTTP transport replaced by a canned
     OpenAI-shape response. This checks OUR loop -- message threading,
     tool_call_id echo, dispatch -- not the model. A real model reply
     requires GEMINI_API_KEY and a live call.
"""

import datetime
import json
import os
import tempfile

import agent
import calendar_db
import tools

PASS, FAIL = [], []


def check(label, condition, detail=""):
    (PASS if condition else FAIL).append(label)
    print("  %s  %s%s" % ("ok  " if condition else "FAIL", label,
                          "" if not detail else "  -- %s" % detail))


def next_weekday():
    d = datetime.date.today()
    while True:
        d += datetime.timedelta(days=1)
        if d.weekday() < 5:
            return d.isoformat()


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    config = json.load(open(os.path.join(here, "business.json")))
    tmp = tempfile.mkdtemp()
    db = calendar_db.open_db(config, os.path.join(tmp, "selftest.db"))
    day = next_weekday()

    print("\n1. calendar + tools   (throwaway db, test day %s)" % day)

    r = tools.dispatch(db, config, "check_availability", {"date": day, "service": "physio"})
    check("availability returns real slots", r["ok"] and len(r["available_times"]) > 0)
    first = r["available_times"][0]

    r = tools.dispatch(db, config, "book_appointment", {
        "name": "Marie Dubois", "phone": "06 12 34 56 78",
        "service": "physio", "date": day, "time": first})
    check("book writes a booking", r["ok"])
    ref = r["booking"]["reference"]

    r = tools.dispatch(db, config, "book_appointment", {
        "name": "Someone Else", "phone": "0698765432",
        "service": "physio", "date": day, "time": first})
    check("same slot is refused", (not r["ok"]) and r["error"] == "slot_unavailable")

    half = "%02d:%02d" % divmod(int(first[:2]) * 60 + int(first[3:]) + 30, 60)
    r = tools.dispatch(db, config, "book_appointment", {
        "name": "Overlap", "phone": "0611112222",
        "service": "consult", "date": day, "time": half})
    check("overlapping the 60-min service is refused", not r["ok"])

    r = tools.dispatch(db, config, "find_booking", {"phone": "+33 6 12 34 56 78"})
    check("phone in another format still finds it", r["ok"] and r["count"] == 1,
          "normalised on the last 9 digits")

    free = tools.dispatch(db, config, "check_availability",
                          {"date": day, "service": "physio"})["available_times"][0]
    r = tools.dispatch(db, config, "reschedule_appointment", {
        "reference": ref, "new_date": day, "new_time": free})
    check("reschedule moves the booking", r["ok"] and r["booking"]["time"] == free)

    blocker = tools.dispatch(db, config, "check_availability",
                             {"date": day, "service": "consult"})["available_times"][0]
    tools.dispatch(db, config, "book_appointment", {
        "name": "Blocker", "phone": "0600000000",
        "service": "consult", "date": day, "time": blocker})
    r = tools.dispatch(db, config, "reschedule_appointment", {
        "reference": ref, "new_date": day, "new_time": blocker})
    check("reschedule into a taken slot is refused", not r["ok"])
    kept = tools.dispatch(db, config, "find_booking", {"phone": "0612345678"})["bookings"][0]
    check("failed reschedule leaves the original intact", kept["time"] == free,
          "transaction rolled back")

    r = tools.dispatch(db, config, "cancel_appointment", {"reference": ref})
    check("cancel marks it cancelled", r["ok"] and r["booking"]["status"] == "cancelled")
    back = tools.dispatch(db, config, "check_availability",
                          {"date": day, "service": "physio"})["available_times"]
    check("cancelled slot returns to availability", free in back)

    r = tools.dispatch(db, config, "take_message", {
        "name": "Jean Petit", "phone": "0655554444", "reason": "Billing complaint"})
    check("take_message saves an escalation", r["ok"] and len(db.list_messages()) == 1)

    r = tools.dispatch(db, config, "book_appointment", {
        "name": "Bad Phone", "phone": "123", "service": "consult",
        "date": day, "time": "11:00"})
    check("too-short phone is rejected, not booked", not r["ok"])

    r = tools.dispatch(db, config, "check_availability",
                       {"date": day, "service": "haircut"})
    check("unknown service is rejected, not guessed", not r["ok"])

    sunday = datetime.date.fromisoformat(day)
    sunday += datetime.timedelta(days=(6 - sunday.weekday()) % 7)
    r = tools.dispatch(db, config, "check_availability",
                       {"date": sunday.isoformat(), "service": "consult"})
    check("closed day reports closed", r["ok"] and r["open"] is False)

    # ---------------------------------------------------------------
    print("\n2. tool-calling loop   (canned transport -- checks our loop, not the model)")

    calls = []

    canned = [
        {"choices": [{"message": {"content": "", "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "check_availability",
                         "arguments": json.dumps({"date": day, "service": "consult"})}}]}}]},
        {"choices": [{"message": {"content": "I have 9 o'clock free. Shall I book it?"}}]},
    ]

    def fake_call(messages, api_key):
        calls.append([m.copy() for m in messages])
        return canned[len(calls) - 1]

    real = agent._call_model
    agent._call_model = fake_call
    try:
        history = [{"role": "system", "content": agent.system_prompt(config)}]
        history.append({"role": "user", "content": "any room tomorrow morning?"})
        reply, trace = agent.run_turn(db, config, history, "fake-key")
    finally:
        agent._call_model = real

    check("loop dispatches the tool the model asked for",
          len(trace) == 1 and trace[0]["tool"] == "check_availability")
    check("tool result is threaded back as role=tool",
          any(m.get("role") == "tool" for m in history))
    check("tool_call_id is echoed back",
          any(m.get("tool_call_id") == "call_1" for m in history))
    check("loop returns the model's final text", reply.startswith("I have 9"))
    check("loop stops once the model stops calling tools", len(calls) == 2)

    prompt = agent.system_prompt(config)
    check("system prompt carries the business facts",
          config["address"] in prompt and "Physiotherapy session" in prompt)
    check("system prompt pins today's date",
          datetime.date.today().isoformat() in prompt)

    print("\n%d passed, %d failed\n" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
