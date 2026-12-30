"""A stand-in for the Rust acquisition programs (``rust/canary_acq``): the
server half of ``src.collection.acquisition_client``, on a real Unix socket.

The programs themselves are tested in Rust. Both sides are held to the bytes in
``tests/fixtures/acq_wire``.
"""

from __future__ import annotations

import asyncio
import socket
import struct
from pathlib import Path
from typing import Any

from src.collection.acquisition_client import Packet, Program
from src.paths import REPO_ROOT
from tests.waits import HANG_GUARD_SECONDS

ANY_AGE = 0xFFFF_FFFF
HELLO, BATCH = 0, 1
SUBSCRIBE, ACK, LATEST, CONFIGURE = 1, 2, 3, 4


def wire(name: str) -> dict[str, bytes]:
    """The packets in one of the shared fixtures, by name."""
    path = REPO_ROOT / "tests" / "fixtures" / "acq_wire" / name
    lines = (line.split() for line in path.read_text().splitlines())
    return {key: bytes.fromhex(data) for key, data in lines}


def packet(records: list[Any], first_seq: int = 0, **header: Any) -> Packet:
    values = {
        "lost_reading": 0,
        "overrun": 0,
        "expired": 0,
        "pending": 0,
        "link_up": True,
        "realtime": False,
        "instance": 1,
        "capacity": 1000,
    }
    return Packet(first_seq=first_seq, records=records, **{**values, **header})


def encode(program: Program, packet: Packet, kind: int = BATCH, version: int = 1) -> bytes:
    head = struct.pack(
        "<HHI5QIIQQ",
        version,
        kind,
        len(packet.records),
        packet.first_seq,
        packet.next_seq,
        packet.lost_reading,
        packet.overrun,
        packet.expired,
        packet.pending,
        packet.link_up | packet.realtime << 1,
        packet.instance,
        packet.capacity,
    )
    return head + b"".join(program.record.pack(*record) for record in packet.records)


class AcquisitionServer:
    """One connection at a time, and it says only what a test tells it to."""

    def __init__(self, program: Program, path: Path) -> None:
        self.program = program
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
        self._listener.bind(str(path))
        self._listener.listen(4)
        self._listener.setblocking(False)
        self._path = path
        self._client: socket.socket | None = None
        #: The body of the last connection's CONFIGURE, if it sent one.
        self.setup: bytes | None = None

    async def subscription(self, hello: Packet, **encoding: int) -> int:
        """Accept the daemon, answer its subscription, and return the age it
        asked for in milliseconds."""
        self._client, _ = await asyncio.wait_for(
            asyncio.get_running_loop().sock_accept(self._listener), HANG_GUARD_SECONDS
        )
        self.setup = None
        kind, age, _seq, body = await self._request()
        if kind == CONFIGURE:
            self.setup = body
            kind, age, _seq, body = await self._request()
        assert (kind, body) == (SUBSCRIBE, b"")
        await self._send(encode(self.program, hello, **{"kind": HELLO, **encoding}))
        return age

    async def send(self, packet: Packet) -> None:
        await self._send(encode(self.program, packet))

    async def acknowledged(self) -> int:
        kind, _arg, seq, _body = await self._request()
        assert kind == ACK
        return seq

    def unread(self) -> bool:
        assert self._client is not None
        try:
            return bool(self._client.recv(64, socket.MSG_PEEK))
        except BlockingIOError:
            return False

    async def _send(self, data: bytes) -> None:
        assert self._client is not None
        await asyncio.get_running_loop().sock_sendall(self._client, data)

    async def _request(self) -> tuple[int, int, int, bytes]:
        assert self._client is not None
        data = await asyncio.wait_for(
            asyncio.get_running_loop().sock_recv(self._client, 256), HANG_GUARD_SECONDS
        )
        version, kind, arg, seq = struct.unpack_from("<HHIQ", data)
        assert version == 1
        return kind, arg, seq, data[16:]

    def hang_up(self) -> None:
        if self._client is not None:
            self._client.close()

    def close(self) -> None:
        self.hang_up()
        self._listener.close()
        self._path.unlink()


__all__ = ["ANY_AGE", "AcquisitionServer", "encode", "packet", "wire"]
