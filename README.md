# AI voice receptionist — tool-calling booking agent

A working voice receptionist for a small clinic or salon. You talk to it in the
browser; it answers questions about the business, checks a real calendar, and
books, reschedules or cancels appointments by calling real functions against a
real SQLite database.

Stdlib Python only. No `pip install`, no build step, no account needed to run it.

## What is real here, and what is not

Read this first — it is the whole point of the repo.

| Layer | In this demo | In production |
|---|---|---|
| Voice in / out | **Browser Web Speech API** — mic + speech synthesis, free, no account | **Vapi or Retell + Twilio** — real phone number, real PSTN call |
| Agent (prompt, tool-calling loop) | **Identical** | **Identical** |
| Tools (availability, book, reschedule, cancel, message) | **Identical** | **Identical** |
| Calendar | SQLite, real slots, real conflict detection | Google Calendar / Square / the client's system |

**There is no telephony in this repo and it has never handled a phone call.**
Nothing here dials a number. Building the demo on the browser's speech API keeps
it free and instantly demoable on a screen share, and — more importantly — it
forces the telephony boundary to be an explicit seam rather than an assumption.
Swapping Web Speech for Vapi or Retell replaces the top box in the diagram
below. Everything under the dotted line is untouched.

## Architecture

```mermaid
graph TD
    subgraph swap["🔀 SWAPPABLE VOICE LAYER — the only part that changes for production"]
        direction LR
        subgraph demo["THIS REPO (demo)"]
            MIC["🎙️ Browser mic<br/>SpeechRecognition"]
            TTS["🔊 Browser voice<br/>SpeechSynthesis"]
        end
        subgraph prod["PRODUCTION (not in this repo)"]
            PHONE["☎️ Caller on a real phone"]
            TW["Twilio number"]
            VAPI["Vapi / Retell<br/>STT · turn-taking · barge-in · TTS"]
            PHONE --- TW --- VAPI
        end
    end

    HTTP["POST /api/chat<br/>text in, text out"]

    subgraph core["UNCHANGED CORE — same code both ways"]
        AGENT["agent.py<br/>tool-calling loop<br/>gemini-2.5-flash via<br/>OpenAI-compatible endpoint"]
        TOOLS["tools.py<br/>check_availability · book_appointment<br/>find_booking · reschedule · cancel<br/>take_message"]
        DB["calendar_db.py<br/>SQLite: slot grid, bookings<br/>conflict enforced by the DB"]
        CFG["business.json<br/>hours · services · prices · FAQ"]
        AGENT -->|"model asks for a function"| TOOLS
        TOOLS --> DB
        CFG -->|"facts injected into<br/>the system prompt"| AGENT
    end

    MIC --> HTTP
    HTTP --> TTS
    VAPI -.->|"webhook — the drop-in replacement"| HTTP
    HTTP --> AGENT
    AGENT -->|"spoken reply"| HTTP

    classDef demoStyle fill:#1d3a4d,stroke:#7aa2c4,color:#e8f1f8
    classDef prodStyle fill:#3d2e14,stroke:#c9a227,color:#f5ead0,stroke-dasharray: 5 3
    classDef coreStyle fill:#1c3a26,stroke:#6fa06f,color:#e4f2e4
    class MIC,TTS demoStyle
    class PHONE,TW,VAPI prodStyle
    class AGENT,TOOLS,DB,CFG,HTTP coreStyle
```

The dashed box is not built here. The line into `/api/chat` is where it would
attach: Vapi and Retell both call a webhook with the caller's transcribed text
and speak back whatever text you return, which is exactly the contract
`/api/chat` already implements.

## Run it in 60 seconds

```bash
export GEMINI_API_KEY=...        # optional — see below
python3 run.py                   # Python 3.9+, stdlib only
# -> http://127.0.0.1:8123
```

Open the URL in **Chrome** (Web Speech recognition is a Chrome/Edge feature),
click **Speak**, and say:

> "Hi, do you have anything for a physio session tomorrow morning?"

Then let it take you through booking. Watch the right-hand panel: it shows the
functions the model actually called and the live contents of the SQLite
calendar, updating as you talk.

Prove the backend without saying a word:

```bash
python3 selftest.py    # 21 checks: books, refuses double-books, rolls back, cancels
```

### Without an API key

The app still runs. It says so, in a banner, and drops into **scripted mode**: a
deterministic command parser (`help`, `availability`, `book`, `find`,
`reschedule`, `cancel`, `message`) that calls the exact same tools and prints
their raw JSON. No model runs, and no output is dressed up to look like one.
The booking engine stays fully demonstrable; the conversation does not get
faked.

### Re-skinning it for another business

Edit **`business.json`** — name, address, hours, services, durations, prices,
FAQ, speech language. That is the entire job; no code changes. The hours drive
the slot grid, the services drive their own durations, and the facts are
injected into the system prompt. Restart, and it is a different business.

## How it works

1. The browser turns speech into text and POSTs it to `/api/chat`.
2. `agent.py` sends the conversation to `gemini-2.5-flash` through Google's
   OpenAI-compatible endpoint, along with six function declarations.
