"""The interpreter's own known answers: the divide steps the factory lookups are built on."""

from __future__ import annotations

import random
import struct

from tests.sh2_interpreter import Sh2

_RTS = [0x000B, 0x0009]
#: r4 / r5, 32 by 32 bits: the shift-and-divide loop, quotient in r4, partial remainder in r2.
_UDIV = [0xE200, 0x0019, *([0x4424, 0x3254] * 32), 0x4424, 0x6043, *_RTS]


def run(code: list[int], **registers: int) -> Sh2:
    cpu = Sh2(struct.pack(f">{len(code)}H", *code))
    for name, value in registers.items():
        cpu.r[int(name[1:])] = value
    cpu.call(0)
    return cpu


def test_the_divide_steps_divide() -> None:
    draw = random.Random(3)  # noqa: S311
    pairs = [(draw.getrandbits(32), draw.getrandbits(bits)) for bits in (4, 8, 16, 31) * 60]
    for dividend, divisor in [*pairs, (0, 7), (0xFFFFFFFF, 1), (6, 7)]:
        if divisor:
            assert run(_UDIV, r4=dividend, r5=divisor).r[0] == dividend // divisor


def test_a_long_product_and_its_halves() -> None:
    # dmuls.l r4,r5; sts mach,r0; sts macl,r1
    signed = run([0x354D, 0x000A, 0x011A, *_RTS], r4=0xFFFFFFFE, r5=3)
    assert (signed.r[0], signed.r[1]) == (0xFFFFFFFF, 0xFFFFFFFA)
    unsigned = run([0x3545, 0x000A, 0x011A, *_RTS], r4=0xFFFFFFFE, r5=3)
    assert (unsigned.r[0], unsigned.r[1]) == (2, 0xFFFFFFFA)


def test_carries() -> None:
    # clrt; addc r4,r5; mov r5,r0; movt r1
    added = run([0x0008, 0x354E, 0x6053, 0x0129, *_RTS], r4=0xFFFFFFFF, r5=2)
    assert (added.r[0], added.r[1]) == (1, 1)
    # sett; subc r4,r5
    taken = run([0x0018, 0x354A, 0x6053, 0x0129, *_RTS], r4=5, r5=5)
    assert (taken.r[0], taken.r[1]) == (0xFFFFFFFF, 1)
