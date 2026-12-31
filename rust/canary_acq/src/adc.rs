//! Reading the ADC on time.
//!
//! One thread does nothing but wait for each burst's moment and read the chip.
//! Once it is running it waits for no lock, allocates nothing and writes nothing
//! anywhere: a burst goes into a queue of fixed size, and [`Adc::pump`], on the
//! serving thread, moves it on from there. The newest one is also left in
//! [`Newest`], for the measurement feed (`feed.rs`).
//!
//! The daemon says how to read ([`Setup`]), so `canary.yaml` stays the one place
//! that decides it. Reading then goes on whether or not a daemon is connected.

use std::io;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::mpsc::{sync_channel, Receiver, SyncSender};
use std::sync::{Arc, Mutex, TryLockError};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use crate::ads8688a::{Ads8688a, Fault, INPUTS};
use crate::history::Record;
use crate::server::{Device, Shared};
use crate::spi::Bus;
use crate::{sys, wire};

/// Bursts that can wait for the serving thread: 16 s at 500 a second.
const QUEUE: usize = 8192;
/// How often every register is read back. One is checked in every burst.
const VERIFY_NS: i64 = 1_000_000_000;
/// A chip that loses its configuration this often, in this long, is not
/// recovering.
const MAX_LOSSES: usize = 3;
const LOSSES_WITHIN_NS: i64 = 10_000_000_000;
/// Between attempts to reach a chip that does not answer.
const RETRY: Duration = Duration::from_secs(1);
/// The longest sleep, so that a slow rate does not hold up a stop.
const LONGEST_SLEEP_NS: i64 = 50_000_000;

/// One reading of every configured input.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Burst {
    /// The middle of the burst, nanoseconds since the epoch.
    pub stamp_ns: i64,
    /// Wall clock minus monotonic clock then.
    pub offset_ns: i64,
    /// Which moment this was read for: they are one burst interval apart, and
    /// one that was missed is a gap in the numbers.
    pub slot: u64,
    /// By ADC input. One that is not in `inputs` is zero.
    pub codes: [u16; INPUTS],
    /// How long after its moment it began.
    pub late_us: u32,
    /// How long the SPI call took, which includes waiting for the CAN driver's.
    pub spi_us: u32,
    /// The inputs that were read, one bit each.
    pub inputs: u8,
    /// The range code they were read on.
    pub range: u8,
}

/// The newest burst, for a reader that cannot wait for a batch.
#[derive(Default)]
pub struct Newest(Mutex<Option<Burst>>);

impl Newest {
    /// Never waits: a reader is copying the one before for a moment, and the
    /// next burst replaces this one 2 ms later.
    fn put(&self, burst: Burst) {
        match self.0.try_lock() {
            Ok(mut newest) => *newest = Some(burst),
            Err(TryLockError::Poisoned(newest)) => *newest.into_inner() = Some(burst),
            Err(TryLockError::WouldBlock) => {}
        }
    }

    pub fn get(&self) -> Option<Burst> {
        *self.0.lock().unwrap_or_else(|error| error.into_inner())
    }

    /// Leave `burst` there (the tests' ADC).
    pub fn set(&self, burst: Option<Burst>) {
        *self.0.lock().unwrap_or_else(|error| error.into_inner()) = burst;
    }
}

impl Record for Burst {
    const BYTES: usize = 48;

    fn stamp_ns(&self) -> i64 {
        self.stamp_ns
    }

    fn offset_ns(&self) -> i64 {
        self.offset_ns
    }

    fn encode(&self, out: &mut Vec<u8>) {
        out.extend_from_slice(&self.slot.to_le_bytes());
        for code in self.codes {
            out.extend_from_slice(&code.to_le_bytes());
        }
        out.extend_from_slice(&self.late_us.to_le_bytes());
        out.extend_from_slice(&self.spi_us.to_le_bytes());
        out.extend_from_slice(&[self.inputs, self.range, 0, 0, 0, 0, 0, 0]);
    }
}

/// How the daemon wants the ADC read: the body of a [`wire::CONFIGURE`].
#[derive(Clone, Debug, PartialEq)]
pub struct Setup {
    pub burst_hz: f64,
    pub speed_hz: u32,
    pub range: u8,
    /// Ascending.
    pub inputs: Vec<u8>,
    pub device: String,
}

impl Setup {
    /// `burst_hz`, `speed_hz`, range code, a bit per input, then the device.
    const HEAD: usize = 14;

