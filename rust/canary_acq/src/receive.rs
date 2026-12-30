//! The receiving thread: the bus into [`Shared`], reopening it when it goes.

use std::io;
use std::os::fd::AsRawFd;
use std::sync::atomic::{AtomicBool, Ordering};
use std::thread::sleep;
use std::time::{Duration, Instant};

use crate::can::{Frame, Receiver};
use crate::server::Shared;
use crate::sys;

/// Frames gather in the kernel for this long between reads. They are stamped on
/// arrival, so waiting costs no accuracy and saves a system call per frame.
const GATHER: Duration = Duration::from_millis(5);
/// How often a quiet bus is checked for the stop flag.
const IDLE_MS: i32 = 200;
/// Between attempts to open an interface that is down or missing.
const RETRY: Duration = Duration::from_secs(1);

/// Receive until `stop`. An interface that cannot be opened or read is logged
/// once per reason and tried again every second.
pub fn run(open: impl Fn() -> io::Result<Receiver>, shared: &Shared<Frame>, stop: &AtomicBool) {
    let mut last_error = String::new();
    while !stop.load(Ordering::Relaxed) {
        let error = match open() {
            Ok(receiver) => read_until_error(receiver, shared, stop, &mut last_error),
            Err(error) => Err(error),
        };
        shared.set_link(false);
        if let Err(error) = error {
            let reason = error.to_string();
            if reason != last_error {
                eprintln!("CAN interface unavailable: {reason}; retrying every second");
                last_error = reason;
            }
            let until = Instant::now() + RETRY;
            while Instant::now() < until && !stop.load(Ordering::Relaxed) {
                sleep(Duration::from_millis(50));
            }
        }
    }
}

fn read_until_error(
    mut receiver: Receiver,
    shared: &Shared<Frame>,
    stop: &AtomicBool,
    last_error: &mut String,
) -> io::Result<()> {
    let mut frames = Vec::new();
    let mut counted = 0u32;
    while !stop.load(Ordering::Relaxed) {
        sys::poll(&[(receiver.as_raw_fd(), libc::POLLIN)], IDLE_MS)?;
        frames.clear();
        let outcome = loop {
            match receiver.read(&mut frames) {
                Ok(taken) if taken.frames + taken.own > 0 => {}
                Ok(_) => break Ok(()),
                Err(error) => break Err(error),
            }
            if frames.len() >= 4096 {
                break Ok(()); // a long backlog reaches the daemon as it is read
            }
        };
        shared.record(&frames);
        let drops = receiver.drops()?;
        shared.add_lost_reading(u64::from(drops.wrapping_sub(counted)));
        counted = drops;
        outcome?;
        // Only a read without an error proves the interface is up: a socket can
        // be opened on one that is down.
        shared.set_link(true);
        if !last_error.is_empty() {
            eprintln!("CAN interface available again");
            last_error.clear();
        }
        if !frames.is_empty() {
            sleep(GATHER);
        }
    }
    Ok(())
}
