import json
from pathlib import Path

from fastapi.testclient import TestClient

from bamdummy.app import Application
from bamdummy.config import PrinterSettings, default_config, save_config


def test_ui_and_control_roundtrip(tmp_path: Path):
    config = default_config()
    config.path = tmp_path / "config.yaml"
    for printer in config.printers:
        printer.enabled = False
        printer.host = "127.0.0.1"
    save_config(config)

    application = Application(config.path)
    with TestClient(application.fastapi) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "BamDummy" in page.text

        listed = client.get("/api/printers")
        assert listed.status_code == 200
        assert {item["id"] for item in listed.json()} == {"mini-1", "mini-2"}

        controlled = client.post(
            "/api/printers/mini-1/control",
            json={"action": "temps", "nozzle": 210, "bed": 60},
        )
        assert controlled.status_code == 200
        state = controlled.json()["state"]
        assert state["nozzle_target_temper"] == 210
        assert state["bed_target_temper"] == 60
        assert state["spool"]["type"] == "PLA"

        saved = client.put(
            "/api/printers/mini-1",
            json={"name": "Shop mini", "simulate_seconds": 45, "enabled": False},
        )
        assert saved.status_code == 200
        assert saved.json()["name"] == "Shop mini"
        assert saved.json()["simulate_seconds"] == 45

    again = Application(config.path)
    match = next(item for item in again.config.printers if item.id == "mini-1")
    assert isinstance(match, PrinterSettings)
    assert match.name == "Shop mini"
    assert match.simulate_seconds == 45
    assert match.access_code == "12345678"


def test_websocket_sends_text_frame_for_enabled_printer(tmp_path: Path):
    config = default_config()
    config.path = tmp_path / "config.yaml"
    for printer in config.printers:
        printer.host = "127.0.0.1"
        printer.enabled = printer.id == "mini-1"
    save_config(config)

    application = Application(config.path)
    with TestClient(application.fastapi) as client:
        with client.websocket_connect("/api/ws/mini-1") as websocket:
            frame = websocket.receive_text()

    payload = json.loads(frame)
    assert payload["id"] == "mini-1"
    assert payload["enabled"] is True
