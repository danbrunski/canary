//! Handing records to the daemon, at the daemon's pace.
//!
//! One daemon at a time. It subscribes, takes batches, and acknowledges each
//! once the records are in its own queue. While it is stalled nothing is lost
//! here until [`History`] wraps, and a daemon that reconnects resumes after the
//! last record it acknowledged.

use std::io;
use std::mem;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::ptr;
use std::sync::atomic::{AtomicBool, AtomicU32, AtomicU64, Ordering};
use std::sync::{Mutex, MutexGuard};
use std::time::{Duration, Instant};

use crate::history::{History, Record};
use crate::sys;
use crate::wire::{self, Header, Request};

/// Records in one packet: of CAN, a third of a second of the Xterra's bus.
pub const BATCH_RECORDS: usize = 512;
/// A device with nothing to say is still reported alive this often.
pub const HEARTBEAT: Duration = Duration::from_secs(1);

/// What the reading thread fills and the serving thread empties.
pub struct Shared<R> {
    history: Mutex<History<R>>,
    lost_reading: AtomicU64,
    /// [`Header::flags`].
    flags: AtomicU32,
}

impl<R: Record> Shared<R> {
    pub fn new(capacity: usize) -> Self {
        Shared {
            history: Mutex::new(History::new(capacity)),
            lost_reading: AtomicU64::new(0),
            flags: AtomicU32::new(0),
        }
    }

    /// A panic elsewhere cannot leave a `History` half-written, so its lock
    /// being poisoned is no reason to stop recording.
    fn history(&self) -> MutexGuard<'_, History<R>> {
        self.history
            .lock()
            .unwrap_or_else(|error| error.into_inner())
    }

    pub fn record(&self, records: &[R]) {
        let mut history = self.history();
        for record in records {
            history.push(*record);
        }
    }

    /// Records lost before they could be passed to [`Self::record`].
    pub fn add_lost_reading(&self, count: u64) {
        self.lost_reading.fetch_add(count, Ordering::Relaxed);
    }

    /// Whether the device can be read.
    pub fn set_link(&self, up: bool) {
        self.set_flag(wire::LINK_UP, up);
    }

    pub fn set_flag(&self, flag: u32, on: bool) {
        if on {
            self.flags.fetch_or(flag, Ordering::Relaxed);
        } else {
            self.flags.fetch_and(!flag, Ordering::Relaxed);
        }
    }

    pub fn received(&self) -> u64 {
        self.history().next()
    }
}

/// What the serving thread asks of the device's side of the program.
pub trait Device {
    /// Read the device as `setup` says from now on.
    fn configure(&mut self, _setup: &[u8]) -> Result<(), String> {
        Err("this program takes no configuration".into())
    }

    /// Called at least once per flush interval, before anything is sent.
    fn pump(&mut self) {}
}

/// A device that is read one way: the CAN bus.
pub struct Fixed;

impl Device for Fixed {}

struct Client {
    socket: OwnedFd,
    /// The next record to send; `None` until it subscribes.
    cursor: Option<u64>,
    /// Its socket is full: wait until it can be written.
    blocked: bool,
    last_sent: Instant,
}

pub struct Server<'a, R> {
    shared: &'a Shared<R>,
    listener: OwnedFd,
    path: PathBuf,
    /// The daemon being served.
    client: Option<Client>,
    /// A connection that has not subscribed. It takes the daemon's place only
    /// when it does, so looking whether the socket answers disturbs nobody.
    newcomer: Option<Client>,
    /// Every record below this is in a daemon's hands, or counted as lost.
    settled: Option<u64>,
    instance: u64,
    capacity: u64,
    overrun: u64,
    expired: u64,
    packet: Vec<u8>,
    records: Vec<R>,
}

impl<'a, R: Record> Server<'a, R> {
    /// Serve on `path` ([`listen`]).
    pub fn bind(path: &Path, shared: &'a Shared<R>) -> io::Result<Self> {
        Ok(Server {
            shared,
            listener: listen(path)?,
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
            records: Vec::with_capacity(BATCH_RECORDS),
        })
    }

    /// Serve until `stop`. Records wait here for up to `flush`, so that the
    /// daemon wakes for a batch and not for every record.
    pub fn run(
        &mut self,
        device: &mut impl Device,
        flush: Duration,
        stop: &AtomicBool,
    ) -> io::Result<()> {
        while !stop.load(Ordering::Relaxed) {
            self.turn(device, flush)?;
        }
        Ok(())
    }

