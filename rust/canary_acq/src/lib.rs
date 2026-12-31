//! Acquisition outside the Python daemon (H10).
//!
//! The daemon can stop for a moment (a garbage collection, a heavy import, a
//! restart), and whatever it was reading is then lost or late. Each program
//! here reads one device in a process of its own, keeps what it read in memory
//! and hands it to the daemon over a Unix socket at the daemon's pace.
//!
//! `canary-can-rx` receives the vehicle's CAN bus. It never transmits.
//! `canary-adc` reads the CANary-HAT's ADC: the TMAP and the other sensors. It
//! also holds the measurement feed ([`feed`]), which sends what it reads on the
//! vehicle's bus for as long as the daemon keeps allowing it.

pub mod adc;
pub mod ads8688a;
pub mod can;
pub mod can_send;
pub mod feed;
pub mod feed_values;
pub mod history;
pub mod receive;
pub mod server;
pub mod spi;
pub mod sys;
pub mod wire;
