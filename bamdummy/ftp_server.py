"""Implicit FTPS file store for one A1 mini.

The control connection is TLS from the first byte. Data connections stay
plain until the transfer reply (150), then upgrade when the client asked
for PROT P. Python's ftplib wraps the data socket only after it has read
that 150, so upgrading earlier deadlocks the handshake.
"""

from __future__ import annotations

import asyncio
import errno
import logging
import socket
import ssl
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

OnStor = Callable[[str, Path], None]
ZIP_MAGIC = b"PK\x03\x04"


class FtpServer:
    def __init__(
        self,
        host: str,
        port: int,
        cert_path: Path,
        key_path: Path,
        access_code: str,
        root: Path,
        passive_start: int,
        on_event: Callable[[str], None] | None = None,
    ):
        self.host = host
        self.port = port
        self.access_code = access_code
        self.root = root
        self.passive_start = passive_start
        self.on_event = on_event
        self.root.mkdir(parents=True, exist_ok=True)
        self._ssl = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ssl.load_cert_chain(str(cert_path), str(key_path))
        self._ssl.verify_mode = ssl.CERT_NONE
        self._ssl.minimum_version = ssl.TLSVersion.TLSv1_2
        self._ssl.check_hostname = False
        # Data sockets are wrapped with this context. Bambuddy's PROT P upload
        # is sendall() then close() with no close_notify. Two OpenSSL behaviors
        # otherwise drop the zip on that SSL_read:
        # - unexpected EOF is a fatal error, so the bytes already in the record
        #   are not returned;
        # - TLS 1.3 writes a NewSessionTicket from that same call, and the
        #   write fails because the client has already closed (WinError 10053).
        self._ssl.options |= ssl.OP_IGNORE_UNEXPECTED_EOF
        self._ssl.num_tickets = 0
        self._server: asyncio.Server | None = None
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, self.host, self.port, ssl=self._ssl)
        self._task = asyncio.create_task(self._server.serve_forever())
        bound = self._server.sockets[0].getsockname() if self._server.sockets else (self.host, self.port)
        self.port = bound[1]
        logger.info("FTPS listening on %s:%s root %s", self.host, self.port, self.root)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    def has_file(self, filename: str) -> bool:
        path = self._safe(filename)
        return path is not None and path.is_file()

    def _safe(self, filename: str) -> Path | None:
        name = Path(filename.replace("\\", "/")).name
        if not name or name in {".", ".."}:
            return None
        path = (self.root / name).resolve()
        if self.root.resolve() not in path.parents and path != self.root.resolve():
            return None
        return path

    def _event(self, text: str) -> None:
        if self.on_event:
            self.on_event(text)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        session = _Session(self)
        try:
            await session.send(writer, 220, "BamDummy A1 mini ready")
            while True:
                line = await reader.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text:
                    continue
                verb, _, arg = text.partition(" ")
                done = await session.command(writer, verb.upper(), arg.strip())
                if done:
                    break
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        finally:
            session.close_listen()
            try:
                writer.close()
                await writer.wait_closed()
            except OSError:
                pass