    fn turn(&mut self, device: &mut impl Device, flush: Duration) -> io::Result<()> {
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
        device.pump();
        self.hear_client(device);
        self.hear_newcomer(device);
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
        if let Some(socket) = accept(&self.listener)? {
            self.newcomer = Some(Client {
                socket,
                cursor: None,
                blocked: false,
                last_sent: Instant::now(),
            });
        }
        Ok(())
    }

    fn hear_newcomer(&mut self, device: &mut impl Device) {
        while let Some(newcomer) = &self.newcomer {
            match receive(newcomer.socket.as_raw_fd()) {
                Ok(None) => return,
                Ok(Some(Request::Subscribe { max_age_ms })) => {
                    if self.client.is_some() {
                        eprintln!("a new daemon subscribed; the earlier connection is closed");
                    }
                    self.client = self.newcomer.take();
                    self.subscribe(max_age_ms);
                }
                Ok(Some(Request::Ack { .. })) => {
                    eprintln!("connection closed: an acknowledgement before subscribing");
                    self.newcomer = None;
                }
                Ok(Some(Request::Latest)) => {
                    let fd = newcomer.socket.as_raw_fd();
                    if let Err(error) = self.send_latest(fd) {
                        eprintln!("connection closed: {error}");
                        self.newcomer = None;
                    }
                }
                Ok(Some(Request::Configure(setup))) => {
                    if let Err(why) = device.configure(&setup) {
                        eprintln!("connection closed: configuration refused: {why}");
                        self.newcomer = None;
                    }
                }
                Err(why) => {
                    if let Some(why) = why {
                        eprintln!("connection refused: {why}");
                    }
                    self.newcomer = None;
                }
            }
        }
    }

    fn hear_client(&mut self, device: &mut impl Device) {
        while let Some(client) = &self.client {
            let sent_to = client.cursor.unwrap_or(0);
            let why = match receive(client.socket.as_raw_fd()) {
                Ok(None) => return,
                Ok(Some(Request::Ack { next_seq })) => {
                    self.settle(next_seq, sent_to);
                    continue;
                }
                Ok(Some(Request::Subscribe { max_age_ms })) => {
                    self.subscribe(max_age_ms);
                    continue;
                }
                Ok(Some(Request::Configure(setup))) => match device.configure(&setup) {
                    Ok(()) => continue,
                    Err(why) => Some(format!("configuration refused: {why}")),
                },
                Ok(Some(Request::Latest)) => Some("asked for one record while subscribed".into()),
                Err(why) => why,
            };
            self.disconnect(why.as_deref());
        }
    }

    /// Everything below `next_seq` is in the daemon's hands. Never past what
    /// was sent: that would skip records later.
    fn settle(&mut self, next_seq: u64, sent_to: u64) {
        let acknowledged = next_seq.min(sent_to);
        self.settled = Some(self.settled.unwrap_or(0).max(acknowledged));
    }

    /// Drop the daemon's connection, after the acknowledgements still in it.
    fn disconnect(&mut self, why: Option<&str>) {
        let Some(client) = self.client.take() else {
            return;
        };
        let sent_to = client.cursor.unwrap_or(0);
        while let Ok(Some(request)) = receive(client.socket.as_raw_fd()) {
            if let Request::Ack { next_seq } = request {
                self.settle(next_seq, sent_to);
            }
        }
        eprintln!(
            "daemon disconnected{}",
            why.map(|why| format!(": {why}")).unwrap_or_default()
        );
    }

