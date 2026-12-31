//! The measurement feed (H10.12): pressure ratio and charge temperature on the
//! vehicle's bus, every 10 ms, for as long as the daemon keeps allowing it.
//!
//! **Permission runs out by itself.** The daemon connects, says what to send
//! (`setup`), and then allows it for a fraction of a second at a time
//! (`permit`). `hold` ends it at once, and so does closing the connection.
//! A daemon that stalls, dies or restarts has therefore stopped the feed without
//! doing anything, and nothing here remembers that it was ever on.
//!
//! **`hold` is answered when it is true.** The sender takes one lock to look at
//! the permission and send, so once `hold` is answered no later frame is handed
//! to the kernel.
//!
//! **One frame can still arrive late, and look fresh.** The next frame waits until
//! the last is on the bus, so readings never queue up. But the last one cannot be
//! taken back, by `hold` or anything else here: the controller repeats a frame that
//! nobody acknowledges until somebody does. If the modules stop listening just as a
//! frame goes out, it stays there and may keep the bus busy, and whoever wakes
//! first receives it, seconds or hours old, with status measured and a good
//! checksum. SocketCAN has no call to withdraw one frame. Its one-shot mode, and
//! resetting the interface, would take the OBD requests along. So a frame's status
//! is its reading's age when it was handed over, and a listener has to discard what
//! comes right after a silence (`reader` in `measurement_feed.yaml`). A frame that
//! is still there when the feed is disarmed is remembered for the next arming, so
//! that no second one joins it. Two can still be there: after a second without an
//! acknowledgment another is tried, and a restart of this program forgets.
//!
//! **Every moment is accounted for.** Each one that was allowed leaves a [`Sent`],
//! whatever became of its frame, for `tools/feed_age.py` to judge.

use std::collections::HashMap;
use std::io;
use std::os::fd::{AsRawFd, OwnedFd};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::{Receiver, SyncSender};
use std::sync::{Arc, Mutex, MutexGuard};
use std::thread::{self, JoinHandle};

use crate::adc::{microseconds, next_slot, Newest, Timing};
use crate::can_send::{Heard, Link};
use crate::feed_values::{Baro, Setup};
use crate::history::Record;
use crate::server::{accept, listen, Device, Shared};
use crate::sys;

/// The longest a single `permit` may allow, whatever it asks for.
pub const LONGEST_PERMIT_NS: i64 = 1_000_000_000;
/// Send this long after the moment, not on it: the ADC is read on it, so the
/// frame carries the reading that has just been taken.
pub const AFTER_THE_MOMENT_NS: i64 = 1_000_000;
/// A frame that has not come back after this long on a bus the daemon calls awake
/// is lost: the controller was reset under it. Try another.
const GIVEN_UP_AFTER_NS: i64 = 1_000_000_000;
/// The feed's threads touch little, and all of it is locked memory.
pub const STACK_BYTES: usize = 256 * 1024;
const LONGEST_REQUEST: usize = 4096;

/// What became of one moment.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
#[repr(u32)]
pub enum Outcome {
    #[default]
    OnTheBus = 0,
    /// On the bus, but the kernel did not say when.
    NoStamp = 1,
    /// On the bus, at a time that cannot be: the wall clock was set meanwhile.
    ClockSet = 2,
    /// Handed over and never seen on the bus.
    GivenUp = 3,
    /// The kernel would not take it.
    Refused = 4,
    /// No frame: the one before was still waiting for the bus.
    HeldBack = 5,
    /// No frame: the daemon did not renew its permission in time.
    Lapsed = 6,
    /// No frame, and none is due until the next record: the daemon said hold.
    Held = 7,
    /// No frame, and none until it is armed again: another node sends this id.
    IdTaken = 8,
}

/// One moment that was allowed a frame, or the first one that was not.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Sent {
    /// The kernel's time for the frame, nanoseconds since the epoch. Without a
    /// frame on the bus, when this was written down.
    pub stamp_ns: i64,
    pub offset_ns: i64,
    /// From the reading in it to the kernel's time for it; -1 when either is
    /// not known.
    pub age_ns: i64,
    /// One up with every record of this program, so one that is lost on the way
    /// to the tool is missed there.
    pub seq: u64,
    /// The moment's number: they are a period apart.
    pub slot: i64,
    /// How long after its moment the frame was handed to the kernel.
    pub late_us: u32,
    /// From then until the kernel's time for it, or until now.
    pub wait_us: u32,
    pub outcome: Outcome,
    /// The frame. At a moment without one, the frame that was still waiting for
    /// the bus, or zeros.
    pub data: [u8; 8],
}

