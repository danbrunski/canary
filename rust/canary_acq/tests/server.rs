//! The receiver as a daemon meets it: a real socket, a client that stalls, goes
//! away and comes back.

use std::io;
use std::os::unix::net::UnixDatagram;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use canary_acq::can::{Frame, Receiver};
use canary_acq::server::{connect, Fixed, Server, Shared, BATCH_RECORDS};
use canary_acq::wire::{self, Request, ANY_AGE};
use canary_acq::{receive, sys};

mod common;
use common::{assert_fixture, hex, socket_path, u32_at, wait_for, Packet};

struct Running {
    path: PathBuf,
    shared: Arc<Shared<Frame>>,
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

fn serve(capacity: usize) -> Running {
    let (path, stop) = (socket_path(), Arc::new(AtomicBool::new(false)));
    let shared = Arc::new(Shared::new(capacity));
    let thread = {
        let (path, stop, shared) = (path.clone(), stop.clone(), shared.clone());
        thread::spawn(move || {
            let mut server = Server::bind(&path, &shared).unwrap();
            server
                .run(&mut Fixed, Duration::from_millis(2), &stop)
                .unwrap();
        })
    };
    wait_for(|| connect(&path).is_ok());
    Running {
        path,
        shared,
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
        }
    }
}

/// Frames numbered by their id, `age_ms` old.
fn frames(ids: std::ops::Range<u32>, age_ms: i64) -> Vec<Frame> {
    ids.map(|id| Frame {
        stamp_ns: sys::wall_ns() - age_ms * 1_000_000,
        offset_ns: sys::clock_offset_ns(),
        id,
        len: 1,
        data: [id as u8, 0, 0, 0, 0, 0, 0, 0],
    })
    .collect()
}

type Daemon = common::Daemon<Frame>;

fn subscribed(running: &Running, max_age_ms: u32) -> (Daemon, Packet) {
    let daemon = Daemon::connect(&running.path);
    let hello = daemon.subscribe(max_age_ms);
    (daemon, hello)
}

fn ids_in(packet: &Packet) -> Vec<u32> {
    packet
        .records
        .iter()
        .map(|frame| u32_at(frame, 8))
        .collect()
}

/// Take packets until `count` frames have come, acknowledging each.
fn take(daemon: &Daemon, count: usize) -> Vec<u32> {
    let mut ids = Vec::new();
    while ids.len() < count {
        let packet = daemon.packet().unwrap();
        ids.extend(ids_in(&packet));
        daemon.acknowledge(&packet);
    }
    ids
}

fn ids(range: std::ops::Range<u32>) -> Vec<u32> {
    range.collect()
}

#[test]
fn a_backlog_and_then_live_frames_arrive_once_each_and_in_order() {
    let running = serve(10_000);
    running.shared.record(&frames(0..2_000, 0));
    let (daemon, hello) = subscribed(&running, ANY_AGE);
    assert_eq!((hello.first_seq, hello.received), (0, 2_000));
    assert_eq!(hello.pending, 2_000);
    assert_eq!(take(&daemon, 2_000), ids(0..2_000));
    running.shared.record(&frames(2_000..2_010, 0));
    assert_eq!(take(&daemon, 10), ids(2_000..2_010));
}

#[test]
fn a_daemon_that_comes_back_resumes_after_what_it_acknowledged() {
    let running = serve(10_000);
    running.shared.record(&frames(0..100, 0));
    let (daemon, _) = subscribed(&running, ANY_AGE);
    assert_eq!(take(&daemon, 100), ids(0..100));
    // This batch reaches the daemon, which dies before taking it in.
    running.shared.record(&frames(100..150, 0));
    assert_eq!(daemon.packet().unwrap().first_seq, 100);
    drop(daemon);
    running.shared.record(&frames(150..200, 0));
    let (daemon, hello) = subscribed(&running, ANY_AGE);
    assert_eq!((hello.overrun, hello.expired), (0, 0));
    assert_eq!(take(&daemon, 100), ids(100..200));
}

#[test]
fn a_daemon_that_dies_with_batches_unread_still_resumes_after_its_last_word() {
    let running = serve(10_000);
    let batch = BATCH_RECORDS as u32;
    running.shared.record(&frames(0..3 * batch, 0));
    let (daemon, _) = subscribed(&running, ANY_AGE);
    assert_eq!(take(&daemon, BATCH_RECORDS), ids(0..batch));
    drop(daemon); // two more batches are in its socket
    let (daemon, hello) = subscribed(&running, ANY_AGE);
    assert_eq!(hello.first_seq, u64::from(batch));
    assert_eq!(take(&daemon, 2 * BATCH_RECORDS), ids(batch..3 * batch));
}

