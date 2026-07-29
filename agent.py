"""The agent: a tool-calling loop over Gemini's OpenAI-compatible endpoint.

Two paths, and the UI always says which one is running:

  llm      -- GEMINI_API_KEY is set. The model reads the caller's words and
              decides which tool to call. This is the real thing.
  scripted -- No key. A deterministic command parser calls the same tools.
              No model is involved and nothing pretends one is. The point is
              that the booking backend stays fully demonstrable without a key.

Python 3.9, stdlib only.
"""

import datetime
import json
import os
import urllib.error
import urllib.request

import tools
from calendar_db import WEEKDAYS

API_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
MODEL = "gemini-2.5-flash"
MAX_TOOL_ROUNDS = 6
TIMEOUT = 45


def has_key():
    return bool(os.environ.get("GEMINI_API_KEY", "").strip())


# --------------------------------------------------------------------------
# prompt
# --------------------------------------------------------------------------


def system_prompt(config):
    today = datetime.date.today()
    lines = []
    lines.append(
        "You are %s, the receptionist for %s. You are on a phone call. "
        "Speak the way a receptionist speaks: short sentences, one question at "
        "a time, no lists, no markdown, no emoji. Your words are read aloud."
        % (config.get("agent_name", "the receptionist"), config["name"])
    )
    lines.append("")
    lines.append("TODAY IS %s (%s). Timezone: %s. Resolve 'tomorrow', 'next "
                 "Tuesday' etc. against today's date yourself and pass tools an "
                 "exact YYYY-MM-DD date."
                 % (today.isoformat(), WEEKDAYS[today.weekday()],
                    config.get("timezone", "local")))
    lines.append("")
    lines.append("BUSINESS FACTS -- these are the only facts you have. If asked "
                 "something not listed here, say you don't know and offer to take "
                 "a message. Never invent a price, a policy or an address.")
    lines.append("Address: %s" % config.get("address", "n/a"))
    lines.append("Phone: %s" % config.get("phone", "n/a"))
    lines.append("Opening hours:")
    for day in WEEKDAYS:
        window = config.get("opening_hours", {}).get(day)
        lines.append("  %-9s %s" % (day, "closed" if not window
                                    else "%s-%s" % (window[0], window[1])))
    lines.append("Services:")
    for s in config["services"]:
        lines.append("  %s (id: %s) -- %d min, %s. %s"
                     % (s["name"], s["id"], s["duration_min"], s["price"],
                        s.get("description", "")))
    if config.get("faq"):
        lines.append("Other facts:")
        for item in config["faq"]:
            lines.append("  Q: %s A: %s" % (item["q"], item["a"]))
    lines.append("")
    lines.append("RULES")
    lines.append("1. Never state a free time you did not get from "
                 "check_availability. Offer at most three times.")
    lines.append("2. Before book_appointment, read back name, phone, service, "
                 "date and time in one sentence and wait for a yes. Never write "
                 "to the calendar on an unconfirmed detail.")
    lines.append("3. Names and phone numbers come from speech and are often "
                 "misheard. Spell the name back and repeat the phone number in "
                 "digits before booking. If the caller corrects you, use the "
                 "correction.")
    lines.append("4. To reschedule or cancel, call find_booking first to get the "
                 "reference. Confirm which booking before changing it.")
    lines.append("5. If a tool returns ok:false, tell the caller plainly and "
                 "offer what the tool did return. Do not retry silently.")
    lines.append("6. %s" % config.get("escalation_note", "Take a message if unsure."))
    lines.append("7. %s" % config.get("language_note", ""))
    return "\n".join(lines)


def greeting(config):
    return "%s, %s speaking. How can I help you?" % (
        config["name"],
        config.get("agent_name", "reception"),
    )


# --------------------------------------------------------------------------
# LLM path
# --------------------------------------------------------------------------


class AgentError(Exception):
    pass


def _call_model(messages, api_key):
    payload = {
        "model": MODEL,
        "messages": messages,
        "tools": tools.SCHEMAS,
        "tool_choice": "auto",
        "temperature": 0.2,
    }
    req = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer %s" % api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:400]
        raise AgentError("Model API returned %s: %s" % (exc.code, body))
    except urllib.error.URLError as exc:
        raise AgentError("Could not reach the model API: %s" % exc.reason)


