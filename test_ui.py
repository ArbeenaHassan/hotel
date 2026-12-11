#!/usr/bin/env python3
"""Local web UI and in-memory mock hotel simulator for testing hotel_bot.py.

Usage:
  python test_ui.py
Then open http://127.0.0.1:8765 in your browser.
"""
import http.server
import json
import os
import sys
import traceback
import urllib.parse

import hotel_bot

PORT = int(os.getenv("TEST_UI_PORT", "8765"))


class MockApi:
    """In-memory replacement for hotel_bot.Api for safe local simulation."""

    def __init__(self, sim):
        self.sim = sim
        self.now = sim.now

    def call(self, method, path, body=None):
        self.now = self.sim.now
        return self.sim.handle_api(method, path, body)


class HotelSimulator:
    def __init__(self):
        self.reset()

    def reset(self):
        self.now = 480  # 08:00
        self.rooms = {
            r: {
                "room": r,
                "room_type": hotel_bot.n_type(r),
                "clean": True,
                "cleaner_inside": False,
                "occupied_by": None,
            }
            for r in hotel_bot.ROOMS
        }
        self.bookings = {}
        self.events = []
        self.next_event_id = 1
        self.next_booking_id = 101
        self.next_msg_id = 1
        self.replies_sent = []
        self.api_log = []
        self.active_cleaners = {}  # room -> finish_at
        self.active_repair = None  # (room, finish_at)
        self.use_ai = False
        self.gemini_key = os.getenv("GEMINI_API_KEY", "")
        self.gemini_model = os.getenv("GEMINI_MODEL", hotel_bot.MODEL)

        self.bot = hotel_bot.Hotel()
        self.bot.api = MockApi(self)
        self._seed_demo()

    def _seed_demo(self):
        self.rooms["203"]["clean"] = False
        self.rooms["102"]["occupied_by"] = "B100"
        self.bookings["B100"] = {
            "booking_id": "B100",
            "guest": "Alice Smith",
            "room_type": "single",
            "arrival_time": "07:30",
            "status": "staying",
            "room": "102",
            "step_free": False,
            "comment": "",
        }
        self.add_booking("Bob Jones", "double", "08:30", True, "Uses a wheelchair, needs ground floor")
        self.add_booking("Clara Lee", "single", "08:45", False, "Quiet high floor preferred")

    def emit(self, kind, data):
        ev = {
            "event_id": self.next_event_id,
            "type": kind,
            "occurred_at": hotel_bot.fmt(self.now),
            "data": data,
        }
        self.next_event_id += 1
        self.events.append(ev)
        return ev

    def add_booking(self, guest, room_type, arrival_time, step_free=False, comment=""):
        bid = f"B{self.next_booking_id}"
        self.next_booking_id += 1
        b = {
            "booking_id": bid,
            "guest": guest,
            "room_type": room_type,
            "arrival_time": arrival_time,
            "status": "confirmed",
            "room": None,
            "step_free": bool(step_free),
            "comment": comment,
        }
        self.bookings[bid] = b
        self.emit("booking.created", dict(b))
        return b

    def trigger_arrival(self, bid):
        b = self.bookings.get(bid)
        if not b:
            return None
        b["status"] = "arrived"
        self.emit("guest.arrived", {"booking_id": bid})
        return b

    def trigger_checkin(self, bid):
        b = self.bookings.get(bid)
        if not b or not b.get("room"):
            return None
        r = str(b["room"])
        self.rooms[r]["occupied_by"] = bid
        b["status"] = "staying"
        return b

    def trigger_checkout(self, bid):
        b = self.bookings.get(bid)
        if not b:
            return None
        r = b.get("room")
        if not r:
            for rn, rs in self.rooms.items():
                if rs.get("occupied_by") in (bid, b.get("guest")):
                    r = rn
                    break
        b["status"] = "checked_out"
        if r and r in self.rooms:
            self.rooms[r]["occupied_by"] = None
            self.rooms[r]["clean"] = False
        self.emit("guest.checked_out", {"booking_id": bid, "room": r})
        return b

    def send_guest_message(self, bid, text):
        mid = f"M{self.next_msg_id}"
        self.next_msg_id += 1
        payload = {"message_id": mid, "booking_id": bid or None, "text": text}
        self.emit("message.received", payload)
        return payload

    def send_notice(self, text):
        return self.emit("notice", {"text": text})

    def advance_time(self, delta):
        self.now += delta
        done_clean = [r for r, end in self.active_cleaners.items() if self.now >= end]
        for r in done_clean:
            del self.active_cleaners[r]
            self.rooms[r]["clean"] = True
            self.rooms[r]["cleaner_inside"] = False
            self.emit("cleaning.finished", {"room": r})
        if self.active_repair and self.now >= self.active_repair[1]:
            r = self.active_repair[0]
            self.active_repair = None
            self.emit("repair.finished", {"room": r})

    def step_bot(self):
        prev_key, prev_model = hotel_bot.AI_KEY, hotel_bot.MODEL
        hotel_bot.AI_KEY = self.gemini_key if self.use_ai else None
        hotel_bot.MODEL = self.gemini_model or prev_model
        try:
            self.bot.api.now = self.now
            if self.now - self.bot.report_at >= 30:
                self.bot.load_report()
            self.bot.load_events()
            if self.bot.load_rooms():
                s = self.bot.settings()
                self.bot.answer_messages()
                self.bot.assign_rooms(s)
                self.bot.send_repair(s)
                self.bot.clean_rooms(s)
        finally:
            hotel_bot.AI_KEY, hotel_bot.MODEL = prev_key, prev_model

    def handle_api(self, method, path, body):
        self.api_log.append({"time": hotel_bot.fmt(self.now), "method": method, "path": path, "body": body})
        self.api_log = self.api_log[-80:]

        if method == "GET" and path == "/status":
            return {"status": "running", "hotel_time": hotel_bot.fmt(self.now)}
        if method == "GET" and path == "/rooms":
            return {"hotel_time": hotel_bot.fmt(self.now), "rooms": list(self.rooms.values())}
        if method == "GET" and path == "/bookings":
            return {"hotel_time": hotel_bot.fmt(self.now), "bookings": list(self.bookings.values())}
        if method == "GET" and path.startswith("/events"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(path).query)
            after = int((q.get("after") or ["0"])[0])
            evs = [e for e in self.events if e["event_id"] > after][:50]
            nxt = evs[-1]["event_id"] if evs else after
            return {"hotel_time": hotel_bot.fmt(self.now), "events": evs, "next": nxt}
        if method == "POST" and path == "/assign":
            bid = body.get("booking_id")
            room = str(body.get("room"))
            if bid in self.bookings and room in self.rooms:
                self.bookings[bid]["room"] = room
                if self.bookings[bid]["status"] == "arrived":
                    self.rooms[room]["occupied_by"] = bid
                    self.bookings[bid]["status"] = "staying"
                return {"ok": True, "hotel_time": hotel_bot.fmt(self.now)}
            return None
        if method == "POST" and path == "/clean":
            room = str(body.get("room"))
            if room in self.rooms:
                self.rooms[room]["cleaner_inside"] = True
                self.active_cleaners[room] = self.now + 20
                return {"ok": True, "hotel_time": hotel_bot.fmt(self.now)}
            return None
        if method == "POST" and path == "/repair":
            room = str(body.get("room"))
            if room in self.rooms:
                self.active_repair = (room, self.now + 30)
                return {"ok": True, "hotel_time": hotel_bot.fmt(self.now)}
            return None
        if method == "POST" and path == "/reply":
            self.replies_sent.append({"time": hotel_bot.fmt(self.now), **body})
            return {"ok": True, "hotel_time": hotel_bot.fmt(self.now)}
        return None

    def snapshot(self):
        return {
            "hotel_time": hotel_bot.fmt(self.now),
            "now": self.now,
            "use_ai": self.use_ai,
            "has_env_gemini": bool(os.getenv("GEMINI_API_KEY")),
            "has_env_hotel": bool(os.getenv("HOTEL_KEY")),
            "gemini_model": self.gemini_model,
            "rooms": [self.rooms[r] for r in hotel_bot.ROOMS],
            "bookings": list(self.bookings.values()),
            "plan": {
                "blocked_rooms": sorted(self.bot.plan["blocked_rooms"]),
                "move_guests": self.bot.plan["move_guests"],
                "max_cleaners": self.bot.plan["max_cleaners"],
            },
            "repairs_queued": {k: v for k, v in self.bot.repairs.items()},
            "repairing": self.bot.repairing,
            "active_cleaners": self.active_cleaners,
            "replies_sent": self.replies_sent[-30:],
            "api_log": self.api_log[-30:],
        }