#[test]
fn a_restarted_daemon_can_leave_the_old_frames_behind() {
    let running = serve(10_000);
    running.shared.record(&frames(0..30, 60_000));
    running.shared.record(&frames(30..50, 100));
    let (daemon, hello) = subscribed(&running, 5_000);
    assert_eq!((hello.first_seq, hello.expired, hello.overrun), (30, 30, 0));
    assert_eq!(take(&daemon, 20), ids(30..50));
}

#[test]
fn a_stall_longer_than_the_history_is_counted_to_the_frame() {
    let running = serve(1_000);
    let (daemon, _) = subscribed(&running, ANY_AGE);
    // The daemon reads nothing: its socket fills, then the history wraps.
    for start in (0..20_000).step_by(100) {
        running.shared.record(&frames(start..start + 100, 0));
        thread::sleep(Duration::from_micros(200));
    }
    let (mut seen, mut expected, mut skipped) = (0u64, 0u64, 0u64);
    let last = loop {
        let packet = daemon.packet().unwrap();
        skipped += packet.first_seq - expected;
        expected = packet.next_seq();
        seen += packet.records.len() as u64;
        assert_eq!(
            ids_in(&packet),
            ids(packet.first_seq as u32..expected as u32),
            "a frame's number and its content parted"
        );
        if expected == 20_000 {
            break packet;
        }
    };
    assert!(
        skipped > 0,
        "nothing was overwritten, so nothing was tested"
    );
    assert_eq!(last.overrun, skipped);
    assert_eq!(seen + skipped, 20_000);
}

#[test]
fn a_connection_that_only_looks_does_not_displace_the_daemon() {
    let running = serve(1_000);
    let (daemon, _) = subscribed(&running, ANY_AGE);
    let looker = Daemon::connect(&running.path);
    thread::sleep(Duration::from_millis(20));
    drop(looker);
    running.shared.record(&frames(0..5, 0));
    assert_eq!(take(&daemon, 5), ids(0..5));
    // One that subscribes does: it is the restarted daemon.
    let (second, _) = subscribed(&running, ANY_AGE);
    wait_for(|| daemon.packet().is_none());
    running.shared.record(&frames(5..8, 0));
    assert_eq!(take(&second, 3), ids(5..8));
}

#[test]
fn the_newest_record_can_be_asked_for_without_disturbing_the_daemon() {
    let running = serve(1_000);
    let looker = Daemon::connect(&running.path);
    looker.ask(Request::Latest);
    let none = looker.packet().unwrap();
    assert_eq!((none.kind, none.records.len()), (wire::BATCH, 0));

    let (daemon, _) = subscribed(&running, ANY_AGE);
    running.shared.record(&frames(0..5, 0));
    assert_eq!(take(&daemon, 5), ids(0..5));
    running.shared.record(&frames(5..8, 0));
    let looker = Daemon::connect(&running.path);
    looker.ask(Request::Latest);
    let newest = looker.packet().unwrap();
    assert_eq!((newest.first_seq, ids_in(&newest)), (7, vec![7]));
    assert_eq!(take(&daemon, 3), ids(5..8));
    drop(daemon);
    let (_, hello) = subscribed(&running, 0);
    assert_eq!((hello.first_seq, hello.expired), (8, 0));
}

#[test]
fn an_acknowledgement_of_frames_never_sent_skips_nothing() {
    let running = serve(1_000);
    let (daemon, _) = subscribed(&running, ANY_AGE);
    daemon.ask(Request::Ack { next_seq: 500 });
    running.shared.record(&frames(0..3, 0));
    assert_eq!(take(&daemon, 3), ids(0..3));
    drop(daemon);
    running.shared.record(&frames(3..6, 0));
    let (daemon, _) = subscribed(&running, ANY_AGE);
    assert_eq!(take(&daemon, 3), ids(3..6));
}

#[test]
fn another_protocol_version_is_refused() {
    let running = serve(1_000);
    let daemon = Daemon::connect(&running.path);
    let mut request = wire::encode_request(&Request::Subscribe { max_age_ms: 0 });
    request[0] += 1;
    daemon.send(&request);
    assert!(daemon.packet().is_none());
}

