import time
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import main
from main import Monitor, MonitorCreate, app, send_alert_email


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    monkeypatch.setattr(
        main, "DATABASE_URL", f"sqlite:///{(tmp_path / 'test.db').as_posix()}"
    )


def payload(monitor_id="device-123", timeout=0.15):
    return {
        "id": monitor_id,
        "timeout": timeout,
        "alert_email": "admin@critmon.com",
    }


def test_create_and_get_monitor():
    with TestClient(app) as client:
        response = client.post("/monitors", json=payload())
        assert response.status_code == 201
        assert client.get("/monitors/device-123").json()["status"] == "up"


def test_heartbeat_resets_timer():
    with TestClient(app) as client:
        client.post("/monitors", json=payload())
        time.sleep(0.1)
        assert client.post("/monitors/device-123/heartbeat").status_code == 200
        time.sleep(0.1)
        assert client.get("/monitors/device-123").json()["status"] == "up"


def test_monitor_goes_down_after_timeout():
    with TestClient(app) as client:
        client.post("/monitors", json=payload())
        time.sleep(0.2)
        assert client.get("/monitors/device-123").json()["status"] == "down"


def test_pause_stops_alert_and_heartbeat_unpauses():
    with TestClient(app) as client:
        client.post("/monitors", json=payload())
        assert client.post("/monitors/device-123/pause").json()["status"] == "paused"
        time.sleep(0.2)
        assert client.get("/monitors/device-123").json()["status"] == "paused"
        assert client.post("/monitors/device-123/heartbeat").json()["status"] == "up"


def test_missing_monitor_returns_404():
    with TestClient(app) as client:
        assert client.post("/monitors/missing/heartbeat").status_code == 404


def test_duplicate_monitor_returns_409():
    with TestClient(app) as client:
        client.post("/monitors", json=payload())
        assert client.post("/monitors", json=payload()).status_code == 409


def test_gmail_alert_uses_environment_variables(monkeypatch):
    monkeypatch.setenv("GMAIL_ADDRESS", "sender@gmail.com")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "fake-app-password")
    monitor = Monitor(MonitorCreate(**payload()))
    smtp = MagicMock()

    with patch("main.smtplib.SMTP_SSL") as smtp_ssl:
        smtp_ssl.return_value.__enter__.return_value = smtp
        assert send_alert_email(monitor, "2026-08-22T20:00:00+00:00") is True

    smtp_ssl.assert_called_once_with("smtp.gmail.com", 465, timeout=15)
    smtp.login.assert_called_once_with("sender@gmail.com", "fake-app-password")
    sent_message = smtp.send_message.call_args.args[0]
    assert sent_message["To"] == "admin@critmon.com"
    assert "device-123" in sent_message["Subject"]


def test_email_is_skipped_without_gmail_configuration(monkeypatch):
    monkeypatch.delenv("GMAIL_ADDRESS", raising=False)
    monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)
    monitor = Monitor(MonitorCreate(**payload()))

    assert send_alert_email(monitor, "2026-08-22T20:00:00+00:00") is False


def test_list_delete_and_health_endpoints():
    with TestClient(app) as client:
        assert client.get("/health").json() == {
            "status": "healthy",
            "database": "connected",
        }
        client.post("/monitors", json=payload(timeout=5))
        monitors = client.get("/monitors").json()
        assert len(monitors) == 1
        assert monitors[0]["deadline"]
        assert monitors[0]["seconds_remaining"] > 0
        assert client.delete("/monitors/device-123").status_code == 204
        assert client.get("/monitors/device-123").status_code == 404


def test_down_monitor_can_be_recovered():
    with TestClient(app) as client:
        client.post("/monitors", json=payload())
        time.sleep(0.2)
        assert client.post("/monitors/device-123/recover").json()["status"] == "up"


def test_monitor_survives_application_restart():
    with TestClient(app) as client:
        client.post("/monitors", json=payload(timeout=5))

    with TestClient(app) as restarted_client:
        saved = restarted_client.get("/monitors/device-123").json()
        assert saved["status"] == "up"
        assert saved["seconds_remaining"] > 0
