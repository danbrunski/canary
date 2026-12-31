//! Receiving from SocketCAN. Nothing here can transmit (`can_send.rs` does).

use std::ffi::CString;
use std::io;
use std::mem;
use std::os::fd::{AsRawFd, FromRawFd, OwnedFd, RawFd};
use std::ptr;

use crate::history::Record;
use crate::sys;

/// One received frame.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Frame {
    /// The kernel's receive time, nanoseconds since the epoch.
    pub stamp_ns: i64,
    /// Wall clock minus monotonic clock when the frame was read.
    pub offset_ns: i64,
    /// SocketCAN's id word: the flags `EFF`, `RTR` and `ERR` in the top bits.
    pub id: u32,
    pub len: u8,
    pub data: [u8; 8],
}

impl Record for Frame {
    const BYTES: usize = 24;

    fn stamp_ns(&self) -> i64 {
        self.stamp_ns
    }

    fn offset_ns(&self) -> i64 {
        self.offset_ns
    }

    fn encode(&self, out: &mut Vec<u8>) {
        out.extend_from_slice(&self.id.to_le_bytes());
        out.extend_from_slice(&[self.len, 0, 0, 0]);
        out.extend_from_slice(&self.data);
    }
}

/// Asked of the kernel; it grants double. The same figure as the daemon's own
/// sockets (`RECEIVE_BUFFER_BYTES` in `src/collection/can_bus.py`), about 4 s
/// of the Xterra's bus. `systemd/sysctl-canary.conf` allows it.
const RECEIVE_BUFFER_BYTES: libc::c_int = 3 * 1024 * 1024;

/// Frames taken per system call.
const BATCH: usize = 64;
/// `struct can_frame`: id, length, three bytes of padding, eight of data.
pub(crate) const CAN_FRAME_BYTES: usize = 16;
/// Room for one `SCM_TIMESTAMPNS` (32 bytes on 64-bit Linux) and one
/// `SCM_PRIORITY` (24).
const CONTROL_BYTES: usize = 64;

/// The socket priority the daemon's OBD loop sends with (`POLLING_PRIORITY` in
/// `src/collection/can_bus.py`). The loop records its own exchanges as decoded
/// readings, so its requests are left out here. Every other frame this host
/// sends is recorded: an ad-hoc request, or another program's. The measurement
/// feed (`can_send.rs`) sends with it too: what it sends is made from readings
/// that are stored already.
pub(crate) const POLLING_PRIORITY: u32 = 4;
/// `SO_RCVPRIORITY` (Linux 6.14): each frame comes with its sender's
/// `SO_PRIORITY`, in a control message of that type.
const SO_RCVPRIORITY: libc::c_int = 82;

/// The buffers `recvmmsg` points into, aligned for the headers it writes.
#[repr(C, align(8))]
struct Buffers {
    frames: [[u8; CAN_FRAME_BYTES]; BATCH],
    control: [[u8; CONTROL_BYTES]; BATCH],
}

/// What one [`Receiver::read`] took off the socket.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Taken {
    pub frames: usize,
    /// Requests of the daemon's OBD loop, skipped ([`POLLING_PRIORITY`]).
    pub own: usize,
}

/// A CAN_RAW socket on `interface`, prepared before it is bound: from then on
/// it hears the bus.
pub(crate) fn raw_socket(
    interface: &str,
    prepare: impl FnOnce(RawFd) -> io::Result<()>,
) -> io::Result<OwnedFd> {
    let name = CString::new(interface).map_err(io::Error::other)?;
    // SAFETY: a C string and plain calls; the descriptor is owned at once.
    unsafe {
        let index = libc::if_nametoindex(name.as_ptr());
        if index == 0 {
            return Err(io::Error::last_os_error());
        }
        let fd = sys::check(libc::socket(
            libc::PF_CAN,
            libc::SOCK_RAW | libc::SOCK_CLOEXEC,
            libc::CAN_RAW,
        ))?;
        let socket = OwnedFd::from_raw_fd(fd);
        prepare(fd)?;
        let mut address: libc::sockaddr_can = mem::zeroed();
        address.can_family = libc::AF_CAN as libc::sa_family_t;
        address.can_ifindex = index as libc::c_int;
        sys::check(libc::bind(
            fd,
            ptr::addr_of!(address).cast(),
            mem::size_of::<libc::sockaddr_can>() as libc::socklen_t,
        ))?;
        Ok(socket)
    }
}

