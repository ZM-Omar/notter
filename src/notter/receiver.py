"""Notter as a LocalSend device: send a photo from your phone straight into the page.

Implements the receiving side of the open LocalSend protocol v2
(https://github.com/localsend/protocol): multicast discovery on 224.0.0.167:53317
and a small HTTP server for prepare-upload / upload / cancel.

Only pictures are accepted; anything else is refused. The server runs only while
Notter is open and the "Receive photos from my phone" setting is on.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import socket
import ssl
import struct
import subprocess
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qsl, urlsplit

GROUP = "224.0.0.167"
PORT = 53317
API = "/api/localsend/v2"
PICTURE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".heic", ".heif"}
MAX_FILE = 80 * 1024 * 1024
MAX_FILES = 50
SESSION_IDLE = 120  # seconds without traffic before a session is dropped

REASONS = {200: "OK", 204: "No Content", 400: "Bad Request", 403: "Forbidden", 404: "Not Found",
           409: "Conflict", 413: "Payload Too Large", 422: "Unprocessable Entity", 500: "Internal Server Error"}


def local_ipv4s() -> list[str]:
    """IPv4 addresses of this computer's network interfaces (no loopback)."""
    ips: list[str] = []
    try:
        out = subprocess.run(["ip", "-j", "-4", "addr", "show", "up"], capture_output=True, text=True, timeout=2).stdout
        for iface in json.loads(out or "[]"):
            if "LOOPBACK" in iface.get("flags", []):
                continue
            for a in iface.get("addr_info", []):
                if a.get("family") == "inet" and a.get("local"):
                    ips.append(a["local"])
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    if not ips:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("10.255.255.255", 1))  # no packet is sent
                ips.append(s.getsockname()[0])
        except OSError:
            pass
    return ips


def is_picture(name: str, mime: str | None) -> bool:
    return (mime or "").startswith("image/") or Path(name).suffix.lower() in PICTURE_EXTS


def safe_name(name: str) -> str:
    name = Path(name.replace("\\", "/")).name
    name = re.sub(r"[^\w.\- ]+", "_", name).strip(" .") or "photo"
    return name[:80]


@dataclass
class Session:
    id: str
    ip: str
    alias: str
    files: dict[str, dict]  # fileId -> {token, fileName, size, sha256, done}
    last: float = field(default_factory=time.time)

    @property
    def finished(self) -> bool:
        return all(f["done"] for f in self.files.values())


