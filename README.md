# Autonomous Hotel Operator

Python 3.8+ (standard library only) bot for running a 20-room hotel (`101–105`, `201–205`, `301–305`, `401–405`) against the Azzurro Hotel HTTP API, with Gemini-powered natural-language understanding and deterministic rule-based fallbacks.

## Files

- `hotel_bot.py` — Main autonomous hotel operator (`Hotel`), HTTP client (`Api`), Gemini client (`ask_ai`), and fallback rules (`read_comment`, `read_message`, `reply_text`, `read_notice`).
- `test_ui.py` — Local stdlib web UI (`http://127.0.0.1:8765`) with an in-memory mock hotel simulator, interactive comment/message/notice tester, and self-test runner.
- `test_hotel_bot.py` — Unit and HTTP endpoint tests (`unittest`).
- `.gitignore` — Excludes `.env`, `run.log`, `overrides.json`, `__pycache__/`, and `*.pyc`.

## Configuration

Set environment variables directly or in a local `.env` file (never commit `.env`):

```env
HOTEL_KEY=your_hotel_api_key
GEMINI_API_KEY=your_gemini_api_key
GEMINI_MODEL=gemini-3.5-flash-lite
HOTEL_BASE=https://ai-interview.azzurrohotels.com:3007/api/hotel/v1
```

- `HOTEL_KEY` is required to run against the live hotel API.
- `GEMINI_API_KEY` is strongly recommended; if unavailable or an AI call fails, `hotel_bot.py` falls back to regex/heuristic rules automatically.

## Usage

### 1. Run Unit & Simulator Tests (Offline)
```bash
python -m unittest test_hotel_bot.py -v
```

### 2. Test Gemini Connectivity & Parsing (`--test`)
```bash
python hotel_bot.py --test
```

### 3. Run the Local Web Test UI
```bash
python test_ui.py
```
Open `http://127.0.0.1:8765` to step through simulated hotel ticks, inject bookings/messages/notices, and test comment/message/notice parsing in either Rules-only or Gemini mode.

### 4. Run Against the Hotel API
```bash
python hotel_bot.py
```
Optional `--after <seq>` resumes event polling from a specific sequence cursor:
```bash
python hotel_bot.py --after 32
```

### Live Manual Overrides (`overrides.json`)
While `hotel_bot.py` is running, you can create or edit `overrides.json` to override notice settings or queue repairs:
```json
{
  "blocked_rooms": ["201"],
  "move_guests": true,
  "max_cleaners": 1,
  "repair_rooms": ["305"]
}
```

## How It Works

- **Polling & State Sync**: Fetches paginated `/bookings` reports, polls `/events` with event deduplication (`seen_events`) and cancellation preservation, and refreshes `/rooms` each tick while respecting API rate limits and retrying transient `429`/`5xx` errors.
- **Room Assignment**: Evaluates `room_type` size (`single` < `double` < `family`), `step_free` ground-floor constraints, booking comments (`read_comment`), active room blocks (including temporary `blocked_until` windows), and `max_floor_with_children` restrictions, then assigns the lowest-scoring free room within 60 minutes of arrival.
- **Cleaning & Repairs**: Dispatches up to `max_cleaners` (default 2) prioritizing notice-required `clean_rooms` and upcoming arrivals before the 4-hour deadline, and queues urgent/non-urgent room repairs sequentially.
- **Guest Messages**: Classifies incoming messages (`read_message`), queues repairs when needed, sets `escalate=true` for safety hazards or refund requests, and responds using fixed templates (`reply_text`) so refunds are never promised automatically.
