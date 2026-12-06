"""Load and save the BamDummy printer list."""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from pathlib import Path

import yaml

VIRTUAL_PRINTER_SERIAL_SUFFIX = "391800001"
VLAN_NETWORK = ipaddress.ip_network("10.88.0.0/24")


@dataclass
class SpoolSettings:
    type: str = "PLA"
    color: str = "FFAF3F"
    nozzle_temp: int = 220
    bed_temp: int = 65
    nozzle_temp_min: int = 190
    nozzle_temp_max: int = 240
    tray_info_idx: str = ""

    def to_dict(self) -> dict:
        return {
            "type": self.type,
            "color": self.color,
            "nozzle_temp": self.nozzle_temp,
            "bed_temp": self.bed_temp,
            "nozzle_temp_min": self.nozzle_temp_min,
            "nozzle_temp_max": self.nozzle_temp_max,
            "tray_info_idx": self.tray_info_idx,
        }

    @classmethod
    def from_dict(cls, raw: dict | None) -> SpoolSettings:
        raw = raw or {}
        return cls(
            type=str(raw.get("type") or "PLA"),
            color=str(raw.get("color") or "FFAF3F").lstrip("#"),
            nozzle_temp=int(raw.get("nozzle_temp") or 220),
            bed_temp=int(raw.get("bed_temp") or 65),
            nozzle_temp_min=int(raw.get("nozzle_temp_min") or 190),
            nozzle_temp_max=int(raw.get("nozzle_temp_max") or 240),
            tray_info_idx=str(raw.get("tray_info_idx") or ""),
        )


@dataclass
class PortSettings:
    mqtt: int = 8883
    ftp: int = 990
    camera: int = 6000
    ssdp: int = 2021
    passive_start: int = 50000

    def to_dict(self) -> dict:
        return {
            "mqtt": self.mqtt,
            "ftp": self.ftp,
            "camera": self.camera,
            "ssdp": self.ssdp,
            "passive_start": self.passive_start,
        }

    @classmethod
    def from_dict(cls, raw: dict | None) -> PortSettings:
        raw = raw or {}
        return cls(
            mqtt=int(raw.get("mqtt") or 8883),
            ftp=int(raw.get("ftp") or 990),
            camera=int(raw.get("camera") or 6000),
            ssdp=int(raw.get("ssdp") or 2021),
            passive_start=int(raw.get("passive_start") or 50000),
        )


@dataclass
class WebSettings:
    host: str = "127.0.0.1"
    port: int = 8090

    def to_dict(self) -> dict:
        return {"host": self.host, "port": self.port}


@dataclass
class PrinterSettings:
    id: str
    enabled: bool = True
    name: str = "A1 mini"
    serial: str = "03000A000000001"
    access_code: str = "12345678"
    host: str = "10.88.0.11"
    model: str = "N1"
    product_name: str = "A1 mini"
    nozzle_diameter: str = "0.4"
    nozzle_type: str = "stainless_steel"
    simulate_seconds: int = 180
    wifi_signal: str = "-44dBm"
    ports: PortSettings = field(default_factory=PortSettings)
    spool: SpoolSettings = field(default_factory=SpoolSettings)
    data_dir: str | None = None

    def to_dict(self) -> dict:
        data = {
            "id": self.id,
            "enabled": self.enabled,
            "name": self.name,
            "serial": self.serial,
            "access_code": self.access_code,
            "host": self.host,
            "model": self.model,
            "product_name": self.product_name,
            "nozzle_diameter": self.nozzle_diameter,
            "nozzle_type": self.nozzle_type,
            "simulate_seconds": self.simulate_seconds,
            "wifi_signal": self.wifi_signal,
            "ports": self.ports.to_dict(),
            "spool": self.spool.to_dict(),
        }
        if self.data_dir:
            data["data_dir"] = self.data_dir
        return data

    @classmethod
    def from_dict(cls, raw: dict) -> PrinterSettings:
        return cls(
            id=str(raw.get("id") or "").strip(),
            enabled=bool(raw.get("enabled", True)),
            name=str(raw.get("name") or "A1 mini"),
            serial=str(raw.get("serial") or "").strip(),
            access_code=str(raw.get("access_code") or ""),
            host=str(raw.get("host") or "10.88.0.11").strip(),
            model=str(raw.get("model") or "N1"),
            product_name=str(raw.get("product_name") or "A1 mini"),
            nozzle_diameter=str(raw.get("nozzle_diameter") or "0.4"),
            nozzle_type=str(raw.get("nozzle_type") or "stainless_steel"),
            simulate_seconds=max(1, int(raw.get("simulate_seconds") or 180)),
            wifi_signal=str(raw.get("wifi_signal") or "-44dBm"),
            ports=PortSettings.from_dict(raw.get("ports")),
            spool=SpoolSettings.from_dict(raw.get("spool")),
            data_dir=(str(raw["data_dir"]) if raw.get("data_dir") else None),
        )