    pub fn decode(body: &[u8]) -> Result<Self, String> {
        if body.len() <= Self::HEAD {
            return Err(format!("an ADC setup of {} bytes", body.len()));
        }
        let (head, device) = body.split_at(Self::HEAD);
        let mut burst_hz = [0u8; 8];
        burst_hz.copy_from_slice(&head[..8]);
        let setup = Setup {
            burst_hz: f64::from_le_bytes(burst_hz),
            speed_hz: u32::from_le_bytes([head[8], head[9], head[10], head[11]]),
            range: head[12],
            inputs: (0..8).filter(|n| head[13] >> n & 1 == 1).collect(),
            device: String::from_utf8(device.to_vec()).map_err(|error| error.to_string())?,
        };
        // The daemon's config allows 2,000. Not a number fails this too.
        if !(0.1..=5_000.0).contains(&setup.burst_hz) {
            return Err(format!("{} bursts a second", setup.burst_hz));
        }
        if setup.speed_hz == 0 {
            return Err("an SPI clock of 0 Hz".into());
        }
        Ok(setup)
    }

    pub fn encode(&self) -> Vec<u8> {
        let mut out = Vec::new();
        out.extend_from_slice(&self.burst_hz.to_le_bytes());
        out.extend_from_slice(&self.speed_hz.to_le_bytes());
        out.extend_from_slice(&[self.range, self.input_bits()]);
        out.extend_from_slice(self.device.as_bytes());
        out
    }

    fn input_bits(&self) -> u8 {
        self.inputs.iter().fold(0, |bits, n| bits | 1 << n)
    }

    fn period_ns(&self) -> i64 {
        (1e9 / self.burst_hz).round() as i64
    }
}

/// How the timing thread is scheduled.
#[derive(Clone, Copy, Debug, Default)]
pub struct Timing {
    /// SCHED_FIFO priority; `None` leaves it an ordinary thread.
    pub priority: Option<i32>,
    /// The one processor it runs on.
    pub processor: Option<usize>,
}

impl Timing {
    /// Put the calling thread on it. Returns whether it is at real-time
    /// priority; what could not be had is said, with `what` the thread does.
    pub fn apply(self, what: &str) -> bool {
        sys::set_exact_wakeups();
        if let Some(processor) = self.processor {
            if let Err(error) = sys::pin_to(processor) {
                eprintln!("{what} is not kept on processor {processor}: {error}");
            }
        }
        let Some(priority) = self.priority else {
            return false;
        };
        match sys::set_realtime(priority) {
            Ok(()) => true,
            Err(error) => {
                eprintln!("{what} is not at real-time priority: {error}");
                false
            }
        }
    }
}

/// What the timing thread tells the serving thread besides bursts.
#[derive(Default)]
struct Link {
    stop: AtomicBool,
    up: AtomicBool,
    realtime: AtomicBool,
    /// Bursts for which there was no room in the queue.
    dropped: AtomicU64,
    /// Times the chip lost its configuration and was given it again.
    reconfigured: AtomicU32,
}

struct Running {
    link: Arc<Link>,
    bursts: Receiver<Burst>,
    reconfigured: u32,
    thread: JoinHandle<Result<(), String>>,
}

/// The ADC as [`crate::server::Server`] sees it.
pub struct Adc<'a, F> {
    shared: &'a Shared<Burst>,
    open: F,
    timing: Timing,
    newest: Arc<Newest>,
    setup: Option<Setup>,
    running: Option<Running>,
    retry_at: Instant,
    last_error: String,
    batch: Vec<Burst>,
}

impl<'a, B, F> Adc<'a, F>
where
    B: Bus,
    F: Fn(&Setup) -> io::Result<B> + Clone + Send + 'static,
{
    /// Reads nothing until it is configured. `open` reaches the chip.
    pub fn new(shared: &'a Shared<Burst>, timing: Timing, open: F) -> Self {
        Adc {
            shared,
            open,
            timing,
            newest: Arc::default(),
            setup: None,
            running: None,
            retry_at: Instant::now(),
            last_error: String::new(),
            batch: Vec::with_capacity(QUEUE),
        }
    }

    /// Also leave each burst in `newest`.
    pub fn leaving_newest_in(mut self, newest: Arc<Newest>) -> Self {
        self.newest = newest;
        self
    }

    fn start(&mut self, setup: Setup) -> io::Result<()> {
        let link = Arc::new(Link::default());
        let (sender, bursts) = sync_channel(QUEUE);
        let (open, timing, its_link) = (self.open.clone(), self.timing, link.clone());
        let newest = self.newest.clone();
        let thread = thread::Builder::new()
            .name("adc-timing".into())
            .spawn(move || read_until_stopped(open, &setup, timing, &its_link, &newest, &sender))?;
        self.running = Some(Running {
            link,
            bursts,
            reconfigured: 0,
            thread,
        });
        Ok(())
    }
}

