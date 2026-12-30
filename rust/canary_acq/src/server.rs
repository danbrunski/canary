//! Handing frames to the daemon, at the daemon's pace.
//!
//! One daemon at a time. It subscribes, takes batches, and acknowledges each
//! once the frames are in its own queue. While it is stalled nothing is lost
//! here until [`History`] wraps, and a daemon that reconnects resumes after the
//! last frame it acknowledged.

use std::io;
use std::mem;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::ptr;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, Instant};

use crate::frames::{Frame, History};
use crate::sys;
use crate::wire::{self, Header, Request};

/// Frames in one packet: 12 KiB, a third of a second of the Xterra's bus.
pub const BATCH_FRAMES: usize = 512;
/// An idle bus still says this often that the receiver is alive.
pub const HEARTBEAT: Duration = Duration::from_secs(1);

/// What the receiving thread fills and the serving thread empties.
pub struct Shared {
    history: Mutex<History>,
    kernel_dropped: AtomicU64,
    link_up: AtomicBool,
}

impl Shared {
    pub fn new(capacity: usize) -> Self {
        Shared {
            history: Mutex::new(History::new(capacity)),
            kernel_dropped: AtomicU64::new(0),
            link_up: AtomicBool::new(false),
        }
    }

    /// A panic elsewhere cannot leave a `History` half-written, so its lock
    /// being poisoned is no reason to stop recording.
    fn history(&self) -> MutexGuard<'_, History> {
        self.history
            .lock()
            .unwrap_or_else(|error| error.into_inner())
    }

    pub fn record(&self, frames: &[Frame]) {
        let mut history = self.history();
        for frame in frames {
            history.push(*frame);
        }
    }

    pub fn add_kernel_drops(&self, count: u32) {
        self.kernel_dropped
            .fetch_add(u64::from(count), Ordering::Relaxed);
    }

    pub fn set_link(&self, up: bool) {
        self.link_up.store(up, Ordering::Relaxed);
    }

    pub fn received(&self) -> u64 {
        self.history().next()
    }
}

struct Client {
    socket: OwnedFd,
    /// The next frame to send; `None` until it subscribes.
    cursor: Option<u64>,
    /// Its socket is full: wait until it can be written.
    blocked: bool,
    last_sent: Instant,
}

pub struct Server<'a> {
    shared: &'a Shared,
    listener: OwnedFd,
    path: PathBuf,
    /// The daemon being served.
    client: Option<Client>,
    /// A connection that has not subscribed. It takes the daemon's place only
    /// when it does, so looking whether the socket answers disturbs nobody.
    newcomer: Option<Client>,
    /// Every frame below this is in a daemon's hands, or counted as lost.
    settled: Option<u64>,
    instance: u64,
    capacity: u64,
    overrun: u64,
    expired: u64,
    packet: Vec<u8>,
    frames: Vec<Frame>,
}