    /// Point the client at its first record and tell it the counters.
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
            "daemon subscribed: starting {} records back",
            next.saturating_sub(first)
        );
        self.records.clear();
        self.send(wire::HELLO);
    }

    fn send_waiting(&mut self) {
        loop {
            let Some(client) = &mut self.client else {
                return;
            };
            let (false, Some(mut cursor)) = (client.blocked, client.cursor) else {
                return;
            };
            self.records.clear();
            {
                let history = self.shared.history();
                let oldest = history.oldest();
                if cursor < oldest {
                    self.overrun += oldest - cursor;
                    self.settled = Some(self.settled.unwrap_or(0).max(oldest));
                    cursor = oldest;
                    client.cursor = Some(oldest);
                }
                let waiting = (history.next() - cursor).min(BATCH_RECORDS as u64);
                self.records
                    .extend((cursor..cursor + waiting).filter_map(|seq| history.get(seq)));
            }
            let count = self.records.len();
            if count == 0 && client.last_sent.elapsed() < HEARTBEAT {
                return;
            }
            if !self.send(wire::BATCH) || count < BATCH_RECORDS {
                return;
            }
        }
    }

    /// Send `self.records` to the daemon. `false` when they did not go.
    fn send(&mut self, kind: u16) -> bool {
        let Some(client) = &self.client else {
            return false;
        };
        let (fd, first_seq) = (client.socket.as_raw_fd(), client.cursor.unwrap_or(0));
        let sent = self
            .packet(kind, first_seq)
            .and_then(|()| self.transmit(fd));
        let next = first_seq + self.records.len() as u64;
        let Some(client) = &mut self.client else {
            return false;
        };
        match sent {
            Ok(()) => {
                client.cursor = Some(next);
                client.last_sent = Instant::now();
                return true;
            }
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => client.blocked = true,
            Err(error) if error.kind() == io::ErrorKind::Interrupted => {}
            Err(error) => self.disconnect(Some(&error.to_string())),
        }
        false
    }

    /// The newest record, to a connection that is not the daemon's.
    fn send_latest(&mut self, fd: RawFd) -> io::Result<()> {
        let first_seq = {
            let history = self.shared.history();
            let newest = history.next().saturating_sub(1);
            self.records.clear();
            self.records.extend(history.get(newest));
            newest
        };
        self.packet(wire::BATCH, first_seq)?;
        self.transmit(fd)
    }

    /// `self.packet` becomes `self.records` and the counters.
    fn packet(&mut self, kind: u16, first_seq: u64) -> io::Result<()> {
        let received = self.shared.received();
        let next = first_seq + self.records.len() as u64;
        let header = Header {
            kind,
            count: u32::try_from(self.records.len()).map_err(io::Error::other)?,
            first_seq,
            received,
            lost_reading: self.shared.lost_reading.load(Ordering::Relaxed),
            overrun: self.overrun,
            expired: self.expired,
            pending: u32::try_from(received.saturating_sub(next)).unwrap_or(u32::MAX),
            flags: self.shared.flags.load(Ordering::Relaxed),
            instance: self.instance,
            capacity: self.capacity,
        };
        let offset = sys::clock_offset_ns();
        wire::encode(&mut self.packet, &header, &self.records, offset);
        Ok(())
    }

    fn transmit(&self, fd: RawFd) -> io::Result<()> {
        // SAFETY: a live buffer of that length.
        let sent = unsafe {
            libc::send(
                fd,
                self.packet.as_ptr().cast(),
                self.packet.len(),
                libc::MSG_DONTWAIT | libc::MSG_NOSIGNAL,
            )
        };
        if sent < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }
}

impl<R> Drop for Server<'_, R> {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.path);
    }
}

/// One request, `None` when none is waiting. The error is why the connection
/// is over; `None` inside it is an ordinary close.
fn receive(fd: RawFd) -> Result<Option<Request>, Option<String>> {
    let mut packet = [0u8; wire::LONGEST_REQUEST];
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

/// Listen on `path`. A socket file nobody answers on is a leftover and is
/// replaced; a live one belongs to another process, and is an error.
pub fn listen(path: &Path) -> io::Result<OwnedFd> {
    if path.exists() {
        if connect(path).is_ok() {
            return Err(io::Error::new(
                io::ErrorKind::AddrInUse,
                format!("another process is serving {}", path.display()),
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
    Ok(listener)
}

/// The next connection waiting on `listener`, if there is one.
pub fn accept(listener: &OwnedFd) -> io::Result<Option<OwnedFd>> {
    // SAFETY: accepting on our own listener without wanting the address.
    let accepted = sys::check(unsafe {
        libc::accept4(
            listener.as_raw_fd(),
            ptr::null_mut(),
            ptr::null_mut(),
            libc::SOCK_NONBLOCK | libc::SOCK_CLOEXEC,
        )
    });
    match accepted {
        // SAFETY: a descriptor the kernel just gave us.
        Ok(fd) => Ok(Some(unsafe { OwnedFd::from_raw_fd(fd) })),
        Err(error)
            if matches!(
                error.kind(),
                io::ErrorKind::WouldBlock
                    | io::ErrorKind::Interrupted
                    | io::ErrorKind::ConnectionAborted
            ) =>
        {
            Ok(None)
        }
        Err(error) => Err(error),
    }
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

/// Connect to a server (the tests' client, and the check for a live one).
pub fn connect(path: &Path) -> io::Result<OwnedFd> {
    let socket = packet_socket()?;
    let (address, length) = unix_address(path)?;
    // SAFETY: a valid address of that length.
    sys::check(unsafe {
        libc::connect(socket.as_raw_fd(), ptr::addr_of!(address).cast(), length)
    })?;
    Ok(socket)
}