impl<B, F> Device for Adc<'_, F>
where
    B: Bus,
    F: Fn(&Setup) -> io::Result<B> + Clone + Send + 'static,
{
    fn configure(&mut self, body: &[u8]) -> Result<(), String> {
        let setup = Setup::decode(body)?;
        if self.setup.as_ref() == Some(&setup) {
            return Ok(()); // the daemon restarted; the readings go on
        }
        eprintln!("reading as configured by the daemon: {setup:?}");
        self.stop();
        self.setup = Some(setup);
        self.last_error.clear();
        self.retry_at = Instant::now();
        Ok(())
    }

    fn pump(&mut self) {
        self.collect();
        if self
            .running
            .as_ref()
            .is_some_and(|running| running.thread.is_finished())
        {
            if let Err(why) = self.finish() {
                self.unavailable(why);
            }
        }
        if self.running.is_none() && Instant::now() >= self.retry_at {
            if let Some(setup) = self.setup.clone() {
                if let Err(error) = self.start(setup) {
                    self.unavailable(error.to_string());
                }
            }
        }
    }
}

impl<F> Adc<'_, F> {
    /// Move what the timing thread has read into the history.
    fn collect(&mut self) {
        let Some(running) = &mut self.running else {
            return;
        };
        self.batch.clear();
        self.batch.extend(running.bursts.try_iter().take(QUEUE));
        self.shared.record(&self.batch);
        let link = &running.link;
        self.shared
            .add_lost_reading(link.dropped.swap(0, Ordering::Relaxed));
        self.shared.set_link(link.up.load(Ordering::Relaxed));
        self.shared
            .set_flag(wire::REALTIME, link.realtime.load(Ordering::Relaxed));
        let reconfigured = link.reconfigured.load(Ordering::Relaxed);
        if reconfigured != running.reconfigured {
            running.reconfigured = reconfigured;
            eprintln!("the ADC had lost its configuration and was given it again");
        }
        if link.up.load(Ordering::Relaxed) && !self.last_error.is_empty() {
            eprintln!("ADC available again");
            self.last_error.clear();
        }
    }

    /// The timing thread has ended, or been told to: take its last bursts and
    /// what it ended with.
    fn finish(&mut self) -> Result<(), String> {
        self.collect();
        let Some(running) = self.running.take() else {
            return Ok(());
        };
        let ended = running.thread.join();
        self.batch.clear();
        self.batch.extend(running.bursts.try_iter());
        self.shared.record(&self.batch);
        self.shared.set_link(false);
        self.shared.set_flag(wire::REALTIME, false);
        ended.unwrap_or_else(|_| Err("the timing thread panicked".into()))
    }

    fn stop(&mut self) {
        if let Some(running) = &self.running {
            running.link.stop.store(true, Ordering::Relaxed);
        }
        if let Err(why) = self.finish() {
            eprintln!("ADC: {why}");
        }
    }

    fn unavailable(&mut self, why: String) {
        self.retry_at = Instant::now() + RETRY;
        if why != self.last_error {
            eprintln!("ADC unavailable: {why}; retrying every second");
            self.last_error = why;
        }
    }
}

impl<F> Drop for Adc<'_, F> {
    fn drop(&mut self) {
        self.stop();
    }
}

/// The timing thread.
fn read_until_stopped<B: Bus>(
    open: impl Fn(&Setup) -> io::Result<B>,
    setup: &Setup,
    timing: Timing,
    link: &Link,
    newest: &Newest,
    bursts: &SyncSender<Burst>,
) -> Result<(), String> {
    let bus = open(setup).map_err(|error| format!("{}: {error}", setup.device))?;
    let mut chip = Ads8688a::new(bus, &setup.inputs, setup.range)?;
    chip.configure().map_err(|fault| fault.to_string())?;
    link.realtime
        .store(timing.apply("reading the ADC"), Ordering::Relaxed);
    link.up.store(true, Ordering::Relaxed);
    read_on_time(&mut chip, setup, link, newest, bursts)
}

