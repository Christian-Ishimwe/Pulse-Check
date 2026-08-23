import asyncio
import json
import os
import smtplib
import sqlite3

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Response, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, EmailStr, Field


load_dotenv()

DATABASE_PATH = os.getenv("DATABASE_PATH", "monitors.db")


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class MonitorCreate(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    timeout: float = Field(gt=0, le=86_400)
    alert_email: EmailStr


class Monitor:
    def __init__(self, data: MonitorCreate):
        self.id = data.id
        self.timeout = data.timeout
        self.alert_email = str(data.alert_email)

        self.status = "up"
        self.last_heartbeat = utc_now()
        self.deadline = self.last_heartbeat + timedelta(
            seconds=self.timeout
        )

        self.alert_sent = False
        self.alert_sent_at = None
        self.alert_attempts = 0
        self.last_alert_error = None

        self.task: asyncio.Task | None = None


monitors: dict[str, Monitor] = {}


def db_connection() -> sqlite3.Connection:
    connection = sqlite3.connect(DATABASE_PATH)
    connection.row_factory = sqlite3.Row
    return connection


def initialize_database() -> None:
    with db_connection() as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS monitors (
                id TEXT PRIMARY KEY,
                timeout REAL NOT NULL,
                alert_email TEXT NOT NULL,
                status TEXT NOT NULL,
                last_heartbeat TEXT NOT NULL,
                deadline TEXT NOT NULL,
                alert_sent INTEGER NOT NULL DEFAULT 0,
                alert_sent_at TEXT,
                alert_attempts INTEGER NOT NULL DEFAULT 0,
                last_alert_error TEXT
            )
            """
        )


def save_monitor(monitor: Monitor) -> None:
    with db_connection() as connection:
        connection.execute(
            """
            INSERT INTO monitors (
                id,
                timeout,
                alert_email,
                status,
                last_heartbeat,
                deadline,
                alert_sent,
                alert_sent_at,
                alert_attempts,
                last_alert_error
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)

            ON CONFLICT(id) DO UPDATE SET
                timeout=excluded.timeout,
                alert_email=excluded.alert_email,
                status=excluded.status,
                last_heartbeat=excluded.last_heartbeat,
                deadline=excluded.deadline,
                alert_sent=excluded.alert_sent,
                alert_sent_at=excluded.alert_sent_at,
                alert_attempts=excluded.alert_attempts,
                last_alert_error=excluded.last_alert_error
            """,
            (
                monitor.id,
                monitor.timeout,
                monitor.alert_email,
                monitor.status,
                monitor.last_heartbeat.isoformat(),
                monitor.deadline.isoformat(),
                int(monitor.alert_sent),
                (
                    monitor.alert_sent_at.isoformat()
                    if monitor.alert_sent_at
                    else None
                ),
                monitor.alert_attempts,
                monitor.last_alert_error,
            ),
        )


def load_monitors() -> None:
    monitors.clear()

    with db_connection() as connection:
        rows = connection.execute(
            "SELECT * FROM monitors"
        ).fetchall()

    for row in rows:
        monitor = Monitor(
            MonitorCreate(
                id=row["id"],
                timeout=row["timeout"],
                alert_email=row["alert_email"],
            )
        )

        monitor.status = row["status"]
        monitor.last_heartbeat = datetime.fromisoformat(
            row["last_heartbeat"]
        )
        monitor.deadline = datetime.fromisoformat(
            row["deadline"]
        )
        monitor.alert_sent = bool(row["alert_sent"])

        monitor.alert_sent_at = (
            datetime.fromisoformat(row["alert_sent_at"])
            if row["alert_sent_at"]
            else None
        )

        monitor.alert_attempts = row["alert_attempts"]
        monitor.last_alert_error = row["last_alert_error"]

        monitors[monitor.id] = monitor

def send_alert_email(monitor: Monitor, alert_time: str) -> bool:
    gmail_address = os.getenv("GMAIL_ADDRESS")
    gmail_app_password = os.getenv("GMAIL_APP_PASSWORD")

    if not gmail_address or not gmail_app_password:
        return False

    message = EmailMessage()

    message["Subject"] = (
        f"CRITICAL: Device {monitor.id} is down"
    )

    message["From"] = gmail_address
    message["To"] = monitor.alert_email

    message.set_content(
        f"Device {monitor.id} stopped sending heartbeats.\n"
        f"The monitor timed out at {alert_time}.\n"
        "Please investigate the device."
    )

    with smtplib.SMTP_SSL(
        "smtp.gmail.com",
        465,
        timeout=15
    ) as smtp:
        smtp.login(
            gmail_address,
            gmail_app_password
        )

        smtp.send_message(message)

    return True


async def deliver_email(
    monitor: Monitor,
    alert_time: str
) -> None:

    if (
        not os.getenv("GMAIL_ADDRESS")
        or not os.getenv("GMAIL_APP_PASSWORD")
    ):
        monitor.last_alert_error = (
            "Gmail is not configured"
        )

        save_monitor(monitor)

        print(
            "Email skipped: Gmail environment variables "
            "are not configured.",
            flush=True
        )

        return

    for attempt in range(1, 4):
        monitor.alert_attempts = attempt

        try:
            monitor.alert_sent = await asyncio.to_thread(
                send_alert_email,
                monitor,
                alert_time
            )

            monitor.alert_sent_at = utc_now()
            monitor.last_alert_error = None

            save_monitor(monitor)

            return

        except Exception as error:
            monitor.last_alert_error = str(error)

            save_monitor(monitor)

            if attempt < 3:
                await asyncio.sleep(1)

    print(
        f"Email alert failed for {monitor.id}: "
        f"{monitor.last_alert_error}",
        flush=True
    )


async def countdown(monitor: Monitor) -> None:
    try:
        seconds_until_deadline = (
            monitor.deadline - utc_now()
        ).total_seconds()

        await asyncio.sleep(
            max(0, seconds_until_deadline)
        )

        monitor.status = "down"

        alert_time = utc_now().isoformat()

        save_monitor(monitor)

        print(
            json.dumps(
                {
                    "ALERT": (
                        f"Device {monitor.id} is down!"
                    ),
                    "time": alert_time,
                }
            ),
            flush=True
        )

        await deliver_email(
            monitor,
            alert_time
        )

    except asyncio.CancelledError:
        pass


def start_timer(
    monitor: Monitor,
    keep_deadline: bool = False
) -> None:

    if monitor.task and not monitor.task.done():
        monitor.task.cancel()

    if not keep_deadline:
        monitor.deadline = (
            utc_now()
            + timedelta(seconds=monitor.timeout)
        )

    monitor.task = asyncio.create_task(
        countdown(monitor)
    )

@asynccontextmanager
async def lifespan(_: FastAPI):
    initialize_database()

    load_monitors()

    for monitor in monitors.values():
        if monitor.status == "up":
            start_timer(
                monitor,
                keep_deadline=True
            )

    yield

    for monitor in monitors.values():
        if (
            monitor.task
            and not monitor.task.done()
        ):
            monitor.task.cancel()

    monitors.clear()


app = FastAPI(
    title="Pulse Check API",
    description="A persistent dead man's switch.",
    version="2.0.0",
    lifespan=lifespan
)


def find_monitor(monitor_id: str) -> Monitor:
    monitor = monitors.get(monitor_id)

    if not monitor:
        raise HTTPException(
            status_code=404,
            detail="Monitor not found"
        )

    return monitor


def monitor_response(monitor: Monitor) -> dict:
    remaining = (
        max(
            0,
            (
                monitor.deadline - utc_now()
            ).total_seconds()
        )
        if monitor.status == "up"
        else 0
    )

    return {
        "id": monitor.id,
        "timeout": monitor.timeout,
        "alert_email": monitor.alert_email,
        "status": monitor.status,
        "last_heartbeat": (
            monitor.last_heartbeat.isoformat()
        ),
        "deadline": (
            monitor.deadline.isoformat()
        ),
        "seconds_remaining": round(
            remaining,
            2
        ),
        "alert_sent": monitor.alert_sent,
        "alert_sent_at": (
            monitor.alert_sent_at.isoformat()
            if monitor.alert_sent_at
            else None
        ),
        "alert_attempts": (
            monitor.alert_attempts
        ),
        "last_alert_error": (
            monitor.last_alert_error
        ),
    }

@app.get("/")
async def root():
    return RedirectResponse(url='/docs')

@app.get("/health")
async def health():
    try:
        with db_connection() as connection:
            connection.execute("SELECT 1")

        return {
            "status": "healthy",
            "database": "connected"
        }

    except sqlite3.Error as error:
        raise HTTPException(
            status_code=503,
            detail=f"Database unavailable: {error}"
        )


@app.post(
    "/monitors",
    status_code=status.HTTP_201_CREATED
)
async def create_monitor(
    data: MonitorCreate
):
    if data.id in monitors:
        raise HTTPException(
            status_code=409,
            detail="Monitor already exists"
        )

    monitor = Monitor(data)

    monitors[data.id] = monitor

    start_timer(monitor)

    save_monitor(monitor)

    return {
        "message": (
            f"Monitor {data.id} created"
        ),
        "status": monitor.status
    }


@app.get("/monitors")
async def list_monitors():
    return [
        monitor_response(
            monitors[key]
        )
        for key in sorted(monitors)
    ]


@app.get("/monitors/{monitor_id}")
async def get_monitor(
    monitor_id: str
):
    return monitor_response(
        find_monitor(monitor_id)
    )
@app.post(
    "/monitors/{monitor_id}/heartbeat"
)
async def heartbeat(
    monitor_id: str
):
    monitor = find_monitor(monitor_id)

    if monitor.status == "down":
        raise HTTPException(
            status_code=409,
            detail=(
                "Monitor is down; "
                "use the recover endpoint"
            )
        )

    monitor.status = "up"
    monitor.last_heartbeat = utc_now()

    monitor.alert_sent = False
    monitor.alert_sent_at = None

    monitor.alert_attempts = 0
    monitor.last_alert_error = None

    start_timer(monitor)

    save_monitor(monitor)

    return {
        "message": (
            f"Heartbeat received for {monitor_id}"
        ),
        "status": "up"
    }


@app.post(
    "/monitors/{monitor_id}/pause"
)
async def pause_monitor(
    monitor_id: str
):
    monitor = find_monitor(monitor_id)

    if monitor.status == "down":
        raise HTTPException(
            status_code=409,
            detail=(
                "A down monitor cannot be paused"
            )
        )

    if (
        monitor.task
        and not monitor.task.done()
    ):
        monitor.task.cancel()

    monitor.status = "paused"

    save_monitor(monitor)

    return {
        "message": (
            f"Monitor {monitor_id} paused"
        ),
        "status": "paused"
    }


@app.post(
    "/monitors/{monitor_id}/recover"
)
async def recover_monitor(
    monitor_id: str
):
    monitor = find_monitor(monitor_id)

    if monitor.status != "down":
        raise HTTPException(
            status_code=409,
            detail=(
                "Only a down monitor "
                "needs recovery"
            )
        )

    monitor.status = "up"
    monitor.last_heartbeat = utc_now()

    monitor.alert_sent = False
    monitor.alert_sent_at = None

    monitor.alert_attempts = 0
    monitor.last_alert_error = None

    start_timer(monitor)

    save_monitor(monitor)

    return {
        "message": (
            f"Monitor {monitor_id} recovered"
        ),
        "status": "up"
    }


@app.delete(
    "/monitors/{monitor_id}",
    status_code=status.HTTP_204_NO_CONTENT
)
async def delete_monitor(
    monitor_id: str
):
    monitor = find_monitor(monitor_id)

    if (
        monitor.task
        and not monitor.task.done()
    ):
        monitor.task.cancel()

    del monitors[monitor_id]

    with db_connection() as connection:
        connection.execute(
            "DELETE FROM monitors WHERE id = ?",
            (monitor_id,)
        )

    return Response(
        status_code=status.HTTP_204_NO_CONTENT
    )