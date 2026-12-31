//! What the measurement feed says: ADC codes in, eight bytes out.
//!
//! The daemon sends the frame's layout and the calibration as text
//! ([`Setup::decode`]). They are `measurement_feed.yaml`, the board map and the
//! sensor's file, so no number of a vehicle or a sensor is written here.
//! `tests/fixtures/acq_wire/feed_frames_v1.txt` holds this arithmetic to the daemon's.

use std::collections::HashMap;
use std::fmt::Display;
use std::str::FromStr;

use crate::adc::Burst;
use crate::can_send::Frame;

/// Bumped on any change to the text below.
pub const VERSION: u32 = 1;

/// What kind of values a frame holds. Its code on the bus is the layout's.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum Status {
    /// Both values are readings of the sensor, no older than the limit.
    Measured = 1,
    /// Readings, but the newest there are is older than that.
    Stale = 2,
    /// At least one value could not be read, and holds the no-reading code.
    SensorFault = 3,
    /// Made up, for a bench without the sensor.
    Synthetic = 4,
}

/// Two bytes, big-endian: `value = raw * scale + offset`.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Field {
    pub byte: usize,
    pub scale: f64,
    pub offset: f64,
}

impl Field {
    /// `None` when the field cannot hold `value`.
    fn raw(&self, value: f64, no_reading: u16) -> Option<u16> {
        let raw = ((value - self.offset) / self.scale).round();
        let fits = (0.0..=f64::from(u16::MAX)).contains(&raw) && raw != f64::from(no_reading);
        fits.then_some(raw as u16)
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct Layout {
    pub id: u16,
    pub len: u8,
    pub ratio: Field,
    pub temp: Field,
    pub status_byte: usize,
    pub counter_byte: usize,
    pub checksum_byte: usize,
    pub no_reading: u16,
    /// On the bus, for measured, stale, sensor fault and synthetic.
    pub codes: [u8; 4],
}

impl Layout {
    /// Every byte used once, inside the frame, so [`Self::frame`] cannot fail.
    fn check(&self) -> Result<(), String> {
        if self.id > 0x7FF || !(1..=8).contains(&self.len) {
            return Err(format!("id {:#x}, {} bytes", self.id, self.len));
        }
        let mut bytes = [
            self.ratio.byte,
            self.ratio.byte.saturating_add(1),
            self.temp.byte,
            self.temp.byte.saturating_add(1),
            self.status_byte,
            self.counter_byte,
            self.checksum_byte,
        ];
        bytes.sort_unstable();
        let twice = bytes.windows(2).any(|pair| pair[0] == pair[1]);
        if twice || bytes[6] >= usize::from(self.len) {
            return Err(format!(
                "bytes {bytes:?} of a frame of {} bytes: each needs its own",
                self.len
            ));
        }
        let mut codes = self.codes;
        codes.sort_unstable();
        if codes.windows(2).any(|pair| pair[0] == pair[1]) {
            return Err(format!("status codes {:?} are not distinct", self.codes));
        }
        for field in [self.ratio, self.temp] {
            if !(field.scale > 0.0 && field.scale.is_finite() && field.offset.is_finite()) {
                return Err(format!("{field:?}"));
            }
        }
        Ok(())
    }

    /// `reading` as it goes on the bus, numbered `counter`.
    pub fn frame(&self, reading: &Reading, counter: u8) -> Frame {
        let mut data = [0u8; 8];
        let mut status = reading.status;
        for (field, value) in [(self.ratio, reading.ratio), (self.temp, reading.temp)] {
            let raw = value.and_then(|value| field.raw(value, self.no_reading));
            if raw.is_none() && status != Status::Synthetic {
                status = Status::SensorFault;
            }
            let bytes = raw.unwrap_or(self.no_reading).to_be_bytes();
            data[field.byte..field.byte + 2].copy_from_slice(&bytes);
        }
        data[self.status_byte] = self.codes[status as usize - 1];
        data[self.counter_byte] = counter;
        data[self.checksum_byte] = self.checksum(&data);
        Frame {
            id: self.id,
            len: self.len,
            data,
        }
    }

    /// CRC-8 SAE J1850 over the id (two bytes, big-endian) and every other byte
    /// of the frame, in order. With the id in it, no other frame passes for this
    /// one.
    fn checksum(&self, data: &[u8; 8]) -> u8 {
        let others = (0..usize::from(self.len)).filter(|&at| at != self.checksum_byte);
        crc8(
            self.id
                .to_be_bytes()
                .into_iter()
                .chain(others.map(|at| data[at])),
        )
    }
}

fn crc8(bytes: impl Iterator<Item = u8>) -> u8 {
    let mut crc = 0xFFu8;
    for byte in bytes {
        crc ^= byte;
        for _ in 0..8 {
            crc = if crc & 0x80 != 0 {
                crc << 1 ^ 0x1D
            } else {
                crc << 1
            };
        }
    }
    !crc
}

/// The board node's volts for a code.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Volts {
    pub input: usize,
    pub gain: f64,
    pub offset: f64,
}

impl Volts {
    /// `None` at full scale: the input clipped.
    fn of(&self, burst: &Burst) -> Option<f64> {
        let code = burst.codes[self.input];
        (code != u16::MAX).then(|| f64::from(code) * self.gain + self.offset)
    }
}

/// `HatAdcBoard` and `ChargeAirSensor`, reduced to what one reading needs.
#[derive(Clone, Debug, PartialEq)]
pub struct Calibration {
    /// The range code that the gains are for.
    pub range: u8,
    pub pressure: Volts,
    pub temp: Volts,
    pub supply: Volts,
    pub supply_min: f64,
    /// Outside these the pressure sensor's output is a fault.
    pub ratio_min: f64,
    pub ratio_max: f64,
    pub kpa_per_ratio: f64,
    pub kpa_offset: f64,
    pub pull_up_ohms: f64,
    pub adc_path_ohms: f64,
    pub bias_volts: f64,
    pub open_above_ohms: f64,
    /// `(ln ohm, degC)`, ascending in ohms. No reading outside it.
    pub table: Vec<(f64, f64)>,
}

impl Calibration {
    /// Absolute kPa and degC, each `None` where it cannot be read.
    fn read(&self, burst: &Burst) -> (Option<f64>, Option<f64>) {
        let wanted = [self.pressure.input, self.temp.input, self.supply.input];
        let there = wanted.iter().all(|&input| burst.inputs >> input & 1 == 1);
        if !there || burst.range != self.range {
            return (None, None); // read under another configuration
        }
        let Some(supply) = self.supply.of(burst).filter(|&v| v >= self.supply_min) else {
            return (None, None);
        };
        let kpa = self.pressure.of(burst).and_then(|volts| {
            let ratio = volts / supply;
            (self.ratio_min..=self.ratio_max)
                .contains(&ratio)
                .then_some(ratio * self.kpa_per_ratio + self.kpa_offset)
        });
        let degc = self
            .temp
            .of(burst)
            .and_then(|volts| self.degc(self.ohms(volts, supply)?));
        (kpa, degc)
    }