3. If the model returns `tool_calls`, the loop runs the real Python function,
   appends the result as a `role: "tool"` message, and calls the model again.
   It repeats until the model answers in words (capped at 6 rounds).
4. The reply text goes back to the browser, which speaks it.

**The model never touches the database directly and never invents an
appointment.** It can only ask for one of six functions; those functions
validate and either commit or refuse. When a slot is taken, the refusal comes
from SQLite, not from the prompt.

## Design decisions & tradeoffs

**Tool-calling, not intent matching.** Keyword routing ("if 'book' in text")
collapses the moment someone says "actually make it Thursday instead, and put it
under my wife's name." Function-calling lets the model handle the mess of real
speech while the functions stay strict about what may be written. The tradeoff
is latency and cost per turn, and a model that occasionally calls the wrong
function — which is why every tool validates its own arguments and returns
`ok: false` with a reason rather than throwing. Errors go back to the model as
data so it can recover in conversation instead of dying.

**Confirm before write.** The agent is instructed to read back name, phone,
service, date and time before calling `book_appointment`. Reads are cheap and
reversible; writes are neither. A wrong booking costs a no-show and a phone
call. The tradeoff is one extra turn on every booking.

**Misheard names and phone numbers.** This is the hardest part of voice, and it
is only partly solved here. Phone numbers are normalised to their last 9 digits,
so `+33 6 12 34 56 78`, `0612345678` and `06 12 34 56 78` all resolve to the
same caller. Numbers under 9 digits are refused outright with a message telling
the agent to read it back rather than booking something unreachable. Names are
stored as heard and matched case-insensitively on substrings; the prompt tells
the agent to spell them back. Production would add DTMF fallback ("type your
number on the keypad"), which is what serious systems use because speech
recognition on digit strings is unreliable.

**Conflicts are the database's job.** `booking_slots.slot_id` is a PRIMARY KEY,
so a double-book is refused by SQLite itself, inside a transaction — not by an
application-level check that two simultaneous callers could race past. A
60-minute service claims two consecutive 30-minute slots, so a 30-minute
appointment cannot be slipped inside one. A failed reschedule rolls back and
leaves the original booking intact; `selftest.py` checks exactly that.

**Latency and barge-in.** Not a concern in this demo and very much one on a real
call. A caller tolerates roughly 1 second of silence before repeating
themselves. The tool-calling loop costs at least two model round trips on any
turn that touches the calendar, so a production build streams the first words
while the tools run, keeps the prompt short, and lets the platform handle
barge-in (Vapi and Retell do this; the browser does not, which is why the demo
cancels speech synthesis when you press Speak).

**Timezone.** The business timezone lives in `business.json` and today's date is
pinned into the system prompt, because models are unreliable at "tomorrow"
without it. Slots are stored as naive local date/time strings in the business's
own timezone — correct for a single-location business, and wrong the moment you
have two locations or a caller in another country. That is a deliberate
simplification, not an oversight.

## Limitations & what production adds

Honest list of what this does not do.

- **No telephony.** No phone number, no PSTN, no calls. Production: Vapi or
  Retell for the voice pipeline, Twilio for the number. The webhook they post to
  is `/api/chat`, which already exists.
- **Web Speech API only.** Chrome and Edge. Firefox and Safari have no
  `SpeechRecognition` — the page detects this, disables the mic and tells you to
  type instead.
- **The mic path has not been tested by an automated test.** The text path is
  covered by `selftest.py` and was exercised end-to-end; a microphone cannot be.
- **SQLite, not a real calendar.** Production swaps `calendar_db.py` for Google
  Calendar, Square, Calendly or the client's booking system. The tool signatures
  in `tools.py` are the seam and would not change.
- **One resource.** The clinic has a single chair/room, so any overlap is a
  conflict. Multi-staff scheduling means a resource dimension on the slot grid.
- **No latency budget.** No streaming, no caching, no first-token optimisation.
- **No call recording, and no consent flow.** A real deployment records calls,
  which in the EU means announcing it at the top of the call, a lawful basis
  under GDPR, and a retention policy. In several US states it means two-party
  consent. This is a legal requirement, not a feature.
- **No auth on the endpoints.** It binds to 127.0.0.1 and is a demo, not a
  service. Production needs webhook signature verification.
- **No test of the live model path in CI.** `selftest.py` tests the tool-calling
  loop against a canned response; it does not call Gemini.

## Files

```
run.py            HTTP server, routes, session state          (stdlib http.server)
agent.py          system prompt, tool-calling loop, scripted fallback
tools.py          the six functions + their OpenAI-style declarations
calendar_db.py    SQLite slot grid, bookings, conflict detection
business.json     the sample business — the only file to edit to re-skin
static/index.html the single-page UI: Web Speech, transcript, tool trace, calendar
selftest.py       21 checks, no key and no network needed
```

The sample business, **Northgate Wellness Clinic**, is fictional. The address,
prices and phone number are invented.

## License

MIT — see [LICENSE](LICENSE).