impl Record for Sent {
    const BYTES: usize = 52;

    fn stamp_ns(&self) -> i64 {
        self.stamp_ns
    }

    fn offset_ns(&self) -> i64 {
        self.offset_ns
    }

    fn encode(&self, out: &mut Vec<u8>) {
        out.extend_from_slice(&self.age_ns.to_le_bytes());
        out.extend_from_slice(&self.seq.to_le_bytes());
        out.extend_from_slice(&self.slot.to_le_bytes());
        out.extend_from_slice(&self.late_us.to_le_bytes());
        out.extend_from_slice(&self.wait_us.to_le_bytes());
        out.extend_from_slice(&(self.outcome as u32).to_le_bytes());
        out.extend_from_slice(&self.data);
    }
}

/// Counters since the setup.
#[derive(Clone, Debug, Default)]
struct Counts {
    /// On the bus, by the kernel's word.
    sent: u64,
    /// Handed to the kernel and never seen on the bus.
    unconfirmed: u64,
    /// Moments passed over because the frame before was not on the bus yet.
    held_back: u64,
    /// Moments passed over because this thread ran late.
    missed: u64,
    /// Frames the kernel would not take, and why not.
    refused: u64,
    error: String,
    /// Times the daemon's permission ran out instead of being renewed.
    lapses: u64,
}

/// What the daemon allows, and what came of it.
#[derive(Default)]
struct Gate {
    until_ns: i64,
    baro: Option<Baro>,
    /// Another node sent this id. Nothing is sent again under this setup.
    id_in_use: bool,
    in_flight: bool,
    counts: Counts,
}

fn lock(gate: &Mutex<Gate>) -> MutexGuard<'_, Gate> {
    gate.lock().unwrap_or_else(|error| error.into_inner())
}

struct InFlight {
    slot: i64,
    data: [u8; 8],
    read_at_ns: Option<i64>,
    handed_over: Now,
    late_us: u32,
}

/// The monotonic clock, and how far the wall clock is ahead of it.
#[derive(Clone, Copy)]
struct Now {
    ns: i64,
    offset_ns: i64,
}

fn clocks() -> Now {
    Now {
        ns: sys::monotonic_ns(),
        offset_ns: sys::clock_offset_ns(),
    }
}

impl InFlight {
    /// When the kernel put it on the bus, on the monotonic clock. `None` for a
    /// time before it was handed over or after `now`, or if the clocks moved
    /// apart meanwhile by more than chrony's corrections: then the wall clock was
    /// set, and `stamp_ns` says nothing about the age.
    fn on_the_bus_at(&self, stamp_ns: i64, now: Now) -> Option<i64> {
        let tolerance = 1_000_000 + (now.ns - self.handed_over.ns) / 10;
        let at = stamp_ns - now.offset_ns;
        let possible = self.handed_over.ns - 1_000_000..=now.ns + 1_000_000;
        let moved = (now.offset_ns - self.handed_over.offset_ns).abs();
        (moved <= tolerance && possible.contains(&at)).then_some(at)
    }
}

/// The sending thread's side. [`Self::moment`] is one frame's worth of work, on
/// whatever clock the caller says.
struct Sender<L> {
    link: L,
    setup: Setup,
    newest: Arc<Newest>,
    gate: Arc<Mutex<Gate>>,
    sent: SyncSender<Sent>,
    /// Numbers the records, for as long as the program runs.
    seq: Arc<AtomicU64>,
    in_flight: Option<InFlight>,
    allowed: bool,
    /// Since when, without a break.
    allowed_since_ns: i64,
    /// It was written down why nothing is due, or nothing was ever allowed.
    held: bool,
}

impl<L: Link> Sender<L> {
    /// Write one moment down. The queue is full only when nobody drains it, and
    /// this thread waits for nobody: then the number is used and never seen.
    fn note(&self, record: Sent) {
        let seq = self.seq.fetch_add(1, Ordering::Relaxed);
        let _ = self.sent.try_send(Sent { seq, ..record });
    }

    fn note_without(&self, outcome: Outcome, slot: i64, now: Now) {
        let waiting = self.in_flight.as_ref();
        self.note(Sent {
            stamp_ns: now.ns + now.offset_ns,
            offset_ns: now.offset_ns,
            age_ns: -1,
            slot,
            late_us: waiting.map_or(0, |waiting| waiting.late_us),
            wait_us: waiting.map_or(0, |waiting| microseconds(now.ns - waiting.handed_over.ns)),
            outcome,
            data: waiting.map_or([0; 8], |waiting| waiting.data),
            ..Sent::default()
        });
    }

