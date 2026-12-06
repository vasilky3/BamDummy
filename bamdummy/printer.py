"""One emulated A1 mini: MQTT, FTPS, camera, and SSDP on its own IP."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from pathlib import Path

from bamdummy.camera import CameraServer
from bamdummy.certs import ensure_cert
from bamdummy.config import PrinterSettings
from bamdummy.ftp_server import FtpServer
from bamdummy.mqtt_broker import MqttBroker
from bamdummy.ssdp import SsdpResponder
from bamdummy.state import PrinterState
from bamdummy.tasks import TaskStore, estimate_layers

logger = logging.getLogger(__name__)


class EmulatedPrinter:
    def __init__(self, settings: PrinterSettings, data_dir: Path):
        self.settings = settings
        self.data_dir = data_dir
        self.ftp_root = data_dir / "ftp"
        self.state = PrinterState(settings)
        self.tasks = TaskStore(data_dir / "tasks")
        self.bind_error = ""
        self.log: list[dict] = []
        self._mqtt: MqttBroker | None = None
        self._ftp: FtpServer | None = None
        self._camera: CameraServer | None = None
        self._ssdp: SsdpResponder | None = None
        self._tick_task: asyncio.Task | None = None
        self.on_spool_changed = None

    def note(self, source: str, summary: str) -> None:
        self.log.append(
            {
                "ts": datetime.now().isoformat(timespec="seconds"),
                "source": source,
                "summary": summary,
            }
        )
        if len(self.log) > 200:
            del self.log[: len(self.log) - 200]

    def snapshot(self) -> dict:
        return {
            "id": self.settings.id,
            "name": self.settings.name,
            "host": self.settings.host,
            "serial": self.settings.serial,
            "access_code": self.settings.access_code,
            "enabled": self.settings.enabled,
            "model": self.settings.model,
            "product_name": self.settings.product_name,
            "simulate_seconds": self.settings.simulate_seconds,
            "wifi_signal": self.settings.wifi_signal,
            "nozzle_diameter": self.settings.nozzle_diameter,
            "nozzle_type": self.settings.nozzle_type,
            "ports": self.settings.ports.to_dict(),
            "spool": self.settings.spool.to_dict(),
            "bind_error": self.bind_error,
            "state": self.state.public_dict(),
            "tasks": self.tasks.list_tasks(),
            "log": list(self.log),
        }

    async def start(self) -> None:
        self.bind_error = ""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        cert, key = ensure_cert(self.data_dir, self.settings.serial)
        ports = self.settings.ports
        self._ftp = FtpServer(
            self.settings.host,
            ports.ftp,
            cert,
            key,
            self.settings.access_code,
            self.ftp_root,
            ports.passive_start,
            on_event=lambda text: self.note("ftp", text),
        )
        self._mqtt = MqttBroker(
            self.settings.host,
            ports.mqtt,
            cert,
            key,
            self.settings.access_code,
            self.settings.serial,
            self.state.status_payload,
            self._on_command,
        )
        self._camera = CameraServer(
            self.settings.host, ports.camera, cert, key, self.settings.access_code
        )
        self._ssdp = SsdpResponder(
            self.settings.host,
            ports.ssdp,
            self.settings.serial,
            self.settings.model,
            self.settings.name,
        )
        started = []
        try:
            await self._ftp.start()
            started.append(self._ftp)
            await self._mqtt.start()
            started.append(self._mqtt)
            await self._camera.start()
            started.append(self._camera)
            await self._ssdp.start()
            started.append(self._ssdp)
        except OSError as exc:
            for service in reversed(started):
                await service.stop()
            self._ftp = self._mqtt = self._camera = self._ssdp = None
            self.bind_error = (
                f"Cannot bind {self.settings.host}: {exc}. "
                "Run scripts/setup-vlan.ps1 as Administrator, or set host to an address "
                "already assigned on this PC."
            )
            self.note("printer", self.bind_error)
            logger.error("%s", self.bind_error)
            return
        self._tick_task = asyncio.create_task(self._tick_loop())
        self.note("printer", f"Listening on {self.settings.host}")

    async def stop(self) -> None:
        if self._tick_task:
            self._tick_task.cancel()
            self._tick_task = None
        for service in (self._ssdp, self._camera, self._mqtt, self._ftp):
            if service is not None:
                await service.stop()
        self._ssdp = self._camera = self._mqtt = self._ftp = None

    async def _tick_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(0.25)
                if self.state.tick() and self.state.task_id:
                    self.tasks.update(self.state.task_id, **self.state.task_fields())
        except asyncio.CancelledError:
            return

    async def _on_command(self, message: dict) -> list[dict]:
        summary = _summarize(message)
        self.note("mqtt", summary)
        outcome = self.state.handle(message, self._file_exists)
        if outcome.project:
            self._archive_project(outcome.project)
        if outcome.spool_dirty and self.on_spool_changed:
            self.on_spool_changed(self)
        if self.state.task_id:
            self.tasks.update(self.state.task_id, **self.state.task_fields())
        return outcome.reports

    def _file_exists(self, filename: str) -> bool:
        return self._ftp.has_file(filename) if self._ftp else (self.ftp_root / filename).is_file()

    def _archive_project(self, project: dict) -> None:
        source = self.ftp_root / project["filename"]
        if not source.is_file():
            return
        layers = estimate_layers(source, project.get("plate") or "")
        project = {**project, "state": "PREPARE", "total_layer_num": layers}
        record = self.tasks.archive(source, project)
        self.state.task_id = record["id"]
        self.state.begin_layers(layers)
        self.note("task", f"Stored {record['filename']} as {record['id']}")

    def apply_control(self, action: str, payload: dict) -> str | None:
        state = self.state
        if action == "pause":
            state.pause()
        elif action == "resume":
            state.resume()
        elif action == "stop":
            state.stop()
        elif action == "fail":
            state.fail(int(payload.get("print_error") or 0))
        elif action == "light":
            state.set_light(bool(payload.get("on")))
        elif action == "speed":
            state.spd_lvl = min(4, max(1, int(payload.get("level") or 2)))
        elif action == "temps":
            nozzle = payload.get("nozzle")
            bed = payload.get("bed")
            state.set_targets(
                None if nozzle is None else float(nozzle),
                None if bed is None else float(bed),
            )
        elif action == "progress":
            state.set_percent(int(payload.get("percent") or 0))
        elif action == "error":
            state.print_error = _parse_error(payload.get("print_error"))
            hms = payload.get("hms")
            if isinstance(hms, dict):
                state.hms = [{"attr": int(hms.get("attr") or 0), "code": int(hms.get("code") or 0)}]
        elif action == "clear_error":
            state.print_error = 0
            state.hms = []
        else:
            return f"Unknown action {action}"
        if state.task_id:
            self.tasks.update(state.task_id, **state.task_fields())
        self.note("ui", action)
        return None


def _summarize(message: dict) -> str:
    for key, block in message.items():
        if isinstance(block, dict) and block.get("command"):
            command = block["command"]
            extra = block.get("file") or block.get("param") or ""
            return f"{key}.{command} {extra}".strip()
    return "message"


def _parse_error(value) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, str):
        text = value.strip().lower()
        if text.startswith("0x"):
            return int(text, 16)
        if any(ch in text for ch in "abcdef") or (len(text) == 8 and all(ch in "0123456789abcdef" for ch in text)):
            return int(text, 16)
        return int(text, 10)
    return int(value)
