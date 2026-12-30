//! What crosses the Unix socket. `src/collection/can_receiver.py` reads it, and
//! `tests/fixtures/acq_wire/` holds the bytes both sides are tested against.
//!
//! The socket is `SOCK_SEQPACKET`: one send is one receive, so there is no
//! framing to get wrong. Everything is little-endian.

use crate::frames::Frame;

/// Bumped on any change to the layout. The reader refuses another version.
pub const VERSION: u16 = 1;

/// Server to client: the counters as they stand at the subscription. No frames.
pub const HELLO: u16 = 0;
/// Server to client: `count` frames, or none (a heartbeat).
pub const BATCH: u16 = 1;

/// Client to server: start sending. `arg` is the oldest frame wanted, in
/// milliseconds ago, or [`ANY_AGE`].
pub const SUBSCRIBE: u16 = 1;
/// Client to server: every frame numbered below `seq` is in the daemon's hands.
pub const ACK: u16 = 2;

pub const ANY_AGE: u32 = u32::MAX;

pub const HEADER_BYTES: usize = 72;
pub const RECORD_BYTES: usize = 24;
pub const REQUEST_BYTES: usize = 16;

/// Set in [`Header::flags`] while the interface can be read.
pub const LINK_UP: u32 = 1;

/// Counters are totals since the receiver started.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Header {
    pub kind: u16,
    pub count: u32,
    /// The first frame's number; the next one to come when there are none.
    pub first_seq: u64,
    /// Frames taken off the bus.
    pub received: u64,
    /// Frames the kernel dropped because this program did not read in time.
    pub kernel_dropped: u64,
    /// Frames overwritten here before the daemon took them.
    pub overrun: u64,
    /// Frames skipped at a subscription because they were older than it asked.
    pub expired: u64,
    /// Frames still waiting here behind this batch.
    pub pending: u32,
    pub flags: u32,
    /// Which run of the receiver this is: numbers and counters start again with
    /// a new one, so the daemon must not compare across it.
    pub instance: u64,
    /// Frames the history holds.
    pub capacity: u64,
}

/// Replace `out` with one packet: `header`, then `frames` stamped on the clock
/// `offset_now` describes.
pub fn encode(out: &mut Vec<u8>, header: &Header, frames: &[Frame], offset_now: i64) {
    debug_assert_eq!(header.count as usize, frames.len());
    out.clear();
    out.extend_from_slice(&VERSION.to_le_bytes());
    out.extend_from_slice(&header.kind.to_le_bytes());
    out.extend_from_slice(&header.count.to_le_bytes());
    for value in [
        header.first_seq,
        header.received,
        header.kernel_dropped,
        header.overrun,
        header.expired,
    ] {
        out.extend_from_slice(&value.to_le_bytes());
    }
    out.extend_from_slice(&header.pending.to_le_bytes());
    out.extend_from_slice(&header.flags.to_le_bytes());
    out.extend_from_slice(&header.instance.to_le_bytes());
    out.extend_from_slice(&header.capacity.to_le_bytes());
    for frame in frames {
        out.extend_from_slice(&frame.stamp_on(offset_now).to_le_bytes());
        out.extend_from_slice(&frame.id.to_le_bytes());
        out.extend_from_slice(&[frame.len, 0, 0, 0]);
        out.extend_from_slice(&frame.data);
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Request {
    Subscribe { max_age_ms: u32 },
    Ack { next_seq: u64 },
}

/// A client's packet, or why it is not one.
pub fn decode_request(packet: &[u8]) -> Result<Request, String> {
    if packet.len() != REQUEST_BYTES {
        return Err(format!("{} bytes, not {REQUEST_BYTES}", packet.len()));
    }
    let version = u16::from_le_bytes([packet[0], packet[1]]);
    if version != VERSION {
        return Err(format!("version {version}; this receiver speaks {VERSION}"));
    }
    let arg = u32::from_le_bytes([packet[4], packet[5], packet[6], packet[7]]);
    let mut seq = [0u8; 8];
    seq.copy_from_slice(&packet[8..16]);
    match u16::from_le_bytes([packet[2], packet[3]]) {
        SUBSCRIBE => Ok(Request::Subscribe { max_age_ms: arg }),
        ACK => Ok(Request::Ack {
            next_seq: u64::from_le_bytes(seq),
        }),
        kind => Err(format!("unknown request {kind}")),
    }
}

/// A request's bytes (the daemon's side of it, for tests here).
pub fn encode_request(request: Request) -> [u8; REQUEST_BYTES] {
    let (kind, arg, seq) = match request {
        Request::Subscribe { max_age_ms } => (SUBSCRIBE, max_age_ms, 0),
        Request::Ack { next_seq } => (ACK, 0, next_seq),
    };
    let mut out = [0u8; REQUEST_BYTES];
    out[0..2].copy_from_slice(&VERSION.to_le_bytes());
    out[2..4].copy_from_slice(&kind.to_le_bytes());
    out[4..8].copy_from_slice(&arg.to_le_bytes());
    out[8..16].copy_from_slice(&seq.to_le_bytes());
    out
}