    /// The moment numbered `slot`. `clock` reads both clocks.
    fn moment(&mut self, slot: i64, clock: impl Fn() -> Now) {
        let gate = self.gate.clone();
        self.hear(&gate, &clock);
        let mut gate = lock(&gate);
        let now = clock();
        if gate.id_in_use || now.ns >= gate.until_ns {
            let was_allowed = std::mem::take(&mut self.allowed);
            if gate.id_in_use {
                if !std::mem::replace(&mut self.held, true) {
                    self.note_without(Outcome::IdTaken, slot, now);
                }
            } else if gate.until_ns != 0 {
                gate.counts.lapses += u64::from(was_allowed);
                self.note_without(Outcome::Lapsed, slot, now);
            } else if !std::mem::replace(&mut self.held, true) {
                self.note_without(Outcome::Held, slot, now);
            }
            return;
        }
        if !std::mem::replace(&mut self.allowed, true) {
            self.allowed_since_ns = now.ns;
        }
        self.held = false;
        if let Some(waiting) = &self.in_flight {
            // While it was on hold the bus may have been asleep, and the frame
            // still be there. On a bus that is awake it would be gone by now.
            let since = waiting.handed_over.ns.max(self.allowed_since_ns);
            if now.ns - since < GIVEN_UP_AFTER_NS {
                gate.counts.held_back += 1;
                self.note_without(Outcome::HeldBack, slot, now);
                return;
            }
            gate.counts.unconfirmed += 1;
            self.note_without(Outcome::GivenUp, waiting.slot, now);
            self.in_flight = None;
        }
        let reading = self.setup.reading(self.newest.get(), gate.baro, now.ns);
        // The slot's own number, so a moment without a frame is a gap in it.
        let frame = self.setup.layout.frame(&reading, slot as u8);
        match self.link.send(&frame) {
            Ok(()) => {
                let due = slot * self.setup.period_ns + AFTER_THE_MOMENT_NS;
                self.in_flight = Some(InFlight {
                    slot,
                    data: frame.data,
                    read_at_ns: reading.read_at_ns,
                    handed_over: now,
                    late_us: microseconds((now.ns - due).max(0)),
                });
            }
            Err(error) => {
                gate.counts.refused += 1;
                gate.counts.error = error.to_string();
                self.note_without(Outcome::Refused, slot, now);
            }
        }
        gate.in_flight = self.in_flight.is_some();
    }

    /// Take what came back: our own frame, or somebody else's under our id.
    fn hear(&mut self, gate: &Mutex<Gate>, clock: &impl Fn() -> Now) {
        // One id's frames, so a handful at most. More would be a babbling node.
        for _ in 0..64 {
            match self.link.heard() {
                Ok(None) => return,
                Ok(Some(Heard::ThisHost)) => {}
                Ok(Some(Heard::AnotherNode)) => {
                    let mut gate = lock(gate);
                    if !std::mem::replace(&mut gate.id_in_use, true) {
                        eprintln!(
                            "another node sends id {:#05x}: the measurement feed has stopped",
                            self.setup.layout.id
                        );
                    }
                }
                Ok(Some(Heard::Sent { data, stamp_ns })) => {
                    let ours = self.in_flight.as_ref().is_some_and(|w| w.data == data);
                    let Some(waiting) = ours.then(|| self.in_flight.take()).flatten() else {
                        continue; // one that was given up on
                    };
                    self.confirmed(&waiting, stamp_ns, clock());
                    let mut gate = lock(gate);
                    gate.in_flight = false;
                    gate.counts.sent += 1;
                }
                Err(error) => {
                    lock(gate).counts.error = error.to_string();
                    return;
                }
            }
        }
    }

    fn confirmed(&self, waiting: &InFlight, stamp_ns: Option<i64>, now: Now) {
        let at = stamp_ns.and_then(|stamp_ns| waiting.on_the_bus_at(stamp_ns, now));
        self.note(Sent {
            stamp_ns: stamp_ns.unwrap_or(now.ns + now.offset_ns),
            offset_ns: now.offset_ns,
            age_ns: at
                .zip(waiting.read_at_ns)
                .map_or(-1, |(at, read)| at - read),
            slot: waiting.slot,
            late_us: waiting.late_us,
            wait_us: at.map_or(0, |at| microseconds((at - waiting.handed_over.ns).max(0))),
            outcome: match (stamp_ns, at) {
                (None, _) => Outcome::NoStamp,
                (Some(_), None) => Outcome::ClockSet,
                (Some(_), Some(_)) => Outcome::OnTheBus,
            },
            data: waiting.data,
            ..Sent::default()
        });
    }

