//! The last few minutes of one device, numbered.
//!
//! Every record gets the next sequence number and stays until it is overwritten,
//! delivered or not. So "what did the reader miss" is subtraction, and a daemon
//! that comes back asks for the number it stopped at.

/// A clock step smaller than this is chrony slewing, not a step.
const CLOCK_STEP_NS: i64 = 500_000_000;

/// One thing a device produced: a CAN frame, a burst of ADC readings.
pub trait Record: Copy + Default + Send {
    /// Its size on the wire, the stamp included.
    const BYTES: usize;

    /// When it happened, in nanoseconds since the epoch.
    fn stamp_ns(&self) -> i64;

    /// Wall clock minus monotonic clock when it was read.
    fn offset_ns(&self) -> i64;

    /// Append everything after the stamp: `BYTES - 8` bytes, little-endian.
    fn encode(&self, out: &mut Vec<u8>);

    /// The stamp on today's clock.
    ///
    /// A Pi without a network can boot with the wrong time and be stepped to
    /// the right one by GPS a minute later. Records read before the step carry
    /// the old clock; `offset_now` (wall minus monotonic) puts them right.
    fn stamp_on(&self, offset_now: i64) -> i64 {
        let step = offset_now - self.offset_ns();
        if step.abs() > CLOCK_STEP_NS {
            self.stamp_ns() + step
        } else {
            self.stamp_ns()
        }
    }
}

/// A fixed number of the newest records. Allocates once.
pub struct History<R> {
    slots: Vec<R>,
    /// The number the next record will get; also how many were ever pushed.
    next: u64,
}

impl<R: Record> History<R> {
    /// `capacity` records. Zero is refused by panicking: a buffer that holds
    /// nothing is a configuration error, and the program checks it first.
    pub fn new(capacity: usize) -> Self {
        assert!(capacity > 0, "a history of nothing");
        History {
            slots: vec![R::default(); capacity],
            next: 0,
        }
    }

    pub fn next(&self) -> u64 {
        self.next
    }

    pub fn capacity(&self) -> usize {
        self.slots.len()
    }

    /// The oldest number still held (equal to [`Self::next`] while empty).
    pub fn oldest(&self) -> u64 {
        self.next.saturating_sub(self.slots.len() as u64)
    }

    pub fn push(&mut self, record: R) {
        let slot = self.slot(self.next);
        self.slots[slot] = record;
        self.next += 1;
    }

    /// The record numbered `seq`, if it is still here.
    pub fn get(&self, seq: u64) -> Option<&R> {
        (self.oldest() <= seq && seq < self.next).then(|| &self.slots[self.slot(seq)])
    }

    /// The first held record stamped at or after `since_ns` on today's clock.
    ///
    /// Newest first, because the caller wants a recent moment and the stamps
    /// are not guaranteed to be sorted.
    pub fn first_since(&self, since_ns: i64, offset_now: i64) -> u64 {
        let mut first = self.next;
        while first > self.oldest() {
            let record = &self.slots[self.slot(first - 1)];
            if record.stamp_on(offset_now) < since_ns {
                break;
            }
            first -= 1;
        }
        first
    }

    fn slot(&self, seq: u64) -> usize {
        (seq % self.slots.len() as u64) as usize
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::can::Frame;

    fn at(stamp_ns: i64) -> Frame {
        Frame {
            stamp_ns,
            ..Frame::default()
        }
    }

    #[test]
    fn numbers_never_repeat_and_the_oldest_are_overwritten() {
        let mut history = History::new(3);
        assert_eq!((history.oldest(), history.next()), (0, 0));
        for stamp in 0..5 {
            history.push(at(stamp));
        }
        assert_eq!((history.oldest(), history.next()), (2, 5));
        assert_eq!(history.get(1), None);
        assert_eq!(history.get(2), Some(&at(2)));
        assert_eq!(history.get(4), Some(&at(4)));
        assert_eq!(history.get(5), None);
    }

    #[test]
    fn first_since_finds_the_moment_and_stops_at_the_oldest_held() {
        let mut history = History::new(4);
        for stamp in [10, 20, 30, 40, 50] {
            history.push(at(stamp));
        }
        assert_eq!(history.first_since(30, 0), 2);
        assert_eq!(history.first_since(35, 0), 3);
        assert_eq!(history.first_since(0, 0), 1, "10 was overwritten");
        assert_eq!(history.first_since(51, 0), 5, "nothing that new");
    }

    #[test]
    fn a_clock_step_moves_the_frames_read_before_it_and_no_others() {
        const HOUR: i64 = 3_600_000_000_000;
        let before = Frame {
            stamp_ns: 1_000,
            offset_ns: 0,
            ..Frame::default()
        };
        let after = Frame {
            stamp_ns: HOUR + 2_000,
            offset_ns: HOUR,
            ..Frame::default()
        };
        assert_eq!(before.stamp_on(HOUR), HOUR + 1_000);
        assert_eq!(after.stamp_on(HOUR), HOUR + 2_000);
        assert_eq!(before.stamp_on(400_000_000), 1_000, "slewing is not a step");

        let mut history = History::new(4);
        history.push(before);
        history.push(after);
        assert_eq!(history.first_since(HOUR, HOUR), 0);
    }
}
