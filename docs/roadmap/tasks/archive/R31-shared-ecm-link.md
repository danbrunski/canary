# R31 — One owner for the ECM link

> **Done and archived 2026-12-31.** All five items are built, and the bench steps passed.

Opened 2026-12-29 from the operator's question: "would it help to have some data bus design
so multiple software modules can access the ecm". Added at their request, to be built **after
the Tuning page panel (W11.C6)**. Built and proven on the
[bench ECM](#what-the-bench-ecm-had-to-show) 2026-12-31.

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

- [x] **R31.1 One module owns the CAN side of the link.** A caller asks for the ECM with who it
  is, why, and how long it expects to need. It gets the link once the question in flight has
  been answered or has timed out, never in the middle of one.
  Built in `src/collection/tx_gate.py`: `take_turn(holder, why=, expected_seconds=, ttl_seconds=)`
  returns a `Turn`. A request and the wait for its answer are one `Question`, the only way a
  frame leaves on CAN. While a caller waits, no new question starts. Tests in
  `tests/test_ecm_turns.py`: `test_a_turn_waits_for_the_question_in_flight`,
  `test_a_turn_taken_while_polling_loses_no_question` (the real loop),
  `test_nothing_more_of_a_question_goes_out_once_passive_is_armed`.
  The source rule `ecm-link-taken-by-hand` refuses, outside a short list of files, the claim,
  reset and repair-hold functions, the privates of `tx_gate`, and a send on a bus, also under
  another name in the same file. It goes by names: a bus handed to a function under a name and
  type that say nothing gets past it (`test_the_ecm_link_rule_catches_these_forms`).
- [x] **R31.2 Short and long turns.** A RAM-table read or change takes 0.5 s; a flash or a
  backup takes minutes. Short turns queue behind each other. A long one refuses new callers and
  says who has it and since when, as `_require_free_ecm` and its likes do one by one today.
  `tx_gate.HOLDERS` gives each holder its kind. Short turns queue in order for up to 10 s:
  RAM tables, the RAM channel check, and the ECU format read, which has its own holder
  `format_read`. A backup, an EEPROM read and a flash refuse at once: "the ECM is in use: held by
  rom_backup (the ECU backup) since 20:14:03 UTC". Tests:
  `test_short_turns_queue_first_come_first_served`,
  `test_who_comes_later_does_not_overtake_the_line`,
  `test_a_long_turn_refuses_at_once_with_who_and_since_when`,
  `test_a_read_waits_behind_another_short_turn`.
  A RAM-table **change** does not stand in line for long. It needs a road speed under 2 s old,
  and a line stops the polling that brings one (the truck also broadcasts its speed): behind a 2.6 s channel check it was refused for
  its road speed. It now waits outside the line until polling runs again (up to 10 s), takes a
  new road speed, and then waits at most 1.2 s for its turn. Past that the refusal names the
  holder. The 2 s limit is unchanged. Tests, each sending a real change:
  `test_a_change_outlasts_another_turn_and_its_old_road_speed`,
  `test_a_change_that_finds_the_ecm_just_taken_names_who_has_it`,
  `test_a_change_during_a_backup_is_refused_by_name`.
- [x] **R31.3 Everyone can see whose turn it is.** `/status` and the vehicle state tell CANary's
  own short turn apart from the operator's passive switch and from another tester. Then the
  special case in `live_vehicle_state` (`src/dashboard/api.py`) goes away.
  `/status.passive` has `quiet_reason` (`passive_switch`, `other_tester`, `long_turn`,
  `short_turn`), `turn` and `turns_waiting`. `vehicle_state` has `quiet_reason` beside `passive`.
  The special case is gone: pairing reads the vehicle state (`key_evidence`), so any short turn
  holds a key cycle, not only a RAM table's. Test:
  `test_status_vehicle_state_and_pairing_say_whose_turn_it_is`, for every holder. The capture
  ledger records turns and the passive switch in the order they happen
  (`test_the_ledger_hears_of_turns_in_order`).
- [x] **R31.4 Polling resumes where it stopped.** No channel is backed off for a turn it lost,
  without the loop comparing capture generations (`note_miss`).
  A turn no longer costs a question. One that a tester, the K-line reader or the passive switch
  cuts off comes back `interrupted`: it is counted as a timeout, not backed off, and still due.
  The comparison and `sent_generation` are removed. Tests:
  `test_a_question_that_was_cut_off_backs_nothing_off` (a tester, and the passive switch),
  `test_batches_that_were_cut_off_do_not_end_batching`,
  `test_a_support_question_that_was_cut_off_is_asked_again`,
  `test_an_identification_read_that_was_cut_off_is_asked_again`,
  `test_a_question_that_was_not_let_out_is_not_a_request`,
  `test_a_channel_the_ecm_ignores_is_still_backed_off`.
- [x] **R31.5 Move the holders over**, RAM tables first. The flash job goes last and only with
  its own tests unchanged: its guards on engine off, battery and permission stay where they are.
  Moved: RAM tables, RAM channel check, ECU format read, ECU backup, EEPROM read, flash. The
  flash job's tests and its guards are unchanged and pass (`tests/test_ecu_flash*.py`,
  `test_nonvolatile_write.py`, `test_flash_conversion_roundtrip.py`). It takes its turn where it
  made its claim, just before the last look at the vehicle, does not queue and never expires. A
  flash still to be repaired keeps the ECM as before (`keep_for_repair`), from before the flash
  lets go. What the move added is tested in `tests/test_ecm_turn_of_a_flash.py`. The backup and
  the EEPROM read renew their turn with every block (`test_every_block_renews_the_turn`, in
  both files).
  **Not moved: `POST /control/obd_request`**, the one-shot request. It takes no turn. It is one
  question between the polls, so during anyone's turn it sends nothing, and now says so instead
  of `responded: false` alone (`test_obd_request_says_when_nothing_was_sent`). A turn waits for
  its answer, up to the 10 s timeout a caller may choose. A series of them is not protected from
  other callers in between.