    fn run(&mut self, stop: &AtomicBool) -> Option<InFlight> {
        let period = self.setup.period_ns;
        let mut slot = (sys::monotonic_ns() - AFTER_THE_MOMENT_NS) / period + 1;
        while !stop.load(Ordering::Relaxed) {
            let due = slot * period + AFTER_THE_MOMENT_NS;
            if sys::monotonic_ns() < due {
                sys::sleep_until(due);
                continue;
            }
            self.moment(slot, clocks);
            let next = next_slot(slot, sys::monotonic_ns() - AFTER_THE_MOMENT_NS, period);
            if self.allowed && next > slot + 1 {
                lock(&self.gate).counts.missed += (next - slot - 1) as u64;
            }
            slot = next;
        }
        self.finish(slot)
    }

    /// The last frame's record, before this thread is gone. The frame itself,
    /// when it is still waiting for the bus.
    fn finish(&mut self, slot: i64) -> Option<InFlight> {
        let gate = self.gate.clone();
        for _ in 0..20 {
            self.hear(&gate, &clocks);
            if self.in_flight.is_none() {
                break;
            }
            sys::sleep_until(sys::monotonic_ns() + 1_000_000);
        }
        if !self.held {
            self.note_without(Outcome::Held, slot, clocks());
        }
        self.in_flight.take()
    }
}

/// A frame that outlasted its arming, and the socket it will come back to.
struct Left<L> {
    link: L,
    interface: String,
    id: u16,
    waiting: InFlight,
}

struct Running<L> {
    gate: Arc<Mutex<Gate>>,
    stop: Arc<AtomicBool>,
    realtime: Arc<AtomicBool>,
    thread: JoinHandle<Option<Left<L>>>,
}

impl<L> Running<L> {
    /// No later frame is handed over once this returns.
    fn end(self) -> Option<Left<L>> {
        lock(&self.gate).until_ns = 0;
        self.stop.store(true, Ordering::Relaxed);
        self.thread.join().ok().flatten()
    }
}

/// The daemon's side: one connection at a time, and its requests.
pub struct Feed<L, F> {
    listener: OwnedFd,
    path: PathBuf,
    newest: Arc<Newest>,
    timing: Timing,
    sent: SyncSender<Sent>,
    seq: Arc<AtomicU64>,
    open: F,
    client: Option<OwnedFd>,
    running: Option<Running<L>>,
    left: Option<Left<L>>,
}

