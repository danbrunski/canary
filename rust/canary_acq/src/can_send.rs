//! Sending on SocketCAN, for the measurement feed (`feed.rs`) alone.
//!
//! The socket hears one id, its own. A frame it sent comes back once the
//! controller has put it on the bus and another node has acknowledged it, with
//! the kernel's time for that. The same id from anywhere else means that it is
//! taken.

use std::io;
use std::mem;
use std::os::fd::{AsRawFd, OwnedFd};
use std::ptr;

use crate::can::{kernel_stamp, raw_socket, CAN_FRAME_BYTES, POLLING_PRIORITY};
use crate::sys;

/// A classic data frame with an 11-bit id.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Frame {
    pub id: u16,
    pub len: u8,
    pub data: [u8; 8],
}

impl Frame {
    fn raw(&self) -> [u8; CAN_FRAME_BYTES] {
        let mut raw = [0; CAN_FRAME_BYTES];
        raw[..4].copy_from_slice(&u32::from(self.id).to_ne_bytes());
        raw[4] = self.len;
        raw[8..].copy_from_slice(&self.data);
        raw
    }
}

/// What the socket heard on the feed's id.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Heard {
    /// This socket's own frame is on the bus. The kernel's time for it,
    /// nanoseconds since the epoch; `None` when the kernel gave none.
    Sent {
        data: [u8; 8],
        stamp_ns: Option<i64>,
    },
    /// Another socket on this host sent it: a frame that the program before this
    /// one left with the controller, for example.
    ThisHost,
    /// Another node on the bus uses this id.
    AnotherNode,
}

/// The bus as the feed sees it.
pub trait Link {
    /// Hand one frame to the kernel. Never waits.
    fn send(&mut self, frame: &Frame) -> io::Result<()>;
    /// What was heard since the last call, one at a time. Never waits.
    fn heard(&mut self) -> io::Result<Option<Heard>>;
}

pub struct CanSender {
    socket: OwnedFd,
}

impl CanSender {
    pub fn open(interface: &str, id: u16) -> io::Result<Self> {
        let only_this_id = libc::can_filter {
            can_id: u32::from(id),
            can_mask: libc::CAN_SFF_MASK | libc::CAN_EFF_FLAG | libc::CAN_RTR_FLAG,
        };
        Self::on(raw_socket(interface, |fd| {
            sys::set_option(fd, libc::SOL_CAN_RAW, libc::CAN_RAW_FILTER, &only_this_id)?;
            sys::set_option(fd, libc::SOL_CAN_RAW, libc::CAN_RAW_RECV_OWN_MSGS, &1i32)
        })?)
    }

    /// On an open datagram socket (`Receiver::on` in `can.rs` says why).
    fn on(socket: OwnedFd) -> io::Result<Self> {
        let fd = socket.as_raw_fd();
        sys::set_option(fd, libc::SOL_SOCKET, libc::SO_TIMESTAMPNS, &1i32)?;
        sys::set_option(fd, libc::SOL_SOCKET, libc::SO_PRIORITY, &POLLING_PRIORITY)?;
        sys::set_nonblocking(fd)?;
        Ok(CanSender { socket })
    }
}

impl CanSender {
    /// One waiting frame: how the kernel marked it, its data and its stamp.
    #[allow(clippy::type_complexity)]
    fn receive(&self) -> io::Result<Option<(libc::c_int, [u8; 8], Option<i64>)>> {
        let mut raw = [0u8; CAN_FRAME_BYTES];
        let mut control = [0u64; 8];
        let mut part = libc::iovec {
            iov_base: raw.as_mut_ptr().cast(),
            iov_len: raw.len(),
        };
        // SAFETY: a zeroed header is valid, and every pointer set in it is to
        // something that outlives the call.
        let mut header: libc::msghdr = unsafe { mem::zeroed() };
        header.msg_iov = ptr::addr_of_mut!(part);
        header.msg_iovlen = 1;
        header.msg_control = control.as_mut_ptr().cast();
        header.msg_controllen = mem::size_of_val(&control) as _;
        // SAFETY: as above.
        let length =
            unsafe { libc::recvmsg(self.socket.as_raw_fd(), &mut header, libc::MSG_DONTWAIT) };
        if length < 0 {
            let error = io::Error::last_os_error();
            return match error.kind() {
                io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted => Ok(None),
                _ => Err(error),
            };
        }
        let mut data = [0; 8];
        data.copy_from_slice(&raw[8..]);
        Ok(Some((header.msg_flags, data, kernel_stamp(&header))))
    }
}