## What the bench ECM had to show

Fakes answer on time and never lose a session. On the bench ECM, with polling running:

1. Read the RAM tables, then change one cell and put it back, ten times. `/status` shows
   `quiet_reason: short_turn` during each, no channel is backed off after, and polling resumes
   within a second.
2. Turn the key on with a reload pending and pair by the key cycle. It completes.
3. Ask for a RAM table read during a RAM channel check: it waits, then answers. Send a RAM table
   change during a check of 3 s or longer: it waits and is applied. Ask for either during an ECU
   backup: it is refused with the holder and the time, and the backup finishes verified.
4. Read the ECU's format. `/status` names `format_read`, and polling resumes.
5. Run a flash rehearsal: polling stops before the kernel entry and resumes after. A real bench
   flash needs the operator's permission for that flash.

**Shown 2026-12-31** (bench Pi and ECM, `bc186b9e…`, `default` profile polling, version `fb7aaa1c`):

1. **Passed.** 30 rounds of one Target AFR cell (14.70 to 14.59) and back, 60 changes, all
   `applied`, 0.7–1.7 s each, `quiet_reason: short_turn` during every one. On the bus the next
   poll followed the last frame of a change by 0.03–0.31 s. 13 requests were backed off before,
   during and after; a clean restart with no change has the same 13, PIDs this ECM never answers.
2. **Passed**, with the operator at the key and one approved cell. Key on: the approved tables ran
   again 3.9 s after CANary saw the key. Key off: the device was paired 2.7 s later. Key on again:
   reloaded again.
3. **Passed.** A RAM table read asked for 0.6 s into a RAM channel check waited 6.2 s and
   answered; a change waited 5.8 s and was applied; both checks completed. During an ECU backup
   the read, the change and the check were each refused with `the ECM is in use: held by
   rom_backup (the ECU backup) since 20:59:15 UTC`. The backup finished verified, 1,048,576 bytes
   in 586 s, no retries, equal to the library's image.
4. **Passed.** The format read took 0.55 s (`canary`). `/status` named `format_read` as
   `passive.ecm_session_owner` and `passive.turn.holder`, with `quiet_reason: short_turn`.
   Polling was fresh again 2 s later.
5. **Passed**, with the operator's permission for a rehearsal: 9.5 s, every step before the first
   erase, nothing written. The last request on the bus was 1.5 s in, the ECM stopped sending at
   2.7 s, and it was back at 9.6 s. Polling was fresh again about 11 s after the start.

The checks in 3 verified no channel: the ECM refuses RAM reads in the session they use. That is
that ECM's state and not the turns (W12.E5, fixed for captures 2027-01-01).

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
tables often or by itself ([adaptive ECU control](../../../skunkworks/adaptive-ecu-control.md)).