impl<L, F> Feed<L, F>
where
    L: Link + Send + 'static,
    F: Fn(&Setup) -> io::Result<L>,
{
    /// Listen on `path`. `open` reaches the bus, once there is a setup.
    pub fn bind(
        path: &Path,
        newest: Arc<Newest>,
        timing: Timing,
        sent: SyncSender<Sent>,
        open: F,
    ) -> io::Result<Self> {
        Ok(Feed {
            listener: listen(path)?,
            path: path.to_owned(),
            newest,
            timing,
            sent,
            seq: Arc::default(),
            open,
            client: None,
            running: None,
            left: None,
        })
    }

    pub fn run(&mut self, stop: &AtomicBool) -> io::Result<()> {
        // As the sender: it holds the lock that the sender needs.
        self.timing.apply("allowing the measurement feed");
        while !stop.load(Ordering::Relaxed) {
            self.turn()?;
        }
        self.disconnect("this program is stopping");
        Ok(())
    }

    fn turn(&mut self) -> io::Result<()> {
        let mut wanted = vec![(self.listener.as_raw_fd(), libc::POLLIN)];
        if let Some(client) = &self.client {
            wanted.push((client.as_raw_fd(), libc::POLLIN));
        }
        let ready = sys::poll(&wanted, 100)?;
        if ready.get(1).is_some_and(|&events| events != 0) {
            self.hear();
        }
        if ready[0] != 0 {
            if let Some(newcomer) = accept(&self.listener)? {
                if self.client.is_none() {
                    self.client = Some(newcomer);
                } else {
                    reply(&newcomer, "refused another program has the feed");
                }
            }
        }
        Ok(())
    }

    fn hear(&mut self) {
        let Some(client) = &self.client else { return };
        let mut packet = [0u8; LONGEST_REQUEST];
        // SAFETY: a live buffer of that length.
        let length = unsafe {
            libc::recv(
                client.as_raw_fd(),
                packet.as_mut_ptr().cast(),
                packet.len(),
                libc::MSG_DONTWAIT,
            )
        };
        if length < 0 {
            let error = io::Error::last_os_error();
            if error.kind() != io::ErrorKind::WouldBlock {
                self.disconnect(&error.to_string());
            }
            return;
        }
        if length == 0 {
            self.disconnect("the daemon closed the connection");
            return;
        }
        let answer = std::str::from_utf8(&packet[..length as usize])
            .map_err(|error| error.to_string())
            .and_then(|request| self.answer(request));
        let Some(client) = &self.client else { return };
        match answer {
            Ok(state) => {
                if !reply(client, &state) {
                    self.disconnect("it does not take the answers");
                }
            }
            Err(why) => {
                reply(client, &format!("refused {why}"));
                self.disconnect(&why);
            }
        }
    }

    fn answer(&mut self, request: &str) -> Result<String, String> {
        let (verb, rest) = request.split_once('\n').unwrap_or((request, ""));
        if verb == "setup" {
            self.start(rest)?;
        } else {
            let running = self.running.as_ref().ok_or("nothing was set up")?;
            let mut gate = lock(&running.gate);
            match verb {
                "permit" => {
                    let (until_ns, baro) = permission(rest)?;
                    if until_ns > sys::monotonic_ns() + LONGEST_PERMIT_NS {
                        return Err("a permit for more than a second".into());
                    }
                    (gate.until_ns, gate.baro) = (until_ns, baro);
                }
                "hold" => gate.until_ns = 0,
                _ => return Err(format!("request {verb:?}")),
            }
        }
        Ok(self.state())
    }

    fn start(&mut self, text: &str) -> Result<(), String> {
        if self.running.is_some() {
            return Err("set up twice".into());
        }
        let setup = Setup::decode(text)?;
        let left = self
            .left
            .take()
            .filter(|left| left.interface == setup.interface && left.id == setup.layout.id);
        let (link, in_flight) = match left {
            Some(left) => (left.link, Some(left.waiting)),
            None => {
                let opened = (self.open)(&setup);
                (
                    opened.map_err(|error| format!("{}: {error}", setup.interface))?,
                    None,
                )
            }
        };
        eprintln!(
            "the measurement feed is armed: id {:#05x} on {} every {} ms",
            setup.layout.id,
            setup.interface,
            setup.period_ns as f64 / 1e6
        );
        let gate = Arc::new(Mutex::new(Gate {
            in_flight: in_flight.is_some(),
            ..Gate::default()
        }));
        let stop = Arc::new(AtomicBool::new(false));
        let realtime = Arc::new(AtomicBool::new(false));
        let mut sender = Sender {
            link,
            setup,
            newest: self.newest.clone(),
            gate: gate.clone(),
            sent: self.sent.clone(),
            seq: self.seq.clone(),
            in_flight,
            allowed: false,
            allowed_since_ns: 0,
            held: true,
        };
        let (its_stop, its_realtime, timing) = (stop.clone(), realtime.clone(), self.timing);
        let thread = thread::Builder::new()
            .name("feed-sender".into())
            .stack_size(STACK_BYTES)
            .spawn(move || {
                its_realtime.store(timing.apply("the measurement feed"), Ordering::Relaxed);
                sender.run(&its_stop).map(|waiting| Left {
                    link: sender.link,
                    interface: sender.setup.interface,
                    id: sender.setup.layout.id,
                    waiting,
                })
            })
            .map_err(|error| error.to_string())?;
        self.running = Some(Running {
            gate,
            stop,
            realtime,
            thread,
        });
        Ok(())
    }

    /// The answer to every request: `ok`, then a key and its value per line.
    fn state(&self) -> String {
        let Some(running) = &self.running else {
            return "ok".into();
        };
        let gate = lock(&running.gate);
        let counts = &gate.counts;
        let ended = running.thread.is_finished();
        format!(
            "ok\npermitted {}\nin_flight {}\nid_in_use {}\nrealtime {}\nrunning {}\nsent {}\n\
             unconfirmed {}\nheld_back {}\nmissed {}\nrefused {}\nlapses {}\nerror {}",
            u8::from(gate.until_ns > sys::monotonic_ns()),
            u8::from(gate.in_flight),
            u8::from(gate.id_in_use),
            u8::from(running.realtime.load(Ordering::Relaxed)),
            u8::from(!ended),
            counts.sent,
            counts.unconfirmed,
            counts.held_back,
            counts.missed,
            counts.refused,
            counts.lapses,
            counts.error,
        )
    }

    fn disconnect(&mut self, why: &str) {
        if let Some(running) = self.running.take() {
            self.left = running.end();
            eprintln!("the measurement feed is disarmed: {why}");
        }
        self.client = None;
    }
}