    /// `HatAdcBoard.resistance`.
    fn ohms(&self, node: f64, supply: f64) -> Option<f64> {
        let to_adc = (node - self.bias_volts) / self.adc_path_ohms;
        let to_sensor = (supply - node) / self.pull_up_ohms - to_adc;
        let ohms = (to_sensor > 0.0).then(|| node / to_sensor)?;
        (ohms > 0.0 && ohms <= self.open_above_ohms).then_some(ohms)
    }

    /// `charge_temp_c`: linear in ln(ohm) between rows.
    fn degc(&self, ohms: f64) -> Option<f64> {
        let at = ohms.ln();
        self.table.windows(2).find_map(|pair| {
            let ((x0, y0), (x1, y1)) = (pair[0], pair[1]);
            (x0..=x1)
                .contains(&at)
                .then(|| y0 + (at - x0) / (x1 - x0) * (y1 - y0))
        })
    }
}

#[derive(Clone, Debug, PartialEq)]
pub enum Source {
    Adc(Box<Calibration>),
    Synthetic,
}

/// The barometer, and when it was read on the monotonic clock.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Baro {
    pub kpa: f64,
    pub at_ns: i64,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Reading {
    pub status: Status,
    pub ratio: Option<f64>,
    pub temp: Option<f64>,
    /// When it was read, on the monotonic clock.
    pub read_at_ns: Option<i64>,
}

#[derive(Clone, Debug, PartialEq)]
pub struct Setup {
    pub interface: String,
    pub layout: Layout,
    pub period_ns: i64,
    pub source: Source,
    /// An ADC reading older than this is stale.
    pub stale_after_ns: i64,
    /// And so is a pressure ratio over a barometer reading older than this.
    pub baro_stale_after_ns: i64,
}

/// How often the ADC is read, for the age of a made-up reading.
const SYNTHETIC_READING_NS: i64 = 2_000_000;

impl Setup {
    /// What is known at `now`. The status follows from where the values came
    /// from and how old they are; nothing else sets it.
    pub fn reading(&self, burst: Option<Burst>, baro: Option<Baro>, now: i64) -> Reading {
        let calibration = match &self.source {
            Source::Adc(calibration) => calibration,
            Source::Synthetic => return synthetic(now),
        };
        let Some(burst) = burst else {
            return Reading {
                status: Status::SensorFault,
                ratio: None,
                temp: None,
                read_at_ns: None,
            };
        };
        let read_at = burst.stamp_ns - burst.offset_ns;
        let (kpa, temp) = calibration.read(&burst);
        let ratio = kpa
            .zip(baro)
            .and_then(|(kpa, baro)| (baro.kpa > 0.0).then(|| kpa / baro.kpa));
        let old = now - read_at > self.stale_after_ns
            || baro.is_some_and(|baro| now - baro.at_ns > self.baro_stale_after_ns);
        Reading {
            status: match (ratio, temp) {
                (Some(_), Some(_)) if old => Status::Stale,
                (Some(_), Some(_)) => Status::Measured,
                _ => Status::SensorFault,
            },
            ratio,
            temp,
            read_at_ns: Some(read_at),
        }
    }

