//! The ADC reader: the chip's protocol against the Python driver's, and the
//! whole path from a chip that resets, stalls and vanishes to the daemon.

use std::collections::VecDeque;
use std::io;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::Arc;
use std::thread::{self, JoinHandle};
use std::time::Duration;

use canary_acq::adc::{Adc, Burst, Newest, Setup, Timing};
use canary_acq::ads8688a::{Ads8688a, Fault};
use canary_acq::server::{connect, Server, Shared};
use canary_acq::spi::{Bus, Frame};
use canary_acq::wire::{self, Request, ANY_AGE};

mod common;
use common::{assert_fixture, fixture_path, hex, socket_path, u32_at, u64_at, wait_for, Packet};

// -- the protocol, against src/collection/ads8688a.py -----------------------

/// Plays a chip's recorded answers, and insists on the recorded questions.
struct Replay(VecDeque<(String, Vec<[u8; 4]>)>);

impl Bus for Replay {
    fn transfer(&mut self, sent: &[Frame], received: &mut [[u8; 4]]) -> io::Result<()> {
        let (questions, answers) = self.0.pop_front().expect("more messages than recorded");
        let asked: Vec<String> = sent.iter().map(|frame| hex(frame.sent())).collect();
        assert_eq!(asked.join(","), questions);
        received[..answers.len()].copy_from_slice(&answers);
        Ok(())
    }
}

fn bytes(text: &str) -> [u8; 4] {
    let mut out = [0; 4];
    for (index, byte) in out.iter_mut().enumerate().take(text.len() / 2) {
        *byte = u8::from_str_radix(&text[2 * index..2 * index + 2], 16).unwrap();
    }
    out
}

/// The Python driver's conversations with a chip, written by
/// `tests/test_ads8688a.py`: the same questions here, and the same conclusions.
#[test]
fn it_says_and_concludes_what_the_python_driver_does() {
    let text = std::fs::read_to_string(fixture_path("ads8688a_v1.txt")).unwrap();
    let mut conversations = 0;
    for conversation in text.split("chip ").skip(1) {
        let mut lines = conversation.lines();
        let (inputs, range) = lines.next().unwrap().split_once(' ').unwrap();
        let inputs: Vec<u8> = inputs.split(',').map(|n| n.parse().unwrap()).collect();
        let steps: Vec<Vec<&str>> = lines.map(|line| line.split(' ').collect()).collect();
        let messages = steps
            .iter()
            .map(|step| (step[2].into(), step[3].split(',').map(bytes).collect()))
            .collect();
        let mut chip =
            Ads8688a::new(Replay(messages), &inputs, range.trim().parse().unwrap()).unwrap();
        for step in &steps {
            let outcome = match step[0] {
                "configure" => chip.configure().map(|()| "ok".to_string()),
                "verify" => chip.verify().map(|()| "ok".to_string()),
                "read" => chip.read().map(|codes| {
                    let codes = inputs.iter().map(|&n| codes[usize::from(n)].to_string());
                    codes.collect::<Vec<_>>().join(",")
                }),
                other => panic!("{other}"),
            };
            let outcome = outcome.unwrap_or_else(|fault| match fault {
                Fault::Register { register, .. } => format!("lost:{register:#04x}"),
                Fault::Bus(error) => panic!("{error}"),
            });
            assert_eq!(outcome, step[1], "{step:?}");
        }
        conversations += 1;
    }
    assert_eq!(conversations, 4);
}

#[test]
fn only_inputs_and_ranges_the_chip_has_are_accepted() {
    let chip = |inputs: &[u8], range| Ads8688a::new(Replay(VecDeque::new()), inputs, range).err();
    assert!(chip(&[0, 7], 6).is_none());
    for (inputs, range) in [
        (&[][..], 6),
        (&[8][..], 6),
        (&[1, 0][..], 6),
        (&[1, 1][..], 6),
        (&[0][..], 4),
    ] {
        assert!(chip(inputs, range).is_some(), "{inputs:?} {range}");
    }
}

// -- the whole program, on a chip that can be upset -------------------------

