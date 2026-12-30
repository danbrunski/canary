//! TI's ADS8688A: 16 bits, 8 inputs, read in bursts of one SPI message.
//!
//! The protocol, with its datasheet references, is written out in
//! `src/collection/ads8688a.py`. `tests/fixtures/acq_wire/ads8688a_v1.txt` is
//! that driver's conversation with a chip, and this one is held to it. In short:
//! a frame returns the conversion the *previous* frame selected, and a chip that
//! resets goes back to its widest range without saying so.

use std::fmt;
use std::io;

use crate::spi::{Bus, Frame, MAX_FRAMES};

pub const INPUTS: usize = 8;
const NO_OP: u16 = 0x0000;
const RESET: u16 = 0x8500;
const POWER_DOWN: u8 = 0x02;
const FEATURE_SELECT: u8 = 0x03;
const RANGE_CODES: [u8; 9] = [0x0, 0x1, 0x2, 0x3, 0x5, 0x6, 0x7, 0xB, 0xF];
/// Every register written here is zero after a reset.
const RESET_VALUE: u8 = 0;

const fn command(word: u16) -> Frame {
    let [high, low] = word.to_be_bytes();
    Frame::four([high, low, 0, 0])
}

/// Convert `input` from the next frame on.
const fn select(input: u8) -> Frame {
    command(0xC000 | (input as u16) << 10)
}

const fn write(register: u8, value: u8) -> Frame {
    Frame::three(register << 1 | 1, value, 0)
}

const fn read(register: u8) -> Frame {
    Frame::three(register << 1, 0, 0)
}

#[derive(Debug)]
pub enum Fault {
    Bus(io::Error),
    /// A register does not hold what was written to it: no chip there, or one
    /// that has reset since.
    Register {
        register: u8,
        holds: u8,
        written: u8,
    },
}

impl fmt::Display for Fault {
    fn fmt(&self, out: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Fault::Bus(error) => write!(out, "{error}"),
            Fault::Register {
                register,
                holds,
                written,
            } => write!(
                out,
                "register {register:#04x} holds {holds:#04x}, not the {written:#04x} written to it"
            ),
        }
    }
}

impl From<io::Error> for Fault {
    fn from(error: io::Error) -> Self {
        Fault::Bus(error)
    }
}

fn holds(register: (u8, u8), answer: &[u8; 4]) -> Result<(), Fault> {
    let (register, written) = register;
    match answer[2] {
        value if value == written => Ok(()),
        holds => Err(Fault::Register {
            register,
            holds,
            written,
        }),
    }
}

pub struct Ads8688a<B> {
    bus: B,
    inputs: Vec<u8>,
    /// Each register written, and its value.
    registers: Vec<(u8, u8)>,
    /// One whose value a reset would change, read at the end of every burst:
    /// it catches a reset in the very burst that it spoils.
    sentinel: Option<(u8, u8)>,
    configuring: Vec<Frame>,
    verifying: Vec<Frame>,
    burst: Vec<Frame>,
}

impl<B: Bus> Ads8688a<B> {
    /// `inputs` in ascending order, all on one `range`. Any other input is
    /// powered down and cannot be read.
    pub fn new(bus: B, inputs: &[u8], range: u8) -> Result<Self, String> {
        let ascending = inputs.windows(2).all(|pair| pair[0] < pair[1]);
        if inputs.is_empty() || !ascending || inputs.iter().any(|&n| usize::from(n) >= INPUTS) {
            return Err(format!("inputs {inputs:?}: need some of 0..8, ascending"));
        }
        if !RANGE_CODES.contains(&range) {
            return Err(format!("no input range has the code {range:#x}"));
        }
        let mut registers: Vec<(u8, u8)> = inputs.iter().map(|&n| (0x05 + n, range)).collect();
        let unused = (0..INPUTS as u8).filter(|n| !inputs.contains(n));
        registers.push((POWER_DOWN, unused.fold(0, |mask, n| mask | 1 << n)));
        registers.push((FEATURE_SELECT, 0));
        let sentinel = registers
            .iter()
            .copied()
            .find(|&(_, value)| value != RESET_VALUE);

        let verifying: Vec<Frame> = registers.iter().map(|&(r, _)| read(r)).collect();
        let mut configuring = vec![command(RESET)];
        configuring.extend(registers.iter().map(|&(r, value)| write(r, value)));
        configuring.extend(&verifying);
        let mut burst: Vec<Frame> = inputs.iter().map(|&n| select(n)).collect();
        burst.push(command(NO_OP));
        burst.extend(sentinel.map(|(register, _)| read(register)));
        debug_assert!(configuring.len() <= MAX_FRAMES);
        Ok(Ads8688a {
            bus,
            inputs: inputs.to_vec(),
            registers,
            sentinel,
            configuring,
            verifying,
            burst,
        })
    }

    /// Reset the chip, write every register and read them all back.
    pub fn configure(&mut self) -> Result<(), Fault> {
        let mut answers = [[0u8; 4]; MAX_FRAMES];
        self.bus.transfer(&self.configuring, &mut answers)?;
        let (echoes, readbacks) = answers[1..].split_at(self.registers.len());
        for (index, &register) in self.registers.iter().enumerate() {
            holds(register, &echoes[index])?;
            holds(register, &readbacks[index])?;
        }
        Ok(())
    }

    /// Read every register back.
    pub fn verify(&mut self) -> Result<(), Fault> {
        let mut answers = [[0u8; 4]; MAX_FRAMES];
        self.bus.transfer(&self.verifying, &mut answers)?;
        for (&register, answer) in self.registers.iter().zip(&answers) {
            holds(register, answer)?;
        }
        Ok(())
    }

    /// Convert each input once. An input that is not configured reads zero.
    /// Nothing is returned from a burst whose chip has reset. Allocates nothing.
    pub fn read(&mut self) -> Result<[u16; INPUTS], Fault> {
        let mut answers = [[0u8; 4]; MAX_FRAMES];
        self.bus.transfer(&self.burst, &mut answers)?;
        if let Some(sentinel) = self.sentinel {
            holds(sentinel, &answers[self.burst.len() - 1])?;
        }
        let mut codes = [0; INPUTS];
        for (&input, answer) in self.inputs.iter().zip(&answers[1..]) {
            codes[usize::from(input)] = u16::from_be_bytes([answer[2], answer[3]]);
        }
        Ok(codes)
    }
}