    /// The daemon's text: a key and its value per line, every key once.
    pub fn decode(text: &str) -> Result<Self, String> {
        let mut keys = Keys::new(text)?;
        let version: u32 = keys.take("version")?;
        if version != VERSION {
            return Err(format!(
                "setup version {version}; this program speaks {VERSION}: rebuild it \
                 (scripts/update_canary.sh)"
            ));
        }
        let layout = Layout {
            id: keys.take("id")?,
            len: keys.take("length")?,
            ratio: keys.field("ratio")?,
            temp: keys.field("temp")?,
            status_byte: keys.take("status_byte")?,
            counter_byte: keys.take("counter_byte")?,
            checksum_byte: keys.take("checksum_byte")?,
            no_reading: keys.take("no_reading")?,
            codes: [
                keys.take("code_measured")?,
                keys.take("code_stale")?,
                keys.take("code_sensor_fault")?,
                keys.take("code_synthetic")?,
            ],
        };
        layout.check()?;
        let source: String = keys.take("source")?;
        let setup = Setup {
            interface: keys.take("interface")?,
            layout,
            period_ns: keys.microseconds("period_us")?,
            stale_after_ns: keys.microseconds("stale_after_us")?,
            baro_stale_after_ns: keys.microseconds("baro_stale_after_us")?,
            source: match source.as_str() {
                "synthetic" => Source::Synthetic,
                "adc" => Source::Adc(Box::new(keys.calibration()?)),
                other => return Err(format!("source {other:?}")),
            },
        };
        if !(1_000_000..=1_000_000_000).contains(&setup.period_ns) {
            return Err(format!("a frame every {} ns", setup.period_ns));
        }
        keys.finish()?;
        Ok(setup)
    }
}

/// Values that sweep the sensors' range, dated as an ADC on time would date
/// them.
fn synthetic(now: i64) -> Reading {
    let sweep = |seconds: i64, low: f64, high: f64| {
        let period = seconds * 1_000_000_000;
        let at = now.rem_euclid(period) as f64 / period as f64;
        low + (high - low) * (1.0 - (2.0 * at - 1.0).abs())
    };
    Reading {
        status: Status::Synthetic,
        ratio: Some(sweep(4, 0.4, 1.5)),
        temp: Some(sweep(30, 10.0, 75.0)),
        read_at_ns: Some(now - now.rem_euclid(SYNTHETIC_READING_NS)),
    }
}

struct Keys(HashMap<String, String>);

impl Keys {
    fn new(text: &str) -> Result<Self, String> {
        let mut keys = HashMap::new();
        for line in text.lines() {
            let (key, value) = line
                .split_once(' ')
                .ok_or_else(|| format!("{line:?} has no value"))?;
            if keys.insert(key.to_owned(), value.to_owned()).is_some() {
                return Err(format!("{key} twice"));
            }
        }
        Ok(Keys(keys))
    }