/// What a test does to the chip, and what it sees of it.
#[derive(Default)]
struct Bench {
    missing: AtomicBool,
    reset: AtomicBool,
    keeps_resetting: AtomicBool,
    /// How long the next message waits for the bus, in milliseconds.
    busy_ms: AtomicU64,
    in_use: AtomicU32,
    configured: AtomicU32,
}

struct Chip {
    bench: Arc<Bench>,
    registers: [u8; 16],
    selected: u8,
}

/// Input `n` always reads this.
fn code(input: u8) -> u16 {
    1000 * u16::from(input) + 7
}

impl Bus for Chip {
    fn transfer(&mut self, sent: &[Frame], received: &mut [[u8; 4]]) -> io::Result<()> {
        let busy = self.bench.busy_ms.swap(0, Ordering::Relaxed);
        thread::sleep(Duration::from_millis(busy));
        if self.bench.missing.load(Ordering::Relaxed) {
            return Err(io::Error::from_raw_os_error(libc::EIO));
        }
        let burst = sent[0].sent()[0] & 0xC0 == 0xC0;
        if self.bench.reset.swap(false, Ordering::Relaxed)
            || (burst && self.bench.keeps_resetting.load(Ordering::Relaxed))
        {
            self.registers = [0; 16];
        }
        for (frame, answer) in sent.iter().zip(received) {
            match *frame.sent() {
                [high, _, _, _] => {
                    let [a, b] = code(self.selected).to_be_bytes();
                    *answer = [0, 0, a, b];
                    match high {
                        0x85 => {
                            self.registers = [0; 16];
                            self.bench.configured.fetch_add(1, Ordering::Relaxed);
                        }
                        0x00 => {}
                        _ => self.selected = high >> 2 & 7,
                    }
                }
                [address, value, _] => {
                    let register = &mut self.registers[usize::from(address >> 1)];
                    if address & 1 == 1 {
                        *register = value;
                    }
                    *answer = [0, 0, *register, 0];
                }
                _ => panic!("{frame:?}"),
            }
        }
        Ok(())
    }
}

impl Drop for Chip {
    fn drop(&mut self) {
        self.bench.in_use.fetch_sub(1, Ordering::Relaxed);
    }
}

struct Running {
    path: PathBuf,
    newest: Arc<Newest>,
    bench: Arc<Bench>,
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

fn serve() -> Running {
    let (path, stop) = (socket_path(), Arc::new(AtomicBool::new(false)));
    let (bench, newest) = (Arc::new(Bench::default()), Arc::new(Newest::default()));
    let thread = {
        let (path, stop, bench) = (path.clone(), stop.clone(), bench.clone());
        let newest = newest.clone();
        thread::spawn(move || {
            let shared = Shared::new(100_000);
            let mut server = Server::bind(&path, &shared).unwrap();
            let open = move |_: &Setup| {
                if bench.missing.load(Ordering::Relaxed) {
                    return Err(io::Error::from_raw_os_error(libc::ENOENT));
                }
                let users = bench.in_use.fetch_add(1, Ordering::Relaxed);
                assert_eq!(users, 0, "the chip has two users");
                Ok(Chip {
                    bench: bench.clone(),
                    registers: [0; 16],
                    selected: 0,
                })
            };
            let mut adc = Adc::new(&shared, Timing::default(), open).leaving_newest_in(newest);
            server
                .run(&mut adc, Duration::from_millis(2), &stop)
                .unwrap();
        })
    };
    wait_for(|| connect(&path).is_ok());
    Running {
        path,
        newest,
        bench,
        stop,
        thread: Some(thread),
    }
}

impl Drop for Running {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Relaxed);
        let ended = self.thread.take().unwrap().join();
        if !thread::panicking() {
            ended.unwrap();
            assert_eq!(self.bench.in_use.load(Ordering::Relaxed), 0);
        }
    }
}

type Daemon = common::Daemon<Burst>;

fn setup(inputs: &[u8]) -> Setup {
    Setup {
        burst_hz: 500.0,
        speed_hz: 8_000_000,
        range: 6,
        inputs: inputs.to_vec(),
        device: "/dev/spidev0.1".into(),
    }
}

fn subscribed(running: &Running, setup: &Setup) -> Daemon {
    let daemon = Daemon::connect(&running.path);
    daemon.ask(Request::Configure(setup.encode()));
    daemon.subscribe(ANY_AGE);
    daemon
}

