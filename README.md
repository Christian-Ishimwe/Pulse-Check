# Pulse-Check API

# Pulse Check API

![Tests](https://github.com/Christian-Ishimwe/Pulse-Check/actions/workflows/tests.yml/badge.svg)

A small FastAPI service that acts as a **dead man's switch**. A device registers a monitor and must send heartbeats before its timeout expires. If it does not, the service marks it down and logs an alert.

## Architecture

```mermaid
flowchart TD
    A[Register monitor] --> S[(SQLite)]
    S --> B[Start or restore countdown]
    B --> C{What happens first?}
    C -->|Heartbeat| D[Cancel old countdown]
    D --> S
    S --> B
    C -->|Pause| E[Cancel countdown and set paused]
    E -->|Heartbeat| B
    C -->|Timeout expires| F[Set status to down]
    F --> G[Log JSON alert]
    G --> H[Send Gmail alert, up to 3 attempts]
    H --> S
```

Each monitor is saved in SQLite and its active countdown is an `asyncio` task. A heartbeat cancels the existing task and creates a new one, while pause cancels it without starting another. On startup, the service reloads saved monitors and resumes their timers from the stored deadlines.

## Setup

Python 3.10 or newer is required.

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env
python -m uvicorn main:app --reload
```

On macOS/Linux, replace `copy` with `cp`. Edit `.env` and provide:

```env
GMAIL_ADDRESS=your-gmail-address@gmail.com
GMAIL_APP_PASSWORD=your-16-character-app-password
DATABASE_PATH=monitors.db
```

Use a Google **App Password**, not your normal Gmail password. The Google account must have 2-Step Verification enabled before you can create an App Password. The committed `.env.example` contains placeholders; the real `.env` is ignored by Git.

Open `http://127.0.0.1:8000/docs` for FastAPI's interactive Swagger documentation.

## API

### Create a monitor

```http
POST /monitors
Content-Type: application/json

{"id":"device-123","timeout":60,"alert_email":"admin@critmon.com"}
```

Returns `201 Created`. Duplicate IDs return `409 Conflict`.

### Send a heartbeat

```http
POST /monitors/device-123/heartbeat
```

Returns `200 OK`, resets the full countdown, and automatically un-pauses a paused monitor. A missing ID returns `404 Not Found`. An already-down monitor returns `409 Conflict` because its deadline has already passed.

### Pause a monitor

```http
POST /monitors/device-123/pause
```

Stops its countdown and sets the status to `paused`.

### Get monitor status

```http
GET /monitors/device-123
```

Returns the ID, timeout, alert email, current status, last heartbeat, deadline, remaining seconds, and email delivery information.

### List all monitors

```http
GET /monitors
```

Returns all monitors, ordered by ID.

### Recover a down monitor

```http
POST /monitors/device-123/recover
```

Marks a repaired device as `up` and starts a fresh countdown.

### Delete a monitor

```http
DELETE /monitors/device-123
```

Cancels the timer and permanently removes the monitor. Returns `204 No Content`.

### Health check

```http
GET /health
```

Returns service and database health. A database failure returns `503 Service Unavailable`.

When a timer expires, the server prints an alert like:

```json
{"ALERT":"Device device-123 is down!","time":"2026-08-22T20:00:00+00:00"}
```

It also connects securely to Gmail's SMTP server and emails the address supplied as `alert_email` during monitor registration. Failed sends are retried up to three times. Delivery status, time, attempt count, and the last error are stored with the monitor. If Gmail is not configured or sending fails, the device remains `down`; the API does not crash.

## Developer's Choice

I added `GET /monitors/{id}`. Operators need a quick way to confirm whether a device is `up`, `paused`, or `down`, and to see its last heartbeat without reading server logs.


