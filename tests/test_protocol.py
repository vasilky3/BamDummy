"""Wire-level checks: MQTT acks, FTPS storage, camera frames, SSDP replies."""

import asyncio
import ftplib
import json
import socket
import ssl
import struct
import zipfile
from pathlib import Path

from bamdummy.camera import CameraServer, JPEG, auth_ok
from bamdummy.certs import ensure_cert
from bamdummy.config import PrinterSettings
from bamdummy.ftp_server import FtpServer, _recv_all
from bamdummy.mqtt_broker import MqttBroker, encode_remaining
from bamdummy.ssdp import BAMBU_SEARCH_TARGET, SsdpResponder
from bamdummy.state import PrinterState


def _utf(text: str) -> bytes:
    raw = text.encode()
    return struct.pack("!H", len(raw)) + raw


def _packet(header: int, body: bytes) -> bytes:
    return bytes([header]) + encode_remaining(len(body)) + body


async def _read_packet(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    first = (await reader.readexactly(1))[0]
    value = 0
    multiplier = 1
    for _ in range(4):
        encoded = (await reader.readexactly(1))[0]
        value += (encoded & 127) * multiplier
        if (encoded & 128) == 0:
            break
        multiplier *= 128
    payload = await reader.readexactly(value) if value else b""
    return first, payload


def _publish_body(payload: bytes) -> tuple[str, bytes]:
    topic_len = struct.unpack("!H", payload[:2])[0]
    topic = payload[2 : 2 + topic_len].decode()
    return topic, payload[2 + topic_len :]


def test_mqtt_command_ack(tmp_path: Path):
    asyncio.run(_mqtt_command_ack(tmp_path))


async def _mqtt_command_ack(tmp_path: Path):
    cert, key = ensure_cert(tmp_path, "03000A000000009")
    settings = PrinterSettings(id="mini", serial="03000A000000009", access_code="12345678", host="127.0.0.1")
    state = PrinterState(settings)
    files = {"Bench.3mf": True}

    async def on_command(message: dict) -> list[dict]:
        return state.handle(message, lambda name: files.get(name, False)).reports

    broker = MqttBroker("127.0.0.1", 0, cert, key, "12345678", settings.serial, state.status_payload, on_command)
    await broker.start()
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", broker.port, ssl=context)
        connect = (
            struct.pack("!H", 4)
            + b"MQTT"
            + bytes([4, 0xC2, 0x00, 0x3C])
            + _utf("bamdummy-test")
            + _utf("bblp")
            + _utf("12345678")
        )
        writer.write(_packet(0x10, connect))
        header, _payload = await asyncio.wait_for(_read_packet(reader), 5)
        assert header == 0x20

        topic = f"device/{settings.serial}/report".encode()
        subscribe = struct.pack("!H", 1) + struct.pack("!H", len(topic)) + topic + bytes([1])
        writer.write(_packet(0x82, subscribe))

        request = f"device/{settings.serial}/request".encode()
        body = json.dumps(
            {"print": {"command": "project_file", "sequence_id": "42", "file": "Bench.3mf", "use_ams": False}}
        ).encode()
        publish = struct.pack("!H", len(request)) + request + struct.pack("!H", 7) + body
        writer.write(_packet(0x32, publish))
        await writer.drain()

        ack = None
        for _ in range(8):
            kind, payload = await asyncio.wait_for(_read_packet(reader), 5)
            if kind >> 4 != 3:
                continue
            _topic, message = _publish_body(payload)
            data = json.loads(message)
            if data.get("print", {}).get("command") == "project_file":
                ack = data["print"]
                break
        assert ack is not None
        assert ack["result"] == "success"
        assert ack["sequence_id"] == "42"
        assert state.gcode_state == "PREPARE"
        writer.close()
        await writer.wait_closed()
    finally:
        await broker.stop()


class _ImplicitFTP(ftplib.FTP_TLS):
    """Implicit FTPS, same shape as Bambuddy's printer client."""

    def connect(self, host="", port=0, timeout=20, source_address=None):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.sock = socket.create_connection((host, port), timeout)
        self.sock = self.context.wrap_socket(self.sock, server_hostname=host)
        self.af = self.sock.family
        self.file = self.sock.makefile("r", encoding=self.encoding, newline="\r\n")
        self.welcome = self.getresp()
        return self.welcome


def test_ftps_stores_zip_and_deletes_only_the_ftp_copy(tmp_path: Path):
    asyncio.run(_ftps(tmp_path))


async def _ftps(tmp_path: Path):
    cert, key = ensure_cert(tmp_path, "printer")
    root = tmp_path / "ftp"
    server = FtpServer("127.0.0.1", 0, cert, key, "12345678", root, passive_start=0)
    await server.start()
    source = tmp_path / "Bench.3mf"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", "G1 X0\n")

    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        ftp = _ImplicitFTP(context=context)
        await asyncio.to_thread(_upload_and_delete, ftp, server.port, source)
        assert not (root / "Bench.3mf").exists()
        ftp_tls = _ImplicitFTP(context=context)
        await asyncio.to_thread(_upload_protected, ftp_tls, server.port, source)
        assert (root / "Bench.3mf").is_file()
    finally:
        await server.stop()


def _upload_and_delete(ftp, port: int, source: Path) -> None:
    ftp.connect("127.0.0.1", port)
    ftp.login("bblp", "12345678")
    ftp.prot_c()
    ftp.set_pasv(True)
    with source.open("rb") as handle:
        ftp.storbinary("STOR Bench.3mf", handle)
    assert ftp.size("Bench.3mf") == source.stat().st_size
    ftp.delete("Bench.3mf")
    ftp.quit()


def _upload_protected(ftp, port: int, source: Path) -> None:
    ftp.connect("127.0.0.1", port)
    ftp.login("bblp", "12345678")
    ftp.prot_p()
    ftp.set_pasv(True)
    with source.open("rb") as handle:
        ftp.storbinary("STOR Bench.3mf", handle)
    assert ftp.size("Bench.3mf") == source.stat().st_size
    ftp.quit()


def test_ftps_prot_p_raw_close_stores_zip(tmp_path: Path):
    asyncio.run(_ftps_raw_close(tmp_path))


async def _ftps_raw_close(tmp_path: Path):
    cert, key = ensure_cert(tmp_path, "printer")
    root = tmp_path / "ftp"
    server = FtpServer("127.0.0.1", 0, cert, key, "12345678", root, passive_start=0)
    await server.start()
    source = tmp_path / "bamdummy-bench.3mf"
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("Metadata/plate_1.gcode", "G1 X0\n")
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    try:
        ftp = _ImplicitFTP(context=context)
        reply = await asyncio.to_thread(_stor_raw_close, ftp, server.port, source.read_bytes(), "bamdummy-bench.3mf")
        stored = root / "bamdummy-bench.3mf"
        assert reply.startswith("226"), reply
        assert stored.is_file()
        assert stored.read_bytes().startswith(b"PK\x03\x04")
        assert stored.read_bytes() == source.read_bytes()

        ftp = _ImplicitFTP(context=context)
        reply = await asyncio.to_thread(_stor_raw_close, ftp, server.port, b"not-a-zip", "notes.txt")
        assert not reply.startswith("226"), reply
        assert not (root / "notes.txt").exists()

        ftp = _ImplicitFTP(context=context)
        reply = await asyncio.to_thread(_stor_raw_close, ftp, server.port, b"", "empty.3mf")
        assert not reply.startswith("226"), reply
        assert not (root / "empty.3mf").exists()

        ftp = _ImplicitFTP(context=context)
        reply = await asyncio.to_thread(_stor_raw_close, ftp, server.port, b"PK\x03", "short.3mf")
        assert not reply.startswith("226"), reply
        assert not (root / "short.3mf").exists()
    finally:
        await server.stop()


def _stor_raw_close(ftp: _ImplicitFTP, port: int, payload: bytes, name: str) -> str:
    """Bambuddy A1 STOR: transfercmd, sendall, raw close, then read the reply."""
    ftp.connect("127.0.0.1", port)
    ftp.login("bblp", "12345678")
    ftp.prot_p()
    ftp.set_pasv(True)
    conn = ftp.transfercmd(f"STOR {name}")
    conn.setblocking(True)
    conn.settimeout(30)
    try:
        if payload:
            conn.sendall(payload)
    finally:
        conn.close()
    try:
        return ftp.voidresp()
    except ftplib.Error as exc:
        return str(exc)
    finally:
        try:
            ftp.quit()
        except (OSError, ftplib.Error, EOFError):
            ftp.close()


class _ScriptedSocket:
    def __init__(self, steps: list):
        self._steps = list(steps)

    def setblocking(self, blocking: bool) -> None:
        return None

    def settimeout(self, timeout: float | None) -> None:
        return None

    def recv(self, size: int) -> bytes:
        if not self._steps:
            raise AssertionError("recv past script")
        step = self._steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    def shutdown(self, how: int) -> None:
        return None

    def close(self) -> None:
        return None


class _ScriptedTLS:
    def __init__(self, steps: list):
        self._data = _ScriptedSocket(steps)

    def wrap_socket(self, conn: socket.socket, server_side: bool = True) -> _ScriptedSocket:
        return self._data


def _must_raise(exc_type: type[BaseException], func) -> None:
    try:
        func()
    except exc_type:
        return
    raise AssertionError(f"expected {exc_type.__name__}")


def test_recv_all_ragged_tls_close_keeps_only_a_zip(tmp_path: Path):
    payload = b"PK\x03\x04" + b"rest-of-zip"
    dest = tmp_path / "bench.3mf"
    total = _recv_all(_ScriptedSocket([]), dest, _ScriptedTLS([payload, ConnectionResetError(10054, "reset")]))
    assert total == len(payload)
    assert dest.read_bytes() == payload

    eof = ssl.SSLEOFError("EOF occurred in violation of protocol")
    dest = tmp_path / "eof.3mf"
    total = _recv_all(_ScriptedSocket([]), dest, _ScriptedTLS([payload, eof]))
    assert total == len(payload)
    assert dest.read_bytes().startswith(b"PK\x03\x04")

    abrupt = ssl.SSLError("EOF occurred in violation of protocol")
    dest = tmp_path / "ssl.3mf"
    total = _recv_all(_ScriptedSocket([]), dest, _ScriptedTLS([payload, abrupt]))
    assert total == len(payload)

    plain = OSError(10054, "forcibly closed", None, 10054)
    dest = tmp_path / "win.3mf"
    total = _recv_all(_ScriptedSocket([]), dest, _ScriptedTLS([payload, plain]))
    assert total == len(payload)

    aborted = ConnectionAbortedError(10053, "aborted")
    dest = tmp_path / "abort.3mf"
    total = _recv_all(_ScriptedSocket([]), dest, _ScriptedTLS([payload, aborted]))
    assert total == len(payload)

    def reset_now(name: str, steps: list) -> None:
        _must_raise(
            OSError,
            lambda: _recv_all(_ScriptedSocket([]), tmp_path / name, _ScriptedTLS(steps)),
        )

    reset_now("empty.3mf", [ConnectionResetError(10054, "reset")])
    reset_now("aborted-empty.3mf", [ConnectionAbortedError(10053, "aborted")])
    reset_now("text.3mf", [b"not-a-zip", ConnectionResetError(10054, "reset")])
    reset_now("short.3mf", [b"PK\x03", ConnectionResetError(10054, "reset")])
    reset_now("timeout.3mf", [payload, TimeoutError("timed out")])
    reset_now("tls.3mf", [payload, ssl.SSLError("CERTIFICATE_VERIFY_FAILED")])

    prot_c = tmp_path / "plain.3mf"
    _must_raise(
        ConnectionResetError,
        lambda: _recv_all(_ScriptedSocket([payload, ConnectionResetError(10054, "reset")]), prot_c, None),
    )


def test_camera_frame_after_auth(tmp_path: Path):
    asyncio.run(_camera(tmp_path))


async def _camera(tmp_path: Path):
    cert, key = ensure_cert(tmp_path, "cam")
    server = CameraServer("127.0.0.1", 0, cert, key, "12345678")
    await server.start()
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    payload = struct.pack(
        "<II8s32s32s",
        0x40,
        0x3000,
        b"\x00" * 8,
        b"bblp".ljust(32, b"\x00"),
        b"12345678".ljust(32, b"\x00"),
    )
    assert auth_ok(payload, "12345678")
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", server.port, ssl=context)
        writer.write(payload)
        await writer.drain()
        header = await asyncio.wait_for(reader.readexactly(16), 5)
        size = struct.unpack("<I", header[:4])[0]
        frame = await asyncio.wait_for(reader.readexactly(size), 5)
        assert frame == JPEG
        assert frame.startswith(b"\xff\xd8") and frame.endswith(b"\xff\xd9")
        writer.close()
    finally:
        await server.stop()


def test_ssdp_unicast(tmp_path: Path):
    asyncio.run(_ssdp())


async def _ssdp():
    responder = SsdpResponder("127.0.0.1", 0, "03000A000000001", "N1", "Bench A1 mini")
    await responder.start()
    try:
        data = await asyncio.to_thread(_ssdp_query, responder.port)
        text = data.decode()
        assert "USN: 03000A000000001" in text
        assert "DevModel.bambu.com: N1" in text
        assert "Location: 127.0.0.1" in text
    finally:
        await responder.stop()


def _ssdp_query(port: int) -> bytes:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(2)
    query = (
        "M-SEARCH * HTTP/1.1\r\n"
        f"HOST: 127.0.0.1:{port}\r\n"
        'MAN: "ssdp:discover"\r\n'
        f"ST: {BAMBU_SEARCH_TARGET}\r\n"
        "\r\n"
    ).encode()
    sock.sendto(query, ("127.0.0.1", port))
    data, _addr = sock.recvfrom(4096)
    sock.close()
    return data