impl<'a> Server<'a> {
    /// Listen on `path`. A socket file nobody answers on is a leftover and is
    /// replaced; a live one belongs to another receiver, and is an error.
    pub fn bind(path: &Path, shared: &'a Shared) -> io::Result<Self> {
        if path.exists() {
            if connect(path).is_ok() {
                return Err(io::Error::new(
                    io::ErrorKind::AddrInUse,
                    format!("another receiver is serving {}", path.display()),
                ));
            }
            std::fs::remove_file(path)?;
        }
        let listener = packet_socket()?;
        let (address, length) = unix_address(path)?;
        // SAFETY: a valid address of that length.
        unsafe {
            sys::check(libc::bind(
                listener.as_raw_fd(),
                ptr::addr_of!(address).cast(),
                length,
            ))?;
            sys::check(libc::listen(listener.as_raw_fd(), 4))?;
        }
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o660))?;
        sys::set_nonblocking(listener.as_raw_fd())?;
        Ok(Server {
            shared,
            listener,
            path: path.to_owned(),
            client: None,
            newcomer: None,
            settled: None,
            // When it started. Two runs cannot share a nanosecond.
            instance: sys::wall_ns() as u64,
            capacity: shared.history().capacity() as u64,
            overrun: 0,
            expired: 0,
            packet: Vec::new(),
            frames: Vec::with_capacity(BATCH_FRAMES),
        })
    }

    /// Serve until `stop`. Frames wait here for up to `flush`, so that the
    /// daemon wakes for a batch and not for every frame.
    pub fn run(&mut self, flush: Duration, stop: &AtomicBool) -> io::Result<()> {
        while !stop.load(Ordering::Relaxed) {
            self.turn(flush)?;
        }
        Ok(())
    }

    fn turn(&mut self, flush: Duration) -> io::Result<()> {
        let mut wanted = vec![(self.listener.as_raw_fd(), libc::POLLIN)];
        for client in [&self.newcomer, &self.client].into_iter().flatten() {
            let write = if client.blocked { libc::POLLOUT } else { 0 };
            wanted.push((client.socket.as_raw_fd(), libc::POLLIN | write));
        }
        let ready = sys::poll(&wanted, flush.as_millis() as i32)?;
        if ready[0] != 0 {
            self.accept()?;
        }
        // The served daemon first: a restarted one must resume after the last
        // acknowledgement its predecessor left in the socket.
        self.hear_client();
        self.hear_newcomer();
        if let Some(client) = &mut self.client {
            let fd = client.socket.as_raw_fd();
            let writable = wanted
                .iter()
                .zip(&ready)
                .any(|(&(polled, _), &events)| polled == fd && events & libc::POLLOUT != 0);
            client.blocked &= !writable;
        }
        self.send_waiting();
        Ok(())
    }

    fn accept(&mut self) -> io::Result<()> {
        // SAFETY: accepting on our own listener without wanting the address.
        let accepted = sys::check(unsafe {
            libc::accept4(
                self.listener.as_raw_fd(),
                ptr::null_mut(),
                ptr::null_mut(),
                libc::SOCK_NONBLOCK | libc::SOCK_CLOEXEC,
            )
        });
        match accepted {
            Ok(fd) => {
                self.newcomer = Some(Client {
                    // SAFETY: a descriptor the kernel just gave us.
                    socket: unsafe { OwnedFd::from_raw_fd(fd) },
                    cursor: None,
                    blocked: false,
                    last_sent: Instant::now(),
                });
                Ok(())
            }
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::WouldBlock
                        | io::ErrorKind::Interrupted
                        | io::ErrorKind::ConnectionAborted
                ) =>
            {
                Ok(())
            }
            Err(error) => Err(error),
        }
    }

    fn hear_newcomer(&mut self) {
        let Some(newcomer) = &self.newcomer else {
            return;
        };
        match receive(newcomer.socket.as_raw_fd()) {
            Ok(None) => {}
            Ok(Some(Request::Subscribe { max_age_ms })) => {
                if self.client.is_some() {
                    eprintln!("a new daemon subscribed; the earlier connection is closed");
                }
                self.client = self.newcomer.take();
                self.subscribe(max_age_ms);
            }
            Ok(Some(request)) => {
                eprintln!("connection closed: {request:?} before subscribing");
                self.newcomer = None;
            }
            Err(why) => {
                if let Some(why) = why {
                    eprintln!("connection refused: {why}");
                }
                self.newcomer = None;
            }
        }
    }

    fn hear_client(&mut self) {
        while let Some(client) = &self.client {
            let sent_to = client.cursor.unwrap_or(0);
            match receive(client.socket.as_raw_fd()) {
                Ok(None) => return,
                Ok(Some(Request::Ack { next_seq })) => {
                    // Never past what was sent: that would skip frames later.
                    let acknowledged = next_seq.min(sent_to);
                    self.settled = Some(self.settled.unwrap_or(0).max(acknowledged));
                }
                Ok(Some(Request::Subscribe { max_age_ms })) => self.subscribe(max_age_ms),
                Err(why) => {
                    eprintln!(
                        "daemon disconnected{}",
                        why.map(|why| format!(": {why}")).unwrap_or_default()
                    );
                    self.client = None;
                }
            }
        }
    }

    /// Point the client at its first frame and tell it the counters.
    fn subscribe(&mut self, max_age_ms: u32) {
        let offset = sys::clock_offset_ns();
        let (oldest, wanted, next) = {
            let history = self.shared.history();
            let wanted = if max_age_ms == wire::ANY_AGE {
                0
            } else {
                let since = sys::wall_ns() - i64::from(max_age_ms) * 1_000_000;
                history.first_since(since, offset)
            };
            (history.oldest(), wanted, history.next())
        };
        let resume = self.settled.unwrap_or(0);
        let first = resume.max(wanted).max(oldest);
        let missed = first - resume.min(first);
        if self.settled.is_some() && wanted <= oldest {
            // It wanted them, and they had been overwritten.
            self.overrun += missed;
        } else {
            self.expired += missed;
        }
        self.settled = Some(first);
        if let Some(client) = &mut self.client {
            client.cursor = Some(first);
        }
        eprintln!(
            "daemon subscribed: starting {} frames back",
            next.saturating_sub(first)
        );
        self.send(wire::HELLO, 0);
    }

    fn send_waiting(&mut self) {
        loop {
            let Some(client) = &mut self.client else {
                return;
            };
            let (false, Some(mut cursor)) = (client.blocked, client.cursor) else {
                return;
            };
            self.frames.clear();
            {
                let history = self.shared.history();
                let oldest = history.oldest();
                if cursor < oldest {
                    self.overrun += oldest - cursor;
                    self.settled = Some(self.settled.unwrap_or(0).max(oldest));
                    cursor = oldest;
                    client.cursor = Some(oldest);
                }
                let waiting = (history.next() - cursor).min(BATCH_FRAMES as u64);
                self.frames
                    .extend((cursor..cursor + waiting).filter_map(|seq| history.get(seq)));
            }
            let count = self.frames.len();
            if count == 0 && client.last_sent.elapsed() < HEARTBEAT {
                return;
            }
            if !self.send(wire::BATCH, count) || count < BATCH_FRAMES {
                return;
            }
        }
    }

    /// Send the first `count` of `self.frames`. `false` when it did not go.
    fn send(&mut self, kind: u16, count: usize) -> bool {
        let Some(client) = &mut self.client else {
            return false;
        };
        let first_seq = client.cursor.unwrap_or(0);
        let received = self.shared.received();
        let next = first_seq + count as u64;
        let header = Header {
            kind,
            count: count as u32,
            first_seq,
            received,
            kernel_dropped: self.shared.kernel_dropped.load(Ordering::Relaxed),
            overrun: self.overrun,
            expired: self.expired,
            pending: u32::try_from(received.saturating_sub(next)).unwrap_or(u32::MAX),
            flags: if self.shared.link_up.load(Ordering::Relaxed) {
                wire::LINK_UP
            } else {
                0
            },
            instance: self.instance,
            capacity: self.capacity,
        };
        let frames = &self.frames[..count];
        wire::encode(&mut self.packet, &header, frames, sys::clock_offset_ns());
        // SAFETY: a live buffer of that length.
        let sent = unsafe {
            libc::send(
                client.socket.as_raw_fd(),
                self.packet.as_ptr().cast(),
                self.packet.len(),
                libc::MSG_DONTWAIT | libc::MSG_NOSIGNAL,
            )
        };
        if sent >= 0 {
            client.cursor = Some(next);
            client.last_sent = Instant::now();
            return true;
        }
        let error = io::Error::last_os_error();
        match error.kind() {
            io::ErrorKind::WouldBlock => client.blocked = true,
            io::ErrorKind::Interrupted => {}
            _ => {
                // It is gone; its last acknowledgements may still be waiting.
                self.hear_client();
                if self.client.take().is_some() {
                    eprintln!("daemon disconnected: {error}");
                }
            }
        }
        false
    }
}