#[derive(Debug)]
struct Seen {
    slot: u64,
    codes: Vec<u16>,
    spi_us: u32,
    inputs: u8,
}

fn bursts_in(packet: &Packet) -> Vec<Seen> {
    let one = |bytes: &Vec<u8>| Seen {
        slot: u64_at(bytes, 8),
        codes: bytes[16..32]
            .chunks(2)
            .map(|code| u16::from_le_bytes([code[0], code[1]]))
            .collect(),
        spi_us: u32_at(bytes, 36),
        inputs: bytes[40],
    };
    packet.records.iter().map(one).collect()
}

/// Take bursts until `enough` of them, acknowledging each packet.
fn take(daemon: &Daemon, enough: impl Fn(&[Seen]) -> bool) -> Vec<Seen> {
    let mut seen = Vec::new();
    while !enough(&seen) {
        let packet = daemon.packet().unwrap();
        seen.extend(bursts_in(&packet));
        daemon.acknowledge(&packet);
        assert!(seen.len() < 20_000, "40 s of bursts");
    }
    seen
}

#[test]
fn readings_go_on_while_the_daemon_is_restarted() {
    let running = serve();
    let daemon = subscribed(&running, &setup(&[0, 1, 4]));
    let before = take(&daemon, |seen| seen.len() >= 50);
    assert_eq!(before[0].codes, [7, 1007, 0, 0, 4007, 0, 0, 0]);
    assert!(before.iter().all(|burst| burst.inputs == 0b1_0011));
    drop(daemon);
    thread::sleep(Duration::from_millis(100));
    // The same configuration again: the chip is left alone.
    let daemon = subscribed(&running, &setup(&[0, 1, 4]));
    let after = take(&daemon, |seen| seen.len() >= 50);
    assert_eq!(running.bench.configured.load(Ordering::Relaxed), 1);
    let slots: Vec<u64> = before.iter().chain(&after).map(|b| b.slot).collect();
    assert!(slots.windows(2).all(|pair| pair[0] < pair[1]), "{slots:?}");
    // It was read while nobody was connected: at 500 Hz, 100 ms is 50 slots.
    // This machine may be busy, so not every one.
    let (last, first) = (before[before.len() - 1].slot, after[0].slot);
    assert!(first - last < 40, "{last} then {first}");
}

/// The feed's thread takes each reading from there (`feed.rs`): without it every
/// frame on the vehicle's bus is a sensor fault.
#[test]
fn each_reading_is_left_for_the_measurement_feed_as_it_is_taken() {
    let running = serve();
    assert_eq!(running.newest.get(), None);
    let daemon = subscribed(&running, &setup(&[0, 1, 4]));
    take(&daemon, |seen| seen.len() >= 5);
    let first = running.newest.get().expect("a reading");
    assert_eq!(first.codes, [7, 1007, 0, 0, 4007, 0, 0, 0]);
    wait_for(|| running.newest.get().is_some_and(|b| b.slot > first.slot));
}

#[test]
fn another_configuration_takes_the_chip_over() {
    let running = serve();
    take(&subscribed(&running, &setup(&[0])), |seen| seen.len() >= 5);
    let daemon = subscribed(&running, &setup(&[2, 3]));
    // What was read before says so, and is followed by what was asked for.
    let seen = take(&daemon, |seen| seen.last().is_some_and(|b| b.inputs != 1));
    let last = seen.last().unwrap();
    assert_eq!((last.inputs, last.codes[2]), (0b1100, 2007));
}

#[test]
fn a_chip_that_resets_loses_one_burst_and_no_more() {
    let running = serve();
    let daemon = subscribed(&running, &setup(&[0]));
    take(&daemon, |seen| seen.len() >= 5);
    running.bench.reset.store(true, Ordering::Relaxed);
    wait_for(|| running.bench.configured.load(Ordering::Relaxed) == 2);
    take(&daemon, |seen| seen.len() >= 20);
    assert!(daemon.packet().unwrap().link_up);
}

