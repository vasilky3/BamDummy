from pathlib import Path

from bamdummy.config import (
    PrinterSettings,
    assign_vlan_addresses,
    load_config,
    save_config,
    validate_printers,
)


def test_yaml_roundtrip_keeps_printer_list(tmp_path: Path):
    path = tmp_path / "config.yaml"
    config = load_config(path)
    assert [item.id for item in config.printers] == ["mini-1", "mini-2"]
    config.printers[0].name = "Renamed"
    save_config(config)
    again = load_config(path)
    assert again.printers[0].name == "Renamed"
    assert again.printers[1].enabled is False
    assert again.web.port == 8090


def test_duplicate_bind_and_forbidden_serial():
    first = PrinterSettings(id="a", host="10.88.0.11", serial="03000A000000001")
    second = PrinterSettings(id="b", host="10.88.0.11", serial="03000A000000002")
    problems = validate_printers([first, second])
    assert "already used" in problems["b"]

    blocked = PrinterSettings(id="c", host="10.88.0.13", serial="03000A391800001")
    problems = validate_printers([blocked])
    assert "391800001" in problems["c"]


def test_disabled_printer_does_not_take_the_port():
    first = PrinterSettings(id="a", enabled=False, host="127.0.0.1", serial="03000A000000001")
    second = PrinterSettings(id="b", enabled=True, host="127.0.0.1", serial="03000A000000002")
    assert validate_printers([first, second]) == {}


def test_assign_vlan_addresses_rewrites_enabled_hosts():
    from bamdummy.config import AppConfig, WebSettings

    config = AppConfig(
        path=Path("config.yaml"),
        web=WebSettings(),
        printers=[
            PrinterSettings(id="a", enabled=True, host="192.168.1.9", serial="03000A000000001"),
            PrinterSettings(id="b", enabled=True, host="192.168.1.10", serial="03000A000000002"),
            PrinterSettings(id="c", enabled=False, host="10.88.0.40", serial="03000A000000003"),
        ],
    )
    ips = assign_vlan_addresses(config)
    assert config.printers[0].host == "10.88.0.11"
    assert config.printers[1].host == "10.88.0.12"
    assert config.printers[2].host == "10.88.0.40"
    assert ips == ["10.88.0.11", "10.88.0.12", "10.88.0.40"]
