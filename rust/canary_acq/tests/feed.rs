//! The measurement feed as the daemon meets it: a real socket, and a bus that
//! writes down what it is given.

use std::io;
use std::os::fd::{AsRawFd, OwnedFd};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::mpsc::sync_channel;
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use canary_acq::adc::{Burst, Newest, Timing};
use canary_acq::can_send::{Frame, Heard, Link};
use canary_acq::feed::{Feed, Outcome, Sent, SentFrames};
use canary_acq::feed_values::{Baro, Setup};
use canary_acq::history::Record;
use canary_acq::server::{connect, Server, Shared};
use canary_acq::sys;
use canary_acq::wire::ANY_AGE;

mod common;
use common::{assert_fixture, fixture_path, hex, socket_path, u32_at, u64_at, wait_for, Daemon};

/// How many frames were sent, and the newest.
#[derive(Default)]
struct Bus {
    frames: AtomicU64,
    newest: Mutex<Option<[u8; 8]>>,
    missing: AtomicBool,
    /// Nobody acknowledges.
    silent: AtomicBool,
}

struct OnBus(Arc<Bus>, Option<Heard>);

impl Link for OnBus {
    fn send(&mut self, frame: &Frame) -> io::Result<()> {
        self.0.frames.fetch_add(1, Ordering::SeqCst);
        *self.0.newest.lock().unwrap() = Some(frame.data);
        let stamp_ns = Some(sys::wall_ns());
        let data = frame.data;
        self.1 = Some(Heard::Sent { data, stamp_ns });
        Ok(())
    }

    fn heard(&mut self) -> io::Result<Option<Heard>> {
        if self.0.silent.load(Ordering::SeqCst) {
            return Ok(None);
        }
        Ok(self.1.take())
    }
}

struct Running {
    feed: PathBuf,
    sent: PathBuf,
    bus: Arc<Bus>,
    stop: Arc<AtomicBool>,
    threads: Vec<JoinHandle<()>>,
}

fn serve() -> Running {
    let (feed, sent) = (socket_path(), socket_path());
    let (bus, stop) = (Arc::new(Bus::default()), Arc::new(AtomicBool::new(false)));
    let (sender, from) = sync_channel(1024);
    let its_bus = bus.clone();
    let open = move |_: &Setup| {
        if its_bus.missing.load(Ordering::SeqCst) {
            return Err(io::Error::from_raw_os_error(libc::ENODEV));
        }
        Ok(OnBus(its_bus.clone(), None))
    };
    let newest = Arc::new(Newest::default());
    let mut control = Feed::bind(&feed, newest, Timing::default(), sender, open).unwrap();
    let (its_stop, its_path, its_other_stop) = (stop.clone(), sent.clone(), stop.clone());
    let threads = vec![
        thread::spawn(move || control.run(&its_stop).unwrap()),
        thread::spawn(move || {
            let shared = Shared::new(1000);
            let mut frames = SentFrames { from, to: &shared };
            Server::bind(&its_path, &shared)
                .unwrap()
                .run(&mut frames, Duration::from_millis(5), &its_other_stop)
                .unwrap();
        }),
    ];
    wait_for(|| connect(&sent).is_ok());
    Running {
        feed,
        sent,
        bus,
        stop,
        threads,
    }
}

impl Running {
    fn frames(&self) -> u64 {
        self.bus.frames.load(Ordering::SeqCst)
    }

    /// Whether any frame goes out in the next 60 ms: six moments.
    fn sends(&self) -> bool {
        let before = self.frames();
        thread::sleep(Duration::from_millis(60));
        self.frames() > before
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        for thread in self.threads.drain(..) {
            let ended = thread.join();
            if !thread::panicking() {
                ended.unwrap();
            }
        }
    }
}

struct Control(OwnedFd);

impl Control {
    fn connect(running: &Running) -> Self {
        Control(connect(&running.feed).unwrap())
    }

    /// The answer; empty when the connection was closed instead.
    fn ask(&self, request: &str) -> String {
        // SAFETY: a live buffer of that length.
        unsafe {
            libc::send(
                self.0.as_raw_fd(),
                request.as_ptr().cast(),
                request.len(),
                libc::MSG_NOSIGNAL,
            )
        };
        self.answer()
    }

    fn answer(&self) -> String {
        let ready = sys::poll(&[(self.0.as_raw_fd(), libc::POLLIN)], 20_000).unwrap();
        assert_ne!(ready, [0], "no answer in 20 s");
        let mut bytes = vec![0u8; 4096];
        // SAFETY: a live buffer of that length.
        let length = unsafe { libc::recv(self.0.as_raw_fd(), bytes.as_mut_ptr().cast(), 4096, 0) };
        bytes.truncate(length.max(0) as usize);
        String::from_utf8(bytes).unwrap()
    }