impl Link for CanSender {
    fn send(&mut self, frame: &Frame) -> io::Result<()> {
        let raw = frame.raw();
        // SAFETY: a live buffer of that length.
        let sent = unsafe {
            libc::send(
                self.socket.as_raw_fd(),
                raw.as_ptr().cast(),
                raw.len(),
                libc::MSG_DONTWAIT | libc::MSG_NOSIGNAL,
            )
        };
        if sent < 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(())
    }

    fn heard(&mut self) -> io::Result<Option<Heard>> {
        Ok(self
            .receive()?
            .map(|(flags, data, stamp_ns)| origin(flags, data, stamp_ns)))
    }
}

/// CAN_RAW marks a frame that this host sent, and one that this socket sent.
fn origin(flags: libc::c_int, data: [u8; 8], stamp_ns: Option<i64>) -> Heard {
    if flags & libc::MSG_CONFIRM != 0 {
        Heard::Sent { data, stamp_ns }
    } else if flags & libc::MSG_DONTROUTE != 0 {
        Heard::ThisHost
    } else {
        Heard::AnotherNode
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::net::UnixDatagram;

    #[test]
    fn a_frame_goes_out_as_socketcan_wants_it_and_never_waits() {
        let (bus, socket) = UnixDatagram::pair().unwrap();
        let mut sender = CanSender::on(socket.into()).unwrap();
        let frame = Frame {
            id: 0x6FF,
            len: 7,
            data: [1, 2, 3, 4, 5, 6, 7, 0],
        };
        sender.send(&frame).unwrap();
        let mut raw = [0; 32];
        assert_eq!(bus.recv(&mut raw).unwrap(), 16);
        assert_eq!(raw[..4], 0x6FFu32.to_ne_bytes());
        assert_eq!(raw[4..16], [7, 0, 0, 0, 1, 2, 3, 4, 5, 6, 7, 0]);
        // Nobody takes them any more: the queue fills, and says so.
        let full = (0..100_000).find_map(|_| sender.send(&frame).err());
        assert_eq!(full.unwrap().kind(), io::ErrorKind::WouldBlock);
    }

    #[test]
    fn what_comes_back_has_its_data_and_an_unmarked_frame_is_another_nodes() {
        let (bus, socket) = UnixDatagram::pair().unwrap();
        let mut sender = CanSender::on(socket.into()).unwrap();
        assert_eq!(sender.heard().unwrap(), None);
        bus.send(&[0; 16]).unwrap();
        // These sockets never set CAN_RAW's marks.
        assert_eq!(sender.heard().unwrap(), Some(Heard::AnotherNode));
        assert_eq!(sender.heard().unwrap(), None);
    }

    #[test]
    fn the_kernels_marks_say_who_sent_it() {
        let (data, stamp_ns) = ([9; 8], Some(5));
        let ours = libc::MSG_DONTROUTE | libc::MSG_CONFIRM;
        let sent = Heard::Sent { data, stamp_ns };
        assert_eq!(origin(ours, data, stamp_ns), sent);
        let here = libc::MSG_DONTROUTE;
        assert_eq!(origin(here, data, stamp_ns), Heard::ThisHost);
        assert_eq!(origin(0, data, stamp_ns), Heard::AnotherNode);
    }

    /// Without `SO_TIMESTAMPNS` there is no age to measure.
    #[test]
    fn the_kernel_says_when_not_the_moment_it_is_read() {
        let (bus, socket) = UnixDatagram::pair().unwrap();
        let sender = CanSender::on(socket.into()).unwrap();
        let before = sys::wall_ns();
        bus.send(&[0; 16]).unwrap();
        let after = sys::wall_ns();
        std::thread::sleep(std::time::Duration::from_millis(30));
        let (_, _, stamp) = sender.receive().unwrap().unwrap();
        let stamp = stamp.expect("the socket asked for the kernel's time");
        assert!((before..=after).contains(&stamp), "stamped when read");
    }

    /// `canary-can-rx` leaves out what this host sends at this priority (`can.rs`).
    #[test]
    fn its_frames_are_left_out_of_recordings_by_their_priority() {
        let (_bus, socket) = UnixDatagram::pair().unwrap();
        let sender = CanSender::on(socket.into()).unwrap();
        let mut priority: libc::c_int = -1;
        let mut length = mem::size_of_val(&priority) as libc::socklen_t;
        // SAFETY: a live integer of that length.
        let got = unsafe {
            libc::getsockopt(
                sender.socket.as_raw_fd(),
                libc::SOL_SOCKET,
                libc::SO_PRIORITY,
                ptr::addr_of_mut!(priority).cast(),
                &mut length,
            )
        };
        assert_eq!((got, priority), (0, POLLING_PRIORITY as libc::c_int));
    }
}
