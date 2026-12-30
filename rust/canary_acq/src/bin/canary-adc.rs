//! `canary-adc`: read the CANary-HAT's ADC on time and keep the last few
//! minutes for the daemon (H10.7).

use std::path::PathBuf;
use std::process::ExitCode;
use std::time::Duration;

use canary_acq::adc::{Adc, Setup, Timing};
use canary_acq::server::{Server, Shared};
use canary_acq::spi::Spidev;
use canary_acq::sys;

const USAGE: &str = "usage: canary-adc [--socket /run/canary/adc.sock] [--priority 40] [--cpu N]
                  [--bursts 150000] [--flush-ms 20]

Reads the CANary-HAT rev 2.1's ADS8688A as the CANary daemon configures it, and
serves the readings to that daemon.
  --priority  real-time priority of the reading thread, below the CAN driver's
              50; 0 leaves it an ordinary thread
  --cpu       keep the reading thread on this processor
  --bursts    how many to keep: 150000 is five minutes at 500 a second, 9 MB
  --flush-ms  the longest a burst waits before it is sent, so they go in batches";

struct Options {
    socket: PathBuf,
    timing: Timing,
    bursts: usize,
    flush: Duration,
}

fn options() -> Result<Options, String> {
    let mut options = Options {
        socket: "/run/canary/adc.sock".into(),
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
    let open = |setup: &Setup| Spidev::open(&setup.device, setup.speed_hz);
    let mut adc = Adc::new(&shared, options.timing, open);
    if let Err(error) = server.run(&mut adc, options.flush, stop) {
        eprintln!("stopped: {error}");
        return ExitCode::FAILURE;
    }
    ExitCode::SUCCESS
}
