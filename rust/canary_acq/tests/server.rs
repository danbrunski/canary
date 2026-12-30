//! The receiver as a daemon meets it: a real socket, a client that stalls, goes
//! away and comes back.

use std::io;
use std::os::fd::{AsRawFd, OwnedFd};
use std::os::unix::net::UnixDatagram;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicU32, Ordering};
use std::sync::{Arc, Mutex};
use std::thread::{self, JoinHandle};
use std::time::{Duration, Instant};

use canary_acq::can::Receiver;
use canary_acq::frames::Frame;
use canary_acq::server::{connect, Server, Shared, BATCH_FRAMES};
use canary_acq::wire::{self, Request, ANY_AGE, HEADER_BYTES, RECORD_BYTES};
use canary_acq::{receive, sys};

struct Running {
    path: PathBuf,
    shared: Arc<Shared>,
    stop: Arc<AtomicBool>,
    thread: Option<JoinHandle<()>>,
}

fn socket_path() -> PathBuf {
    static NUMBER: AtomicU32 = AtomicU32::new(0);
    let number = NUMBER.fetch_add(1, Ordering::Relaxed);
    std::env::temp_dir().join(format!("can-rx-{}-{number}.sock", std::process::id()))
}

fn serve(capacity: usize) -> Running {
    let (path, stop) = (socket_path(), Arc::new(AtomicBool::new(false)));
    let shared = Arc::new(Shared::new(capacity));
    let thread = {
        let (path, stop, shared) = (path.clone(), stop.clone(), shared.clone());
        thread::spawn(move || {
            let mut server = Server::bind(&path, &shared).unwrap();
            server.run(Duration::from_millis(2), &stop).unwrap();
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

fn wait_for(mut ready: impl FnMut() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while !ready() {
        assert!(Instant::now() < deadline, "waited 20 s");
        thread::sleep(Duration::from_millis(2));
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

#[derive(Debug)]
struct Packet {
    kind: u16,
    first_seq: u64,
    received: u64,
    kernel_dropped: u64,
    overrun: u64,
    expired: u64,
    pending: u32,
    link_up: bool,
    ids: Vec<u32>,
}

struct Daemon(OwnedFd);

impl Daemon {
    fn connect(running: &Running) -> Self {
        Daemon(connect(&running.path).unwrap())
    }

    fn subscribed(running: &Running, max_age_ms: u32) -> (Self, Packet) {
        let daemon = Self::connect(running);
        daemon.ask(Request::Subscribe { max_age_ms });
        let hello = daemon.packet().unwrap();
        assert_eq!((hello.kind, hello.ids.len()), (wire::HELLO, 0));
        (daemon, hello)
    }

    fn ask(&self, request: Request) {
        self.send(&wire::encode_request(request));
    }

    fn send(&self, bytes: &[u8]) {
        // SAFETY: a live buffer of that length.
        let sent = unsafe {
            libc::send(
                self.0.as_raw_fd(),
                bytes.as_ptr().cast(),
                bytes.len(),
                libc::MSG_NOSIGNAL,
            )
        };
        assert_eq!(sent, bytes.len() as isize);
    }

    /// The next packet; `None` when the receiver closed the connection.
    fn packet(&self) -> Option<Packet> {
        let ready = sys::poll(&[(self.0.as_raw_fd(), libc::POLLIN)], 20_000).unwrap();
        assert_ne!(ready, [0], "no packet in 20 s");
        let mut bytes = vec![0u8; HEADER_BYTES + BATCH_FRAMES * RECORD_BYTES + 1];
        // SAFETY: a live buffer of that length.
        let length = unsafe {
            libc::recv(
                self.0.as_raw_fd(),
                bytes.as_mut_ptr().cast(),
                bytes.len(),
                0,
            )
        };
        if length <= 0 {
            return None;
        }
        bytes.truncate(length as usize);
        let u32_at = |at: usize| u32::from_le_bytes(bytes[at..at + 4].try_into().unwrap());
        let u64_at = |at: usize| u64::from_le_bytes(bytes[at..at + 8].try_into().unwrap());
        let count = u32_at(4) as usize;
        assert_eq!(bytes.len(), HEADER_BYTES + count * RECORD_BYTES);
        Some(Packet {
            kind: u16::from_le_bytes([bytes[2], bytes[3]]),
            first_seq: u64_at(8),
            received: u64_at(16),
            kernel_dropped: u64_at(24),
            overrun: u64_at(32),
            expired: u64_at(40),
            pending: u32_at(48),
            link_up: u32_at(52) & wire::LINK_UP != 0,
            ids: (0..count)
                .map(|index| u32_at(HEADER_BYTES + index * RECORD_BYTES + 8))
                .collect(),
        })
    }

    /// Take packets until `count` frames have come, acknowledging each.
    fn take(&self, count: usize) -> Vec<u32> {
        let mut ids = Vec::new();
        while ids.len() < count {
            let packet = self.packet().unwrap();
            let next_seq = packet.first_seq + packet.ids.len() as u64;
            ids.extend(packet.ids);
            self.ask(Request::Ack { next_seq });
        }
        ids
    }
}

fn ids(range: std::ops::Range<u32>) -> Vec<u32> {
    range.collect()
}

#[test]
fn a_backlog_and_then_live_frames_arrive_once_each_and_in_order() {
    let running = serve(10_000);
    running.shared.record(&frames(0..2_000, 0));
    let (daemon, hello) = Daemon::subscribed(&running, ANY_AGE);
    assert_eq!((hello.first_seq, hello.received), (0, 2_000));
    assert_eq!(hello.pending, 2_000);
    assert_eq!(daemon.take(2_000), ids(0..2_000));
    running.shared.record(&frames(2_000..2_010, 0));
    assert_eq!(daemon.take(10), ids(2_000..2_010));
}

#[test]
fn a_daemon_that_comes_back_resumes_after_what_it_acknowledged() {
    let running = serve(10_000);
    running.shared.record(&frames(0..100, 0));
    let (daemon, _) = Daemon::subscribed(&running, ANY_AGE);
    assert_eq!(daemon.take(100), ids(0..100));
    // This batch reaches the daemon, which dies before taking it in.
    running.shared.record(&frames(100..150, 0));
    assert_eq!(daemon.packet().unwrap().first_seq, 100);
    drop(daemon);
    running.shared.record(&frames(150..200, 0));
    let (daemon, hello) = Daemon::subscribed(&running, ANY_AGE);
    assert_eq!((hello.overrun, hello.expired), (0, 0));
    assert_eq!(daemon.take(100), ids(100..200));
}

#[test]
fn a_daemon_that_dies_with_batches_unread_still_resumes_after_its_last_word() {
    let running = serve(10_000);
    let batch = BATCH_FRAMES as u32;
    running.shared.record(&frames(0..3 * batch, 0));
    let (daemon, _) = Daemon::subscribed(&running, ANY_AGE);
    assert_eq!(daemon.take(BATCH_FRAMES), ids(0..batch));
    drop(daemon); // two more batches are in its socket
    let (daemon, hello) = Daemon::subscribed(&running, ANY_AGE);
    assert_eq!(hello.first_seq, u64::from(batch));
    assert_eq!(daemon.take(2 * BATCH_FRAMES), ids(batch..3 * batch));
}

#[test]
fn a_restarted_daemon_can_leave_the_old_frames_behind() {
    let running = serve(10_000);
    running.shared.record(&frames(0..30, 60_000));
    running.shared.record(&frames(30..50, 100));
    let (daemon, hello) = Daemon::subscribed(&running, 5_000);
    assert_eq!((hello.first_seq, hello.expired, hello.overrun), (30, 30, 0));
    assert_eq!(daemon.take(20), ids(30..50));
}

#[test]
fn a_stall_longer_than_the_history_is_counted_to_the_frame() {
    let running = serve(1_000);
    let (daemon, _) = Daemon::subscribed(&running, ANY_AGE);
    // The daemon reads nothing: its socket fills, then the history wraps.
    for start in (0..20_000).step_by(100) {
        running.shared.record(&frames(start..start + 100, 0));
        thread::sleep(Duration::from_micros(200));
    }
    let (mut seen, mut expected, mut skipped) = (0u64, 0u64, 0u64);
    let last = loop {
        let packet = daemon.packet().unwrap();
        skipped += packet.first_seq - expected;
        expected = packet.first_seq + packet.ids.len() as u64;
        seen += packet.ids.len() as u64;
        assert_eq!(
            packet.ids,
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
    let (daemon, _) = Daemon::subscribed(&running, ANY_AGE);
    let looker = Daemon::connect(&running);
    thread::sleep(Duration::from_millis(20));
    drop(looker);
    running.shared.record(&frames(0..5, 0));
    assert_eq!(daemon.take(5), ids(0..5));
    // One that subscribes does: it is the restarted daemon.
    let (second, _) = Daemon::subscribed(&running, ANY_AGE);
    wait_for(|| daemon.packet().is_none());
    running.shared.record(&frames(5..8, 0));
    assert_eq!(second.take(3), ids(5..8));
}

#[test]
fn an_acknowledgement_of_frames_never_sent_skips_nothing() {
    let running = serve(1_000);
    let (daemon, _) = Daemon::subscribed(&running, ANY_AGE);
    daemon.ask(Request::Ack { next_seq: 500 });
    running.shared.record(&frames(0..3, 0));
    assert_eq!(daemon.take(3), ids(0..3));
    drop(daemon);
    running.shared.record(&frames(3..6, 0));
    let (daemon, _) = Daemon::subscribed(&running, ANY_AGE);
    assert_eq!(daemon.take(3), ids(3..6));
}

#[test]
fn another_protocol_version_is_refused() {
    let running = serve(1_000);
    let daemon = Daemon::connect(&running);
    let mut request = wire::encode_request(Request::Subscribe { max_age_ms: 0 });
    request[0] += 1;
    daemon.send(&request);
    assert!(daemon.packet().is_none());
}

#[test]
fn a_silent_bus_still_sends_heartbeats_with_the_counters() {
    let running = serve(1_000);
    running.shared.set_link(true);
    let (daemon, hello) = Daemon::subscribed(&running, ANY_AGE);
    assert_eq!((hello.link_up, hello.kernel_dropped), (true, 0));
    running.shared.add_kernel_drops(7);
    running.shared.set_link(false);
    let beat = daemon.packet().unwrap();
    assert_eq!((beat.kind, beat.ids.len()), (wire::BATCH, 0));
    assert_eq!((beat.kernel_dropped, beat.link_up), (7, false));
}

#[test]
fn a_second_receiver_is_refused_and_a_leftover_socket_file_is_not() {
    let running = serve(10);
    let shared = Shared::new(10);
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

/// The bytes `src/collection/can_receiver.py` is tested against. Regenerate
/// after a protocol change (bump `wire::VERSION`) with `UPDATE_ACQ_WIRE=1`.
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
        kernel_dropped: 3,
        overrun: 5,
        expired: 7,
        pending: 10,
        flags: wire::LINK_UP,
        instance: 1_798_588_700_000_000_001,
        capacity: 524_288,
    };
    let mut packet = Vec::new();
    wire::encode(&mut packet, &header, &sample, 0);
    let hex = |bytes: &[u8]| -> String { bytes.iter().map(|b| format!("{b:02x}")).collect() };
    let text = format!(
        "batch {}\nsubscribe_5000ms {}\nack_4294967298 {}\n",
        hex(&packet),
        hex(&wire::encode_request(Request::Subscribe {
            max_age_ms: 5_000
        })),
        hex(&wire::encode_request(Request::Ack {
            next_seq: 0x1_0000_0002
        })),
    );
    let path =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/acq_wire/can_v1.txt");
    if std::env::var_os("UPDATE_ACQ_WIRE").is_some() {
        std::fs::write(&path, &text).unwrap();
    }
    assert_eq!(std::fs::read_to_string(&path).unwrap(), text);
}
