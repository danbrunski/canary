//! `canary-adc`: read the CANary-HAT's ADC on time and keep the last few
//! minutes for the daemon (H10.7). While the daemon allows it, also send
//! pressure ratio and charge temperature on the vehicle's bus (H10.12).

use std::io;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::atomic::AtomicBool;
use std::sync::mpsc::{sync_channel, SyncSender};
use std::sync::Arc;
use std::thread;
use std::time::Duration;

use canary_acq::adc::{Adc, Newest, Setup, Timing};
use canary_acq::can_send::CanSender;
use canary_acq::feed::{Feed, Sent, SentFrames, STACK_BYTES};
use canary_acq::feed_values;
use canary_acq::server::{Server, Shared};
use canary_acq::spi::Spidev;
use canary_acq::sys;

const USAGE: &str = "usage: canary-adc [--socket /run/canary/adc.sock] [--priority 40] [--cpu N]
                  [--bursts 150000] [--flush-ms 20]
                  [--feed-socket /run/canary/feed.sock]
                  [--sent-socket /run/canary/feed-sent.sock]

Reads the CANary-HAT rev 2.1's ADS8688A as the CANary daemon configures it, and
serves the readings to that daemon.
  --priority  real-time priority of the reading thread, below the CAN driver's
              50; 0 leaves it an ordinary thread. The measurement feed's too
  --cpu       keep those threads on this processor
  --bursts    how many to keep: 150000 is five minutes at 500 a second, 9 MB
  --flush-ms  the longest a burst waits before it is sent, so they go in batches
  --feed-socket  where the daemon arms the measurement feed: pressure ratio and
              charge temperature on the vehicle's CAN bus. Nothing is sent on
              the bus until it does, or once it stops renewing its permission
  --sent-socket  where the frames that were sent can be fetched, with their
              ages (tools/feed_age.py)";

/// Eleven minutes of the feed.
const SENT_FRAMES: usize = 65_536;

struct Options {
    socket: PathBuf,
    feed_socket: PathBuf,
    sent_socket: PathBuf,
    timing: Timing,
    bursts: usize,
    flush: Duration,
}

fn options() -> Result<Options, String> {
    let mut options = Options {
        socket: "/run/canary/adc.sock".into(),
        feed_socket: "/run/canary/feed.sock".into(),
        sent_socket: "/run/canary/feed-sent.sock".into(),
        timing: Timing {
            priority: Some(40),
            processor: None,
        },
        bursts: 150_000,
        flush: Duration::from_millis(20),
    };
    let mut arguments = std::env::args().skip(1);
    while let Some(name) = arguments.next() {
        if matches!(name.as_str(), "-h" | "--help") {
            println!("{USAGE}");
            std::process::exit(0);
        }
        let value = arguments
            .next()
            .ok_or_else(|| format!("{name} needs a value"))?;
        let number = |low: u64, high: u64| match value.parse::<u64>() {
            Ok(number) if (low..=high).contains(&number) => Ok(number),
            _ => Err(format!("{name} {value}: not a number from {low} to {high}")),
        };
        match name.as_str() {
            "--socket" => options.socket = value.into(),
            "--feed-socket" => options.feed_socket = value.into(),
            "--sent-socket" => options.sent_socket = value.into(),
            // 50 is where the kernel runs interrupt threads, the CAN driver's
            // among them.
            "--priority" => {
                options.timing.priority = match number(0, 49)? {
                    0 => None,
                    priority => Some(priority as i32),
                }
            }
            "--cpu" => options.timing.processor = Some(number(0, 1023)? as usize),
            "--bursts" => options.bursts = number(1_000, 10_000_000)? as usize,
            "--flush-ms" => options.flush = Duration::from_millis(number(1, 1_000)?),
            _ => return Err(format!("unknown option {name}")),
        }
    }
    Ok(options)
}

/// The measurement feed's control socket. It opens the bus only when armed.
fn feed(
    options: &Options,
    newest: Arc<Newest>,
    sent: SyncSender<Sent>,
    stop: &AtomicBool,
) -> io::Result<()> {
    let open = |setup: &feed_values::Setup| CanSender::open(&setup.interface, setup.layout.id);
    Feed::bind(&options.feed_socket, newest, options.timing, sent, open)?.run(stop)
}

fn main() -> ExitCode {
    let options = match options() {
        Ok(options) => options,
        Err(why) => {
            eprintln!("{why}\n{USAGE}");
            return ExitCode::from(2);
        }
    };
    let stop = sys::stop_on_signals();
    if let Err(error) = sys::lock_memory() {
        eprintln!("memory is not locked, so a page fault can delay a reading: {error}");
    }
    let shared = Shared::new(options.bursts);
    let mut server = match Server::bind(&options.socket, &shared) {
        Ok(server) => server,
        Err(error) => {
            eprintln!("cannot serve {}: {error}", options.socket.display());
            return ExitCode::FAILURE;
        }
    };
    eprintln!(
        "serving {}, keeping {} bursts; waiting for the daemon's configuration",
        options.socket.display(),
        options.bursts
    );
    let newest = Arc::new(Newest::default());
    let open = |setup: &Setup| Spidev::open(&setup.device, setup.speed_hz);
    let mut adc = Adc::new(&shared, options.timing, open).leaving_newest_in(newest.clone());

    let (sent, from) = sync_channel(1024);
    let frames = Shared::new(SENT_FRAMES);
    let mut sent_frames = SentFrames { from, to: &frames };
    let ended = thread::scope(|threads| {
        // Neither of these may end the reading of the ADC: without them there
        // is no feed, and that is all.
        let thread = |name: &str| {
            thread::Builder::new()
                .name(name.into())
                .stack_size(STACK_BYTES)
        };
        let feeding = thread("feed").spawn_scoped(threads, || {
            if let Err(error) = feed(&options, newest, sent, stop) {
                eprintln!("no measurement feed: {error}");
            }
        });
        let reporting = thread("feed-sent").spawn_scoped(threads, || {
            let served = Server::bind(&options.sent_socket, &frames).and_then(|mut server| {
                server.run(&mut sent_frames, Duration::from_millis(100), stop)
            });
            if let Err(error) = served {
                eprintln!("the feed's frames cannot be fetched: {error}");
            }
        });
        for error in [feeding.err(), reporting.err()].into_iter().flatten() {
            eprintln!("no measurement feed: {error}");
        }
        let ended = server.run(&mut adc, options.flush, stop);
        // An error here has to end the others too, or this would wait for them.
        stop.store(true, std::sync::atomic::Ordering::Relaxed);
        ended
    });
    if let Err(error) = ended {
        eprintln!("stopped: {error}");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}