impl<L, F> Drop for Feed<L, F> {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

/// `until <ns>`, and `baro <kPa> <ns>` when there is one. Both times are the
/// monotonic clock's, which the daemon shares.
fn permission(text: &str) -> Result<(i64, Option<Baro>), String> {
    let mut lines: HashMap<&str, &str> = text
        .lines()
        .filter_map(|line| line.split_once(' '))
        .collect();
    let bad = |what: &str| format!("a permit with a bad {what}");
    let until = lines.remove("until").and_then(|ns| ns.parse().ok());
    let baro = match lines.remove("baro") {
        None => None,
        Some(text) => {
            let (kpa, at) = text.split_once(' ').ok_or_else(|| bad("baro"))?;
            Some(Baro {
                kpa: kpa.parse().map_err(|_| bad("baro"))?,
                at_ns: at.parse().map_err(|_| bad("baro"))?,
            })
        }
    };
    Ok((until.ok_or_else(|| bad("until"))?, baro))
}

fn reply(client: &OwnedFd, text: &str) -> bool {
    // SAFETY: a live buffer of that length.
    let sent = unsafe {
        libc::send(
            client.as_raw_fd(),
            text.as_ptr().cast(),
            text.len(),
            libc::MSG_DONTWAIT | libc::MSG_NOSIGNAL,
        )
    };
    sent == text.len() as isize
}

/// Moves the sender's record of each frame to where the measuring tool
/// (`tools/feed_age.py`) can fetch it, on a thread of its own.
pub struct SentFrames<'a> {
    pub from: Receiver<Sent>,
    pub to: &'a Shared<Sent>,
}