#[test]
fn a_chip_that_keeps_resetting_is_reported_and_gives_no_readings() {
    let running = serve();
    running.bench.keeps_resetting.store(true, Ordering::Relaxed);
    let daemon = subscribed(&running, &setup(&[0]));
    wait_for(|| running.bench.configured.load(Ordering::Relaxed) >= 3);
    let beat = daemon.packet().unwrap();
    assert_eq!((beat.received, beat.records.len()), (0, 0));
    wait_for(|| !daemon.packet().unwrap().link_up);
    running
        .bench
        .keeps_resetting
        .store(false, Ordering::Relaxed);
    take(&daemon, |seen| seen.len() >= 5);
}

#[test]
fn a_missing_chip_is_reported_and_waited_for() {
    let running = serve();
    running.bench.missing.store(true, Ordering::Relaxed);
    let daemon = subscribed(&running, &setup(&[0]));
    assert!(!daemon.packet().unwrap().link_up);
    running.bench.missing.store(false, Ordering::Relaxed);
    take(&daemon, |seen| seen.len() >= 5);
    // It goes away while it is being read, and comes back.
    running.bench.missing.store(true, Ordering::Relaxed);
    wait_for(|| {
        let packet = daemon.packet().unwrap();
        daemon.acknowledge(&packet);
        !packet.link_up
    });
    running.bench.missing.store(false, Ordering::Relaxed);
    take(&daemon, |seen| seen.len() >= 5);
}

#[test]
fn a_wait_for_the_bus_is_measured_and_the_missed_slots_are_not_caught_up() {
    let running = serve();
    let daemon = subscribed(&running, &setup(&[0]));
    take(&daemon, |seen| seen.len() >= 5);
    running.bench.busy_ms.store(60, Ordering::Relaxed);
    let slow = |burst: &Seen| burst.spi_us >= 60_000;
    let seen = take(&daemon, |seen| seen.iter().rev().skip(3).any(slow));
    let at = seen.iter().position(slow).unwrap();
    // 60 ms is 30 slots, and the next burst is for the one that had just begun.
    assert!(seen[at + 1].slot - seen[at].slot >= 30, "{seen:?}");
}

#[test]
fn the_newest_reading_can_be_asked_for() {
    let running = serve();
    let looker = Daemon::connect(&running.path);
    looker.ask(Request::Latest);
    assert_eq!(looker.packet().unwrap().records.len(), 0);
    let daemon = subscribed(&running, &setup(&[0]));
    take(&daemon, |seen| seen.len() >= 5);
    let looker = Daemon::connect(&running.path);
    looker.ask(Request::Latest);
    let newest = bursts_in(&looker.packet().unwrap());
    assert_eq!((newest.len(), newest[0].codes[0]), (1, 7));
}

#[test]
fn a_configuration_it_cannot_use_ends_the_connection() {
    let running = serve();
    let daemon = Daemon::connect(&running.path);
    daemon.ask(Request::Configure(vec![0; 40]));
    assert!(daemon.packet().is_none());
}

/// The bytes `src/collection/hat_adc_process.py` is tested against.
#[test]
fn the_wire_format_is_the_one_the_daemon_is_tested_against() {
    let sample = [Burst {
        stamp_ns: 1_798_588_800_123_456_789,
        offset_ns: 0,
        slot: 0x1_0000_0005,
        codes: [29_184, 19_200, 8_960, 64_000, 33_050, 0, 0, 0],
        late_us: 73,
        spi_us: 1_250,
        inputs: 0b1_1111,
        range: 6,
    }];
    let header = wire::Header {
        kind: wire::BATCH,
        count: 1,
        first_seq: 9,
        received: 10,
        lost_reading: 1,
        overrun: 2,
        expired: 3,
        pending: 0,
        flags: wire::LINK_UP | wire::REALTIME,
        instance: 1_798_588_700_000_000_001,
        capacity: 150_000,
    };
    let mut packet = Vec::new();
    wire::encode(&mut packet, &header, &sample, 0);
    let configure = wire::encode_request(&Request::Configure(setup(&[0, 1, 2, 3, 4]).encode()));
    let latest = wire::encode_request(&Request::Latest);
    let text = format!(
        "batch {}\nconfigure {}\nlatest {}\n",
        hex(&packet),
        hex(&configure),
        hex(&latest)
    );
    assert_fixture("adc_v1.txt", &text);
}
