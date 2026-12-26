# CANary-PWR supervisor firmware

Firmware for the STM32G031K8 on CANary-PWR rev 1.0 (`docs/CANary-PWR-Spec.md`
§P7), and the Pi-side tool that flashes and reads it. Built and run on the Pi;
no SWD probe is needed at any step, including the one-time option-byte change.

**Firmware 0.2 decides when the Pi has power. It has not run on a board yet**:
the board still has 0.1, which reports and switches nothing. Its first run is
[BENCH-TEST-0.2.md](BENCH-TEST-0.2.md).

- **Parks.** When the Pi has shut down it cuts the 5 V, waits for the CAN bus to
  be quiet for a minute, and sleeps (Stop 1, awake a few ms every 2 s).
- **Wakes** the Pi on 3 s of CAN traffic, on the battery rising to charging
  voltage, on SW1, or on 12 V coming back after an unplug.
- **Refuses a CAN wake below 11.8 V.** SW1 and the alternator still work.
- **Tells a crank from an unplug.** A dip up to 5 s is carried and recorded; near
  0 V, a longer dip, or a bank down to its reserve pulls `~PWR_FAIL` low.
- **Restarts a hung Pi**, once the Pi has armed it with a heartbeat.
- **Default-on.** PB0 is driven only to switch the 5 V off. A reset, a fault, a
  hang (the independent watchdog, 8 s) or the bootloader all leave it on.

It serves all of that, and the measurements 0.1 made, on I²C1 at **0x2E**. It
never writes the LTC3350.

LEDs: both on for the first second, then **green** blinks 100 ms a second
(solid while SW1 is held, a faint wink every 2 s while parked) and **red** is on
while the input is low or the INA226 or LTC3350 does not answer.

## Files

| Path | What it is |
|---|---|
| `src/regs.h` | The register map the Pi reads: the one copy of the contract. The C struct is checked against it at compile time and `pwr_tool.py` parses it at run time. |
| `src/supervisor.c`, `src/supervisor.h` | Every decision and every threshold, with no hardware in it. `tests/test_pwr_supervisor.py` compiles this same file for the laptop and plays the truck. |
| `src/main.c`, `src/startup.c`, `src/board.h` | The hardware around it. HSI16, no PLL; I2C1 target (PB6/PB7) for the Pi, I2C2 controller (PA11/PA12) for the private bus. |
| `stm32g031k8.ld` | Link map. `.fw_tag` ("CANary-PWR fw") sits at 0xC0, right after the vectors, and the tool refuses an image without it. |
| `ram/helper.c`, `ram/helper.h`, `ram/helper.ld` | The RAM helper. The ST bootloader loads it at 0x20001000 and runs it with Go: one build clears nBOOT_SEL, the other samples BOOT0 and the button. It reports through status words at 0x20001E00, which the Pi reads back through the bootloader. |
| `pwr_tool.py` | Pi-side tool, standard library only. It drives GPIO27 (`PI_BOOT0`) and GPIO24 (`PI_NRST`) around stm32flash, which speaks the AN4221 bootloader protocol. Anything that resets the MCU refuses while a capture is recording. |
| `vendor/st`, `vendor/arm` | CMSIS device header (STMicroelectronics/cmsis-device-g0 v1.4.5) and core headers (ARM-software/CMSIS_5 5.9.0), unmodified, Apache-2.0 (licences alongside). |

## Build

With `gcc-arm-none-eabi`, on the Pi (Debian) or the laptop (Ubuntu
15:13.2.rel1-2, GCC 13.2.1, built 0.2 without warnings). Flashing is the Pi's job
and needs `stm32flash`:

```bash
cd ~/canary/hardware/canary-pwr-firmware
make            # build/pwr.bin, build/ram-boot-sel.bin, build/ram-pins.bin
```

`PWR_REG_BUILD_ID` carries the checkout's short commit hash, so `status` shows
which commit is on the board. Commit first: it cannot tell a clean checkout from
an edited one.

