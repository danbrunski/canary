# First run of firmware 0.2

Firmware 0.2 is the first that switches the Pi's 5 V. The decision code is
tested in simulation (`tests/test_pwr_supervisor.py`); **none of what is below
has been tried on the board.** Do it in this order: each step only relies on
what the ones before it showed.

**You need** 12 V into the board's vehicle connector (a bench supply that can go
to 14.5 V, 2 A or more), since USB-C on the Pi does not power the supervisor. No
capture running. `P` below is
`python3 ~/canary/hardware/canary-pwr-firmware/pwr_tool.py`.

**If the Pi will not come up:** power it from its own USB-C, or take 12 V off
for a minute until the bank is empty and put it back. The supervisor starts with
the Pi on. `P flash <old image>` goes back to 0.1.

| # | Do | Pass |
|---|---|---|
| 1 | `P flash`, then `P status` | Firmware 0.2, state `run`, woken by `reset`, battery within 0.1 V of a meter at the connector. The Pi did not lose power |
| 2 | Leave it 15 minutes | Still `run`, on count 1, last reset is not `independent watchdog` |
| 3 | Install the software (`scripts/install_pi.sh`), `systemctl status ups-shutdown` | Log says `CANary-PWR watch armed`. `GET /control/power` has a `pwr` block |
| 4 | `sudo reboot` | The Pi comes back by itself; on count is still 1 |
| 5 | `sudo poweroff`, with a clock | 5 V goes off within 4 s of the Pi's activity LED stopping. Longer (30 s) means the hook did not reach the board |
| 6 | Wait 90 s, measure the 12 V current | State is `parked`: green LED winks every 2 s. Expected about 4.5 mA; above 10 mA, something stayed on |
| 7 | Press SW1 | The Pi starts. `P status`: woken by `button`, last off `shutdown` |
| 8 | Power off, wait 90 s, raise the supply from 12.6 V to 14 V | The Pi starts after 3–5 s, woken by `alternator` |
| 9 | Power off, wait 90 s, put traffic on the CAN pair for 5 s (the truck's key-on does it) | Woken by `can`. **If it never wakes and `can_deaf` is set**, the transceiver holds its wake line with its 5 V off, which its datasheet leaves unclear |
| 10 | Pull 12 V with the Pi running, with a clock | The Pi begins shutting down within 1 s and finishes before the bank is empty (about 25 s). Record the time: it is §P10 item 3 |
| 11 | Put 12 V back | The Pi starts within 5 s, woken by `input` |
| 12 | Drop the supply to 7 V for 2 s, then back to 12.6 V | The Pi stays up; dip count +1, one crank listed |
| 13 | `P watchdog 30`, then nothing | The Pi loses power after 30 s and starts again; watchdog cuts 1. (This one is not a clean shutdown) |

**In the truck:** start it five times. Each start should add one crank with
believable volts (§P10 items 2 and 7) and never take the Pi down. Then park,
power off, and look the next morning: `P status` lists the night's battery
voltages and any wakes.

**Only after all of that:** `collection.idle_shutdown.enabled: true`, so parking
powers the Pi off by itself, and `PWR_WATCHDOG_S=120` in
`ups-shutdown.service`, so a hung Pi is restarted.