pub struct Receiver {
    socket: OwnedFd,
    buffers: Box<Buffers>,
}

impl Receiver {
    /// Open `interface` (`can0`), error frames included.
    pub fn open(interface: &str) -> io::Result<Self> {
        Self::on(raw_socket(interface, |fd| {
            sys::set_option(
                fd,
                libc::SOL_CAN_RAW,
                libc::CAN_RAW_ERR_FILTER,
                &libc::CAN_ERR_MASK,
            )
        })?)
    }

    /// Receive on an open datagram socket carrying `struct can_frame`s. The
    /// tests use other kinds: the dev laptop's kernel and CI have no SocketCAN,
    /// and everything below the bind belongs to the socket layer.
    pub fn on(socket: OwnedFd) -> io::Result<Self> {
        let fd = socket.as_raw_fd();
        sys::set_option(fd, libc::SOL_SOCKET, libc::SO_RCVBUF, &RECEIVE_BUFFER_BYTES)?;
        sys::set_option(fd, libc::SOL_SOCKET, libc::SO_TIMESTAMPNS, &1i32)?;
        // An older kernel refuses it. Then no sender is known, and everything
        // this host sends is taken for the OBD loop's.
        let _ = sys::set_option(fd, libc::SOL_SOCKET, SO_RCVPRIORITY, &1i32);
        sys::set_nonblocking(fd)?;
        Ok(Receiver {
            socket,
            // SAFETY: all-zero is a valid value for arrays of bytes.
            buffers: Box::new(unsafe { mem::zeroed() }),
        })
    }

    /// Frames the kernel dropped on this socket because its buffer was full.
    pub fn drops(&self) -> io::Result<u32> {
        sys::socket_drops(&self.socket)
    }

    /// Append every waiting frame to `out`, up to one batch. Never waits.
    /// A full batch means there may be more.
    pub fn read(&mut self, out: &mut Vec<Frame>) -> io::Result<Taken> {
        let buffers = &mut *self.buffers;
        // SAFETY: zeroed headers are valid; every pointer set below is into
        // `buffers`, which outlives the call.
        let mut parts: [libc::iovec; BATCH] = unsafe { mem::zeroed() };
        let mut headers: [libc::mmsghdr; BATCH] = unsafe { mem::zeroed() };
        for index in 0..BATCH {
            parts[index] = libc::iovec {
                iov_base: buffers.frames[index].as_mut_ptr().cast(),
                iov_len: CAN_FRAME_BYTES,
            };
            let header = &mut headers[index].msg_hdr;
            header.msg_iov = &mut parts[index];
            header.msg_iovlen = 1;
            header.msg_control = buffers.control[index].as_mut_ptr().cast();
            header.msg_controllen = CONTROL_BYTES as _;
        }
        // SAFETY: `BATCH` live headers.
        let received = unsafe {
            libc::recvmmsg(
                self.socket.as_raw_fd(),
                headers.as_mut_ptr(),
                BATCH as libc::c_uint,
                libc::MSG_DONTWAIT as _,
                ptr::null_mut(),
            )
        };
        let received = match sys::check(received) {
            Ok(count) => count as usize,
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                ) =>
            {
                0
            }
            Err(error) => return Err(error),
        };
        let offset_ns = sys::clock_offset_ns();
        let mut taken = Taken::default();
        for (header, raw) in headers.iter().zip(&buffers.frames).take(received) {
            if header.msg_len as usize != CAN_FRAME_BYTES {
                continue; // a CAN FD frame, which this socket never asked for
            }
            // The kernel marks a frame that a socket on this host sent.
            let sent_here = header.msg_hdr.msg_flags & libc::MSG_DONTROUTE != 0;
            if sent_here && from_the_obd_loop(priority(&header.msg_hdr)) {
                taken.own += 1;
                continue;
            }
            let stamp_ns = kernel_stamp(&header.msg_hdr).unwrap_or_else(sys::wall_ns);
            out.push(parse(raw, stamp_ns, offset_ns));
            taken.frames += 1;
        }
        Ok(taken)
    }
}

