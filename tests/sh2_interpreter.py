"""A small SH-2 interpreter, for running one routine of the ECM's real program (W11).

Enough of the instruction set to run the factory service dispatchers, UpRev's patch
and CANary's own receiver against a flash image: no interrupts, no peripherals, no
timing. An
instruction it does not know raises, so a test can never pass on code that was
skipped. Routines are entered with :meth:`Sh2.call`; a callee that needs
hardware is replaced through ``stubs``.
"""

from __future__ import annotations

from collections.abc import Callable

_M32 = 0xFFFFFFFF
_RETURN = 0xDEAD0000


def _sign(value: int, bits: int) -> int:
    value &= (1 << bits) - 1
    return value - (1 << bits) if value >> (bits - 1) else value


class Sh2:
    def __init__(self, rom: bytes) -> None:
        self.rom = rom
        self.ram: dict[int, int] = {}
        self.r = [0] * 16
        self.r[15] = 0xFFFF7FFC
        self.pr = self.gbr = self.t = self.macl = 0
        self.sr = 0xF0  # the T bit is kept apart, in ``t``
        #: Every byte stored, in order: address, value.
        self.writes: list[tuple[int, int]] = []
        #: Address of a callee -> what to do instead; it then returns.
        self.stubs: dict[int, Callable[[Sh2], None]] = {}
        #: Instructions run, for bounding how long a routine takes.
        self.executed = 0

    def load(self, address: int, size: int) -> int:
        address &= _M32
        if address % size:
            raise ValueError(f"misaligned {size}-byte read at 0x{address:08X}")
        value = 0
        for k in range(size):
            at = address + k
            value = value << 8 | (self.rom[at] if at < len(self.rom) else self.ram.get(at, 0))
        return value

    def store(self, address: int, size: int, value: int) -> None:
        address &= _M32
        if address % size:
            raise ValueError(f"misaligned {size}-byte write at 0x{address:08X}")
        if address < len(self.rom):
            raise ValueError(f"write to flash at 0x{address:08X}")
        for k in range(size):
            byte = value >> (8 * (size - 1 - k)) & 0xFF
            self.ram[address + k] = byte
            self.writes.append((address + k, byte))

    def call(self, address: int, limit: int = 200_000) -> None:
        self.pr, pc = _RETURN, address
        for _ in range(limit):
            if pc == _RETURN:
                return
            if pc in self.stubs:
                self.stubs[pc](self)
                pc = self.pr
                continue
            jump = self._execute(pc)
            if jump is None:
                pc += 2
                continue
            target, delayed = jump
            if delayed and self._execute(pc + 2) is not None:
                raise ValueError(f"a branch in the delay slot at 0x{pc + 2:X}")
            pc = target
        raise RuntimeError(f"still running after {limit} instructions")

    def _execute(self, pc: int) -> tuple[int, bool] | None:  # noqa: PLR0911, PLR0912, PLR0915
        """Run one instruction; ``(target, has a delay slot)`` when it branches."""
        self.executed += 1
        op = self.load(pc, 2)
        r, top, n, m, low, d8 = self.r, op >> 12, op >> 8 & 15, op >> 4 & 15, op & 15, op & 255
        size = 1 << (low & 3) if low & 3 != 3 else 0

        def put(register: int, value: int) -> None:
            r[register] = value & _M32

        match top:
            case 0x0 if low in (4, 5, 6):
                self.store(r[0] + r[n], size, r[m])
            case 0x0 if low in (0xC, 0xD, 0xE):
                put(n, _sign(self.load(r[0] + r[m], size), 8 * size))
            case 0x0 if op == 0x0009:
                pass
            case 0x0 if op == 0x000B:
                return self.pr, True
            case 0x0 if low == 7:
                self.macl = (r[n] * r[m]) & _M32
            case 0x0 if d8 == 0x02:
                put(n, self.sr | self.t)
            case 0x0 if d8 == 0x12:
                put(n, self.gbr)
            case 0x0 if d8 == 0x1A:
                put(n, self.macl)
            case 0x0 if d8 == 0x29:
                put(n, self.t)
            case 0x1:
                self.store(r[n] + 4 * low, 4, r[m])
            case 0x2 if low <= 2:
                self.store(r[n], size, r[m])
            case 0x2 if low in (4, 5, 6):
                value = r[m]
                put(n, r[n] - size)
                self.store(r[n], size, value)
            case 0x2 if low == 8:
                self.t = int(r[n] & r[m] == 0)
            case 0x2 if low == 9:
                put(n, r[n] & r[m])
            case 0x2 if low == 0xA:
                put(n, r[n] ^ r[m])
            case 0x2 if low == 0xB:
                put(n, r[n] | r[m])
            case 0x2 if low == 0xE:
                self.macl = (r[n] & 0xFFFF) * (r[m] & 0xFFFF)
            case 0x3 if low == 0:
                self.t = int(r[n] == r[m])
            case 0x3 if low == 2:
                self.t = int(r[n] >= r[m])
            case 0x3 if low == 3:
                self.t = int(_sign(r[n], 32) >= _sign(r[m], 32))
            case 0x3 if low == 6:
                self.t = int(r[n] > r[m])
            case 0x3 if low == 7:
                self.t = int(_sign(r[n], 32) > _sign(r[m], 32))
            case 0x3 if low == 8:
                put(n, r[n] - r[m])
            case 0x3 if low == 0xC:
                put(n, r[n] + r[m])
            case 0x4:
                return self._execute_4(op, n, pc)
            case 0x5:
                put(n, self.load(r[m] + 4 * low, 4))
            case 0x6 if low <= 2:
                put(n, _sign(self.load(r[m], size), 8 * size))
            case 0x6 if low == 3:
                put(n, r[m])
            case 0x6 if low in (4, 5, 6):
                address = r[m]
                put(m, address + size)
                put(n, _sign(self.load(address, size), 8 * size))
            case 0x6 if low == 7:
                put(n, ~r[m])
            case 0x6 if low == 8:
                put(n, r[m] & 0xFFFF0000 | (r[m] & 0xFF) << 8 | r[m] >> 8 & 0xFF)
            case 0x6 if low == 0xC:
                put(n, r[m] & 0xFF)
            case 0x6 if low == 0xD:
                put(n, r[m] & 0xFFFF)
            case 0x6 if low in (0xE, 0xF):
                put(n, _sign(r[m], 8 << (low - 0xE)))
            case 0x7:
                put(n, r[n] + _sign(d8, 8))
            case 0x8 if n <= 1:
                self.store(r[m] + (low << n), 1 << n, r[0])
            case 0x8 if n in (4, 5):
                width = 1 << (n - 4)
                put(0, _sign(self.load(r[m] + low * width, width), 8 * width))
            case 0x8 if n == 8:
                self.t = int(r[0] == _sign(d8, 8) & _M32)
            case 0x8 if n in (9, 0xB, 0xD, 0xF):
                if bool(self.t) == (n in (9, 0xD)):
                    return pc + 4 + 2 * _sign(d8, 8), n >= 0xD
            case 0x9:
                put(n, _sign(self.load(pc + 4 + 2 * d8, 2), 16))
            case 0xA | 0xB:
                if top == 0xB:
                    self.pr = pc + 4
                return pc + 4 + 2 * _sign(op, 12), True
            case 0xC if n <= 2:
                self.store(self.gbr + (d8 << n), 1 << n, r[0])
            case 0xC if 4 <= n <= 6:
                width = 1 << (n - 4)
                put(0, _sign(self.load(self.gbr + d8 * width, width), 8 * width))
            case 0xC if n == 8:
                self.t = int(r[0] & d8 == 0)
            case 0xC if n == 9:
                put(0, r[0] & d8)
            case 0xC if n == 0xA:
                put(0, r[0] ^ d8)
            case 0xC if n == 0xB:
                put(0, r[0] | d8)
            case 0xC if n == 0xD:
                at = self.gbr + r[0]
                self.store(at, 1, self.load(at, 1) & d8)
            case 0xC if n == 0xF:
                at = self.gbr + r[0]
                self.store(at, 1, self.load(at, 1) | d8)
            case 0xD:
                put(n, self.load((pc & ~3) + 4 + 4 * d8, 4))
            case 0xE:
                put(n, _sign(d8, 8))
            case _:
                raise NotImplementedError(f"0x{pc:X}: {op:04x}")
        return None

    def _execute_4(self, op: int, n: int, pc: int) -> tuple[int, bool] | None:
        r = self.r
        shifts = {0x00: 1, 0x08: 2, 0x18: 8, 0x28: 16, 0x01: -1, 0x09: -2, 0x19: -8, 0x29: -16}
        match op & 0xFF:
            case 0x00 | 0x01 | 0x08 | 0x09 | 0x18 | 0x19 | 0x28 | 0x29 as kind:
                by = shifts[kind]
                if kind <= 1:
                    self.t = r[n] >> 31 if kind == 0 else r[n] & 1
                r[n] = (r[n] << by if by > 0 else r[n] >> -by) & _M32
            case 0x10:
                r[n] = (r[n] - 1) & _M32
                self.t = int(r[n] == 0)
            case 0x11:
                self.t = int(_sign(r[n], 32) >= 0)
            case 0x15:
                self.t = int(_sign(r[n], 32) > 0)
            case 0x0E:
                self.sr, self.t = r[n] & 0x3F2, r[n] & 1
            case 0x12 | 0x13 | 0x22 as kind:
                r[n] = (r[n] - 4) & _M32
                self.store(r[n], 4, {0x12: self.macl, 0x13: self.gbr, 0x22: self.pr}[kind])
            case 0x16:
                self.macl = self.load(r[n], 4)
                r[n] = (r[n] + 4) & _M32
            case 0x17:
                self.gbr = self.load(r[n], 4)
                r[n] = (r[n] + 4) & _M32
            case 0x26:
                self.pr = self.load(r[n], 4)
                r[n] = (r[n] + 4) & _M32
            case 0x1E:
                self.gbr = r[n]
            case 0x0B:
                self.pr = pc + 4
                return r[n], True
            case 0x2B:
                return r[n], True
            case _:
                raise NotImplementedError(f"0x{pc:X}: {op:04x}")
        return None