class Receiver:
    """LocalSend receiver. Callbacks run on the asyncio loop it was started on."""

    def __init__(self, inbox: Path, alias: str, fingerprint: str, *,
                 on_file: Callable[[Path, str], None],
                 on_event: Callable[[str, str, int], None] | None = None) -> None:
        self.inbox = inbox
        self.alias = alias
        self.fingerprint = fingerprint
        self.on_file = on_file
        self.on_event = on_event or (lambda kind, alias, n: None)
        self.port = PORT + 1
        self.session: Session | None = None
        self._server: asyncio.base_events.Server | None = None
        self._udp: asyncio.DatagramTransport | None = None
        self._send_sock: socket.socket | None = None
        self._tasks: set[asyncio.Task] = set()
        self.running = False
        self.error = ""

    # ------------------------------------------------------------ info
    def info(self, *, with_net: bool = True, announce: bool | None = None) -> dict:
        d = {"alias": self.alias, "version": "2.1", "deviceModel": "Notter", "deviceType": "desktop",
             "fingerprint": self.fingerprint, "download": False}
        if with_net:
            d.update(port=self.port, protocol="http")
        if announce is not None:
            d["announce"] = announce
            d["announcement"] = announce  # v1 name, harmless for v2
        return d

    # ------------------------------------------------------------ start / stop
    async def start(self) -> None:
        self.inbox.mkdir(parents=True, exist_ok=True)
        # Not 53317 itself: that is the LocalSend desktop app's port, and both should be able to
        # run at once. The port we pick is announced, so phones still find us.
        for port in (PORT + 1, PORT + 2, PORT + 3, PORT + 4):
            try:
                self._server = await asyncio.start_server(self._handle, host="0.0.0.0", port=port,
                                                          reuse_address=True, limit=1 << 16)
                self.port = port
                break
            except OSError:
                continue
        if self._server is None:
            self.error = "No free port for LocalSend (53318–53321)."
            return
        try:
            await self._start_udp()
        except OSError as e:
            # Still reachable if the phone scans the network, just not via multicast.
            self.error = f"Discovery unavailable: {e}"
        self.running = True
        self._spawn(self._announce_loop())

    async def stop(self) -> None:
        self.running = False
        for t in list(self._tasks):
            t.cancel()
        if self._udp:
            self._udp.close()
        if self._send_sock:
            self._send_sock.close()
        if self._server:
            self._server.close()
            try:
                await asyncio.wait_for(self._server.wait_closed(), 1)
            except (asyncio.TimeoutError, Exception):
                pass

    def _spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    # ------------------------------------------------------------ discovery (UDP multicast)
    async def _start_udp(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        sock.bind(("", PORT))
        joined = False
        for ip in local_ipv4s() or ["0.0.0.0"]:
            try:
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                socket.inet_aton(GROUP) + socket.inet_aton(ip))
                joined = True
            except OSError:
                pass
        if not joined:
            mreq = struct.pack("4sl", socket.inet_aton(GROUP), socket.INADDR_ANY)
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        sock.setblocking(False)
        loop = asyncio.get_running_loop()
        self._udp, _ = await loop.create_datagram_endpoint(lambda: _Discovery(self), sock=sock)
        send = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        send.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        send.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        self._send_sock = send

    def multicast(self, announce: bool) -> None:
        if not self._send_sock:
            return
        data = json.dumps(self.info(announce=announce)).encode()
        for ip in local_ipv4s() or [None]:
            try:
                if ip:
                    self._send_sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                self._send_sock.sendto(data, (GROUP, PORT))
            except OSError:
                pass

    async def _announce_loop(self) -> None:
        # A few quick announcements so phones that are already looking see us,
        # then an occasional one in case a phone missed them.
        for delay in (0, 1, 3):
            await asyncio.sleep(delay)
            self.multicast(True)
        while True:
            await asyncio.sleep(30)
            self.multicast(True)

    def heard(self, msg: dict, ip: str) -> None:
        """A device announced itself; answer so it lists us."""
        if msg.get("fingerprint") == self.fingerprint:
            return
        if not (msg.get("announce") or msg.get("announcement")):
            return
        self._spawn(self._register_with(msg, ip))
        self.multicast(False)  # UDP fallback answer

    async def _register_with(self, msg: dict, ip: str) -> None:
        proto = "https" if msg.get("protocol", "https") == "https" else "http"
        port = int(msg.get("port") or PORT)
        url = f"{proto}://{ip}:{port}{API}/register"
        body = json.dumps(self.info()).encode()

        def post() -> None:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE  # LocalSend devices use self-signed certificates
            req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"},
                                         method="POST")
            try:
                urllib.request.urlopen(req, timeout=3, context=ctx).read()
            except Exception:
                pass

        await asyncio.to_thread(post)

    # ------------------------------------------------------------ HTTP
    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ip = (writer.get_extra_info("peername") or ("?",))[0]
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 15)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    k, v = line.split(":", 1)
                    headers[k.strip().lower()] = v.strip()
            if headers.get("expect", "").lower() == "100-continue":
                writer.write(b"HTTP/1.1 100 Continue\r\n\r\n")
            url = urlsplit(target)
            q = dict(parse_qsl(url.query))
            code, body = await self._route(method.upper(), url.path.rstrip("/"), q, headers, reader, ip)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ValueError,
                ConnectionError):
            code, body = 400, b""
        except Exception:
            code, body = 500, b""
        try:
            writer.write((f"HTTP/1.1 {code} {REASONS.get(code, 'OK')}\r\n"
                          f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n"
                          "Connection: close\r\n\r\n").encode() + body)
            await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def _chunks(self, reader: asyncio.StreamReader, headers: dict, limit: int):
        """Yield the request body, for Content-Length or chunked uploads."""
        total = 0
        if "chunked" in headers.get("transfer-encoding", "").lower():
            while True:
                size_line = await asyncio.wait_for(reader.readline(), 30)
                size = int(size_line.split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    await reader.readline()
                    return
                total += size
                if total > limit:
                    raise OverflowError
                left = size
                while left:
                    part = await asyncio.wait_for(reader.read(min(left, 1 << 16)), 30)
                    if not part:
                        raise asyncio.IncompleteReadError(b"", left)
                    left -= len(part)
                    yield part
                await reader.readline()
        else:
            left = int(headers.get("content-length", "0") or 0)
            if left > limit:
                raise OverflowError
            while left:
                part = await asyncio.wait_for(reader.read(min(left, 1 << 16)), 30)
                if not part:
                    raise asyncio.IncompleteReadError(b"", left)
                left -= len(part)
                yield part

    async def _json(self, reader, headers) -> dict:
        data = b"".join([c async for c in self._chunks(reader, headers, 2 << 20)])
        return json.loads(data or b"{}")

    async def _route(self, method: str, path: str, q: dict, headers: dict, reader, ip: str):
        if path in (f"{API}/info", "/api/localsend/v1/info"):
            return 200, json.dumps(self.info(with_net=False)).encode()
        if path in (f"{API}/register", "/api/localsend/v1/register") and method == "POST":
            await self._json(reader, headers)
            return 200, json.dumps(self.info(with_net=False)).encode()
        if path == f"{API}/prepare-upload" and method == "POST":
            return self._prepare(await self._json(reader, headers), ip)
        if path == f"{API}/upload" and method == "POST":
            return await self._upload(q, headers, reader, ip)
        if path == f"{API}/cancel" and method == "POST":
            s = self.session
            if s and s.id == q.get("sessionId"):
                self.session = None
                self.on_event("cancel", s.alias, 0)
            return 200, b""
        return 404, b""

    def _prepare(self, body: dict, ip: str):
        s = self.session
        if s and not s.finished and time.time() - s.last < SESSION_IDLE:
            return 409, b""
        info = body.get("info") or {}
        alias = str(info.get("alias") or "phone")[:40]
        files = body.get("files") or {}
        accepted: dict[str, dict] = {}
        for fid, f in list(files.items())[:MAX_FILES]:
            name = str(f.get("fileName") or "")
            size = int(f.get("size") or 0)
            if not is_picture(name, f.get("fileType")) or size <= 0 or size > MAX_FILE:
                continue
            accepted[str(fid)] = {"token": secrets.token_urlsafe(16), "fileName": safe_name(name),
                                  "size": size, "sha256": f.get("sha256"), "done": False}
        if not accepted:
            self.on_event("rejected", alias, len(files))
            return 403, b""
        self.session = Session(secrets.token_urlsafe(12), ip, alias, accepted)
        self.on_event("start", alias, len(accepted))
        return 200, json.dumps({"sessionId": self.session.id,
                                "files": {fid: f["token"] for fid, f in accepted.items()}}).encode()

    async def _upload(self, q: dict, headers: dict, reader, ip: str):
        s = self.session
        sid, fid, token = q.get("sessionId"), q.get("fileId"), q.get("token")
        if not (sid and fid and token):
            return 400, b""
        if s is None or s.id != sid or s.ip != ip or fid not in s.files or s.files[fid]["token"] != token:
            return 403, b""
        f = s.files[fid]
        part = self.inbox / f".{sid}-{safe_name(fid)}.part"
        digest = hashlib.sha256()
        got = 0
        try:
            with open(part, "wb") as out:
                async for chunk in self._chunks(reader, headers, f["size"]):
                    out.write(chunk)
                    digest.update(chunk)
                    got += len(chunk)
                    s.last = time.time()
        except Exception:
            part.unlink(missing_ok=True)
            raise
        if got != f["size"]:
            part.unlink(missing_ok=True)
            return 400, b""
        if f["sha256"] and str(f["sha256"]).lower() != digest.hexdigest():
            part.unlink(missing_ok=True)
            return 422, b""
        dest = self._unique(self.inbox / f["fileName"])
        os.replace(part, dest)
        f["done"] = True
        self.on_file(dest, s.alias)
        if s.finished:
            self.on_event("done", s.alias, len(s.files))
        return 200, b""

    @staticmethod
    def _unique(path: Path) -> Path:
        if not path.exists():
            return path
        for i in range(2, 1000):
            cand = path.with_name(f"{path.stem}-{i}{path.suffix}")
            if not cand.exists():
                return cand
        return path.with_name(f"{path.stem}-{secrets.token_hex(3)}{path.suffix}")


class _Discovery(asyncio.DatagramProtocol):
    def __init__(self, receiver: Receiver) -> None:
        self.r = receiver

    def datagram_received(self, data: bytes, addr) -> None:
        try:
            msg = json.loads(data)
        except ValueError:
            return
        if isinstance(msg, dict):
            self.r.heard(msg, addr[0])