impl Device for SentFrames<'_> {
    fn pump(&mut self) {
        let batch: Vec<Sent> = self.from.try_iter().take(4096).collect();
        self.to.record(&batch);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::adc::Burst;
    use crate::can_send::Frame;
    use crate::feed_values::tests::{adc_setup, synthetic_setup};
    use std::sync::mpsc::sync_channel;

    const MS: i64 = 1_000_000;

    /// A bus that acknowledges, or does not.
    #[derive(Default)]
    struct Bus {
        frames: Vec<Frame>,
        heard: Vec<Heard>,
        silent: bool,
        full: bool,
        no_stamps: bool,
        /// The fake wall clock is the monotonic one plus this.
        now_ns: i64,
        offset_ns: i64,
    }

    impl Bus {
        fn acknowledge(&mut self, data: [u8; 8]) {
            let stamp_ns = (!self.no_stamps).then_some(self.now_ns + self.offset_ns);
            self.heard.push(Heard::Sent { data, stamp_ns });
        }
    }

    struct Fake(Arc<Mutex<Bus>>);

    impl Link for Fake {
        fn send(&mut self, frame: &Frame) -> io::Result<()> {
            let mut bus = self.0.lock().unwrap();
            if bus.full {
                return Err(io::Error::from_raw_os_error(libc::ENOBUFS));
            }
            bus.frames.push(*frame);
            if !bus.silent {
                bus.acknowledge(frame.data);
            }
            Ok(())
        }

        fn heard(&mut self) -> io::Result<Option<Heard>> {
            Ok(self.0.lock().unwrap().heard.pop())
        }
    }

    struct Desk {
        sender: Sender<Fake>,
        bus: Arc<Mutex<Bus>>,
        sent: Receiver<Sent>,
        now: i64,
        slot: i64,
    }

    impl Desk {
        fn new(setup: Setup) -> Self {
            let bus = Arc::new(Mutex::new(Bus::default()));
            let (sender, sent) = sync_channel(1000);
            let sender = Sender {
                link: Fake(bus.clone()),
                setup,
                newest: Arc::default(),
                gate: Arc::default(),
                sent: sender,
                seq: Arc::default(),
                in_flight: None,
                allowed: false,
                allowed_since_ns: 0,
                held: true,
            };
            Desk {
                sender,
                bus,
                sent,
                now: 1000 * MS,
                slot: 100,
            }
        }

        fn permit(&self, for_ns: i64) {
            lock(&self.sender.gate).until_ns = self.now + for_ns;
        }

        /// The next moment, 10 ms later. The frame it sent, if any.
        fn moment(&mut self) -> Option<Frame> {
            self.slot += 1;
            self.now += 10 * MS;
            let (before, now) = {
                let mut bus = self.bus.lock().unwrap();
                bus.now_ns = self.now;
                let now = Now {
                    ns: self.now,
                    offset_ns: bus.offset_ns,
                };
                (bus.frames.len(), now)
            };
            self.sender.moment(self.slot, || now);
            self.bus.lock().unwrap().frames.get(before).copied()
        }

        fn hold(&self) {
            lock(&self.sender.gate).until_ns = 0;
        }

        fn outcomes(&self) -> Vec<(i64, Outcome)> {
            let records = self.sent.try_iter();
            records.map(|r| (r.slot - 100, r.outcome)).collect()
        }

        fn counts(&self) -> Counts {
            lock(&self.sender.gate).counts.clone()
        }
    }

    #[test]
    fn nothing_is_sent_without_permission_or_after_it_ran_out() {
        let mut desk = Desk::new(synthetic_setup());
        assert_eq!(desk.moment(), None);
        desk.permit(35 * MS);
        assert_eq!((0..10).filter_map(|_| desk.moment()).count(), 3);
        assert_eq!(desk.counts().lapses, 1);
        // Taken back, it does not count as having run out.
        desk.permit(1000 * MS);
        assert!(desk.moment().is_some());
        lock(&desk.sender.gate).until_ns = 0;
        assert_eq!(desk.moment(), None);
        assert_eq!(desk.counts().lapses, 1);
    }

    #[test]
    fn the_counter_rises_with_every_moment_and_wraps() {
        let mut desk = Desk::new(synthetic_setup());
        desk.permit(10_000 * MS);
        let counters: Vec<u8> = (0..300).map(|_| desk.moment().unwrap().data[5]).collect();
        assert!(counters
            .windows(2)
            .all(|pair| pair[1] == pair[0].wrapping_add(1)));
        assert!(counters.contains(&255) && counters.contains(&0));
    }

    #[test]
    fn a_bus_that_nobody_acknowledges_holds_one_frame_not_a_queue() {
        let mut desk = Desk::new(synthetic_setup());
        desk.permit(10_000 * MS);
        desk.bus.lock().unwrap().silent = true;
        let first = desk.moment().unwrap();
        assert_eq!((0..90).filter_map(|_| desk.moment()).count(), 0);
        assert_eq!(desk.counts().held_back, 90);
        // It got through after all, and the feed goes on with a new reading.
        desk.bus.lock().unwrap().silent = false;
        desk.bus.lock().unwrap().acknowledge(first.data);
        assert_ne!(desk.moment().unwrap().data, first.data);
        assert_eq!(desk.counts().unconfirmed, 0);
        // One that never does is given up after a second.
        desk.bus.lock().unwrap().silent = true;
        desk.moment();
        desk.moment();
        assert_eq!((0..101).filter_map(|_| desk.moment()).count(), 1);
        assert_eq!(desk.counts().unconfirmed, 1);
    }

    #[test]
    fn an_id_that_another_node_uses_ends_it() {
        let mut desk = Desk::new(synthetic_setup());
        desk.permit(10_000 * MS);
        assert!(desk.moment().is_some());
        desk.bus.lock().unwrap().heard.push(Heard::ThisHost);
        assert!(desk.moment().is_some(), "an earlier feed's last frame");
        desk.bus.lock().unwrap().heard.push(Heard::AnotherNode);
        assert_eq!(desk.moment(), None);
        desk.permit(10_000 * MS);
        assert_eq!(desk.moment(), None, "allowing it again changes nothing");
        assert!(lock(&desk.sender.gate).id_in_use);
        let last = desk.outcomes().pop();
        assert_eq!(last, Some((3, Outcome::IdTaken)), "written down, once");
    }

    #[test]
    fn a_frame_the_kernel_refuses_is_counted_and_named() {
        let mut desk = Desk::new(synthetic_setup());
        desk.permit(1000 * MS);
        desk.bus.lock().unwrap().full = true;
        assert_eq!(desk.moment(), None);
        assert_eq!(desk.counts().refused, 1);
        assert!(desk.counts().error.contains("buffer space"));
        desk.bus.lock().unwrap().full = false;
        assert!(desk.moment().is_some());
    }

    /// 5 ms before the desk's next moment, on a wall clock 7 s ahead.
    fn with_a_reading(desk: &mut Desk) {
        const AHEAD: i64 = 7_000 * MS;
        desk.bus.lock().unwrap().offset_ns = AHEAD;
        lock(&desk.sender.gate).baro = Some(Baro {
            kpa: 80.0,
            at_ns: desk.now,
        });
        desk.sender.newest.set(Some(Burst {
            stamp_ns: desk.now + 5 * MS + AHEAD,
            offset_ns: AHEAD,
            codes: [0, 19_200, 8_960, 64_000, 0, 0, 0, 0],
            inputs: 0b1111,
            range: 6,
            ..Burst::default()
        }));
    }

    #[test]
    fn each_frame_on_the_bus_is_reported_with_the_age_of_its_reading() {
        let mut desk = Desk::new(adc_setup());
        desk.permit(1000 * MS);
        with_a_reading(&mut desk);
        let frame = desk.moment().unwrap();
        assert_eq!(frame.data[4], 1, "measured");
        desk.moment();
        let sent = desk.sent.try_recv().unwrap();
        assert_eq!((sent.data, sent.outcome), (frame.data, Outcome::OnTheBus));
        assert_eq!((sent.slot, sent.age_ns), (101, 5 * MS));
    }

    #[test]
    fn a_time_the_kernel_did_not_give_or_that_cannot_be_is_said_so() {
        for (step, no_stamps, outcome) in [
            (0, true, Outcome::NoStamp),
            (-3_000 * MS, false, Outcome::ClockSet),
            (3_000 * MS, false, Outcome::ClockSet),
            (-5 * MS, false, Outcome::ClockSet),
        ] {
            let mut desk = Desk::new(adc_setup());
            desk.permit(1000 * MS);
            with_a_reading(&mut desk);
            desk.bus.lock().unwrap().no_stamps = no_stamps;
            desk.moment().unwrap();
            // The wall clock is set between the frame and the look at it.
            desk.bus.lock().unwrap().offset_ns += step;
            desk.moment();
            let sent = desk.sent.try_recv().unwrap();
            assert_eq!((sent.outcome, sent.age_ns), (outcome, -1), "{step}");
        }
    }

    #[test]
    fn every_moment_that_was_allowed_a_frame_is_accounted_for() {
        use Outcome::*;
        let mut desk = Desk::new(synthetic_setup());
        desk.moment(); // 1: nothing allowed yet, and nothing to say
        desk.permit(1000 * MS);
        desk.moment(); // 2
        desk.bus.lock().unwrap().full = true;
        desk.moment(); // 3
        desk.bus.lock().unwrap().full = false;
        desk.permit(15 * MS);
        desk.moment(); // 4
        desk.moment(); // 5 and 6: the permission ran out
        desk.moment();
        desk.hold();
        desk.moment(); // 7 and 8: held
        desk.moment();
        desk.permit(1000 * MS);
        desk.moment(); // 9
        desk.moment();
        assert_eq!(
            desk.outcomes(),
            [
                (2, OnTheBus),
                (3, Refused),
                (4, OnTheBus),
                (5, Lapsed),
                (6, Lapsed),
                (7, Held),
                (9, OnTheBus)
            ]
        );
    }

    #[test]
    fn a_frame_that_never_got_through_is_reported_too() {
        use Outcome::*;
        let mut desk = Desk::new(synthetic_setup());
        desk.permit(10_000 * MS);
        desk.bus.lock().unwrap().silent = true;
        for _ in 0..101 {
            desk.moment();
        }
        let outcomes = desk.outcomes();
        assert_eq!(outcomes[..2], [(2, HeldBack), (3, HeldBack)]);
        assert_eq!(outcomes.last(), Some(&(1, GivenUp)));
        // The last one, still waiting when the feed ends, is passed on.
        assert_eq!(desk.sender.finish(300).unwrap().slot, 201);
        assert_eq!(desk.outcomes(), [(200, Held)]);
    }

    #[test]
    fn a_frame_left_behind_by_a_hold_is_not_joined_by_another() {
        let mut desk = Desk::new(synthetic_setup());
        desk.permit(100 * MS);
        desk.bus.lock().unwrap().silent = true;
        let left = desk.moment().unwrap();
        desk.hold();
        assert_eq!(desk.moment(), None);
        let held = desk.sent.try_recv().unwrap();
        assert_eq!((held.outcome, held.data), (Outcome::Held, left.data));
        assert_eq!(held.wait_us, 10_000);
        (1..1000).for_each(|_| assert_eq!(desk.moment(), None));
        // A module wakes. The old frame may still be with the controller.
        desk.permit(10_000 * MS);
        assert_eq!(desk.moment(), None);
        desk.bus.lock().unwrap().acknowledge(left.data);
        assert!(desk.moment().is_some());
        let late = desk
            .sent
            .try_iter()
            .find(|r| r.outcome == Outcome::OnTheBus);
        assert!(late.unwrap().age_ns > 10_000 * MS, "{late:?}");
    }

    #[test]
    fn a_record_that_does_not_fit_leaves_a_gap_in_the_numbers() {
        let mut desk = Desk::new(synthetic_setup());
        desk.permit(100_000 * MS);
        for _ in 0..1200 {
            desk.moment();
        }
        assert_eq!(desk.sent.try_iter().count(), 1000);
        desk.moment();
        assert_eq!(desk.sent.try_recv().unwrap().seq, 1199);
    }
}