def run_turn(db, config, messages, api_key):
    """One caller turn. Loops until the model stops asking for tools.

    `messages` is the full OpenAI-shape history and is mutated in place.
    Returns (reply_text, trace) where trace is the list of tool calls made.
    """
    trace = []
    for _ in range(MAX_TOOL_ROUNDS):
        data = _call_model(messages, api_key)
        choices = data.get("choices") or []
        if not choices:
            raise AgentError("Model returned no choices: %s" % json.dumps(data)[:300])
        msg = choices[0].get("message") or {}
        calls = msg.get("tool_calls") or []

        # Echo the assistant turn back into history exactly as received.
        messages.append(
            {
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": calls,
            }
            if calls
            else {"role": "assistant", "content": msg.get("content") or ""}
        )

        if not calls:
            return (msg.get("content") or "").strip(), trace

        for call in calls:
            fn = call.get("function") or {}
            name = fn.get("name") or ""
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = {}
            result = tools.dispatch(db, config, name, args)
            trace.append({"tool": name, "arguments": args, "result": result})
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id"),
                    "content": json.dumps(result),
                }
            )

    return (
        "Sorry, I'm having trouble with that. Let me take a message and have "
        "someone call you back.",
        trace,
    )


# --------------------------------------------------------------------------
# scripted path (no key) -- deterministic, no model
# --------------------------------------------------------------------------

SCRIPTED_HELP = (
    "Scripted mode: no GEMINI_API_KEY is set, so no model is running and "
    "nothing here is generated. These commands call the same tools the model "
    "would call:\n"
    "  hours\n"
    "  services\n"
    "  availability <YYYY-MM-DD> <service-id>\n"
    "  book <name> | <phone> | <service-id> | <YYYY-MM-DD> | <HH:MM>\n"
    "  find <phone>\n"
    "  reschedule <REF> <YYYY-MM-DD> <HH:MM>\n"
    "  cancel <REF>\n"
    "  message <name> | <phone> | <reason>"
)


def scripted_turn(db, config, text):
    """Deterministic command parser. Returns (reply, trace)."""
    raw = (text or "").strip()
    if not raw:
        return SCRIPTED_HELP, []
    parts = raw.split()
    cmd = parts[0].lower()
    rest = raw[len(parts[0]):].strip()
    fields = [f.strip() for f in rest.split("|")]

    def run(name, args):
        result = tools.dispatch(db, config, name, args)
        return [{"tool": name, "arguments": args, "result": result}]

    if cmd in ("help", "?"):
        return SCRIPTED_HELP, []

    if cmd == "hours":
        out = ["Opening hours (from business.json, not from a model):"]
        for day in WEEKDAYS:
            w = config.get("opening_hours", {}).get(day)
            out.append("  %-9s %s" % (day, "closed" if not w else "%s-%s" % (w[0], w[1])))
        out.append("Address: %s" % config.get("address", "n/a"))
        return "\n".join(out), []

    if cmd == "services":
        out = ["Services (from business.json, not from a model):"]
        for s in config["services"]:
            out.append("  %-9s %s -- %d min, %s"
                       % (s["id"], s["name"], s["duration_min"], s["price"]))
        return "\n".join(out), []

    if cmd == "availability":
        if len(parts) < 3:
            return "Usage: availability <YYYY-MM-DD> <service-id>", []
        trace = run("check_availability", {"date": parts[1], "service": parts[2]})
        return _format(trace), trace

    if cmd == "book":
        if len(fields) != 5:
            return "Usage: book <name> | <phone> | <service-id> | <YYYY-MM-DD> | <HH:MM>", []
        trace = run("book_appointment", {
            "name": fields[0], "phone": fields[1], "service": fields[2],
            "date": fields[3], "time": fields[4],
        })
        return _format(trace), trace

    if cmd == "find":
        if len(parts) < 2:
            return "Usage: find <phone>", []
        trace = run("find_booking", {"phone": parts[1]})
        return _format(trace), trace

    if cmd == "reschedule":
        if len(parts) < 4:
            return "Usage: reschedule <REF> <YYYY-MM-DD> <HH:MM>", []
        trace = run("reschedule_appointment", {
            "reference": parts[1], "new_date": parts[2], "new_time": parts[3],
        })
        return _format(trace), trace

    if cmd == "cancel":
        if len(parts) < 2:
            return "Usage: cancel <REF>", []
        trace = run("cancel_appointment", {"reference": parts[1]})
        return _format(trace), trace

    if cmd == "message":
        if len(fields) != 3:
            return "Usage: message <name> | <phone> | <reason>", []
        trace = run("take_message", {
            "name": fields[0], "phone": fields[1], "reason": fields[2],
        })
        return _format(trace), trace

    return ("Not a command. No model is running to interpret free speech.\n\n"
            + SCRIPTED_HELP), []


def _format(trace):
    """Raw tool output. Deliberately not prose -- no model wrote this."""
    result = trace[-1]["result"]
    return "%s ->\n%s" % (trace[-1]["tool"], json.dumps(result, indent=2))