impl Drop for Server<'_> {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

/// One request, `None` when none is waiting. The error is why the connection
/// is over; `None` inside it is an ordinary close.
fn receive(fd: RawFd) -> Result<Option<Request>, Option<String>> {
    let mut packet = [0u8; wire::REQUEST_BYTES + 1];
    let mut reset = false;
    let length = loop {
        // SAFETY: a live buffer of that length.
        let length = unsafe {
            libc::recv(
                fd,
                packet.as_mut_ptr().cast(),
                packet.len(),
                libc::MSG_DONTWAIT,
            )
        };
        if length >= 0 {
            break length as usize;
        }
        let error = io::Error::last_os_error();
        match error.kind() {
            io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted => return Ok(None),
            // The daemon died with batches unread. The kernel says so once,
            // ahead of the acknowledgements it had already sent.
            io::ErrorKind::ConnectionReset if !reset => reset = true,
            _ => return Err(Some(error.to_string())),
        }
    };
    if length == 0 {
        return Err(None);
    }
    wire::decode_request(&packet[..length])
        .map(Some)
        .map_err(Some)
}

fn packet_socket() -> io::Result<OwnedFd> {
    // SAFETY: a plain call; the descriptor is owned at once.
    unsafe {
        let fd = sys::check(libc::socket(
            libc::AF_UNIX,
            libc::SOCK_SEQPACKET | libc::SOCK_CLOEXEC,
            0,
        ))?;
        Ok(OwnedFd::from_raw_fd(fd))
    }
}

fn unix_address(path: &Path) -> io::Result<(libc::sockaddr_un, libc::socklen_t)> {
    let bytes = path.as_os_str().as_bytes();
    // SAFETY: all-zero is a valid sockaddr_un.
    let mut address: libc::sockaddr_un = unsafe { mem::zeroed() };
    if bytes.is_empty() || bytes.len() >= address.sun_path.len() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            format!("{}: not usable as a socket path", path.display()),
        ));
    }
    address.sun_family = libc::AF_UNIX as libc::sa_family_t;
    for (slot, byte) in address.sun_path.iter_mut().zip(bytes) {
        *slot = *byte as libc::c_char;
    }
    Ok((address, mem::size_of::<libc::sockaddr_un>() as _))
}

/// Connect to a receiver (the tests' client, and the check for a live one).
pub fn connect(path: &Path) -> io::Result<OwnedFd> {
    let socket = packet_socket()?;
    let (address, length) = unix_address(path)?;
    // SAFETY: a valid address of that length.
    sys::check(unsafe {
        libc::connect(socket.as_raw_fd(), ptr::addr_of!(address).cast(), length)
    })?;
    Ok(socket)
}
