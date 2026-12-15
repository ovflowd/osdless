"""A fake IOKit for osdless's macOS tests: the External DCPAVServiceProxy services and the DDC/CI chip behind them.

It answers Get VCP and capabilities requests from a monitor fixture (the shape of an `osdless report`) with
the packets a DDC/CI monitor sends, applies a Set VCP to its registers (which the monitor does not answer),
and keeps every packet osdless writes and when. Anything osdless must never do lands in `violations`: a
request other than Get VCP, Set VCP or capabilities, a never-send or never-write code, a bad checksum or
length, or transactions closer than DDC/CI allows. The lists here are written out on their own
rather than imported, so a mistake in osdless's lists cannot hide here too.
"""

from __future__ import annotations

import time
from typing import Any

NEVER_SEND = {0x01, 0x04, 0x05, 0x06, 0x08, 0x0A, 0xB0, 0xEC, 0xFE, 0xDD, 0xE8, 0xEB}
NEVER_WRITE = {0x10, 0xFC, 0xE2, 0xC5, 0xD6, 0xED, 0x47, 0xF2}
GET_VCP = 0x01
SET_VCP = 0x03
CAPS_REQUEST = 0xF3


def checksum(seed: int, data: bytes) -> int:
    for byte in data:
        seed ^= byte
    return seed


def reply(body: list[int]) -> bytes:
    return bytes([*body, checksum(0x50, bytes(body))])


def countdown(table: dict[Any, int], key: Any) -> bool:
    """True if the scenario table says this reply should be garbled; -1 means always."""
    left = table.get(key, 0)
    if left == 0:
        return False
    if left > 0:
        table[key] = left - 1
    return True


class FakeIoKit:
    def __init__(self, fixture: dict[str, Any], *, proxies: int = 1, gap: float = 0.05, wait: float = 0.04) -> None:
        self.caps = fixture["capabilities"].encode()
        self.regs = {int(code, 16): reg for code, reg in fixture["registers"].items()}
        self.proxies = proxies
        self.gap = gap
        self.wait = wait
        self.packets: list[bytes] = []
        self.violations: list[str] = []
        # Replies to garble, by VCP code or by capabilities offset ("caps", offset).
        self.garble: dict[Any, int] = {}
        # A monitor that takes a Set VCP and changes nothing.
        self.ignore_sets = False
        # Seconds after a Set VCP during which the monitor does not answer, as the PG39WCDM does
        # after a Power Setting switch.
        self.silent_after_set = 0.0
        self._silent_until = 0.0
        self._pending = b""
        self._written = 0.0
        self._read = 0.0

    def external_services(self) -> list[int]:
        return list(range(1, self.proxies + 1))

    def write_i2c(self, service: int, packet: bytes, *, writes: bool = False) -> int:
        now = time.monotonic()
        if self._read and now - self._read < self.gap:
            self.violations.append(f"a request {now - self._read:.3f} s after the last reply")
        self._written = now
        packet = bytes(packet)
        self.packets.append(packet)
        self._pending = b""
        if packet[0] != 0x80 | (len(packet) - 2):
            self.violations.append(f"bad length byte in {packet.hex(' ')}")
        if checksum(0x6E ^ 0x51, packet[:-1]) != packet[-1]:
            self.violations.append(f"bad checksum in {packet.hex(' ')}")
        if packet[1] == GET_VCP and len(packet) == 4:
            code = packet[2]
            if code in NEVER_SEND:
                self.violations.append(f"Get VCP 0x{code:02X}")
            self._pending = self.vcp(code)
        elif packet[1] == CAPS_REQUEST and len(packet) == 5:
            self._pending = self.fragment(packet[2] << 8 | packet[3])
        elif packet[1] == SET_VCP and len(packet) == 6:
            code = packet[2]
            if code in NEVER_SEND or code in NEVER_WRITE:
                self.violations.append(f"Set VCP 0x{code:02X}")
            elif code in self.regs and not self.ignore_sets:
                self.regs[code] = (packet[3] << 8 | packet[4], self.regs[code][1])
            self._silent_until = now + self.silent_after_set
        else:
            self.violations.append(f"request {packet.hex(' ')}")
        return 0

    def read_i2c(self, service: int, size: int) -> tuple[int, bytes]:
        now = time.monotonic()
        if now - self._written < self.wait:
            self.violations.append(f"a reply read {now - self._written:.3f} s after its request")
        self._read = now
        data, self._pending = self._pending, b""
        if now < self._silent_until:
            data = b""
        return 0, data.ljust(size, b"\0")[:size]

    def vcp(self, code: int) -> bytes:
        reg = self.regs.get(code)
        if reg is None:
            data = reply([0x6E, 0x88, 0x02, 0x01, code, 0, 0, 0, 0, 0])
        else:
            cur, mx = reg
            data = reply([0x6E, 0x88, 0x02, 0x00, code, 0x00, mx >> 8, mx & 0xFF, cur >> 8, cur & 0xFF])
        return garbled(data) if countdown(self.garble, code) else data

    def fragment(self, offset: int) -> bytes:
        chunk = self.caps[offset : offset + 32]
        data = reply([0x6E, 0x80 | (3 + len(chunk)), 0xE3, offset >> 8, offset & 0xFF, *chunk])
        return garbled(data) if countdown(self.garble, ("caps", offset)) else data

    def requests(self, opcode: int, code: int | None = None) -> list[bytes]:
        return [p for p in self.packets if p[1] == opcode and (code is None or p[2] == code)]


def garbled(data: bytes) -> bytes:
    return data[:-1] + bytes([data[-1] ^ 0xFF])