impl AsRawFd for Receiver {
    fn as_raw_fd(&self) -> RawFd {
        self.socket.as_raw_fd()
    }
}

/// A `struct can_frame`. Its id is in the host's byte order.
fn parse(raw: &[u8; CAN_FRAME_BYTES], stamp_ns: i64, offset_ns: i64) -> Frame {
    let mut data = [0u8; 8];
    data.copy_from_slice(&raw[8..16]);
    Frame {
        stamp_ns,
        offset_ns,
        id: u32::from_ne_bytes([raw[0], raw[1], raw[2], raw[3]]),
        len: raw[4].min(8),
        data,
    }
}

/// Whether a frame this host sent is the OBD loop's, by its sender's priority.
fn from_the_obd_loop(priority: Option<u32>) -> bool {
    priority.unwrap_or(POLLING_PRIORITY) == POLLING_PRIORITY
}

pub(crate) fn kernel_stamp(header: &libc::msghdr) -> Option<i64> {
    control::<libc::timespec>(header, libc::SCM_TIMESTAMPNS).map(|time| sys::timespec_ns(&time))
}

fn priority(header: &libc::msghdr) -> Option<u32> {
    control(header, libc::SO_PRIORITY)
}

/// The socket-level control message of type `kind`. `T` is what the kernel puts
/// in it: plain integers, valid for any bytes.
fn control<T: Copy>(header: &libc::msghdr, kind: libc::c_int) -> Option<T> {
    // SAFETY: the kernel filled `header`; the macros walk only what it wrote,
    // and the payload is copied out without assuming its alignment.
    unsafe {
        let mut control = libc::CMSG_FIRSTHDR(header);
        while !control.is_null() {
            if (*control).cmsg_level == libc::SOL_SOCKET
                && (*control).cmsg_type == kind
                && (*control).cmsg_len as usize >= libc::CMSG_LEN(mem::size_of::<T>() as _) as usize
            {
                return Some(ptr::read_unaligned(libc::CMSG_DATA(control).cast()));
            }
            control = libc::CMSG_NXTHDR(header, control);
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::net::UdpSocket;
    use std::os::unix::net::UnixDatagram;
    use std::time::Duration;

    fn raw(id: u32, data: &[u8]) -> [u8; CAN_FRAME_BYTES] {
        let mut raw = [0u8; CAN_FRAME_BYTES];
        raw[0..4].copy_from_slice(&id.to_ne_bytes());
        raw[4] = data.len() as u8;
        raw[8..8 + data.len()].copy_from_slice(data);
        raw
    }

    /// Read until nothing has arrived for 100 ms.
    fn read_all(receiver: &mut Receiver) -> Vec<Frame> {
        let mut out = Vec::new();
        loop {
            while receiver.read(&mut out).unwrap().frames > 0 {}
            let ready = sys::poll(&[(receiver.as_raw_fd(), libc::POLLIN)], 100).unwrap();
            if ready == [0] {
                return out;
            }
        }
    }

    #[test]
    fn frames_carry_their_id_flags_data_and_the_kernels_time() {
        let (sender, socket) = UnixDatagram::pair().unwrap();
        let mut receiver = Receiver::on(socket.into()).unwrap();
        let before = sys::wall_ns();
        sender.send(&raw(0x1F9, &[1, 2, 3])).unwrap();
        let extended = libc::CAN_EFF_FLAG | 0x18DA_F110;
        sender.send(&raw(extended, &[9; 8])).unwrap();
        let sent = sys::wall_ns();
        std::thread::sleep(Duration::from_millis(30));
        let mut out = Vec::new();
        assert_eq!(
            receiver.read(&mut out).unwrap(),
            Taken { frames: 2, own: 0 }
        );
        assert_eq!((out[0].id, out[0].len), (0x1F9, 3));
        assert_eq!(out[0].data, [1, 2, 3, 0, 0, 0, 0, 0]);
        assert_eq!(out[1].id, 0x98DA_F110);
        for frame in &out {
            let stamp = frame.stamp_ns;
            assert!(before <= stamp && stamp <= sent, "stamped when read");
        }
        assert_eq!(receiver.read(&mut out).unwrap(), Taken::default());
    }

    #[test]
    fn frames_come_out_whole_and_in_order() {
        // Not UDP: this laptop's IP loopback delivers a burst out of order.
        let (sender, socket) = UnixDatagram::pair().unwrap();
        let mut receiver = Receiver::on(socket.into()).unwrap();
        let sending = std::thread::spawn(move || {
            for id in 0..1000u32 {
                sender.send(&raw(id, &[id as u8])).unwrap();
            }
        });
        let out = read_all(&mut receiver);
        sending.join().unwrap();
        let ids: Vec<u32> = out.iter().map(|frame| frame.id).collect();
        assert_eq!(ids, (0..1000).collect::<Vec<_>>());
        assert_eq!(receiver.drops().unwrap(), 0);
    }

    #[test]
    fn what_the_kernel_drops_is_counted() {
        // UDP, because a full Unix socket makes its sender wait instead.
        let socket = UdpSocket::bind("127.0.0.1:0").unwrap();
        let address = socket.local_addr().unwrap();
        let sender = UdpSocket::bind("127.0.0.1:0").unwrap();
        let mut receiver = Receiver::on(socket.into()).unwrap();
        sys::set_option(
            receiver.as_raw_fd(),
            libc::SOL_SOCKET,
            libc::SO_RCVBUF,
            &8192i32,
        )
        .unwrap();
        for id in 0..300u32 {
            sender.send_to(&raw(id, &[]), address).unwrap();
        }
        let received = read_all(&mut receiver).len();
        let dropped = receiver.drops().unwrap() as usize;
        assert!(dropped > 0);
        assert_eq!(received + dropped, 300);
    }

    #[test]
    fn only_the_obd_loops_own_requests_are_left_out() {
        assert!(from_the_obd_loop(Some(POLLING_PRIORITY)));
        assert!(!from_the_obd_loop(Some(0)), "any other socket's");
        assert!(from_the_obd_loop(None), "a kernel that cannot say");
    }

    #[test]
    fn a_control_message_is_found_behind_another() {
        // SAFETY: zeroed headers are valid, and every write stays inside
        // `space`, which is aligned for them.
        unsafe {
            let mut space = [0u64; CONTROL_BYTES / 8];
            let mut header: libc::msghdr = mem::zeroed();
            header.msg_control = space.as_mut_ptr().cast();
            header.msg_controllen = CONTROL_BYTES as _;
            let time = libc::timespec {
                tv_sec: 3,
                tv_nsec: 7,
            };
            let first = libc::CMSG_FIRSTHDR(&header);
            (*first).cmsg_level = libc::SOL_SOCKET;
            (*first).cmsg_type = libc::SCM_TIMESTAMPNS;
            (*first).cmsg_len = libc::CMSG_LEN(mem::size_of_val(&time) as _) as _;
            ptr::write_unaligned(libc::CMSG_DATA(first).cast(), time);
            assert_eq!(priority(&header), None);
            let second = libc::CMSG_NXTHDR(&header, first);
            assert!(!second.is_null(), "CONTROL_BYTES holds both");
            (*second).cmsg_level = libc::SOL_SOCKET;
            (*second).cmsg_type = libc::SO_PRIORITY;
            (*second).cmsg_len = libc::CMSG_LEN(4) as _;
            ptr::write_unaligned(libc::CMSG_DATA(second).cast(), 6u32);
            assert_eq!(kernel_stamp(&header), Some(3_000_000_007));
            assert_eq!(priority(&header), Some(6));
        }
    }

    #[test]
    fn an_interface_that_does_not_exist_is_an_error() {
        assert!(Receiver::open("no-such-can").is_err());
    }
}