    fn permit(&self, ms: i64) -> String {
        self.ask(&format!(
            "permit\nuntil {}",
            sys::monotonic_ns() + ms * 1_000_000
        ))
    }
}

/// What the daemon sends (`tests/test_measurement_feed.py` writes the file).
fn setup(name: &str) -> String {
    let text = std::fs::read_to_string(fixture_path("feed_setup_v1.txt")).unwrap();
    let (_, rest) = text.split_once(&format!("[{name}]\n")).unwrap();
    rest.split("\n\n").next().unwrap().trim_end().to_owned()
}

fn armed(running: &Running) -> Control {
    let control = Control::connect(running);
    let answer = control.ask(&format!("setup\n{}", setup("synthetic")));
    assert!(answer.starts_with("ok\npermitted 0\n"), "{answer}");
    control
}

#[test]
fn it_sends_only_while_it_is_allowed_to() {
    let running = serve();
    let control = armed(&running);
    assert!(!running.sends(), "set up, and not allowed yet");
    assert!(control.permit(900).contains("permitted 1"));
    wait_for(|| running.frames() >= 5);
    assert_eq!(
        running.bus.newest.lock().unwrap().unwrap()[4],
        4,
        "synthetic"
    );
    // Once this is answered there is not one frame more.
    assert!(control.ask("hold").contains("permitted 0"));
    assert!(!running.sends());
    // Permission that is not renewed runs out.
    control.permit(50);
    thread::sleep(Duration::from_millis(150));
    assert!(!running.sends());
    assert!(control.ask("hold").contains("lapses 1"));
}

#[test]
fn a_daemon_that_goes_away_has_stopped_it() {
    let running = serve();
    let control = armed(&running);
    control.permit(900);
    wait_for(|| running.frames() >= 2);
    drop(control);
    // Long before the permission would have run out, and for good.
    let gone = Instant::now();
    wait_for(|| !running.sends());
    assert!(gone.elapsed() < Duration::from_millis(600));
    let next = Control::connect(&running);
    let answer = next.permit(900);
    assert!(answer.starts_with("refused nothing was set up"), "{answer}");
    assert!(!running.sends());
}

#[test]
fn a_frame_left_with_the_controller_is_remembered_by_the_next_arming() {
    let running = serve();
    running.bus.silent.store(true, Ordering::SeqCst);
    let control = armed(&running);
    control.permit(900);
    wait_for(|| running.frames() == 1);
    drop(control);
    wait_for(|| connect(&running.feed).is_ok());
    thread::sleep(Duration::from_millis(200)); // that connection is gone again
    let next = armed(&running);
    assert!(next.permit(300).contains("in_flight 1"));
    assert!(!running.sends(), "no second one joins it");
    running.bus.silent.store(false, Ordering::SeqCst);
    next.permit(900);
    wait_for(|| running.frames() >= 5);
}

#[test]
fn one_program_has_it_at_a_time() {
    let running = serve();
    let first = armed(&running);
    let second = Control::connect(&running);
    assert_eq!(second.answer(), "refused another program has the feed");
    first.permit(900);
    wait_for(|| running.frames() >= 2);
}

#[test]
fn a_request_that_it_cannot_use_ends_the_connection_and_the_feed() {
    for (request, why) in [
        (format!("permit\nuntil {}", i64::MAX), "more than a second"),
        ("permit\nuntil soon".into(), "bad until"),
        ("permit\nuntil 1\nbaro 80".into(), "bad baro"),
        ("shout".into(), "request \"shout\""),
        (format!("setup\n{}", setup("synthetic")), "set up twice"),
    ] {
        let running = serve();
        let control = armed(&running);
        control.permit(900);
        let answer = control.ask(&request);
        assert!(answer.starts_with("refused"), "{answer}");
        assert!(answer.contains(why), "{answer}");
        assert!(!running.sends(), "{request}");
        assert_eq!(control.answer(), "", "closed");
    }
}

#[test]
fn a_bus_that_cannot_be_opened_is_named() {
    let running = serve();
    running.bus.missing.store(true, Ordering::SeqCst);
    let control = Control::connect(&running);
    let answer = control.ask(&format!("setup\n{}", setup("synthetic")));
    assert!(
        answer.starts_with("refused can0: No such device"),
        "{answer}"
    );
}

