"""Minimal MQTT 3.1.1 broker over TLS, enough for Bambuddy's printer client.

User ``bblp``, password is the access code. Subscribing to
``device/<serial>/request`` is allowed. QoS 1 publishes are acknowledged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import ssl
from collections.abc import Awaitable, Callable
from pathlib import Path

logger = logging.getLogger(__name__)

StatusFn = Callable[[], dict]
CommandFn = Callable[[dict], Awaitable[list[dict]]]


def encode_remaining(length: int) -> bytes:
    out = bytearray()
    while True:
        byte = length % 128
        length //= 128
        if length:
            byte |= 0x80
        out.append(byte)
        if not length:
            return bytes(out)


def publish_packet(topic: str, payload: bytes) -> bytes:
    topic_bytes = topic.encode("utf-8")
    body = bytes([len(topic_bytes) >> 8, len(topic_bytes) & 0xFF]) + topic_bytes + payload
    return bytes([0x30]) + encode_remaining(len(body)) + body


class MqttBroker:
    def __init__(
        self,
        host: str,
        port: int,
        cert_path: Path,
        key_path: Path,
        access_code: str,
        serial: str,
        status_payload: StatusFn,
        on_command: CommandFn,
    ):
        self.host = host
        self.port = port
        self.cert_path = cert_path
        self.key_path = key_path
        self.access_code = access_code
        self.serial = serial
        self.status_payload = status_payload
        self.on_command = on_command
        self._server: asyncio.Server | None = None
        self._tasks: list[asyncio.Task] = []
        self._clients: dict[str, asyncio.StreamWriter] = {}
        self._push_task: asyncio.Task | None = None

    async def start(self) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(self.cert_path), str(self.key_path))
        context.verify_mode = ssl.CERT_NONE
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.check_hostname = False
        try:
            context.set_ciphers("DEFAULT:AES256-GCM-SHA384:AES128-GCM-SHA256")
        except ssl.SSLError:
            logger.debug("Cipher list left at the platform default")
        self._server = await asyncio.start_server(self._handle, self.host, self.port, ssl=context)
        self._tasks.append(asyncio.create_task(self._server.serve_forever()))
        self._push_task = asyncio.create_task(self._push_loop())
        bound = self._server.sockets[0].getsockname() if self._server.sockets else (self.host, self.port)
        self.port = bound[1]
        logger.info("MQTT listening on %s:%s serial %s", self.host, self.port, self.serial)

    async def stop(self) -> None:
        if self._push_task:
            self._push_task.cancel()
        for task in self._tasks:
            task.cancel()
        for writer in list(self._clients.values()):
            writer.close()
        self._clients.clear()
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def publish_all(self, payload: dict) -> None:
        topic = f"device/{self.serial}/report"
        packet = publish_packet(topic, json.dumps(payload, indent=4).encode("utf-8"))
        dead = []
        for client_id, writer in list(self._clients.items()):
            try:
                writer.write(packet)
                await asyncio.wait_for(writer.drain(), timeout=5)
            except (OSError, asyncio.TimeoutError):
                dead.append(client_id)
        for client_id in dead:
            self._clients.pop(client_id, None)

    async def _push_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(1.0)
                if self._clients:
                    await self.publish_all(self.status_payload())
        except asyncio.CancelledError:
            return

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        client_id = f"{peer[0]}:{peer[1]}" if peer else "unknown"
        authenticated = False
        try:
            while True:
                header = await reader.readexactly(1)
                remaining = await _read_remaining(reader)
                payload = await reader.readexactly(remaining) if remaining else b""
                packet_type = header[0] >> 4
                if packet_type == 1:
                    ok = await self._connect(payload, writer)
                    if not ok:
                        break
                    authenticated = True
                    self._clients[client_id] = writer
                    await self.publish_all(self.status_payload())
                elif packet_type == 3 and authenticated:
                    await self._publish(header[0], payload, writer)
                elif packet_type == 8 and authenticated:
                    await self._subscribe(payload, writer)
                elif packet_type == 12 and authenticated:
                    writer.write(b"\xd0\x00")
                    await writer.drain()
                elif packet_type == 14:
                    break
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            self._clients.pop(client_id, None)
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass

    async def _connect(self, payload: bytes, writer: asyncio.StreamWriter) -> bool:
        try:
            username, password = _parse_connect(payload)
        except (IndexError, UnicodeDecodeError, ValueError):
            writer.write(bytes([0x20, 0x02, 0x00, 0x02]))
            await writer.drain()
            return False
        if username == "bblp" and password == self.access_code:
            writer.write(bytes([0x20, 0x02, 0x00, 0x00]))
            await writer.drain()
            return True
        writer.write(bytes([0x20, 0x02, 0x00, 0x05]))
        await writer.drain()
        logger.info("MQTT auth failed for user %r", username)
        return False

    async def _subscribe(self, payload: bytes, writer: asyncio.StreamWriter) -> None:
        if len(payload) < 2:
            return
        packet_id = (payload[0] << 8) | payload[1]
        granted = []
        idx = 2
        while idx + 2 <= len(payload):
            topic_len = (payload[idx] << 8) | payload[idx + 1]
            idx += 2 + topic_len
            if idx >= len(payload):
                break
            granted.append(min(payload[idx], 1))
            idx += 1
        packet = bytes([0x90, 2 + len(granted), packet_id >> 8, packet_id & 0xFF]) + bytes(granted)
        writer.write(packet)
        await writer.drain()
        await self.publish_all(self.status_payload())

    async def _publish(self, flags: int, payload: bytes, writer: asyncio.StreamWriter) -> None:
        qos = (flags >> 1) & 0x03
        idx = 0
        topic_len = (payload[idx] << 8) | payload[idx + 1]
        idx += 2
        topic = payload[idx : idx + topic_len].decode("utf-8", "replace")
        idx += topic_len
        if qos:
            packet_id = (payload[idx] << 8) | payload[idx + 1]
            idx += 2
            if qos == 1:
                writer.write(bytes([0x40, 0x02, packet_id >> 8, packet_id & 0xFF]))
                await writer.drain()
        body = payload[idx:].decode("utf-8", "replace").rstrip("\x00 \r\n\t")
        if "/request" not in topic:
            return
        try:
            message = json.loads(body) if body else {}
        except json.JSONDecodeError:
            logger.info("Ignored non-JSON MQTT payload on %s", topic)
            return
        if not isinstance(message, dict):
            return
        reports = await self.on_command(message)
        for report in reports:
            await self.publish_all(report)


async def _read_remaining(reader: asyncio.StreamReader) -> int:
    value = 0
    multiplier = 1
    for _ in range(4):
        encoded = (await reader.readexactly(1))[0]
        value += (encoded & 127) * multiplier
        if (encoded & 128) == 0:
            return value
        multiplier *= 128
    raise ValueError("MQTT remaining length is too long")


def _parse_connect(payload: bytes) -> tuple[str, str]:
    idx = 0
    proto_len = (payload[idx] << 8) | payload[idx + 1]
    idx += 2 + proto_len
    flags = payload[idx + 1]
    idx += 2
    idx += 2  # keepalive
    client_len = (payload[idx] << 8) | payload[idx + 1]
    idx += 2 + client_len
    if flags & 0x04:  # will
        will_len = (payload[idx] << 8) | payload[idx + 1]
        idx += 2 + will_len
        will_msg_len = (payload[idx] << 8) | payload[idx + 1]
        idx += 2 + will_msg_len
    if not (flags & 0x80):
        raise ValueError("MQTT CONNECT has no username")
    user_len = (payload[idx] << 8) | payload[idx + 1]
    idx += 2
    username = payload[idx : idx + user_len].decode("utf-8")
    idx += user_len
    if not (flags & 0x40):
        raise ValueError("MQTT CONNECT has no password")
    pass_len = (payload[idx] << 8) | payload[idx + 1]
    idx += 2
    password = payload[idx : idx + pass_len].decode("utf-8")
    return username, password