@dataclass
class AppConfig:
    path: Path
    web: WebSettings = field(default_factory=WebSettings)
    printers: list[PrinterSettings] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "web": self.web.to_dict(),
            "printers": [printer.to_dict() for printer in self.printers],
        }


def default_config() -> AppConfig:
    second = PrinterSettings(
        id="mini-2",
        enabled=False,
        name="Second A1 mini",
        serial="03000A000000002",
        access_code="87654321",
        host="10.88.0.12",
    )
    second.ports = PortSettings(passive_start=50100)
    return AppConfig(
        path=Path("config.yaml"),
        printers=[
            PrinterSettings(id="mini-1", name="Bench A1 mini"),
            second,
        ],
    )


def load_config(path: Path) -> AppConfig:
    path = path.resolve()
    if not path.exists():
        config = default_config()
        config.path = path
        save_config(config)
        return config
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    web_raw = raw.get("web") or {}
    printers = [PrinterSettings.from_dict(item) for item in raw.get("printers") or []]
    return AppConfig(
        path=path,
        web=WebSettings(host=str(web_raw.get("host") or "127.0.0.1"), port=int(web_raw.get("port") or 8090)),
        printers=printers,
    )


def save_config(config: AppConfig) -> None:
    config.path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(config.to_dict(), sort_keys=False, allow_unicode=True)
    config.path.write_text(text, encoding="utf-8")


def printer_data_dir(config: AppConfig, printer: PrinterSettings) -> Path:
    raw = Path(printer.data_dir) if printer.data_dir else Path("data") / printer.id
    if not raw.is_absolute():
        raw = config.path.parent / raw
    return raw


def validate_printers(printers: list[PrinterSettings]) -> dict[str, str]:
    """Return printer id -> reason it must not be started."""
    problems: dict[str, str] = {}
    seen_ids: set[str] = set()
    seen_serials: set[str] = set()
    seen_binds: dict[tuple[str, int], str] = {}
    for printer in printers:
        if not printer.id:
            problems[printer.id or "?"] = "Printer id is empty"
            continue
        if printer.id in seen_ids:
            problems[printer.id] = "Duplicate printer id"
        seen_ids.add(printer.id)
        if not printer.serial:
            problems[printer.id] = "Serial is empty"
        elif printer.serial.endswith(VIRTUAL_PRINTER_SERIAL_SUFFIX):
            problems[printer.id] = (
                f"Serial {printer.serial} ends with {VIRTUAL_PRINTER_SERIAL_SUFFIX}, "
                "which Bambuddy ignores as its own virtual printer"
            )
        elif printer.serial in seen_serials:
            problems[printer.id] = f"Duplicate serial {printer.serial}"
        seen_serials.add(printer.serial)
        if not printer.access_code:
            problems[printer.id] = "Access code is empty"
        try:
            ipaddress.ip_address(printer.host)
        except ValueError:
            problems[printer.id] = f"Host {printer.host!r} is not an IP address"
        for port in (printer.ports.mqtt, printer.ports.ftp, printer.ports.camera, printer.ports.ssdp):
            if port != 0 and not 1 <= port <= 65535:
                problems[printer.id] = f"Port {port} is out of range"
        if not printer.enabled:
            continue
        for label, port in (
            ("mqtt", printer.ports.mqtt),
            ("ftp", printer.ports.ftp),
            ("camera", printer.ports.camera),
            ("ssdp", printer.ports.ssdp),
        ):
            key = (printer.host, port)
            other = seen_binds.get(key)
            if other:
                problems[printer.id] = f"{label} {printer.host}:{port} is already used by {other}"
            else:
                seen_binds[key] = printer.id
    return problems


def assign_vlan_addresses(config: AppConfig) -> list[str]:
    """Give each enabled printer the next 10.88.0.0/24 address.

    Also returns disabled printers that already use an address on that
    network, so the adapter script can add those too.
    """
    octet = 11
    assigned: list[str] = []
    for printer in config.printers:
        if not printer.enabled:
            continue
        printer.host = f"10.88.0.{octet}"
        assigned.append(printer.host)
        octet += 1
        if octet > 250:
            break
    for printer in config.printers:
        try:
            ip = ipaddress.ip_address(printer.host)
        except ValueError:
            continue
        if ip in VLAN_NETWORK and printer.host not in assigned:
            assigned.append(printer.host)
    return assigned


def next_serial(existing: list[str]) -> str:
    highest = 0
    for serial in existing:
        if serial.startswith("03000A") and serial[6:].isdigit():
            highest = max(highest, int(serial[6:]))
    number = highest + 1
    while True:
        serial = f"03000A{number:09d}"
        if not serial.endswith(VIRTUAL_PRINTER_SERIAL_SUFFIX):
            return serial
        number += 1


def next_host(existing: list[str]) -> str:
    used = set(existing)
    for octet in range(11, 251):
        host = f"10.88.0.{octet}"
        if host not in used:
            return host
    return "127.0.0.1"


def next_printer_id(existing: list[str]) -> str:
    number = 1
    used = set(existing)
    while f"mini-{number}" in used:
        number += 1
    return f"mini-{number}"
