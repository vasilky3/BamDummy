"""SSDP replies for one printer, bound to that printer's own IP.

Bambuddy's subnet scan sends M-SEARCH directly to the printer address on
UDP 2021. Multicast on the Windows loopback adapter is not used.
"""

from __future__ import annotations

import asyncio
import logging
import socket

logger = logging.getLogger(__name__)

BAMBU_SEARCH_TARGET = "urn:bambulab-com:device:3dprinter:1"


def build_msearch_response(host: str, serial: str, model: str, name: str) -> bytes:
    message = (
        "HTTP/1.1 200 OK\r\n"
        "Server: UPnP/1.0\r\n"
        f"Location: {host}\r\n"
        f"ST: {BAMBU_SEARCH_TARGET}\r\n"
        f"USN: {serial}\r\n"
        "Cache-Control: max-age=1800\r\n"
        f"DevModel.bambu.com: {model}\r\n"
        f"DevName.bambu.com: {name}\r\n"
        "DevSignal.bambu.com: -44\r\n"
        "DevConnect.bambu.com: lan\r\n"
        "DevBind.bambu.com: free\r\n"
        "Devseclink.bambu.com: secure\r\n"
        "DevInf.bambu.com: eth0\r\n"
        "DevVersion.bambu.com: 01.07.00.00\r\n"
        "DevCap.bambu.com: 1\r\n"
        "\r\n"
    )
    return message.encode("utf-8")


class SsdpResponder:
    def __init__(self, host: str, port: int, serial: str, model: str, name: str):
        self.host = host
        self.port = port
        self.serial = serial
        self.model = model
        self.name = name
        self._sock: socket.socket | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self.host, self.port))
        sock.setblocking(False)
        self.port = sock.getsockname()[1]
        self._sock = sock
        self._task = asyncio.create_task(self._serve())
        logger.info("SSDP listening on %s:%s serial %s", self.host, self.port, self.serial)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self._sock:
            self._sock.close()
            self._sock = None

    async def _serve(self) -> None:
        assert self._sock is not None
        loop = asyncio.get_running_loop()
        try:
            while True:
                data, addr = await loop.sock_recvfrom(self._sock, 4096)
                text = data.decode("utf-8", "ignore")
                if "M-SEARCH" not in text:
                    continue
                if BAMBU_SEARCH_TARGET not in text and "ssdp:all" not in text:
                    continue
                packet = build_msearch_response(self.host, self.serial, self.model, self.name)
                await loop.sock_sendto(self._sock, packet, addr)
        except asyncio.CancelledError:
            return
        except OSError as exc:
            logger.info("SSDP stopped on %s: %s", self.host, exc)
