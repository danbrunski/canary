//! The few system calls the standard library does not wrap.

use std::io;
use std::mem;
use std::os::fd::{AsRawFd, RawFd};
use std::sync::atomic::{AtomicBool, Ordering};

/// A C call's result: `-1` is the thread's last error.
pub fn check(result: libc::c_int) -> io::Result<libc::c_int> {
    if result == -1 {
        Err(io::Error::last_os_error())
    } else {
        Ok(result)
    }
}

fn nanoseconds(clock: libc::clockid_t) -> i64 {
    let mut now = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: `now` is a valid timespec. These clocks always exist on Linux.
    unsafe { libc::clock_gettime(clock, &mut now) };
    timespec_ns(&now)
}

pub fn timespec_ns(time: &libc::timespec) -> i64 {
    // The fields are narrower than i64 on some 32-bit targets.
    #[allow(clippy::unnecessary_cast)]
    (time.tv_sec as i64 * 1_000_000_000 + time.tv_nsec as i64)
}

pub fn wall_ns() -> i64 {
    nanoseconds(libc::CLOCK_REALTIME)
}

pub fn monotonic_ns() -> i64 {
    nanoseconds(libc::CLOCK_MONOTONIC)
}

/// Wall clock minus monotonic clock: constant until something sets the clock.
pub fn clock_offset_ns() -> i64 {
    wall_ns() - monotonic_ns()
}

/// Sleep until [`monotonic_ns`] reads `deadline_ns`, or a signal arrives.
pub fn sleep_until(deadline_ns: i64) {
    let deadline = libc::timespec {
        tv_sec: (deadline_ns / 1_000_000_000) as libc::time_t,
        tv_nsec: (deadline_ns % 1_000_000_000) as _,
    };
    // SAFETY: a valid timespec, and no remainder is asked for.
    unsafe {
        libc::clock_nanosleep(
            libc::CLOCK_MONOTONIC,
            libc::TIMER_ABSTIME,
            &deadline,
            std::ptr::null_mut(),
        )
    };
}

/// Run the calling thread ahead of every ordinary one, at SCHED_FIFO `priority`.
pub fn set_realtime(priority: i32) -> io::Result<()> {
    // SAFETY: a plain C struct for which zero is valid.
    let mut parameters: libc::sched_param = unsafe { mem::zeroed() };
    parameters.sched_priority = priority;
    // SAFETY: this thread, and a live struct.
    match unsafe {
        libc::pthread_setschedparam(libc::pthread_self(), libc::SCHED_FIFO, &parameters)
    } {
        0 => Ok(()),
        error => Err(io::Error::from_raw_os_error(error)),
    }
}

/// Keep the calling thread on one processor.
pub fn pin_to(processor: usize) -> io::Result<()> {
    if processor >= libc::CPU_SETSIZE as usize {
        return Err(io::Error::from(io::ErrorKind::InvalidInput));
    }
    // SAFETY: a zeroed set is empty, and `processor` is inside it.
    check(unsafe {
        let mut processors: libc::cpu_set_t = mem::zeroed();
        libc::CPU_SET(processor, &mut processors);
        libc::sched_setaffinity(0, mem::size_of_val(&processors), &processors)
    })
    .map(drop)
}

/// Wake the calling thread when its sleep ends: an ordinary thread is otherwise
/// woken up to 50 microseconds later, together with others.
pub fn set_exact_wakeups() {
    // SAFETY: affects only this thread's timers.
    unsafe { libc::prctl(libc::PR_SET_TIMERSLACK, 1 as libc::c_ulong) };
}

/// Keep all of this process's memory, now and later, out of reach of paging.
pub fn lock_memory() -> io::Result<()> {
    // SAFETY: no pointers are involved.
    check(unsafe { libc::mlockall(libc::MCL_CURRENT | libc::MCL_FUTURE) }).map(drop)
}

pub fn set_option<T>(
    fd: RawFd,
    level: libc::c_int,
    name: libc::c_int,
    value: &T,
) -> io::Result<()> {
    // SAFETY: `value` is a live T and the length is its size.
    check(unsafe {
        libc::setsockopt(
            fd,
            level,
            name,
            (value as *const T).cast(),
            mem::size_of::<T>() as libc::socklen_t,
        )
    })
    .map(drop)
}

pub fn set_nonblocking(fd: RawFd) -> io::Result<()> {
    // SAFETY: plain flag calls on an open descriptor.
    unsafe {
        let flags = check(libc::fcntl(fd, libc::F_GETFL))?;
        check(libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK))?;
    }
    Ok(())
}

/// Wait for any of `events` on each descriptor. Returns what each has ready;
/// all zero after a timeout or a signal.
pub fn poll(wanted: &[(RawFd, libc::c_short)], timeout_ms: i32) -> io::Result<Vec<libc::c_short>> {
    let mut fds: Vec<libc::pollfd> = wanted
        .iter()
        .map(|&(fd, events)| libc::pollfd {
            fd,
            events,
            revents: 0,
        })
        .collect();
    // SAFETY: `fds` is a live array of that length.
    let result = unsafe { libc::poll(fds.as_mut_ptr(), fds.len() as libc::nfds_t, timeout_ms) };
    match check(result) {
        Ok(_) => Ok(fds.iter().map(|fd| fd.revents).collect()),
        Err(error) if error.kind() == io::ErrorKind::Interrupted => Ok(vec![0; wanted.len()]),
        Err(error) => Err(error),
    }
}

/// `SO_MEMINFO` (Linux 4.12): nine counters, the last of which is how many
/// packets the kernel dropped because this socket's buffer was full.
const SO_MEMINFO: libc::c_int = 55;

/// Packets dropped on `socket` since it was opened.
pub fn socket_drops(socket: &impl AsRawFd) -> io::Result<u32> {
    let mut counters = [0u32; 9];
    let mut length = mem::size_of_val(&counters) as libc::socklen_t;
    // SAFETY: `counters` and `length` are live and agree on the size.
    check(unsafe {
        libc::getsockopt(
            socket.as_raw_fd(),
            libc::SOL_SOCKET,
            SO_MEMINFO,
            counters.as_mut_ptr().cast(),
            &mut length,
        )
    })?;
    Ok(counters[8])
}

static STOP: AtomicBool = AtomicBool::new(false);

extern "C" fn on_stop(_signal: libc::c_int) {
    STOP.store(true, Ordering::Relaxed);
}

/// SIGTERM and SIGINT end the program at its next check of the returned flag.
pub fn stop_on_signals() -> &'static AtomicBool {
    let handler = on_stop as extern "C" fn(libc::c_int);
    for signal in [libc::SIGTERM, libc::SIGINT] {
        // SAFETY: the handler only stores to an atomic.
        unsafe { libc::signal(signal, handler as libc::sighandler_t) };
    }
    &STOP
}
