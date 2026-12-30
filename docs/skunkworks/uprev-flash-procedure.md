# How UpRev flashes the Xterra ECM, as observed

What UpRev does on the wire when the operator flashes a ROM, from three
recorded flashes: 2026-09-20 (a USB capture of UpRev's cable,
`uprev-flash-20260920.md`), 2026-10-04 (candump) and 2026-11-11 (candump plus
the daemon's K-line sniffer). The three agree step for step. This is the
reference for recording and verifying the next flash, and the groundwork for
CANary doing one itself.

**Flashing stays with UpRev.** Nothing here was sent by CANary, and nothing
here changes AGENTS.md: a non-volatile write needs the operator's explicit
permission for that write, key on, engine off.

## The sequence

Times are the 2026-11-11 flash (UTC); the K-line column is what
`source = 'kline'` holds in session `2026-11-11T173212`.

| When | Where | What |
|---|---|---|
| connected | K-line | UpRev polls DID 0x1103 at about 3.6 Hz the whole time it is connected (2,778 frames from 17:37:51). |
| operator starts the flash | CAN 0x7E0 | Pre-checks (10-04 capture; this one started later): `10 FB`, then `23` reads of 16 bytes at 0x080000, 0x0C0000 and 0x020004, and one at 0x100000 that the ECM refuses (`7F 23 22`, past the end of flash). |
| 17:44:15 | K-line | Polling stops. Four wake-up attempts, the last answered at 17:44:21.5. |
| 17:44:21.6 | K-line | `A0 84 D8 F0 0D` → `E0 84`: an EEPROM word write, record 0xD8 = 0xF00D (inferred), which the ECM itself never reads (`A0 34 …` is refused first). `27 03` → a 4-byte seed, `27 04` + 4-byte key → `67 02`. `34 80` → `74 80`; the ECM's download entry then zeroes its RAM up to `0xFFFF6AC7`, battery-backed learning included. |
| 17:44:21.8 – 28.5 | K-line | The loader: 132 `36` blocks of 32 bytes, numbered 0–131, each acknowledged `76`. 4,224 bytes in 6.7 s. Its sha256 is `ca8f06a0…f959406c`, the same bytes as on 2026-09-20. The ECM's own program stops as the upload begins: its broadcast frames (0x23D and the rest) leave the bus (on 2026-10-04, 6.9 s before the loader's first CAN frame). |
| 17:44:28.58 | K-line | `37` + 3 bytes → `7F 37 78` (pending) → `77`. `BF 00` → `FF 00` (acknowledged only), `BF 01` → `FF 01`, which makes the ECM's download loop jump to the uploaded code at `0xFFFF84A0`. The loader is now running. |
| 17:44:28.63 | CAN 0x742 / 0x762 | `04` → `04 00 00 26 1C`; `65` → `65`. |
| 17:44:28.65 – 29.20 | CAN | Sixteen range CRCs (`20`) over the whole image: eight 4 KiB spans, 0x8000–0x1FFFF, then seven 128 KiB spans. All sixteen matched the image that was running. |
| 17:44:29.21 – 30.13 | CAN | Erase sector 15 (0xE0000–0xFFFFF, 0.28 s), then sector 8 (0x8000–0x1FFFF, 0.64 s). Only those two, every time. |
| 17:44:30.15 – 33.63 | CAN, data on 0x743 | Eight pages of 8 KiB. Per page: `64`, 1,024 raw frames on 0x743 in 0.38 s, `22` → the loader's CRC-32 of what it received, `55 <address>` → programmed. Pages 0x8000, 0xA000, 0xC000, 0xE000, 0x10000, 0xE0000, 0xE2000, 0xFE000. The other twenty pages of the two sectors are blank (0xFF) and are not sent. |
| 17:44:33.64 – 34.19 | CAN | The same sixteen range CRCs again. All sixteen matched the new image. **The last reply is the flash boundary: 17:44:34.185467Z.** |
| 17:44:34.19 | CAN | `67` + the CRC-32 of the whole 1 MiB image → `67 00` after 0.45 s. The ECM's program restarts and its broadcast frames return. |
| 17:44:35.7 – 42.1 | CAN 0x7E0 | UpRev asks the operator to switch the ignition off and polls `10 85` every 78 ms until the ECM stops answering. |
| 17:44:42.1 – 53.5 | — | Ignition off (ECM silent for 11 s). UpRev waits, then asks for ignition on. |
| 17:44:53.5 | CAN 0x7E0 | ECM back. `10 FB`, `10 C0`, then `14 FF 00` → `54 FF 00`: **UpRev clears the ECM's trouble codes.** |
| 17:44:58.4 | CAN 0x742 | `66`, no reply (nothing is listening by then). |
| 17:45:01 | CAN 0x7E0, then K-line | Identification again (`21 10` reads `1ZS44A00000`), and K-line polling resumes. |

