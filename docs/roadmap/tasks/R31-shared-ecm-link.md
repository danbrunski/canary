# R31 — One owner for the ECM link

Opened 2026-12-29 from the operator's question: "would it help to have some data bus design
so multiple software modules can access the ecm". Added at their request, to be built **after
the Tuning page panel (W11.C6)**. Nothing here is implemented.

## What is shared today, and what is not

- **Listening is shared.** Every module reads the broadcast frames from one stream.
- **Asking is not, and cannot be done by two at once.** The ECM holds one diagnostic session.
  RAM tables need session 0xFB and Mode 01 needs the default one, so they take turns whatever
  CANary does.
- **The turns are crude.** `src/collection/tx_gate.py` keeps a claim per holder: `ram_tables`,
  `rom_backup`, `memory_verify`, `ecu_flash`, `ecu_repair`, `kline`, and `foreign` for another
  tester. A claim stands the moment it is made. The polling loop finds out on its next tick,
  and everyone else sees `passive`.

## What that cost on 2026-12-29

- Pairing by the key could not finish. A RAM-table reload after each key-on looked like
  "CANary is not asking".
- A question in flight when the claim was made was lost, and its channel was then not asked
  for 30 s. A reload needs a road speed, so it waited for the very channel it had silenced.

Both are fixed where they showed (`cf1b9bb9`): pairing names the holder it waits for, and
polling ignores a miss from before a claim. Each is a rule the next module would have to know.

## Items

- [ ] **R31.1 One module owns the CAN side of the link.** A caller asks for the ECM with who it
  is, why, and how long it expects to need. It gets the link once the question in flight has
  been answered or has timed out, never in the middle of one.
- [ ] **R31.2 Short and long turns.** A RAM-table read or change takes 0.5 s; a flash or a
  backup takes minutes. Short turns queue behind each other. A long one refuses new callers and
  says who has it and since when, as `_require_free_ecm` and its likes do one by one today.
- [ ] **R31.3 Everyone can see whose turn it is.** `/status` and the vehicle state tell CANary's
  own short turn apart from the operator's passive switch and from another tester. Then the
  special case in `live_vehicle_state` (`src/dashboard/api.py`) goes away.
- [ ] **R31.4 Polling resumes where it stopped.** No channel is backed off for a turn it lost,
  without the loop comparing capture generations (`note_miss`).
- [ ] **R31.5 Move the holders over**, RAM tables first. The flash job goes last and only with
  its own tests unchanged: its guards on engine off, battery and permission stay where they are.

## Python, not a Rust service (asked 2026-12-29)

- **The time goes on waiting for the ECM.** H10's Part B already judged the poller that way. A
  faster language does not shorten an answer.
- **The trouble was in the turn-taking rules**, and the callers that need the rules (limits,
  parked checks, permission for a flash, the audit log) are all Python. A separate service would
  put a protocol between them, and add "the service died holding the ECM" as a new failure.
- **Rust fits what must happen on time whatever the daemon does**: receiving frames (H10.6,
  built) and sending one every 10 ms (H10.12). The second is a plain broadcast, not a
  diagnostic conversation, so it needs no turn.
- **What would change this:** a measured need to ask faster than Python can. The daemon sustained
  117 requests/s on a drive where the ECM alone can answer about 478/s. So R31.1 keeps its
  interface to "ask for a turn, send a request, get the answer", which a Rust process could take
  over later without the callers noticing.

## Not in scope

- The K-line collector and another tester on the wire. CANary cannot queue a scan tool, so a
  foreign claim stays a claim.
- More speed. The ECM answers one question at a time in either design.

## When it is worth doing

The parked drive-and-adjust loop (W11) does not need it. It matters before anything changes
tables often or by itself ([adaptive ECU control](../../skunkworks/adaptive-ecu-control.md)).