    fn text(&mut self, key: &str) -> Result<String, String> {
        self.0.remove(key).ok_or_else(|| format!("no {key}"))
    }

    fn take<T: FromStr>(&mut self, key: &str) -> Result<T, String>
    where
        T::Err: Display,
    {
        let text = self.text(key)?;
        text.parse()
            .map_err(|error| format!("{key} {text:?}: {error}"))
    }

    fn microseconds(&mut self, key: &str) -> Result<i64, String> {
        self.take::<u32>(key).map(|us| i64::from(us) * 1000)
    }

    fn field(&mut self, name: &str) -> Result<Field, String> {
        Ok(Field {
            byte: self.take(&format!("{name}_byte"))?,
            scale: self.take(&format!("{name}_scale"))?,
            offset: self.take(&format!("{name}_offset"))?,
        })
    }

    fn volts(&mut self, name: &str) -> Result<Volts, String> {
        let input = self.take(&format!("{name}_input"))?;
        if input >= crate::ads8688a::INPUTS {
            return Err(format!("{name}_input {input}"));
        }
        Ok(Volts {
            input,
            gain: self.take(&format!("{name}_gain"))?,
            offset: self.take(&format!("{name}_offset_volts"))?,
        })
    }

    fn calibration(&mut self) -> Result<Calibration, String> {
        let mut table = Vec::new();
        for row in self.text("table_ohm_degc")?.split(',') {
            let (ohm, degc) = row.split_once(':').ok_or_else(|| format!("row {row:?}"))?;
            let number = |text: &str| text.parse::<f64>().map_err(|_| format!("row {row:?}"));
            table.push((number(ohm)?.ln(), number(degc)?));
        }
        if table.len() < 2 || !table.windows(2).all(|pair| pair[0].0 < pair[1].0) {
            return Err("table_ohm_degc needs two rows or more, ascending in ohms".into());
        }
        Ok(Calibration {
            range: self.take("range")?,
            pressure: self.volts("pressure")?,
            temp: self.volts("temp_port")?,
            supply: self.volts("supply")?,
            supply_min: self.take("supply_min_volts")?,
            ratio_min: self.take("sensor_ratio_min")?,
            ratio_max: self.take("sensor_ratio_max")?,
            kpa_per_ratio: self.take("kpa_per_ratio")?,
            kpa_offset: self.take("kpa_offset")?,
            pull_up_ohms: self.take("pull_up_ohms")?,
            adc_path_ohms: self.take("adc_path_ohms")?,
            bias_volts: self.take("bias_volts")?,
            open_above_ohms: self.take("open_above_ohms")?,
            table,
        })
    }

