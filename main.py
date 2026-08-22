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