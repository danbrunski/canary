//! `canary-can-rx`: receive the vehicle's CAN bus and keep the last few minutes
//! for the daemon (H10.6). It never transmits.

use std::path::PathBuf;
use std::process::ExitCode;
use std::thread;
use std::time::Duration;

use canary_acq::can::Receiver;
use canary_acq::server::{Fixed, Server, Shared};
use canary_acq::{receive, sys};

const USAGE: &str = "usage: canary-can-rx [--interface can0] [--socket /run/canary/can-rx.sock]
                     [--frames 524288] [--flush-ms 20]

Receives a SocketCAN interface and serves its frames to the CANary daemon.
  --frames    how many to keep: 524288 is five minutes at 1,750 a second, 17 MB
  --flush-ms  the longest a frame waits before it is sent, so they go in batches";

struct Options {
    interface: String,
    socket: PathBuf,
    frames: usize,
    flush: Duration,
}

fn options() -> Result<Options, String> {
    let mut options = Options {
        interface: "can0".into(),
        socket: "/run/canary/can-rx.sock".into(),
        frames: 524_288,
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
            "--interface" => options.interface = value,
            "--socket" => options.socket = value.into(),
            "--frames" => options.frames = number(1_000, 50_000_000)? as usize,
            "--flush-ms" => options.flush = Duration::from_millis(number(1, 1_000)?),
            _ => return Err(format!("unknown option {name}")),
        }
    }
    Ok(options)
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
    let shared = Shared::new(options.frames);
    let mut server = match Server::bind(&options.socket, &shared) {
        Ok(server) => server,
        Err(error) => {
            eprintln!("cannot serve {}: {error}", options.socket.display());
            return ExitCode::FAILURE;
        }
    };
    eprintln!(
        "receiving {} for {}, keeping {} frames",
        options.interface,
        options.socket.display(),
        options.frames
    );
    let served = thread::scope(|scope| {
        scope.spawn(|| receive::run(|| Receiver::open(&options.interface), &shared, stop));
        let served = server.run(&mut Fixed, options.flush, stop);
        // An error ends the program, so it must end the other thread as well.
        stop.store(true, std::sync::atomic::Ordering::Relaxed);
        served
    });
    if let Err(error) = served {
        eprintln!("stopped: {error}");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}