    fn finish(self) -> Result<(), String> {
        match self.0.keys().min() {
            None => Ok(()),
            Some(key) => Err(format!("unknown key {key}")),
        }
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    const FRAME: &str = "version 1\ninterface can0\nid 1791\nlength 7\nperiod_us 10000\n\
        ratio_byte 0\nratio_scale 0.0001220703125\nratio_offset 0.0\n\
        temp_byte 2\ntemp_scale 0.0078125\ntemp_offset -64.0\n\
        status_byte 4\ncounter_byte 5\nchecksum_byte 6\nno_reading 65535\n\
        code_measured 1\ncode_stale 2\ncode_sensor_fault 3\ncode_synthetic 4\n\
        stale_after_us 20000\nbaro_stale_after_us 120000000\n";
    /// Volts are the codes' own, so a test can say them.
    const ADC: &str = "source adc\nrange 6\n\
        pressure_input 1\npressure_gain 0.000078125\npressure_offset_volts 0.0\n\
        temp_port_input 2\ntemp_port_gain 0.000078125\ntemp_port_offset_volts 0.0\n\
        supply_input 3\nsupply_gain 0.000078125\nsupply_offset_volts 0.0\n\
        supply_min_volts 4.5\nsensor_ratio_min 0.05\nsensor_ratio_max 0.96\n\
        kpa_per_ratio 341.175\nkpa_offset -17.294\npull_up_ohms 4990\n\
        adc_path_ohms 1001000\nbias_volts 2.5\nopen_above_ohms 500000\n\
        table_ohm_degc 323:80,2500:20,9397:-10";

    pub fn synthetic_setup() -> Setup {
        Setup::decode(&format!("{FRAME}source synthetic")).unwrap()
    }

    pub fn adc_setup() -> Setup {
        Setup::decode(&format!("{FRAME}{ADC}")).unwrap()
    }

    const NOW: i64 = 900_000_000_000;
    const MS: i64 = 1_000_000;

    /// 1.5 V, 0.7 V and a 5 V supply, `age` old.
    fn burst(age: i64) -> Option<Burst> {
        Some(Burst {
            stamp_ns: NOW - age,
            codes: [0, 19_200, 8_960, 64_000, 0, 0, 0, 0],
            inputs: 0b1110,
            range: 6,
            ..Burst::default()
        })
    }

    fn baro(age: i64) -> Option<Baro> {
        Some(Baro {
            kpa: 80.0,
            at_ns: NOW - age,
        })
    }

    #[test]
    fn the_checksum_is_crc_8_sae_j1850() {
        assert_eq!(crc8(b"123456789".iter().copied()), 0x4B);
    }

    #[test]
    fn an_old_reading_or_barometer_is_stale_and_keeps_its_value() {
        let setup = adc_setup();
        let fresh = setup.reading(burst(20 * MS), baro(0), NOW);
        assert_eq!(fresh.status, Status::Measured);
        assert!((fresh.ratio.unwrap() - (0.3 * 341.175 - 17.294) / 80.0).abs() < 1e-9);
        for (burst, baro) in [(burst(21 * MS), baro(0)), (burst(0), baro(121_000 * MS))] {
            let old = setup.reading(burst, baro, NOW);
            assert_eq!((old.status, old.ratio), (Status::Stale, fresh.ratio));
            assert_eq!(setup.layout.frame(&old, 0).data[4], 2);
        }
    }

    #[test]
    fn what_cannot_be_read_is_a_fault_and_no_number() {
        let setup = adc_setup();
        let with = |change: &dyn Fn(&mut Burst)| {
            let mut burst = burst(0).unwrap();
            change(&mut burst);
            setup.reading(Some(burst), baro(0), NOW)
        };
        for (what, reading, ratio, temp) in [
            (
                "no ADC reading",
                setup.reading(None, baro(0), NOW),
                false,
                false,
            ),
            (
                "no barometer",
                setup.reading(burst(0), None, NOW),
                false,
                true,
            ),
            ("supply off", with(&|b| b.codes[3] = 50_000), false, false),
            (
                "supply clipped",
                with(&|b| b.codes[3] = 65_535),
                false,
                false,
            ),
            ("pressure shorted", with(&|b| b.codes[1] = 100), false, true),
            (
                "pressure clipped",
                with(&|b| b.codes[1] = 65_535),
                false,
                true,
            ),
            ("NTC open", with(&|b| b.codes[2] = 63_990), true, false),
            ("NTC shorted", with(&|b| b.codes[2] = 0), true, false),
            ("another range", with(&|b| b.range = 5), false, false),
            ("not read", with(&|b| b.inputs = 0b0110), false, false),
        ] {
            assert_eq!(reading.status, Status::SensorFault, "{what}");
            let there = (reading.ratio.is_some(), reading.temp.is_some());
            assert_eq!(there, (ratio, temp), "{what}");
            let data = setup.layout.frame(&reading, 0).data;
            assert_eq!(data[4], 3, "{what}");
            assert_eq!(data[..2] == [0xFF, 0xFF], !ratio, "{what}");
            assert_eq!(data[2..4] == [0xFF, 0xFF], !temp, "{what}");
        }
    }

    #[test]
    fn a_value_the_field_cannot_hold_is_a_fault() {
        let layout = adc_setup().layout;
        for ratio in [-0.1, 8.0, f64::NAN, f64::INFINITY] {
            let reading = Reading {
                status: Status::Measured,
                ratio: Some(ratio),
                temp: Some(20.0),
                read_at_ns: Some(0),
            };
            let data = layout.frame(&reading, 0).data;
            assert_eq!((data[0], data[1], data[4]), (0xFF, 0xFF, 3), "{ratio}");
        }
    }

    /// The one value that would be sent as the no-reading code is a fault, not a
    /// reading that a listener takes for none with status measured.
    #[test]
    fn a_value_that_would_read_as_no_reading_is_a_fault() {
        let layout = adc_setup().layout;
        let frame = |raw: f64| {
            let reading = Reading {
                status: Status::Measured,
                ratio: Some(1.0),
                temp: Some(raw * layout.temp.scale + layout.temp.offset),
                read_at_ns: Some(0),
            };
            let data = layout.frame(&reading, 0).data;
            (u16::from_be_bytes([data[2], data[3]]), data[4])
        };
        assert_eq!(layout.no_reading, 65_535);
        assert_eq!(frame(65_534.0), (65_534, 1));
        assert_eq!(frame(65_535.0), (65_535, 3));
    }

    #[test]
    fn made_up_values_always_say_so() {
        let setup = synthetic_setup();
        for ms in 0..40_000 {
            // Even with a real ADC's reading lying there.
            let reading = setup.reading(burst(0), baro(0), NOW + ms * MS);
            assert_eq!(setup.layout.frame(&reading, 0).data[4], 4);
        }
    }

    #[test]
    fn a_setup_with_something_missing_unknown_or_overlapping_is_refused() {
        let good = format!("{FRAME}source synthetic");
        for (from, to, why) in [
            ("version 1", "version 2", "rebuild"),
            ("id 1791\n", "", "no id"),
            ("id 1791", "id 4096", "0x1000"),
            ("length 7", "length 6", "needs its own"),
            ("temp_byte 2", "temp_byte 1", "needs its own"),
            ("code_stale 2", "code_stale 4", "not distinct"),
            ("ratio_scale 0.0001220703125", "ratio_scale 0", "scale: 0"),
            ("period_us 10000", "period_us 10", "every 10000 ns"),
            ("source synthetic", "source guess", "guess"),
            (
                "source synthetic",
                "source synthetic\nextra 1",
                "unknown key extra",
            ),
            ("length 7", "length 7\nlength 7", "length twice"),
        ] {
            assert!(good.contains(from), "{from}");
            let error = Setup::decode(&good.replace(from, to)).unwrap_err();
            assert!(error.contains(why), "{error}");
        }
        let error = Setup::decode(&format!("{FRAME}source adc")).unwrap_err();
        assert!(error.starts_with("no "), "{error}");
    }
}