class _Session:
    def __init__(self, server: FtpServer):
        self.server = server
        self.user = ""
        self.authed = False
        self.prot = "C"
        self._listen: socket.socket | None = None
        self._data: socket.socket | None = None
        self._accepted = asyncio.Event()
        self._accept_task: asyncio.Task | None = None

    async def send(self, writer: asyncio.StreamWriter, code: int, message: str) -> None:
        writer.write(f"{code} {message}\r\n".encode("utf-8"))
        await writer.drain()

    async def command(self, writer: asyncio.StreamWriter, verb: str, arg: str) -> bool:
        if verb == "QUIT":
            await self.send(writer, 221, "Bye")
            return True
        if verb in {"NOOP", "SYST", "FEAT", "TYPE", "OPTS", "PBSZ", "CLNT", "MODE", "STRU"}:
            await self._simple(writer, verb, arg)
            return False
        if verb == "USER":
            self.user = arg
            await self.send(writer, 331, "Password required")
            return False
        if verb == "PASS":
            if self.user == "bblp" and arg == self.server.access_code:
                self.authed = True
                await self.send(writer, 230, "Logged in")
            else:
                await self.send(writer, 530, "Login incorrect")
            return False
        if not self.authed:
            await self.send(writer, 530, "Not logged in")
            return False
        if verb == "PROT":
            self.prot = "P" if arg.upper().startswith("P") else "C"
            await self.send(writer, 200, f"Protection set to {self.prot}")
            return False
        if verb == "PWD":
            await self.send(writer, 257, '"/" is the current directory')
            return False
        if verb == "CWD":
            target = arg.strip().strip('"') or "/"
            if target in {"/", "."}:
                await self.send(writer, 250, "Directory changed")
            else:
                await self.send(writer, 550, "No such directory")
            return False
        if verb == "PASV":
            await self._pasv(writer)
            return False
        if verb == "EPSV":
            await self._epsv(writer)
            return False
        if verb == "DELE":
            await self._dele(writer, arg)
            return False
        if verb == "SIZE":
            await self._size(writer, arg)
            return False
        if verb == "STOR":
            await self._stor(writer, arg)
            return False
        if verb == "RETR":
            await self._retr(writer, arg)
            return False
        if verb in {"LIST", "NLST"}:
            await self._list(writer, verb)
            return False
        await self.send(writer, 502, f"{verb} not implemented")
        return False

    async def _simple(self, writer: asyncio.StreamWriter, verb: str, arg: str) -> None:
        if verb == "SYST":
            await self.send(writer, 215, "UNIX Type: L8")
        elif verb == "FEAT":
            writer.write(b"211-Features:\r\n PASV\r\n EPSV\r\n SIZE\r\n UTF8\r\n PBSZ\r\n PROT\r\n211 End\r\n")
            await writer.drain()
        else:
            await self.send(writer, 200, "OK" if not arg else f"OK {arg}")

    def close_listen(self) -> None:
        if self._accept_task:
            self._accept_task.cancel()
        for sock in (self._data, self._listen):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self._data = None
        self._listen = None

    async def _open_passive(self) -> int | None:
        self.close_listen()
        self._accepted = asyncio.Event()
        start = self.server.passive_start
        attempts = 1 if start == 0 else 30
        for offset in range(attempts):
            port = 0 if start == 0 else start + offset
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.bind((self.server.host, port))
                sock.listen(1)
                sock.setblocking(False)
            except OSError:
                sock.close()
                continue
            self._listen = sock
            chosen = sock.getsockname()[1]
            self._accept_task = asyncio.create_task(self._accept())
            return chosen
        return None

    async def _accept(self) -> None:
        if self._listen is None:
            return
        try:
            conn, _addr = await asyncio.get_running_loop().sock_accept(self._listen)
            self._data = conn
            self._accepted.set()
        except (OSError, asyncio.CancelledError):
            return

    async def _pasv(self, writer: asyncio.StreamWriter) -> None:
        port = await self._open_passive()
        if port is None:
            await self.send(writer, 425, "Cannot open passive port")
            return
        parts = self.server.host.split(".")
        await self.send(
            writer,
            227,
            f"Entering Passive Mode ({parts[0]},{parts[1]},{parts[2]},{parts[3]},{port // 256},{port % 256})",
        )

    async def _epsv(self, writer: asyncio.StreamWriter) -> None:
        port = await self._open_passive()
        if port is None:
            await self.send(writer, 425, "Cannot open passive port")
            return
        await self.send(writer, 229, f"Entering Extended Passive Mode (|||{port}|)")

    async def _wait_data(self, writer: asyncio.StreamWriter) -> socket.socket | None:
        if self._listen is None:
            await self.send(writer, 425, "Use PASV first")
            return None
        try:
            await asyncio.wait_for(self._accepted.wait(), timeout=30)
        except asyncio.TimeoutError:
            await self.send(writer, 425, "Data connection timeout")
            return None
        return self._data

    async def _stor(self, writer: asyncio.StreamWriter, arg: str) -> None:
        path = self.server._safe(arg)
        conn = await self._wait_data(writer)
        if conn is None or path is None:
            if path is None and conn is not None:
                await self.send(writer, 553, "Bad filename")
            return
        await self.send(writer, 150, f"Opening data connection for {path.name}")
        try:
            total = await asyncio.to_thread(_recv_all, conn, path, self.server._ssl if self.prot == "P" else None)
        except (OSError, ssl.SSLError) as exc:
            logger.info("FTP STOR failed for %s: %s", path.name, exc)
            path.unlink(missing_ok=True)
            await self.send(writer, 426, "Transfer aborted")
            return
        finally:
            self.close_listen()
        with path.open("rb") as handle:
            magic = handle.read(4)
        if total < 4 or magic != ZIP_MAGIC:
            path.unlink(missing_ok=True)
            await self.send(writer, 553, "Only 3MF zip uploads are stored")
            self.server._event(f"FTP rejected {path.name}")
            return
        self.server._event(f"FTP stored {path.name} ({total} bytes)")
        await self.send(writer, 226, "Transfer complete")

    async def _retr(self, writer: asyncio.StreamWriter, arg: str) -> None:
        path = self.server._safe(arg)
        if path is None or not path.is_file():
            await self.send(writer, 550, "File not found")
            return
        conn = await self._wait_data(writer)
        if conn is None:
            return
        payload = path.read_bytes()
        await self.send(writer, 150, f"Opening data connection for {path.name}")
        try:
            await asyncio.to_thread(_send_all, conn, payload, self.server._ssl if self.prot == "P" else None)
        except (OSError, ssl.SSLError) as exc:
            logger.info("FTP RETR failed for %s: %s", path.name, exc)
            await self.send(writer, 426, "Transfer aborted")
            return
        finally:
            self.close_listen()
        self.server._event(f"FTP sent {path.name}")
        await self.send(writer, 226, "Transfer complete")

    async def _list(self, writer: asyncio.StreamWriter, verb: str) -> None:
        conn = await self._wait_data(writer)
        if conn is None:
            return
        lines = []
        for path in sorted(self.server.root.iterdir()):
            if not path.is_file():
                continue
            if verb == "NLST":
                lines.append(path.name)
            else:
                lines.append(f"-rw-r--r-- 1 bblp bblp {path.stat().st_size} Jan 01 00:00 {path.name}")
        payload = ("\r\n".join(lines) + ("\r\n" if lines else "")).encode("utf-8")
        await self.send(writer, 150, "Opening data connection for listing")
        try:
            await asyncio.to_thread(_send_all, conn, payload, self.server._ssl if self.prot == "P" else None)
        except (OSError, ssl.SSLError):
            await self.send(writer, 426, "Transfer aborted")
            return
        finally:
            self.close_listen()
        await self.send(writer, 226, "Transfer complete")

    async def _dele(self, writer: asyncio.StreamWriter, arg: str) -> None:
        path = self.server._safe(arg)
        if path is None or not path.is_file():
            await self.send(writer, 550, "File not found")
            return
        path.unlink()
        self.server._event(f"FTP deleted {path.name}")
        await self.send(writer, 250, "Deleted")

    async def _size(self, writer: asyncio.StreamWriter, arg: str) -> None:
        path = self.server._safe(arg)
        if path is None or not path.is_file():
            await self.send(writer, 550, "File not found")
            return
        await self.send(writer, 213, str(path.stat().st_size))


