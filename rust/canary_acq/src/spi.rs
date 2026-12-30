//! Full-duplex SPI through Linux's `/dev/spidevB.C`. The Python side is
//! `src/collection/spi_dev.py`.

use std::fs::{File, OpenOptions};
use std::io;
use std::mem;
use std::os::fd::AsRawFd;

use crate::sys;

/// Frames in one message: configuring all eight inputs takes 21.
pub const MAX_FRAMES: usize = 24;

/// What is sent during one chip-select cycle: up to four bytes.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Frame {
    bytes: [u8; 4],
    length: u8,
}

impl Frame {
    pub const fn four(bytes: [u8; 4]) -> Self {
        Frame { bytes, length: 4 }
    }

    pub const fn three(a: u8, b: u8, c: u8) -> Self {
        Frame {
            bytes: [a, b, c, 0],
            length: 3,
        }
    }

    pub fn sent(&self) -> &[u8] {
        &self.bytes[..usize::from(self.length)]
    }
}

pub trait Bus {
    /// Send every frame in one message, each in its own chip-select cycle.
    /// `received[i]` gets the bytes clocked in during `sent[i]`.
    fn transfer(&mut self, sent: &[Frame], received: &mut [[u8; 4]]) -> io::Result<()>;
}

/// `struct spi_ioc_transfer`, `linux/spi/spidev.h`.
#[repr(C)]
#[derive(Clone, Copy, Default)]
struct Transfer {
    tx_buf: u64,
    rx_buf: u64,
    len: u32,
    speed_hz: u32,
    delay_usecs: u16,
    bits_per_word: u8,
    cs_change: u8,
    tx_nbits: u8,
    rx_nbits: u8,
    word_delay_usecs: u8,
    pad: u8,
}
const _: () = assert!(mem::size_of::<Transfer>() == 32);

const fn write_request(number: u32, size: usize) -> u32 {
    (1 << 30) | ((size as u32) << 16) | ((b'k' as u32) << 8) | number
}
const WR_MODE: u32 = write_request(1, 1);
const WR_BITS_PER_WORD: u32 = write_request(3, 1);
const WR_MAX_SPEED_HZ: u32 = write_request(4, 4);
/// Clock idles low, data is sampled on the falling edge.
const MODE_1: u8 = 1;

pub struct Spidev {
    device: File,
    speed_hz: u32,
}

impl Spidev {
    /// Open `device` for this process alone. Whoever configures the chip holds
    /// this lock (`LinuxSpiBus(exclusive=True)` in Python takes the same one):
    /// two readers would convert each other's channels.
    pub fn open(device: &str, speed_hz: u32) -> io::Result<Self> {
        let device = OpenOptions::new().read(true).write(true).open(device)?;
        // SAFETY: flock on an open descriptor.
        sys::check(unsafe { libc::flock(device.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) })
            .map_err(|error| match error.kind() {
                io::ErrorKind::WouldBlock => io::Error::other("another process is using it"),
                _ => error,
            })?;
        let bus = Spidev { device, speed_hz };
        bus.set(WR_MODE, &MODE_1)?;
        bus.set(WR_BITS_PER_WORD, &8u8)?;
        bus.set(WR_MAX_SPEED_HZ, &speed_hz)?;
        Ok(bus)
    }

    fn set<T>(&self, request: u32, value: &T) -> io::Result<()> {
        // SAFETY: `value` is live and of the size the request encodes.
        sys::check(unsafe { libc::ioctl(self.device.as_raw_fd(), request as _, value as *const T) })
            .map(drop)
    }
}

impl Bus for Spidev {
    fn transfer(&mut self, sent: &[Frame], received: &mut [[u8; 4]]) -> io::Result<()> {
        if sent.is_empty() || sent.len() > MAX_FRAMES || received.len() < sent.len() {
            return Err(io::Error::from(io::ErrorKind::InvalidInput));
        }
        let mut transfers = [Transfer::default(); MAX_FRAMES];
        for (index, frame) in sent.iter().enumerate() {
            transfers[index] = Transfer {
                tx_buf: frame.bytes.as_ptr() as u64,
                rx_buf: received[index].as_mut_ptr() as u64,
                len: u32::from(frame.length),
                speed_hz: self.speed_hz,
                bits_per_word: 8,
                // Deselect between frames. On the last one it would leave the
                // chip selected afterwards instead.
                cs_change: u8::from(index + 1 < sent.len()),
                ..Transfer::default()
            };
        }
        let request = write_request(0, sent.len() * mem::size_of::<Transfer>());
        // SAFETY: the request encodes how many transfers there are, and every
        // buffer they point to outlives the call and holds `len` bytes.
        sys::check(unsafe {
            libc::ioctl(
                self.device.as_raw_fd(),
                request as _,
                transfers.as_mut_ptr(),
            )
        })
        .map(drop)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_requests_are_spidevs() {
        assert_eq!(write_request(0, 32), 0x4020_6B00);
        assert_eq!(
            [WR_MODE, WR_BITS_PER_WORD, WR_MAX_SPEED_HZ],
            [0x4001_6B01, 0x4001_6B03, 0x4004_6B04]
        );
    }

    #[test]
    fn a_device_has_one_user_at_a_time() {
        let path = std::env::temp_dir().join(format!("spi-lock-{}", std::process::id()));
        let holder = File::create(&path).unwrap();
        // SAFETY: flock on an open descriptor.
        assert_eq!(unsafe { libc::flock(holder.as_raw_fd(), libc::LOCK_EX) }, 0);
        let refused = Spidev::open(path.to_str().unwrap(), 1).err().unwrap();
        assert!(refused.to_string().contains("another process"), "{refused}");
        drop(holder);
        // Free now, so it gets as far as asking a plain file to be an SPI bus.
        let refused = Spidev::open(path.to_str().unwrap(), 1).err().unwrap();
        assert_eq!(refused.raw_os_error(), Some(libc::ENOTTY));
        std::fs::remove_file(path).unwrap();
    }
}
