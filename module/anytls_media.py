"""One AnyTLS stream per Telegram media socket. No listener or global proxy changes."""
import asyncio
import hashlib
import ipaddress
import ssl
import struct
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass(frozen=True)
class Node:
    name: str
    host: str = field(repr=False)
    port: int = field(repr=False)
    sni: str = field(repr=False)
    verify: bool = field(repr=False)
    token: bytes = field(repr=False)

    @property
    def key(self):
        identity = (self.name, self.host, self.port, self.sni, self.verify)
        return hashlib.sha256(repr(identity).encode()).hexdigest()[:24]


def load_nodes(path, port):
    """Only the local Party profile's explicit AnyTLS nodes, never provider URLs."""
    with Path(path).open("rb") as source:
        raw = source.read(2**20 + 1)
    if len(raw) > 2**20:
        return []
    config = yaml.safe_load(raw)
    if not isinstance(config, dict) or config.get("mixed-port") != port:
        return []
    if (config.get("tun") or {}).get("enable") or config.get("mode") != "rule":
        return []
    allowed = {"name", "server", "port", "sni", "password", "type", "skip-cert-verify", "udp"}
    result = {}
    for item in config.get("proxies") or []:
        if not isinstance(item, dict) or item.get("type") != "anytls" or item.keys() - allowed:
            continue
        name, host, password = (item.get(k) for k in ("name", "server", "password"))
        sni = item.get("sni", host)
        if not all(isinstance(x, str) and x.strip() for x in (name, host, password, sni)):
            continue
        if not isinstance(item.get("port"), int) or not 0 < item["port"] < 65536:
            continue
        if any(not c.isprintable() for c in name) or len(name) > 80:
            continue
        node = Node(
            name,
            host,
            item["port"],
            sni,
            item.get("skip-cert-verify") is not True,
            hashlib.sha256(password.encode()).digest(),
        )
        result[node.key] = node
    return list(result.values())


_HEADER = struct.Struct("!BIH")
_SETTINGS, _OPEN, _DATA, _CLOSE, _ALERT, _ACK, _PING, _PONG = 4, 1, 2, 3, 5, 7, 8, 9


def _frame(cmd, stream, data=b""):
    return _HEADER.pack(cmd, stream, len(data)) + data


class Stream:
    """Expose the StreamReader/Writer operations used by Pyrogram's TCP transport."""

    def __init__(self, reader, writer):
        self.reader = reader
        self.writer = writer
        self.remaining = 0

    async def read(self, size):
        try:
            while not self.remaining:
                header = await self.reader.readexactly(_HEADER.size)
                cmd, stream, length = _HEADER.unpack(header)
                if cmd == _DATA and stream == 1:
                    self.remaining = length
                    continue
                await self.reader.readexactly(length)
                if cmd in (_ALERT, _CLOSE) or (cmd == _ACK and length):
                    return b""
                if cmd == _PING:
                    self.writer.write(_frame(_PONG, stream))
                    await self.writer.drain()
            data = await self.reader.read(min(size, self.remaining))
            self.remaining -= len(data)
            return data
        except asyncio.IncompleteReadError:
            return b""

    def write(self, data):
        for i in range(0, len(data), 65535):
            self.writer.write(_frame(_DATA, 1, data[i : i + 65535]))

    async def drain(self):
        await self.writer.drain()

    def close(self):
        self.writer.close()

    async def wait_closed(self):
        await self.writer.wait_closed()


async def open_media(node, destination):
    """Establish one stream, scoped to the Telegram DC address supplied by Pyrogram."""
    ip = ipaddress.ip_address(destination[0])
    if not ip.is_global or destination[1] != 443:
        raise OSError("Unsupported media destination")
    context = (
        ssl.create_default_context() if node.verify else ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    )
    if not node.verify:
        # Explicitly configured by this node in Clash. Never change global TLS settings.
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    reader, writer = await asyncio.open_connection(
        node.host, node.port, ssl=context, server_hostname=node.sni
    )
    try:
        writer.write(node.token + struct.pack("!H", 30) + bytes(30))
        address = bytes([1 if ip.version == 4 else 4]) + ip.packed + struct.pack("!H", 443)
        writer.write(
            _frame(_SETTINGS, 0, b"v=2\nclient=telegram-media-downloader/2")
            + _frame(_OPEN, 1)
            + _frame(_DATA, 1, address)
        )
        await writer.drain()
        return Stream(reader, writer)
    except BaseException:
        writer.close()
        raise