def _ragged_tls_close(exc: BaseException) -> bool:
    """True when the peer dropped TLS without close_notify.

    Bambuddy closes the PROT P data socket with ``close()`` and no ``unwrap()``.
    Windows reports that as WinError 10054 (reset) or 10053 (aborted). OpenSSL
    reports ``SSLEOF`` / unexpected EOF. A clean ``SSLZeroReturnError`` is not
    this path.
    """
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, ssl.SSLEOFError)):
        return True
    if isinstance(exc, ssl.SSLError):
        reason = str(getattr(exc, "reason", "") or "")
        if reason in {"EOF_OCCURRED", "UNEXPECTED_EOF_WHILE_READING"}:
            return True
        text = str(exc)
        return "UNEXPECTED_EOF" in text or "EOF occurred in violation of protocol" in text
    if isinstance(exc, OSError):
        if getattr(exc, "winerror", None) in {10053, 10054}:
            return True
        if exc.errno in {errno.ECONNABORTED, errno.ECONNRESET, 10053, 10054}:
            return True
    return False


def _recv_all(conn: socket.socket, dest: Path, ssl_context: ssl.SSLContext | None) -> int:
    sock: socket.socket = conn
    try:
        if ssl_context is not None:
            conn.setblocking(True)
            conn.settimeout(10)
            sock = ssl_context.wrap_socket(conn, server_side=True)
        sock.settimeout(15)
        total = 0
        prefix = b""
        with dest.open("wb") as handle:
            while True:
                try:
                    chunk = sock.recv(65536)
                except ssl.SSLZeroReturnError:
                    break
                except OSError as exc:
                    # PROT P only, and only once a zip header is in hand.
                    # A reset before that, or of a non-zip, still aborts.
                    if ssl_context is not None and prefix == ZIP_MAGIC and _ragged_tls_close(exc):
                        logger.info(
                            "FTP STOR kept %s after abrupt TLS close (%s bytes): %s",
                            dest.name,
                            total,
                            exc,
                        )
                        break
                    raise
                if not chunk:
                    break
                handle.write(chunk)
                total += len(chunk)
                if len(prefix) < 4:
                    prefix = (prefix + chunk)[:4]
                if total > 2_000_000_000:
                    raise OSError("upload exceeds 2 GB")
        return total
    finally:
        _close_data(sock)


def _send_all(conn: socket.socket, payload: bytes, ssl_context: ssl.SSLContext | None) -> None:
    sock: socket.socket = conn
    try:
        if ssl_context is not None:
            conn.settimeout(30)
            sock = ssl_context.wrap_socket(conn, server_side=True)
        sock.settimeout(15)
        view = memoryview(payload)
        sent = 0
        while sent < len(view):
            sent += sock.send(view[sent:])
    finally:
        _close_data(sock)


def _close_data(sock: socket.socket) -> None:
    """Send TLS close_notify when the socket is wrapped.

    ftplib calls ``unwrap()`` after a protected transfer and waits for this
    notify. A plain ``shutdown`` leaves that call blocked.
    """
    try:
        if isinstance(sock, ssl.SSLSocket):
            sock.settimeout(5)
            try:
                sock.unwrap()
            except (OSError, ssl.SSLError):
                pass
        else:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
    finally:
        try:
            sock.close()
        except OSError:
            pass