#[test]
fn the_frames_that_were_sent_can_be_fetched_with_their_ages() {
    let running = serve();
    let control = armed(&running);
    control.permit(900);
    wait_for(|| running.frames() >= 10);
    control.ask("hold");
    let tool = Daemon::<Sent>::connect(&running.sent);
    tool.subscribe(ANY_AGE);
    let mut frames = Vec::new();
    while frames.len() < 9 {
        let packet = tool.packet().unwrap();
        tool.acknowledge(&packet);
        frames.extend(packet.records);
    }
    for frame in &frames {
        // A made-up reading is at most 2 ms old when it is sent, plus however
        // long this machine took.
        assert!(u64_at(frame, 8) < 500_000_000, "age {}", u64_at(frame, 8));
        assert!(u32_at(frame, 32) < 500_000, "late {}", u32_at(frame, 32));
        assert_eq!(u32_at(frame, 40), 0, "on the bus");
        assert_eq!(frame[44 + 4], 4, "synthetic");
    }
    let numbers: Vec<u64> = frames.iter().map(|frame| u64_at(frame, 16)).collect();
    assert!(numbers.windows(2).all(|pair| pair[1] == pair[0] + 1));
}

/// The records as `tools/feed_age.py` reads them, one of each outcome.
#[test]
fn the_records_are_the_ones_the_tool_is_tested_with() {
    use Outcome::*;
    let mut text = String::new();
    let outcomes = [
        OnTheBus, NoStamp, ClockSet, GivenUp, Refused, HeldBack, Lapsed, Held, IdTaken,
    ];
    for (outcome, seq) in outcomes.into_iter().zip(7..) {
        let record = Sent {
            stamp_ns: 1_800_000_000_000_000_001,
            offset_ns: 0,
            age_ns: if seq == 7 { 1_234_567 } else { -1 },
            seq,
            slot: 123_456_789_012,
            late_us: 11,
            wait_us: 22,
            outcome,
            data: [1, 2, 3, 4, 5, 6, 7, 0],
        };
        let mut bytes = record.stamp_ns.to_le_bytes().to_vec();
        record.encode(&mut bytes);
        assert_eq!(bytes.len(), Sent::BYTES);
        text += &format!("{outcome:?} {}\n", hex(&bytes));
    }
    assert_fixture("feed_sent_v1.txt", &text);
}

/// The daemon's setup, and what this side makes of some readings.
/// `tests/test_measurement_feed.py` checks every value here against the daemon's
/// own converters.
#[test]
fn the_values_are_the_ones_the_daemon_checks() {
    const NOW: i64 = 1_000_000_000_000;
    let adc = Setup::decode(&setup("adc")).unwrap();
    let mut text = String::new();
    let mut counter = 250u8;
    for (codes, baro, age_ms) in [
        // Idle, full boost, hot, cold, 63 kPa at a pass.
        ([29_184, 5_600, 8_960, 64_000], 81.0, 1),
        ([29_184, 27_000, 5_200, 64_000], 80.0, 1),
        ([29_184, 24_000, 4_000, 63_500], 80.0, 2),
        ([29_184, 20_000, 38_000, 64_300], 79.0, 3),
        ([29_184, 26_000, 12_000, 64_000], 63.0, 19),
        // Late.
        ([29_184, 26_000, 12_000, 64_000], 80.0, 21),
        // Pressure wire open, NTC open, sensor supply off.
        ([29_184, 300, 12_000, 64_000], 80.0, 1),
        ([29_184, 26_000, 63_900, 64_000], 80.0, 1),
        ([29_184, 26_000, 12_000, 20_000], 80.0, 1),
    ] {
        let burst = Burst {
            stamp_ns: NOW - age_ms * 1_000_000,
            codes: [codes[0], codes[1], codes[2], codes[3], 33_050, 0, 0, 0],
            inputs: 0b1_1111,
            range: 6,
            ..Burst::default()
        };
        let baro_then = Baro {
            kpa: baro,
            at_ns: NOW,
        };
        let reading = adc.reading(Some(burst), Some(baro_then), NOW);
        let frame = adc.layout.frame(&reading, counter);
        let sent = hex(&frame.data[..usize::from(frame.len)]);
        let codes = codes.map(|code| code.to_string()).join(",");
        text += &format!(
            "{codes} {baro} {age_ms} {counter} {:03x}#{sent}\n",
            frame.id
        );
        counter = counter.wrapping_add(1);
    }
    assert_fixture("feed_frames_v1.txt", &text);
}
