//! A daemon as the server meets it: a real socket, and the bytes on it.
#![allow(dead_code)] // each test program uses its own part of this

use std::marker::PhantomData;
use std::os::fd::{AsRawFd, OwnedFd};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU32, Ordering};
use std::thread;
use std::time::{Duration, Instant};

use canary_acq::history::Record;
use canary_acq::server::{connect, BATCH_RECORDS};
use canary_acq::sys;
use canary_acq::wire::{self, Request, HEADER_BYTES};

pub fn socket_path() -> PathBuf {
    static NUMBER: AtomicU32 = AtomicU32::new(0);
    let number = NUMBER.fetch_add(1, Ordering::Relaxed);
    std::env::temp_dir().join(format!("canary-acq-{}-{number}.sock", std::process::id()))
}

pub fn wait_for(mut ready: impl FnMut() -> bool) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while !ready() {
        assert!(Instant::now() < deadline, "waited 20 s");
        thread::sleep(Duration::from_millis(2));
    }
}

#[derive(Debug)]
pub struct Packet {
    pub kind: u16,
    pub first_seq: u64,
    pub received: u64,
    pub lost_reading: u64,
    pub overrun: u64,
    pub expired: u64,
    pub pending: u32,
    pub link_up: bool,
    /// Each record's bytes.
    pub records: Vec<Vec<u8>>,
}

impl Packet {
    pub fn next_seq(&self) -> u64 {
        self.first_seq + self.records.len() as u64
    }
}

pub struct Daemon<R> {
    socket: OwnedFd,
    record: PhantomData<R>,
}

impl<R: Record> Daemon<R> {
    pub fn connect(path: &Path) -> Self {
        Daemon {
            socket: connect(path).unwrap(),
            record: PhantomData,
        }
    }

    pub fn ask(&self, request: Request) {
        self.send(&wire::encode_request(&request));
    }

    /// Subscribe, and return the answer.
    pub fn subscribe(&self, max_age_ms: u32) -> Packet {
        self.ask(Request::Subscribe { max_age_ms });
        let hello = self.packet().unwrap();
        assert_eq!((hello.kind, hello.records.len()), (wire::HELLO, 0));
        hello
    }

    pub fn acknowledge(&self, packet: &Packet) {
        let next_seq = packet.next_seq();
        self.ask(Request::Ack { next_seq });
    }

    pub fn send(&self, bytes: &[u8]) {
        // SAFETY: a live buffer of that length.
        let sent = unsafe {
            libc::send(
                self.socket.as_raw_fd(),
                bytes.as_ptr().cast(),
                bytes.len(),
                libc::MSG_NOSIGNAL,
            )
        };
        assert_eq!(sent, bytes.len() as isize);
    }

    /// The next packet; `None` when the server closed the connection.
    pub fn packet(&self) -> Option<Packet> {
        let ready = sys::poll(&[(self.socket.as_raw_fd(), libc::POLLIN)], 20_000).unwrap();
        assert_ne!(ready, [0], "no packet in 20 s");
        let mut bytes = vec![0u8; HEADER_BYTES + BATCH_RECORDS * R::BYTES + 1];
        // SAFETY: a live buffer of that length.
        let length = unsafe {
            libc::recv(
                self.socket.as_raw_fd(),
                bytes.as_mut_ptr().cast(),
                bytes.len(),
                0,
            )
        };
        if length <= 0 {
            return None;
        }
        bytes.truncate(length as usize);
        let count = u32_at(&bytes, 4) as usize;
        assert_eq!(bytes.len(), HEADER_BYTES + count * R::BYTES);
        Some(Packet {
            kind: u16::from_le_bytes([bytes[2], bytes[3]]),
            first_seq: u64_at(&bytes, 8),
            received: u64_at(&bytes, 16),
            lost_reading: u64_at(&bytes, 24),
            overrun: u64_at(&bytes, 32),
            expired: u64_at(&bytes, 40),
            pending: u32_at(&bytes, 48),
            link_up: u32_at(&bytes, 52) & wire::LINK_UP != 0,
            records: bytes[HEADER_BYTES..]
                .chunks(R::BYTES)
                .map(<[u8]>::to_vec)
                .collect(),
        })
    }
}

pub fn u32_at(bytes: &[u8], at: usize) -> u32 {
    u32::from_le_bytes(bytes[at..at + 4].try_into().unwrap())
}

pub fn u64_at(bytes: &[u8], at: usize) -> u64 {
    u64::from_le_bytes(bytes[at..at + 8].try_into().unwrap())
}

/// Compare `text` with a file in `tests/fixtures/acq_wire`, which the Python
/// side is tested on. After a protocol change (bump `wire::VERSION`),
/// `UPDATE_ACQ_WIRE=1` rewrites it.
pub fn assert_fixture(name: &str, text: &str) {
    let path = fixture_path(name);
    if std::env::var_os("UPDATE_ACQ_WIRE").is_some() {
        std::fs::write(&path, text).unwrap();
    }
    assert_eq!(std::fs::read_to_string(&path).unwrap(), text);
}

pub fn fixture_path(name: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/acq_wire")
        .join(name)
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}