## Bringing up a new board

Every step is safe with the Pi powered from PWR. In reset or in the
bootloader, the MCU's pins float and the pull-downs keep the buck on.

```bash
python3 pwr_tool.py info --stay        # bootloader 0x56, option bytes, flash blank
python3 pwr_tool.py probe-pins         # GPIO27 reaches BOOT0, GPIO24 resets the MCU
python3 pwr_tool.py boot-sel           # dry run: shows the one-bit plan
python3 pwr_tool.py boot-sel --yes     # nBOOT_SEL 1 -> 0, checked after the reload
python3 pwr_tool.py flash              # write build/pwr.bin, verify, start it
python3 pwr_tool.py check-reentry      # back into the bootloader by pins and by command
python3 pwr_tool.py status             # what the board sees
```

**Why `boot-sel` comes first.** A new STM32G0 ships with `nBOOT_SEL = 1`,
which makes it ignore the BOOT0 pin. A blank chip still starts its bootloader
(AN2606 pattern 11), but once the flash holds code the Pi's GPIO27 could no
longer bring it back: only the firmware's own command or an SWD probe could.
`flash` refuses while `nBOOT_SEL` is 1. `boot-sel` loads the RAM helper, which
runs ST's own option-byte sequence (the G0 HAL's unlock, OPTR write, OPTSTRT
and OBL_LAUNCH). It first refuses unless readout protection is level 0
(0xAA), BOOT_LOCK is clear and the new word differs in nBOOT_SEL only: 0xCC
in the RDP byte would lock the chip for good. Afterwards the tool reads the
whole option area back through the bootloader and fails unless OPTR is the
planned word and every other option register is unchanged.

## What the first board taught (2026-11-20)

- **FLASH_OPTR reads back the value loaded at the last option-byte load, not
  the value just written.** The helper's first version refused because a
  read-back straight after the write returned the old word. ST's
  `HAL_FLASHEx_OBGetConfig` warns of exactly this. The helper now only records
  that read, and the check happens after the reload.
- **OPTSTRT rewrites every option word from the registers**, which read their
  reserved bits as 0, so the factory `0xFF00FF3F` (WRP1AR) is stored as
  `0x0000001F` afterwards with the same settings. `option_settings()` compares
  implemented bits only. The before/after dumps are fixtures in
  `tests/test_pwr_tool.py`.
- **The first reset after flashing came straight up in the firmware**, so
  `start_app()`'s fallback to the bootloader's Go was not needed. It stays for
  a part that keeps PROGEMPTY latched. The firmware also clears PROGEMPTY at
  start.
- **The TCAN1043 shows RXD and nFAULT low** with EN and nSTB left undriven
  (their internal pull-downs): that is its wake-request flag after power-up,
  not a fault. The supervisor firmware will clear it when it takes the pins.
- **With the Pi off, the MCU side of the TCA9511A sits low**: R34/R35 pull up
  to the Pi's 3V3. The supervisor firmware should stop its I2C1 target while
  `PI_3V3_SENSE` is low.

First board's readings, parked with the cap bank fitted: Pi 5 V 5.06–5.10 V
at 0.66–1.06 A; VIN 12.19 V (MCU ADC) and 12.28 V (LTC3350); VCAP 10.01 V with
cells 2.495–2.500 V; charger `stepdown cv cappg`; LTC3350 die 43.7 °C; main
loop 1.85 kHz, about 940 INA226 bus readings a second.

## Not done yet

- **0.2 on hardware**: all of BENCH-TEST-0.2.md.
- The spec's second option change, hardware IWDG (`IWDG_SW = 0`). The firmware
  starts the watchdog itself; the option would also cover a crash before that.
- LTC3350 configuration (§P9), the bank-discharge command and the no-bank flag
  (§P7).
- `vehicle_state` still takes its supply voltage from the HAT, which sits behind
  the hold-up bank, not from this board.
- The parked battery history is shown (`status`, `GET /control/power`), not
  stored on the Pi.
