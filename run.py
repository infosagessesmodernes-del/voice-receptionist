#!/usr/bin/env python3
"""Start the demo:  python3 run.py

Stdlib only, Python 3.9. No pip install, no build step.
Open the URL it prints. If GEMINI_API_KEY is set the model runs; if not, the
page says so and the booking tools stay demonstrable in scripted mode.
"""

import argparse
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import agent
import calendar_db

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "business.json")
INDEX_PATH = os.path.join(HERE, "static", "index.html")

_lock = threading.Lock()
_sessions = {}


def load_config(path=CONFIG_PATH):
    with open(path, "r") as fh:
        return json.load(fh)


class Handler(BaseHTTPRequestHandler):
    server_version = "voice-receptionist"
    config = None
    db = None

    def log_message(self, fmt, *args):
        sys.stderr.write("  %s\n" % (fmt % args))

    # ---------------- plumbing ----------------

    def _send(self, code, body, ctype="application/json"):
        raw = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), "application/json")

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}

    # ---------------- routes ----------------

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            try:
                with open(INDEX_PATH, "rb") as fh:
                    return self._send(200, fh.read(), "text/html; charset=utf-8")
            except IOError:
                return self._send(404, b"index.html missing", "text/plain")
        if path == "/api/state":
            return self._json(200, self._state())
        if path == "/api/bookings":
            rows = self.db.find_bookings() + self.db.find_bookings(status="cancelled")
            rows.sort(key=lambda r: (r["slot_date"], r["slot_time"]))
            return self._json(200, {
                "bookings": rows,
                "messages": self.db.list_messages(),
            })
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/chat":
            return self._chat()
        if path == "/api/reset":
            body = self._body()
            with _lock:
                _sessions.pop(body.get("session") or "default", None)
            return self._json(200, {"ok": True})
        return self._json(404, {"error": "not found"})

    # ---------------- handlers ----------------

    def _state(self):
        return {
            "business": {
                "name": self.config["name"],
                "fictional": self.config.get("fictional", True),
                "address": self.config.get("address"),
                "timezone": self.config.get("timezone"),
                "speech_lang": self.config.get("speech_lang", "en-US"),
                "agent_name": self.config.get("agent_name"),
                "services": self.config["services"],
            },
            "mode": "llm" if agent.has_key() else "scripted",
            "model": agent.MODEL if agent.has_key() else None,
            "greeting": agent.greeting(self.config),
            "scripted_help": agent.SCRIPTED_HELP,
        }

    def _chat(self):
        body = self._body()
        text = (body.get("message") or "").strip()
        session = body.get("session") or "default"
        if not text:
            return self._json(400, {"error": "empty message"})

        if not agent.has_key():
            reply, trace = agent.scripted_turn(self.db, self.config, text)
            return self._json(200, {"mode": "scripted", "reply": reply, "trace": trace})

        with _lock:
            history = _sessions.setdefault(
                session,
                [{"role": "system", "content": agent.system_prompt(self.config)}],
            )
        try:
            reply, trace = agent.run_turn(self.db, self.config, history, os.environ["GEMINI_API_KEY"])
        except agent.AgentError as exc:
            # Never fabricate a reply when the model call fails.
            return self._json(502, {"mode": "llm", "error": str(exc)})
        return self._json(200, {"mode": "llm", "reply": reply, "trace": trace})


def main():
    parser = argparse.ArgumentParser(description="AI voice receptionist demo")
    parser.add_argument("--port", type=int, default=8123)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--db", default=os.path.join(HERE, "clinic.db"))
    parser.add_argument("--reset-db", action="store_true",
                        help="delete the database before starting")
    args = parser.parse_args()

    if args.reset_db and os.path.exists(args.db):
        os.remove(args.db)

    config = load_config()
    db = calendar_db.open_db(config, args.db)

    Handler.config = config
    Handler.db = db

    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    keyed = agent.has_key()
    print("")
    print("  %s -- voice receptionist demo" % config["name"])
    print("  (fictional sample business; edit business.json to re-skin it)")
    print("")
    print("  mode:  %s" % ("LLM  -- %s via Gemini, tool-calling live" % agent.MODEL
                           if keyed else
                           "SCRIPTED -- no GEMINI_API_KEY set, no model running"))
    if not keyed:
        print("         the booking tools still work; type 'help' in the page")
        print("         export GEMINI_API_KEY=... and restart for the model path")
    print("  db:    %s" % args.db)
    print("")
    print("  ->  http://%s:%d" % (args.host, args.port))
    print("")
    print("  Ctrl-C to stop.")
    sys.stdout.flush()  # so the URL shows even when output is piped
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n  stopped.")
    finally:
        httpd.server_close()
        db.close()


if __name__ == "__main__":
    main()