SIM = HotelSimulator()

HTML_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Hotel Bot Test Console</title>
<style>
  :root {
    --bg: #0f172a; --panel: #1e293b; --panel2: #162032; --border: #334155;
    --text: #e2e8f0; --muted: #94a3b8; --accent: #38bdf8; --ok: #22c55e;
    --warn: #f59e0b; --danger: #ef4444; --purple: #a78bfa;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); }
  header { padding: 14px 22px; background: var(--panel); border-bottom: 1px solid var(--border); display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
  header h1 { margin: 0; font-size: 18px; display: flex; align-items: center; gap: 10px; }
  .pill { font-size: 12px; padding: 3px 9px; border-radius: 999px; background: #0ea5e922; color: var(--accent); border: 1px solid #38bdf844; }
  .pill.warn { background: #f59e0b22; color: var(--warn); border-color: #f59e0b44; }
  .pill.ok { background: #22c55e22; color: var(--ok); border-color: #22c55e44; }
  .tabs { display: flex; gap: 8px; padding: 12px 22px 0; border-bottom: 1px solid var(--border); background: var(--panel2); }
  .tab { background: transparent; color: var(--muted); border: 1px solid transparent; border-bottom: none; padding: 9px 15px; border-radius: 8px 8px 0 0; cursor: pointer; font-weight: 600; font-size: 14px; }
  .tab.active { background: var(--bg); color: var(--text); border-color: var(--border); }
  main { padding: 18px 22px; max-width: 1380px; margin: 0 auto; }
  .hidden { display: none; }
  .grid2 { display: grid; grid-template-columns: 1.2fr 1fr; gap: 16px; }
  .grid3 { display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; }
  @media (max-width: 980px) { .grid2, .grid3 { grid-template-columns: 1fr; } }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 14px 16px; margin-bottom: 14px; }
  .card h2 { margin: 0 0 10px; font-size: 15px; color: #f8fafc; display: flex; justify-content: space-between; align-items: center; }
  label { display: block; font-size: 12px; color: var(--muted); margin: 8px 0 4px; }
  input, select, textarea { width: 100%; background: #0f172a; color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; font-size: 13px; font-family: inherit; }
  textarea { min-height: 70px; resize: vertical; }
  button { background: var(--accent); color: #082f49; border: none; border-radius: 6px; padding: 7px 12px; font-weight: 600; font-size: 13px; cursor: pointer; }
  button.sec { background: #334155; color: var(--text); }
  button.ok { background: var(--ok); color: #052e16; }
  button.warn { background: var(--warn); color: #451a03; }
  button.danger { background: var(--danger); color: #fff; }
  button:disabled { opacity: 0.5; cursor: not-allowed; }
  .row { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .rooms-grid { display: grid; grid-template-columns: repeat(5, 1fr); gap: 8px; }
  .room { border: 1px solid var(--border); background: #0f172a; border-radius: 8px; padding: 8px; font-size: 12px; position: relative; }
  .room.dirty { border-color: var(--warn); }
  .room.blocked { border-color: var(--danger); background: #450a0a55; }
  .room.occupied { border-color: var(--accent); background: #0c4a6e44; }
  .room-num { font-weight: 700; font-size: 14px; display: flex; justify-content: space-between; }
  .badge { display: inline-block; font-size: 10px; padding: 1px 6px; border-radius: 4px; margin-top: 4px; margin-right: 3px; background: #334155; }
  .badge.clean { background: #14532d; color: #86efac; }
  .badge.dirty { background: #78350f; color: #fde68a; }
  .badge.blocked { background: #7f1d1d; color: #fecaca; }
  .badge.cleaner { background: #4c1d95; color: #ddd6fe; }
  .badge.repair { background: #9a3412; color: #fed7aa; }
  pre { background: #090e1a; border: 1px solid var(--border); border-radius: 6px; padding: 10px; font-size: 12px; overflow: auto; max-height: 260px; margin: 8px 0 0; white-space: pre-wrap; }
  table { width: 100%; border-collapse: collapse; font-size: 12px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; }
  .preset { font-size: 11px; padding: 3px 8px; background: #1e293b; border: 1px solid var(--border); color: var(--accent); }
</style>
</head>
<body>
<header>
  <h1>Hotel Bot Test Console <span class="pill" id="clock">08:00</span> <span class="pill warn" id="mode-pill">Mode: Rules Only</span></h1>
  <div class="row">
    <span class="pill" id="env-status">Checking env...</span>
  </div>
</header>

<div class="tabs">
  <button class="tab active" onclick="showTab('sim', this)">Hotel Simulator</button>
  <button class="tab" onclick="showTab('nlp', this)">Comment / Message / Notice Tester</button>
  <button class="tab" onclick="showTab('settings', this)">AI Config &amp; Self-Test</button>
</div>

<main>
  <!-- TAB 1: SIMULATOR -->
  <section id="tab-sim">
    <div class="card">
      <div class="row" style="justify-content:space-between">
        <div class="row">
          <button class="ok" onclick="simAction('step')">Step Bot Tick</button>
          <button class="sec" onclick="simAction('advance', {minutes: 10})">+10 min</button>
          <button class="sec" onclick="simAction('advance', {minutes: 30})">+30 min</button>
          <button class="sec" onclick="simAction('step_n', {ticks: 5, minutes: 5})">Run 5 ticks (+25m)</button>
        </div>
        <div class="row">
          <span id="plan-summary" style="font-size:12px;color:var(--muted)"></span>
          <button class="danger" onclick="simAction('reset')">Reset Sim</button>
        </div>
      </div>
    </div>

    <div class="grid2">
      <div>
        <div class="card">
          <h2>Rooms (401–405 down to 101–105)</h2>
          <div id="rooms-grid" class="rooms-grid"></div>
        </div>

        <div class="card">
          <h2>Bookings</h2>
          <table>
            <thead><tr><th>ID</th><th>Guest</th><th>Type</th><th>Due</th><th>Status</th><th>Room</th><th>Actions</th></tr></thead>
            <tbody id="bookings-body"></tbody>
          </table>
        </div>
      </div>

      <div>
        <div class="card">
          <h2>Inject Event</h2>
          <label>Add Booking</label>
          <div class="row">
            <input id="bk-guest" placeholder="Guest name" value="Dana Fox" style="flex:2" />
            <select id="bk-type" style="flex:1">
              <option value="single">single</option>
              <option value="double">double</option>
              <option value="family">family</option>
            </select>
            <input id="bk-due" value="09:00" style="width:75px" />
            <label style="margin:0;display:flex;align-items:center;gap:4px"><input type="checkbox" id="bk-step" style="width:auto" />step-free</label>
          </div>
          <input id="bk-comment" placeholder="Booking comment (e.g. near Alice, cot needed)" style="margin-top:6px" />
          <button style="margin-top:6px" onclick="addBooking()">Create Booking</button>

          <label style="margin-top:14px">Send Guest Message</label>
          <div class="row">
            <select id="msg-bid" style="width:120px"></select>
            <input id="msg-text" placeholder="e.g. The AC in 102 is leaking!" style="flex:1" />
            <button onclick="sendMessage()">Send</button>
          </div>

          <label style="margin-top:14px">Send Operations Notice</label>
          <div class="row">
            <input id="notice-text" placeholder="e.g. Pipe burst on floor 2, move guests. 1 cleaner sick." style="flex:1" />
            <button class="warn" onclick="sendNotice()">Send Notice</button>
          </div>
        </div>

        <div class="card">
          <h2>Bot Replies Sent</h2>
          <pre id="replies-log">No replies yet.</pre>
        </div>

        <div class="card">
          <h2>Recent Mock API Calls</h2>
          <pre id="api-log">No API calls yet.</pre>
        </div>
      </div>
    </div>
  </section>

  <!-- TAB 2: NLP TESTER -->
  <section id="tab-nlp" class="hidden">
    <div class="grid3">
      <div class="card">
        <h2>Booking Comment <button class="preset" onclick="document.getElementById('t-comment').value='My father uses a walking frame and cannot manage stairs'">Sample</button></h2>
        <textarea id="t-comment">My father uses a walking frame and cannot manage stairs</textarea>
        <div class="row" style="margin-top:8px">
          <button onclick="testNlp('comment')">Parse Comment</button>
        </div>
        <pre id="out-comment">Click "Parse Comment" to test.</pre>
      </div>

      <div class="card">
        <h2>Guest Message <button class="preset" onclick="document.getElementById('t-message').value='The socket is sparking and I want my money back'">Sample</button></h2>
        <textarea id="t-message">The socket is sparking and I want my money back</textarea>
        <div class="row" style="margin-top:8px">
          <button onclick="testNlp('message')">Classify &amp; Reply</button>
          <button class="preset" onclick="document.getElementById('t-message').value='My flight is delayed, what is the Wi-Fi password?'">Edge case</button>
        </div>
        <pre id="out-message">Click "Classify &amp; Reply" to test.</pre>
      </div>

      <div class="card">
        <h2>Operations Notice <button class="preset" onclick="document.getElementById('t-notice').value='A pipe burst. Do not use floor 2 today. One cleaner has gone home.'">Sample</button></h2>
        <textarea id="t-notice">A pipe burst. Do not use floor 2 today. One cleaner has gone home.</textarea>
        <div class="row" style="margin-top:8px">
          <button onclick="testNlp('notice')">Parse Notice</button>
        </div>
        <pre id="out-notice">Click "Parse Notice" to test.</pre>
      </div>
    </div>
  </section>

  <!-- TAB 3: SETTINGS & SELF-TEST -->
  <section id="tab-settings" class="hidden">
    <div class="grid2">
      <div class="card">
        <h2>AI &amp; Test Configuration</h2>
        <label><input type="checkbox" id="cfg-use-ai" style="width:auto" /> Enable Gemini AI calls (when unchecked, uses deterministic rules fallback)</label>
        <label>Gemini API Key (optional; overrides GEMINI_API_KEY env var in memory only)</label>
        <input id="cfg-key" type="password" placeholder="Leave blank to use env var or rules fallback" />
        <label>Gemini Model</label>
        <input id="cfg-model" value="gemini-3.5-flash-lite" />
        <div class="row" style="margin-top:12px">
          <button onclick="saveConfig()">Apply Config</button>
          <button class="sec" onclick="runSelfTest()">Run Built-in Test Suite</button>
        </div>
      </div>

      <div class="card">
        <h2>Self-Test Output</h2>
        <pre id="selftest-out">Click "Run Built-in Test Suite" to test comment, message, notice, and AI connectivity.</pre>
      </div>
    </div>
  </section>
</main>

<script>
function showTab(name, btn) {
  document.querySelectorAll('main > section').forEach(s => s.classList.add('hidden'));
  document.getElementById('tab-' + name).classList.remove('hidden');
  document.querySelectorAll('.tab').forEach(b => b.classList.remove('active'));
  btn.classList.add('active');
}

async function api(url, data) {
  const opts = data !== undefined
    ? { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) }
    : {};
  const res = await fetch(url, opts);
  return await res.json();
}

function render(s) {
  document.getElementById('clock').textContent = s.hotel_time;
  const mp = document.getElementById('mode-pill');
  mp.textContent = s.use_ai ? ('Mode: Gemini (' + s.gemini_model + ')') : 'Mode: Rules Only';
  mp.className = 'pill ' + (s.use_ai ? 'ok' : 'warn');
  document.getElementById('env-status').textContent =
    `Env GEMINI_API_KEY: ${s.has_env_gemini ? 'set' : 'unset'} | HOTEL_KEY: ${s.has_env_hotel ? 'set' : 'unset'}`;
  document.getElementById('cfg-use-ai').checked = s.use_ai;
  document.getElementById('cfg-model').value = s.gemini_model;

  const blocked = new Set(s.plan.blocked_rooms || []);
  document.getElementById('plan-summary').textContent =
    `Blocked: ${blocked.size ? [...blocked].join(',') : 'none'} | Move guests: ${s.plan.move_guests} | Max cleaners: ${s.plan.max_cleaners} | Repairs queued: ${Object.keys(s.repairs_queued).join(',') || 'none'}`;

  // Render rooms floor 4 down to 1
  const byFloor = [...s.rooms].sort((a, b) => (b.room[0] - a.room[0]) || (a.room - b.room));
  const rg = document.getElementById('rooms-grid');
  rg.innerHTML = byFloor.map(r => {
    const isBlk = blocked.has(r.room);
    const isRep = (s.repairing && s.repairing[0] === r.room) || (r.room in s.repairs_queued);
    const cls = ['room', isBlk ? 'blocked' : '', r.occupied_by ? 'occupied' : '', !r.clean ? 'dirty' : ''].join(' ');
    return `<div class="${cls}">
      <div class="room-num"><span>${r.room}</span><span style="color:var(--muted);font-weight:400">${r.room_type[0].toUpperCase()}</span></div>
      <div>
        <span class="badge ${r.clean ? 'clean' : 'dirty'}">${r.clean ? 'clean' : 'dirty'}</span>
        ${isBlk ? '<span class="badge blocked">blocked</span>' : ''}
        ${r.cleaner_inside ? '<span class="badge cleaner">cleaning</span>' : ''}
        ${isRep ? '<span class="badge repair">repair</span>' : ''}
      </div>
      <div style="margin-top:4px;color:var(--accent)">${r.occupied_by ? ('Guest: ' + r.occupied_by) : '&nbsp;'}</div>
    </div>`;
  }).join('');

  const bb = document.getElementById('bookings-body');
  bb.innerHTML = s.bookings.map(b => `<tr>
    <td>${b.booking_id}</td>
    <td>${b.guest || ''}${b.step_free ? ' <span class="badge">step-free</span>' : ''}</td>
    <td>${b.room_type || ''}</td>
    <td>${b.arrival_time || ''}</td>
    <td>${b.status || ''}</td>
    <td>${b.room || '-'}</td>
    <td class="row">
      <button class="sec" style="padding:3px 7px;font-size:11px" onclick="simAction('arrive',{booking_id:'${b.booking_id}'})">Arrive</button>
      <button class="sec" style="padding:3px 7px;font-size:11px" onclick="simAction('checkin',{booking_id:'${b.booking_id}'})">CheckIn</button>
      <button class="sec" style="padding:3px 7px;font-size:11px" onclick="simAction('checkout',{booking_id:'${b.booking_id}'})">CheckOut</button>
    </td>
  </tr>`).join('');

  const sel = document.getElementById('msg-bid');
  const prev = sel.value;
  sel.innerHTML = s.bookings.map(b => `<option value="${b.booking_id}">${b.booking_id} (${b.guest})</option>`).join('') + '<option value="">(no booking)</option>';
  if ([...sel.options].some(o => o.value === prev)) sel.value = prev;

  document.getElementById('replies-log').textContent = s.replies_sent.length
    ? s.replies_sent.map(r => `[${r.time}] ${r.message_id} escalate=${r.escalate} topics=${JSON.stringify(r.topics)}\n  ${r.text}`).join('\n\n')
    : 'No replies yet.';
  document.getElementById('api-log').textContent = s.api_log.length
    ? s.api_log.slice().reverse().map(a => `[${a.time}] ${a.method} ${a.path} ${a.body ? JSON.stringify(a.body) : ''}`).join('\n')
    : 'No API calls yet.';
}

async function simAction(action, payload={}) {
  render(await api('/api/sim', { action, ...payload }));
}
async function addBooking() {
  await simAction('add_booking', {
    guest: document.getElementById('bk-guest').value,
    room_type: document.getElementById('bk-type').value,
    arrival_time: document.getElementById('bk-due').value,
    step_free: document.getElementById('bk-step').checked,
    comment: document.getElementById('bk-comment').value,
  });
}
async function sendMessage() {
  await simAction('message', {
    booking_id: document.getElementById('msg-bid').value,
    text: document.getElementById('msg-text').value,
  });
}
async function sendNotice() {
  await simAction('notice', { text: document.getElementById('notice-text').value });
}
async function testNlp(kind) {
  const text = document.getElementById('t-' + kind).value;
  const res = await api('/api/test_nlp', { kind, text });
  document.getElementById('out-' + kind).textContent = JSON.stringify(res, null, 2);
}
async function saveConfig() {
  render(await api('/api/config', {
    use_ai: document.getElementById('cfg-use-ai').checked,
    api_key: document.getElementById('cfg-key').value,
    model: document.getElementById('cfg-model').value,
  }));
}
async function runSelfTest() {
  document.getElementById('selftest-out').textContent = 'Running...';
  const res = await api('/api/selftest', {});
  document.getElementById('selftest-out').textContent = JSON.stringify(res, null, 2);
}

api('/api/state').then(render);
</script>
</body>
</html>
"""


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass  # keep console clean

    def _send(self, code, content_type, body):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def do_GET(self):
        if self.path == "/" or self.path == "/index.html":
            self._send(200, "text/html; charset=utf-8", HTML_PAGE)
        elif self.path == "/api/state":
            self._send(200, "application/json", json.dumps(SIM.snapshot()))
        else:
            self._send(404, "application/json", json.dumps({"error": "not found"}))

    def do_POST(self):
        try:
            body = self._json_body()
            if self.path == "/api/sim":
                act = body.get("action")
                if act == "reset":
                    SIM.reset()
                elif act == "step":
                    SIM.step_bot()
                elif act == "advance":
                    SIM.advance_time(int(body.get("minutes", 10)))
                elif act == "step_n":
                    ticks = max(1, int(body.get("ticks", 5)))
                    mins = max(1, int(body.get("minutes", 5)))
                    for _ in range(ticks):
                        SIM.step_bot()
                        SIM.advance_time(mins)
                elif act == "add_booking":
                    SIM.add_booking(
                        body.get("guest", "Guest"),
                        body.get("room_type", "single"),
                        body.get("arrival_time", "09:00"),
                        bool(body.get("step_free")),
                        body.get("comment", ""),
                    )
                elif act == "arrive":
                    SIM.trigger_arrival(body.get("booking_id"))
                elif act == "checkin":
                    SIM.trigger_checkin(body.get("booking_id"))
                elif act == "checkout":
                    SIM.trigger_checkout(body.get("booking_id"))
                elif act == "message":
                    SIM.send_guest_message(body.get("booking_id"), body.get("text", ""))
                elif act == "notice":
                    SIM.send_notice(body.get("text", ""))
                self._send(200, "application/json", json.dumps(SIM.snapshot()))
            elif self.path == "/api/config":
                SIM.use_ai = bool(body.get("use_ai"))
                if body.get("api_key"):
                    SIM.gemini_key = str(body["api_key"])
                if body.get("model"):
                    SIM.gemini_model = str(body["model"])
                self._send(200, "application/json", json.dumps(SIM.snapshot()))
            elif self.path == "/api/test_nlp":
                kind = body.get("kind")
                text = str(body.get("text") or "")
                prev_key, prev_model = hotel_bot.AI_KEY, hotel_bot.MODEL
                hotel_bot.AI_KEY = SIM.gemini_key if SIM.use_ai else None
                hotel_bot.MODEL = SIM.gemini_model or prev_model
                try:
                    mode = "gemini" if hotel_bot.AI_KEY else "rules"
                    if kind == "comment":
                        out = hotel_bot.read_comment(text)
                    elif kind == "message":
                        info = hotel_bot.read_message(text)
                        out = {"parsed": info, "reply_text": hotel_bot.reply_text(info)}
                    elif kind == "notice":
                        out = hotel_bot.read_notice(text, list(SIM.rooms.values()))
                    else:
                        out = {"error": "unknown kind"}
                    self._send(200, "application/json", json.dumps({"mode": mode, "result": out}))
                finally:
                    hotel_bot.AI_KEY, hotel_bot.MODEL = prev_key, prev_model
            elif self.path == "/api/selftest":
                prev_key, prev_model = hotel_bot.AI_KEY, hotel_bot.MODEL
                hotel_bot.AI_KEY = SIM.gemini_key if SIM.use_ai else None
                hotel_bot.MODEL = SIM.gemini_model or prev_model
                try:
                    ai_ping = hotel_bot.ask_ai('Return {"ok": true}.', "ping") if hotel_bot.AI_KEY else "skipped (AI disabled)"
                    comment = hotel_bot.read_comment("My father uses a walking frame and cannot manage stairs")
                    msg = hotel_bot.read_message("The socket is sparking and I want my money back")
                    notice = hotel_bot.read_notice("A pipe burst. Do not use floor 2 today. One cleaner has gone home.", [])
                    self._send(200, "application/json", json.dumps({
                        "mode": "gemini" if hotel_bot.AI_KEY else "rules",
                        "ai_ping": ai_ping,
                        "comment_test": comment,
                        "message_test": msg,
                        "reply_preview": hotel_bot.reply_text(msg),
                        "notice_test": notice,
                    }))
                finally:
                    hotel_bot.AI_KEY, hotel_bot.MODEL = prev_key, prev_model
            else:
                self._send(404, "application/json", json.dumps({"error": "not found"}))
        except Exception as exc:
            self._send(500, "application/json", json.dumps({"error": str(exc), "trace": traceback.format_exc()}))


def main():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Hotel Bot Test UI running at http://127.0.0.1:{PORT}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