#[test]
fn a_silent_bus_still_sends_heartbeats_with_the_counters() {
    let running = serve(1_000);
    running.shared.set_link(true);
    let (daemon, hello) = subscribed(&running, ANY_AGE);
    assert_eq!((hello.link_up, hello.lost_reading), (true, 0));
    running.shared.add_lost_reading(7);
    running.shared.set_link(false);
    let beat = daemon.packet().unwrap();
    assert_eq!((beat.kind, beat.records.len()), (wire::BATCH, 0));
    assert_eq!((beat.lost_reading, beat.link_up), (7, false));
}

#[test]
fn a_second_receiver_is_refused_and_a_leftover_socket_file_is_not() {
    let running = serve(10);
    let shared = Shared::<Frame>::new(10);
    let second = Server::bind(&running.path, &shared);
    assert_eq!(second.err().unwrap().kind(), io::ErrorKind::AddrInUse);

    let leftover = socket_path();
    drop(std::os::unix::net::UnixListener::bind(&leftover).unwrap());
    assert!(leftover.exists());
    drop(Server::bind(&leftover, &shared).unwrap());
    assert!(!leftover.exists(), "a stopped receiver leaves its socket");
}

#[test]
fn an_interface_that_comes_back_is_received_again() {
    let shared = Arc::new(Shared::new(1_000));
    let stop = Arc::new(AtomicBool::new(false));
    // Attempts to open: down, then one that works.
    let (bus, socket) = UnixDatagram::pair().unwrap();
    let attempts = Arc::new(Mutex::new(vec![
        Ok(Receiver::on(socket.into()).unwrap()),
        Err(io::Error::from_raw_os_error(libc::ENETDOWN)),
    ]));
    let thread = {
        let (shared, stop, attempts) = (shared.clone(), stop.clone(), attempts.clone());
        thread::spawn(move || {
            let open = || {
                let mut attempts = attempts.lock().unwrap();
                attempts
                    .pop()
                    .unwrap_or_else(|| Err(io::Error::from_raw_os_error(libc::ENODEV)))
            };
            receive::run(open, &shared, &stop);
        })
    };
    let mut raw = [0u8; 16];
    raw[0] = 0x55;
    bus.send(&raw).unwrap();
    wait_for(|| shared.received() == 1);
    assert_eq!(attempts.lock().unwrap().len(), 0);
    stop.store(true, Ordering::Relaxed);
    thread.join().unwrap();
}

/// The bytes `src/collection/can_receiver.py` is tested against.
#[test]
fn the_wire_format_is_the_one_the_daemon_is_tested_against() {
    let sample = [
        Frame {
            stamp_ns: 1_798_588_800_123_456_789,
            id: 0x1F9,
            len: 8,
            data: [0x05, 0x12, 0xFF, 0x00, 0x80, 0x7F, 0x01, 0xFE],
            ..Frame::default()
        },
        Frame {
            stamp_ns: 1_798_588_800_124_000_000,
            id: libc::CAN_EFF_FLAG | 0x18DA_F110,
            len: 3,
            data: [1, 2, 3, 0, 0, 0, 0, 0],
            ..Frame::default()
        },
        Frame {
            stamp_ns: 1_798_588_800_125_000_000,
            id: libc::CAN_ERR_FLAG | 0x4,
            len: 8,
            data: [0, 1, 0, 0, 0, 0, 0, 0],
            ..Frame::default()
        },
        Frame {
            stamp_ns: 1_798_588_800_126_000_000,
            id: libc::CAN_RTR_FLAG | 0x321,
            len: 2,
            ..Frame::default()
        },
    ];
    let header = wire::Header {
        kind: wire::BATCH,
        count: sample.len() as u32,
        first_seq: 0x1_0000_0002,
        received: 0x1_0000_0010,
        lost_reading: 3,
        overrun: 5,
        expired: 7,
        pending: 10,
        flags: wire::LINK_UP,
        instance: 1_798_588_700_000_000_001,
        capacity: 524_288,
    };
    let mut packet = Vec::new();
    wire::encode(&mut packet, &header, &sample, 0);
    let text = format!(
        "batch {}\nsubscribe_5000ms {}\nack_4294967298 {}\n",
        hex(&packet),
        hex(&wire::encode_request(&Request::Subscribe {
            max_age_ms: 5_000
        })),
        hex(&wire::encode_request(&Request::Ack {
            next_seq: 0x1_0000_0002
        })),
    );
    assert_fixture("can_v1.txt", &text);
}
