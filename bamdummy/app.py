"""Process-wide printer list and the FastAPI app."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from pydantic import BaseModel

from bamdummy.config import (
    AppConfig,
    PrinterSettings,
    load_config,
    next_host,
    next_printer_id,
    next_serial,
    printer_data_dir,
    save_config,
    validate_printers,
)
from bamdummy.printer import EmulatedPrinter
from bamdummy.web import STATIC_DIR


class PrinterIn(BaseModel):
    id: str | None = None
    enabled: bool = True
    name: str = "A1 mini"
    serial: str = ""
    access_code: str = "12345678"
    host: str = ""
    model: str = "N1"
    product_name: str = "A1 mini"
    nozzle_diameter: str = "0.4"
    nozzle_type: str = "stainless_steel"
    simulate_seconds: int = 180
    wifi_signal: str = "-44dBm"
    ports: dict | None = None
    spool: dict | None = None


class ControlIn(BaseModel):
    action: str
    on: bool | None = None
    level: int | None = None
    nozzle: float | None = None
    bed: float | None = None
    percent: int | None = None
    print_error: int | str | None = None
    hms: dict | None = None


class Application:
    def __init__(self, config_path: Path):
        self.config: AppConfig = load_config(config_path)
        self.printers: dict[str, EmulatedPrinter] = {}
        self._lock = asyncio.Lock()

        @asynccontextmanager
        async def lifespan(_app: FastAPI):
            await self.start()
            yield
            await self.stop()

        self.fastapi = FastAPI(title="BamDummy", lifespan=lifespan)
        self._routes()

    async def start(self) -> None:
        problems = validate_printers(self.config.printers)
        for settings in self.config.printers:
            if not settings.enabled:
                continue
            problem = problems.get(settings.id)
            printer = self._make(settings)
            if problem:
                printer.bind_error = problem
                printer.note("printer", problem)
                self.printers[settings.id] = printer
                continue
            await printer.start()
            self.printers[settings.id] = printer

    async def stop(self) -> None:
        for printer in list(self.printers.values()):
            await printer.stop()
        self.printers.clear()

    def _make(self, settings: PrinterSettings) -> EmulatedPrinter:
        printer = EmulatedPrinter(settings, printer_data_dir(self.config, settings))
        printer.on_spool_changed = self._spool_changed
        return printer

    def _spool_changed(self, printer: EmulatedPrinter) -> None:
        save_config(self.config)

    def _routes(self) -> None:
        app = self.fastapi

        @app.get("/")
        async def index():
            return FileResponse(STATIC_DIR / "index.html")

        @app.get("/api/printers")
        async def list_printers():
            return [_card(printer, self.config) for printer in self._ordered()]

        @app.get("/api/printers/{printer_id}")
        async def get_printer(printer_id: str):
            return self._require(printer_id).snapshot()

        @app.post("/api/printers")
        async def add_printer(body: PrinterIn):
            async with self._lock:
                return await self._add(body)

        @app.put("/api/printers/{printer_id}")
        async def update_printer(printer_id: str, body: PrinterIn):
            async with self._lock:
                return await self._update(printer_id, body)

        @app.delete("/api/printers/{printer_id}")
        async def delete_printer(printer_id: str):
            async with self._lock:
                await self._delete(printer_id)
            return {"ok": True}

        @app.post("/api/printers/{printer_id}/control")
        async def control(printer_id: str, body: ControlIn):
            printer = self._require(printer_id)
            error = printer.apply_control(body.action, body.model_dump(exclude_none=True))
            if error:
                raise HTTPException(400, error)
            return printer.snapshot()

        @app.get("/api/printers/{printer_id}/tasks/{task_id}/file")
        async def download_task(printer_id: str, task_id: str):
            printer = self._require(printer_id)
            path = printer.tasks.file_path(task_id)
            if path is None:
                raise HTTPException(404, "Task file not found")
            record = next((item for item in printer.tasks.list_tasks() if item["id"] == task_id), None)
            name = (record or {}).get("filename") or "task.3mf"
            return FileResponse(path, filename=name, media_type="application/octet-stream")

        @app.delete("/api/printers/{printer_id}/tasks/{task_id}")
        async def delete_task(printer_id: str, task_id: str):
            printer = self._require(printer_id)
            if not printer.tasks.delete(task_id):
                raise HTTPException(404, "Task not found")
            return {"ok": True}

        @app.websocket("/api/ws/{printer_id}")
        async def ws(socket: WebSocket, printer_id: str):
            await socket.accept()
            try:
                while True:
                    printer = self.printers.get(printer_id)
                    if printer is None:
                        await socket.send_json({"error": "missing"})
                        break
                    await socket.send_json(printer.snapshot())
                    await asyncio.sleep(0.5)
            except WebSocketDisconnect:
                return

    def _ordered(self) -> list[EmulatedPrinter]:
        found = []
        for settings in self.config.printers:
            printer = self.printers.get(settings.id)
            if printer is None:
                printer = self._make(settings)
                printer.settings.enabled = False
            found.append(printer)
        return found

    def _require(self, printer_id: str) -> EmulatedPrinter:
        printer = self.printers.get(printer_id)
        if printer is None:
            for settings in self.config.printers:
                if settings.id == printer_id:
                    printer = self._make(settings)
                    self.printers[printer_id] = printer
                    break
        if printer is None:
            raise HTTPException(404, "Printer not found")
        return printer

    async def _add(self, body: PrinterIn) -> dict:
        ids = [item.id for item in self.config.printers]
        serials = [item.serial for item in self.config.printers]
        hosts = [item.host for item in self.config.printers]
        settings = PrinterSettings.from_dict(
            {
                "id": body.id or next_printer_id(ids),
                "enabled": body.enabled,
                "name": body.name,
                "serial": body.serial or next_serial(serials),
                "access_code": body.access_code,
                "host": body.host or next_host(hosts),
                "model": body.model,
                "product_name": body.product_name,
                "nozzle_diameter": body.nozzle_diameter,
                "nozzle_type": body.nozzle_type,
                "simulate_seconds": body.simulate_seconds,
                "wifi_signal": body.wifi_signal,
                "ports": body.ports,
                "spool": body.spool,
            }
        )
        self.config.printers.append(settings)
        save_config(self.config)
        await self._restart_one(settings)
        return self._require(settings.id).snapshot()

    async def _update(self, printer_id: str, body: PrinterIn) -> dict:
        current = next((item for item in self.config.printers if item.id == printer_id), None)
        if current is None:
            raise HTTPException(404, "Printer not found")
        updated = PrinterSettings.from_dict({**current.to_dict(), **_present(body), "id": printer_id})
        index = self.config.printers.index(current)
        self.config.printers[index] = updated
        save_config(self.config)
        await self._restart_one(updated)
        return self._require(printer_id).snapshot()

    async def _delete(self, printer_id: str) -> None:
        printer = self.printers.pop(printer_id, None)
        if printer:
            await printer.stop()
        self.config.printers = [item for item in self.config.printers if item.id != printer_id]
        save_config(self.config)

    async def _restart_one(self, settings: PrinterSettings) -> None:
        previous = self.printers.get(settings.id)
        problems = validate_printers(self.config.printers)
        problem = problems.get(settings.id)
        if (
            previous
            and not previous.bind_error
            and not problem
            and settings.enabled
            and not _bind_changed(previous.settings, settings)
        ):
            previous.settings = settings
            previous.state.config = settings
            previous.bind_error = ""
            self.printers[settings.id] = previous
            return
        if previous:
            await previous.stop()
            self.printers.pop(settings.id, None)
        printer = self._make(settings)
        if settings.enabled and not problem:
            await printer.start()
        elif problem:
            printer.bind_error = problem
            printer.note("printer", problem)
        self.printers[settings.id] = printer


def _present(body: PrinterIn) -> dict:
    return {
        key: value
        for key, value in body.model_dump().items()
        if key in body.model_fields_set and key != "id"
    }


def _bind_changed(old: PrinterSettings, new: PrinterSettings) -> bool:
    if old.ports.to_dict() != new.ports.to_dict():
        return True
    return any(
        getattr(old, name) != getattr(new, name)
        for name in ("host", "serial", "access_code", "enabled")
    )


def _card(printer: EmulatedPrinter, config: AppConfig) -> dict:
    state = printer.state
    return {
        "id": printer.settings.id,
        "name": printer.settings.name,
        "host": printer.settings.host,
        "serial": printer.settings.serial,
        "enabled": printer.settings.enabled,
        "bind_error": printer.bind_error,
        "gcode_state": state.gcode_state,
        "mc_percent": state.mc_percent,
        "in_config": any(item.id == printer.settings.id for item in config.printers),
    }
