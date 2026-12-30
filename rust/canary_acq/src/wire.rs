//! What crosses the Unix socket. `src/collection/acquisition_client.py` reads
//! it, and `tests/fixtures/acq_wire/` holds the bytes both sides are tested on.
//!
//! The socket is `SOCK_SEQPACKET`: one send is one receive, so there is no
//! framing to get wrong. Everything is little-endian.

use crate::history::Record;

/// Bumped on any change to the layout. The reader refuses another version.
pub const VERSION: u16 = 1;

/// Server to client: the counters as they stand at the subscription. No records.
pub const HELLO: u16 = 0;
/// Server to client: `count` records, or none (a heartbeat).
pub const BATCH: u16 = 1;

/// Client to server: start sending. `arg` is the oldest record wanted, in
/// milliseconds ago, or [`ANY_AGE`].
pub const SUBSCRIBE: u16 = 1;
/// Client to server: every record numbered below `seq` is in the daemon's hands.
pub const ACK: u16 = 2;
/// Client to server: send the newest record, once, and leave everything else as
/// it is. Answered with a [`BATCH`] of one, or of none.
pub const LATEST: u16 = 3;
/// Client to server: how to read the device. What follows the request is that
/// device's own ([`crate::adc::Setup`]); the CAN receiver takes none.
pub const CONFIGURE: u16 = 4;

pub const ANY_AGE: u32 = u32::MAX;

pub const HEADER_BYTES: usize = 72;
pub const REQUEST_BYTES: usize = 16;
/// The longest request, a [`CONFIGURE`].
pub const LONGEST_REQUEST: usize = 128;

/// Set in [`Header::flags`] while the device can be read.
pub const LINK_UP: u32 = 1;
/// Set in [`Header::flags`] while the device is read at real-time priority.
pub const REALTIME: u32 = 2;

/// Counters are totals since the receiver started.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Header {
    pub kind: u16,
    pub count: u32,
    /// The first record's number; the next one to come when there are none.
    pub first_seq: u64,
    /// Records read from the device.
    pub received: u64,
    /// Records lost before they reached the history: frames the kernel dropped
    /// because this program did not read in time.
    pub lost_reading: u64,
    /// Records overwritten here before the daemon took them.
    pub overrun: u64,
    /// Records skipped at a subscription because they were older than it asked.
    pub expired: u64,
    /// Records still waiting here behind this batch.
    pub pending: u32,
    pub flags: u32,
    /// Which run of the receiver this is: numbers and counters start again with
    /// a new one, so the daemon must not compare across it.
    pub instance: u64,
    /// Records the history holds.
    pub capacity: u64,
}

/// Replace `out` with one packet: `header`, then `records` stamped on the clock
/// `offset_now` describes.
pub fn encode<R: Record>(out: &mut Vec<u8>, header: &Header, records: &[R], offset_now: i64) {
    debug_assert_eq!(header.count as usize, records.len());
    out.clear();
    out.extend_from_slice(&VERSION.to_le_bytes());
    out.extend_from_slice(&header.kind.to_le_bytes());
    out.extend_from_slice(&header.count.to_le_bytes());
    for value in [
        header.first_seq,
        header.received,
        header.lost_reading,
        header.overrun,
        header.expired,
    ] {
        out.extend_from_slice(&value.to_le_bytes());
    }
    out.extend_from_slice(&header.pending.to_le_bytes());
    out.extend_from_slice(&header.flags.to_le_bytes());
    out.extend_from_slice(&header.instance.to_le_bytes());
    out.extend_from_slice(&header.capacity.to_le_bytes());
    for record in records {
        let start = out.len();
        out.extend_from_slice(&record.stamp_on(offset_now).to_le_bytes());
        record.encode(out);
        debug_assert_eq!(out.len() - start, R::BYTES);
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Request {
    Subscribe {
        max_age_ms: u32,
    },
    Ack {
        next_seq: u64,
    },
    Latest,
    /// The device's own part, undecoded.
    Configure(Vec<u8>),
}

/// A client's packet, or why it is not one.
pub fn decode_request(packet: &[u8]) -> Result<Request, String> {
    if packet.len() < REQUEST_BYTES {
        return Err(format!("a request of {} bytes", packet.len()));
    }
    let (head, body) = packet.split_at(REQUEST_BYTES);
    let version = u16::from_le_bytes([head[0], head[1]]);
    if version != VERSION {
        return Err(format!("version {version}; this program speaks {VERSION}"));
    }
    let kind = u16::from_le_bytes([head[2], head[3]]);
    if kind == CONFIGURE {
        return Ok(Request::Configure(body.to_vec()));
    }
    if !body.is_empty() {
        return Err(format!("{} bytes too many for request {kind}", body.len()));
    }
    let mut seq = [0u8; 8];
    seq.copy_from_slice(&head[8..16]);
    match kind {
        SUBSCRIBE => Ok(Request::Subscribe {
            max_age_ms: u32::from_le_bytes([head[4], head[5], head[6], head[7]]),
        }),
        ACK => Ok(Request::Ack {
            next_seq: u64::from_le_bytes(seq),
        }),
        LATEST => Ok(Request::Latest),
        kind => Err(format!("unknown request {kind}")),
    }
}

/// A request's bytes (the daemon's side of it, for tests here).
pub fn encode_request(request: &Request) -> Vec<u8> {
    let (kind, arg, seq, body): (u16, u32, u64, &[u8]) = match request {
        Request::Subscribe { max_age_ms } => (SUBSCRIBE, *max_age_ms, 0, &[]),
        Request::Ack { next_seq } => (ACK, 0, *next_seq, &[]),
        Request::Latest => (LATEST, 0, 0, &[]),
        Request::Configure(body) => (CONFIGURE, 0, 0, body),
    };
    let mut out = Vec::with_capacity(REQUEST_BYTES + body.len());
    out.extend_from_slice(&VERSION.to_le_bytes());
    out.extend_from_slice(&kind.to_le_bytes());
    out.extend_from_slice(&arg.to_le_bytes());
    out.extend_from_slice(&seq.to_le_bytes());
    out.extend_from_slice(body);
    out
}