From the first K-line wake-up to the last CRC is 13 seconds; flash memory is
being erased or written for 4.4 of them.

## Can it be flashed with the engine running?

Not usefully, and the ECM appears to refuse. Read from the firmware 2026-12-29, never
tried on a running engine.

- **The engine would stop.** The ECM's own program, which runs fuel and spark, ends when
  the loader upload begins (17:44:21.8 above), before anything is erased.
- **The unlock refuses.** The seed handler (`FUN_00034398`) checks bit 5 of `0xFFFF282C`
  and answers `7F 27 94` when it is set. That bit is set in states 2–4 of the state
  machine at `0x027CC4`, which are the engine starting or running (inferred). Below
  10.48 V it answers `7F 27 92`.
- **The download checks again.** The `34` handler (`0x035230`) tests the same bits.

CANary does not rely on this: it checks engine off and stationary itself just before the
upload.

## What a flash resets

From the firmware (`docs/ecu-firmware-analysis.md`, "What a flash or a
battery disconnect clears"); a read across a flash is still owed.

- The ECM's battery-backed RAM, exactly as a battery disconnect would. The
  `34 80` download entry zeroes it, and the restart re-initialises it.
- Long-term fuel trim, back to 0.00 (both 8 × 8 learned maps return to 1.0).
- **Not** the throttle closed positions, the pedal released positions or
  the idle-air learning. The ECM restores those from its serial EEPROM, as
  saved at the last key-off, so a flash needs none of the FSM relearns.
- The readiness monitors and stored codes, by UpRev's own `14 FF 00` after the
  key cycle. With any monitor incomplete the MIL blinks for 10 s at key-on
  (FSM EC-52), which is what the operator saw on 2026-11-11. It is not a fault.
- The calibration id does not change (`1ZS44A00000`), so it cannot be used to
  tell whether a flash happened.

## Side effects on the bus

- Another module answers on 0x763 to a few of the 0x743 data frames that happen
  to parse as a diagnostic request addressed to it (`7F xx 11`, service not supported):
  five on 2026-11-11, nine on 2026-10-04. Harmless.
- The ECM broadcasts nothing for about 13 s. Other modules may log a lost-
  communication code for it.

## Recording the next flash

1. Pi on the OBD port, key on, engine off. Arm passive mode
   (`POST /control/passive {"enabled": true}`), so CANary's own polling is off
   the bus. The daemon keeps listening on CAN and K-line.
2. **Start candump before UpRev's flash button, not after:**
   `nohup candump -L can0,0:0,#FFFFFFFF > /data/canary/flash-captures/flash-$(date -u +%Y%m%dT%H%M%SZ).candump.log &`
   (`-e` cannot be combined with `-L`). On 2026-11-11 it started 2.5 s into
   the loader upload. That lost nothing on CAN, but the pre-checks on
   0x7E0 were missed.
3. Let the flash, the ignition-off and the ignition-on finish. Stop candump
   after UpRev shows the ECU identification again, about 30 s after "done".
4. Verify on the laptop:
   `.venv/bin/python scripts/decode_uprev_flash.py CAPTURE.log --old <running>.OsirisROM --new <flashed>.OsirisROM --json evidence.json`.
   `verified` means the post-program CRCs cover the whole image and all match
   the new one. The printed `boundary` is `flashed_at`.
5. The K-line half needs nothing extra: it is in the session that was live,
   as `source = 'kline'`, `channel = 'FRAME'`.
6. Record the revision (`tune_revisions.yaml`, `afr_calibration.yaml`,
   `ecu_application_model.yaml`), disarm passive, re-arm capture autostart.
   `scripts/tune_fingerprint.py <flashed>.OsirisROM` prints the entry's
   `fingerprint` line.
7. Get the record onto the Pi: push it, then `scripts/queue_pi_update.sh`. The
   Pi updates once the truck has been parked for 10 minutes.

If steps 6 and 7 are forgotten, `/status` says so: the daemon reads the tune's
checksum words back from the ECU (`access.calibration_id.fingerprint` in
`data/dids.yaml`), and a tune its history does not have reads `registry_revision:
null` with a calibration alert. On 2026-12-28 it kept the previous tune's name for
28 hours, because UpRev never changes the calibration id.

The decoder was checked against two flashes whose answers were already on
record: it reproduces the 2026-10-04 boundary to the microsecond
(23:02:33.183902Z) with 16/16, 8/8 and 16/16, and refuses the 2026-11-11
capture when handed the wrong image.

## What CANary would still need to flash by itself

Everything UpRev sends is now on record, on both buses. What is missing is
understanding, not observation. Most of it is now closed: the security unlock,
UpRev's loader (reconstructed and verified) and the loader's command protocol
(including the `65` handshake) and, as of 2026-12-28, the `A0 84` entry step.
What is left is narrower — which flash sectors a non-map edit touches, and the
loader's exact internals if we want to rewrite it:

- **The entry gate — service 0xA0, and there is no CAN route (2026-12-28,
  bench ECU `canary-0750`).** Probed live and non-destructively: after a plain
  K-line StartCommunication the ECM answers reads but refuses both `0x10`
  (StartDiagnosticSession, every form — `10 85`, `10 85 14`, `10 C0`, `10 FB`)
  and `0x27` with `7F .. 11` *serviceNotSupported*. The only thing between
  connect and `27 03` in the recorded flashes is the `A0 84 D8 F0 0D` step, so
  **service 0xA0 is what unlocks the extended set** (`0x10`/`0x27`/`0x34`). Over
  **CAN** the ECM takes `10 85` (→`50 85`) and memory reads, but `0x27` (levels
  01/03/05) and `0x34` return `7F .. 11` even physically addressed (7E0/7E8) in
  the `10 85` session — so SecurityAccess and RequestDownload live **only on
  K-line**, and the 0x742/0x743 CAN channel is live only after the loader is
  already uploaded there. A CANary flasher must therefore start on K-line.
  Confirmed from the firmware (`~/ecu-re` NOTES F01.11 `[V]`, dispatcher
  `FUN_00030714`, 0x27 handler `FUN_00034398`): `A0 84 <rec> <hi> <lo>` is a
  single-word write to the external SPI serial EEPROM (handler `0xD986A`), and
  UpRev's `A0 84 D8 F0 0D` writes scratch record `0xD8 = 0xF00D`, which no in-ROM
  code reads — not the program/calibration flash, not a mode bit, and not any
  learned record. So it *is* a non-volatile write (hence needs the operator's
  explicit per-operation OK), but a benign marker one. The 0x27 seed handler
  gates on RAM conditions only (battery voltage, attempt counter/delay, status
  bits), not on that EEPROM write, so `A0 84` is UpRev's bookkeeping rather than
  the unlock gate. (The live `7F 27 11` was read here as session-state routing;
  it is the handler refusing a level its program does not serve, below.)
- **Service 0xA0 is also on CAN, and reads the EEPROM (2026-12-29, bench ECU).**
  It is Nissan's own service: the same handlers, byte for byte, in the bench ECM's
  factory ROM, the truck's UpRev ROM and CANary's. On CAN it needs `10 85`, then
  `10 FB`. The first request is answered `7F A0 23` (not finished); the same request
  sent again gets the data. No SecurityAccess is needed.

  | Request | What it does |
  |---|---|
  | `A0 93 <addr hi> <addr lo>` | reads 32 bytes; the chip is 4,096 bytes |
  | `A0 92 <addr hi> <addr lo>` | reads one byte |
  | `A0 82 <rec>` | reads one word, at address 2 × rec |
  | `A0 84` `88` `94` `98` | **write** a word, a block, a byte, a block |
  | `A0 81` `91` `85` `95` `96` | **overwrite the whole chip**: a test pattern, `FF`, or `FF` and then 146 default bytes |
  | `A0 61` / `A0 05` | clears the learned RAM and restarts / hangs until the watchdog resets it |

  Read on the bench: 128 `A0 93` requests take 2.9 s, two whole reads were identical,
  and `82`, `92` and `93` agreed. Records `E0`-`E8` hold the VIN, and 0-4 are the exact
  complements of `78`-`7C`, as the firmware expects. `D8`, UpRev's marker, is 0 there.
  The writes and wipes are from the code only; none was sent. **Never probe this
  service by trying sub-functions.** An EEPROM write is a non-volatile write: the
  operator's explicit permission, each time.
- **The security key — worked out (2026-12-28).** SID `0x27` level 3/4 on
  K-line uses the public **NPT_DDL** algorithm (`genkey1` → `enc1`;
  fenugrec/nissutils and nisprog, GPLv3). This ECM's scramble code (`scode`) is
  one of the 91 published keysets in that project's `keysets.csv`, stored
  big-endian in the program at ROM `0x35BD4`. It was recovered independently
  from the four recorded seed/key exchanges by a split 16-bit search
  (`mess1` fixes the scode's high word, `mess2` its low word) and reproduces all
  four, 4/4; the same value is the one found in the ROM image. A seed→key helper
  (`unlock.py`), the recovered pairs and the scode live **outside the repo** in
  `~/canary-data/ecu-seedkey/`, and the GPL reference tools are cloned at
  `~/code/nissutils` and `~/code/nisprog` — none of it committed here. A bench
  ECU may carry a different scode: read it from that ECU's own ROM at the same
  offset, or with nissutils' keyfinder, then validate against one real exchange.
  **Validated live on the bench ECU `canary-0750` (2026-12-28), zero writes.**
  Its base K-line session (after plain StartCommunication, no `A0 84`) exposes
  SecurityAccess at **level 01/02** — *not* UpRev's 3/4, which the base session
  refuses as `7F 27 11`. `27 01` → seed, `unlock.key(seed)` with the ROM-read
  scode `0x3621E84E`, `27 02` → `67 02` (unlocked). `0x10` StartDiagnosticSession
  stays `7F 10 11` even unlocked, but the flash path is unlock → `0x34`
  RequestDownload → `0x36` upload → run, never `0x10`. So the K-line unlock needs
  no EEPROM write at all; `A0 84` is purely UpRev's own marker.
  **The level belongs to the program (2026-12-29).** UpRev's patch changes the
  0x27 handler's two compares (`0x3439F` 01 → 03, `0x343A7` 02 → 04) and nothing
  else in it, so a stock ECM serves 01/02 and a patched one 03/04, still
  answering `67 01` / `67 02`. CANary asks 01, then 03 (`rom_flash.yaml`).
- **The loader — reconstructed and verified (2026-12-28).** The 4,224 bytes
  UpRev uploads are its own RAM program, and we now have them: the K-line upload
  frame is `24 36 <block#, 16-bit> <b> <32 data> <cksum>`, and the 32-byte data
  of all 132 blocks concatenates to a 4,224-byte image whose sha256 is
  `ca8f06a0…f959406c` — the hash recorded across every flash. It is SH-2 code
  (all 256 byte values present, not fill). Saved locally at
  `~/canary-data/ecu-seedkey/loader-20261228/uprev_loader.bin`, **not committed**.
  To flash ourselves we can now either (a) replay this loader with our own host,
  or (b) use/port `npkern` (`~/code/npkern`), which already implements a flash
  kernel for the SH7058 — its `platf_7055`/`pl_flash_705x_180nm` erase/write
  primitives are the brick-prone part, already solved. Running UpRev's own loader
  is fine for personal bench use but stays non-distributed.
- **The loader's command protocol — now legible.** On CAN the loader takes a
  tiny fixed command set (request on `0x742`, reply on `0x762`, bulk data on
  `0x743`), constant across all recorded flashes:

  | Cmd | Meaning | Request → reply |
  |---|---|---|
  | `04` | identify / hello | `04` → `04 00 00 26 1C` (constant id) |
  | `65` | **enter reflash mode / ready** — a no-arg handshake | `65` → `65` (bare echo) |
  | `20` | CRC a memory range (verify) | `20 <addr3> <len3>` → `20 <crc32>` |
  | *(erase)* | erase a sector | sectors 8 and 15 only, so far |
  | `64`/`22`/`55` | program a page | `64` begin, 8 KiB on `0x743`, `22 <crc32>` of what was received, `55 <addr>` programmed |
  | `67` | whole-image CRC | `67 <crc32>` → `67 00 00 00 00` on success |
  | `66` | exit / done | sent last, no reply |

  **`65` is the one that was unexplained**: it carries no argument, the loader
  echoes it unchanged, and it always sits between the identify (`04`) and the
  first range-CRC (`20`) — i.e. "host is ready, enter the reflash command loop."
  Its exact internal effect is the one thing still pending a disassembly of the
  now-recovered loader (owner-session Ghidra); the observed behaviour is enough
  to reproduce it.
- **Which sectors a different edit needs.** Every flash so far touched sectors
  8 and 15 only, because every edit was in the map slots (0xE0000) and moved
  the checksum words (0x9598, 0x95A0). An edit anywhere else has never been
  watched.

The seeds, the keys, the recovered `scode` and the loader bytes are deliberately
not in this repo. They are in the session and capture files on the Pi and the
laptop, and under `~/canary-data/ecu-seedkey/`.

## Evidence

| Flash | Capture | sha256 |
|---|---|---|
| 2026-09-20 | USB capture of UpRev's cable | `99fbd62b…f06e56` (`uprev-flash-20260920-evidence.json`) |
| 2026-10-04 | `/data/canary/re/uprev-flash-20261004/can0-20261004T230137Z.log` | `b6dc201e…699e991` |
| 2026-11-11 | `/data/canary/flash-captures/flash-20261111T174424Z.candump.log`; K-line in session `2026-11-11T173212` | `33a2974c…48b77331` (`uprev-flash-20261111-evidence.json`) |
| 2026-11-12 (ZS44A-20261111-2) | `/data/canary/flash-captures/flash-20261112T010129Z.candump.log`; K-line in session `2026-11-11T183314` | `916066c6…ad3cf462` (`uprev-flash-20261111-2-evidence.json`) |