fn read_on_time<B: Bus>(
    chip: &mut Ads8688a<B>,
    setup: &Setup,
    link: &Link,
    newest: &Newest,
    bursts: &SyncSender<Burst>,
) -> Result<(), String> {
    let (period, inputs) = (setup.period_ns(), setup.input_bits());
    let mut losses = Losses::default();
    // Numbered from the system's start, so the numbers go on rising across a
    // restart of this program.
    let mut slot = sys::monotonic_ns() / period + 1;
    let mut verify_at = sys::monotonic_ns() + VERIFY_NS;
    while !link.stop.load(Ordering::Relaxed) {
        let due = slot * period;
        let now = sys::monotonic_ns();
        if now < due {
            sys::sleep_until(due.min(now + LONGEST_SLEEP_NS));
            continue;
        }
        let stamp = sys::wall_ns();
        let read = chip.read();
        let took = sys::monotonic_ns() - now;
        match read {
            Ok(codes) => {
                let burst = Burst {
                    stamp_ns: stamp + took / 2,
                    offset_ns: stamp - now,
                    slot: slot as u64,
                    codes,
                    late_us: microseconds(now - due),
                    spi_us: microseconds(took),
                    inputs,
                    range: setup.range,
                };
                newest.put(burst);
                // Fails only when the queue is full, and never waits.
                if bursts.try_send(burst).is_err() {
                    link.dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
            Err(fault) => configure_again(chip, fault, &mut losses, link)?,
        }
        if now >= verify_at {
            verify_at = now + VERIFY_NS;
            if let Err(fault) = chip.verify() {
                configure_again(chip, fault, &mut losses, link)?;
            }
        }
        slot = next_slot(slot, sys::monotonic_ns(), period);
    }
    Ok(())
}

/// The slot after `slot`. When whole ones have been missed, the latest one that
/// has begun: a train of late bursts would hold the CAN controller's bus.
pub(crate) fn next_slot(slot: i64, now: i64, period: i64) -> i64 {
    (slot + 1).max(now / period)
}

pub(crate) fn microseconds(nanoseconds: i64) -> u32 {
    u32::try_from(nanoseconds / 1000).unwrap_or(u32::MAX)
}

/// When the chip last lost its configuration.
#[derive(Default)]
struct Losses([i64; MAX_LOSSES]);

impl Losses {
    /// Whether this makes too many.
    fn add(&mut self, now: i64) -> bool {
        self.0.rotate_left(1);
        self.0[MAX_LOSSES - 1] = now;
        self.0[0] != 0 && now - self.0[0] <= LOSSES_WITHIN_NS
    }
}

fn configure_again<B: Bus>(
    chip: &mut Ads8688a<B>,
    fault: Fault,
    losses: &mut Losses,
    link: &Link,
) -> Result<(), String> {
    if matches!(fault, Fault::Bus(_)) {
        return Err(fault.to_string());
    }
    if losses.add(sys::monotonic_ns()) {
        return Err(format!(
            "it lost its configuration {MAX_LOSSES} times in {} s; last: {fault}",
            LOSSES_WITHIN_NS / 1_000_000_000
        ));
    }
    link.reconfigured.fetch_add(1, Ordering::Relaxed);
    chip.configure().map_err(|fault| fault.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn missed_slots_are_skipped_and_a_slightly_late_one_is_not() {
        assert_eq!(next_slot(10, 10_100, 1000), 11);
        assert_eq!(next_slot(10, 11_900, 1000), 11); // 0.9 late: read it now
        assert_eq!(next_slot(10, 12_100, 1000), 12);
        assert_eq!(next_slot(10, 57_500, 1000), 57);
    }

    #[test]
    fn three_losses_in_ten_seconds_are_too_many() {
        const SECOND: i64 = 1_000_000_000;
        let mut losses = Losses::default();
        assert!(!losses.add(100 * SECOND));
        assert!(!losses.add(105 * SECOND));
        assert!(!losses.add(111 * SECOND));
        assert!(losses.add(114 * SECOND));
    }

    #[test]
    fn a_setup_survives_the_wire_and_a_bad_one_is_refused() {
        let setup = Setup {
            burst_hz: 500.0,
            speed_hz: 8_000_000,
            range: 6,
            inputs: vec![0, 1, 2, 3, 4],
            device: "/dev/spidev0.1".into(),
        };
        assert_eq!(Setup::decode(&setup.encode()), Ok(setup.clone()));
        assert_eq!(setup.period_ns(), 2_000_000);
        for burst_hz in [0.0, -1.0, f64::NAN, f64::INFINITY, 1e6] {
            let bad = Setup {
                burst_hz,
                ..setup.clone()
            };
            assert!(Setup::decode(&bad.encode()).is_err(), "{burst_hz}");
        }
        assert!(Setup::decode(&setup.encode()[..14]).is_err());
    }
}
