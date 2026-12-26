/*
 * CANary-PWR supervisor: the I2C register map the Pi reads.
 *
 * The one copy of this contract. The firmware's struct pwr_regs is checked
 * against these offsets at compile time, and pwr_tool.py parses this file at
 * run time, so neither side can drift from it. Rules for editing it:
 *
 *   - every PWR_REG_* line's comment starts with the field's type:
 *     char4, u8, u16, s16, u32, or u16[PWR_LTC_COUNT];
 *   - fields are naturally aligned (a u16 at an even offset, a u32 at a
 *     multiple of 4), so the main loop's single stores never tear a field
 *     the I2C interrupt is copying;
 *   - everything is little-endian, and every value is raw: the scales live
 *     in pwr_tool.py next to the datasheet figure each comes from.
 *
 * Bus: the Pi's I2C1 (GPIO2/3) through the TCA9511A, the same pins the ST
 * system bootloader answers on at 0x56. A read returns a snapshot taken when
 * the read starts. Write the register pointer first, then read. Reads past
 * PWR_REG_SIZE return 0xFF.
 */
#ifndef PWR_REGS_H
#define PWR_REGS_H

#define PWR_I2C_ADDR           0x2E

#define PWR_REG_MAGIC          0x00 /* char4 "CPWR" */
#define PWR_REG_FW_MAJOR       0x04 /* u8 */
#define PWR_REG_FW_MINOR       0x05 /* u8 */
#define PWR_REG_BOARD_MAJOR    0x06 /* u8 board revision, 1 for rev 1.0 */
#define PWR_REG_BOARD_MINOR    0x07 /* u8 */
#define PWR_REG_BUILD_ID       0x08 /* u32 git short hash the image was built from, 0 if unknown */
#define PWR_REG_UPTIME_MS      0x0C /* u32 milliseconds since reset */
#define PWR_REG_OPTR           0x10 /* u32 FLASH_OPTR as loaded (RDP, nBOOT_SEL, ...) */
#define PWR_REG_RESET_FLAGS    0x14 /* u32 RCC_CSR at boot (reset cause), cleared after copying */
#define PWR_REG_INPUTS         0x18 /* u16 PWR_IN_* bits, pin levels now */
#define PWR_REG_BUTTON_PRESSES 0x1A /* u16 debounced presses since the trackers were cleared */
#define PWR_REG_DEVICES        0x1C /* u16 PWR_DEV_* bits: the device's last transfer succeeded */
#define PWR_REG_BUS_ERRORS     0x1E /* u16 failed private-bus transfers since boot, saturating */
#define PWR_REG_INA_BUS        0x20 /* u16 INA226 bus voltage, Pi 5 V, 1.25 mV/LSB */
#define PWR_REG_INA_SHUNT      0x22 /* s16 INA226 shunt voltage, 2.5 uV/LSB across R28 */
#define PWR_REG_INA_BUS_MIN    0x24 /* u16 lowest bus reading since the trackers were cleared */
#define PWR_REG_INA_BUS_MAX    0x26 /* u16 highest bus reading */
#define PWR_REG_INA_SHUNT_MAX  0x28 /* s16 highest shunt reading (peak Pi current) */
#define PWR_REG_INA_ID         0x2A /* u16 INA226 manufacturer ID, 0x5449 once it has answered */
#define PWR_REG_INA_SAMPLES    0x2C /* u32 bus readings behind the trackers */
#define PWR_REG_ADC_VIN        0x30 /* u16 PA0 VIN_SENSE, 12-bit, mean of PWR_ADC_MEAN conversions */
#define PWR_REG_ADC_PI3V3      0x32 /* u16 PA4 PI_3V3_SENSE, same */
#define PWR_REG_ADC_VREFINT    0x34 /* u16 internal reference, same; gives VDDA */
#define PWR_REG_VREFINT_CAL    0x36 /* u16 factory VREFINT reading at VDDA = 3.0 V */
#define PWR_REG_ADC_VIN_MIN    0x38 /* u16 lowest single VIN conversion since the trackers were cleared */
#define PWR_REG_ADC_VIN_MAX    0x3A /* u16 highest single VIN conversion */
#define PWR_REG_LOOP_HZ        0x3C /* u16 main-loop passes in the last second */
#define PWR_REG_RESERVED       0x3E /* u16 */
#define PWR_REG_LTC            0x40 /* u16[PWR_LTC_COUNT] LTC3350 registers, in PWR_LTC_REGS order */

/* 0x68..0x7F reads as 0 (0x70 is where commands are written). From 0x80 on:
 * the supervisor, firmware 0.2 and later. Firmware 0.1 returns 0xFF there, so
 * a reader must check PWR_REG_FW_MAJOR/MINOR first (pwr_tool.py does). */
#define PWR_REG_GAP            0x68 /* u8[PWR_GAP_COUNT] zero */
#define PWR_REG_STATE          0x80 /* u8 PWR_STATE_* */
#define PWR_REG_WAKE           0x81 /* u8 PWR_WAKE_*: what last switched the Pi on */
#define PWR_REG_OFF_CAUSE      0x82 /* u8 PWR_OFF_*: why the Pi was last switched off */
#define PWR_REG_FLAGS          0x83 /* u8 PWR_FLAG_* bits */
#define PWR_REG_STATE_S        0x84 /* u32 seconds in this state */
#define PWR_REG_PARKED_S       0x88 /* u32 seconds the Pi was off, this time or the last */
#define PWR_REG_ON_COUNT       0x8C /* u16 times the Pi was switched on since the MCU reset */
#define PWR_REG_WATCHDOG_CUTS  0x8E /* u16 power cycles for a silent Pi */
#define PWR_REG_DIP_COUNT      0x90 /* u16 input dips the bank carried */
#define PWR_REG_REFUSED_WAKES  0x92 /* u16 CAN wakes refused for a low battery */
#define PWR_REG_WATCHDOG_S     0x94 /* u16 heartbeat timeout in force, 0 = disarmed */
#define PWR_REG_WATCHDOG_LEFT  0x96 /* u16 seconds until it fires */
#define PWR_REG_VIN_MV         0x98 /* u16 battery at the input, mV */
#define PWR_REG_VIN_PARKED_MIN 0x9A /* u16 lowest while the Pi was off, mV, 0xFFFF = none yet */
#define PWR_REG_PI3V3_MV       0x9C /* u16 the Pi's 3.3 V rail, mV */
#define PWR_REG_CAN_QUIET_S    0x9E /* u16 seconds since the last CAN traffic, saturating */
#define PWR_REG_CRANK_COUNT    0xA0 /* u16 cranks since the MCU reset; newest is entry (count - 1) % PWR_CRANK_COUNT */
#define PWR_REG_HISTORY_COUNT  0xA2 /* u16 valid entries of PWR_REG_HISTORY */
#define PWR_REG_CRANKS         0xA4 /* u16[PWR_CRANK_WORDS] per crank: rest mV, lowest mV, ms, ms to 13 V (0xFFFF = never) */
#define PWR_REG_HISTORY_S      0xC4 /* u32 seconds between history entries */
#define PWR_REG_HISTORY        0xC8 /* u16[PWR_HISTORY_COUNT] battery mV while the Pi was off, oldest first */
#define PWR_REG_CRANK_AGE_S    0xF0 /* u32 seconds since the newest crank was recorded */
#define PWR_REG_SIZE           0xF4

#define PWR_GAP_COUNT          24
#define PWR_CRANK_COUNT        4
#define PWR_CRANK_WORDS        16
#define PWR_HISTORY_COUNT      20

#define PWR_ADC_MEAN           16

/* The LTC3350 registers mirrored at PWR_REG_LTC: vcapfb_dac, vshunt, ctl_reg,
 * then num_caps through meas_dtemp. Read-only here: the bring-up firmware
 * never writes the LTC3350. */
#define PWR_LTC_COUNT          20
#define PWR_LTC_REGS           { 0x05, 0x06, 0x17, 0x1A, 0x1B, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, \
                                 0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x29, 0x2A }

/* Writes: [PWR_REG_COMMAND, command, key...] in one transaction. */
#define PWR_REG_COMMAND        0x70
#define PWR_CMD_CLEAR_TRACKERS 0xC1 /* no key */
#define PWR_CMD_BOOTLOADER     0xB7 /* key "LDR": reset into the ST system bootloader at 0x56 */
#define PWR_CMD_BOOTLOADER_KEY "LDR"
#define PWR_CMD_HEARTBEAT      0xD1 /* u16 seconds, low byte first: arm or refresh the watchdog; 0 disarms */
#define PWR_CMD_GOING_DOWN     0xD2 /* a PWR_DOWN_* byte, then the key: the Pi's shutdown is in its last step */
#define PWR_CMD_GOING_DOWN_KEY "BYE"
#define PWR_DOWN_OFF           0 /* halting: cut the 5 V once it has */
#define PWR_DOWN_REBOOT        1 /* rebooting: expect a gap, keep the 5 V on */

/* PWR_REG_INPUTS: bit numbers. 1 = the pin reads high, except BUTTON (1 =
 * pressed). From firmware 0.2 the supervisor drives the last four; what is read
 * back is still the pin. */
#define PWR_IN_BUTTON          0  /* PA5, SW1 to GND, internal pull-up */
#define PWR_IN_BOOT0           1  /* PA14 SWCLK/BOOT0, high while the Pi holds GPIO27 */
#define PWR_IN_LTC_PFO         2  /* PB8, low = LTC3350 input below PFI */
#define PWR_IN_LTC_SMBALERT    3  /* PB9, low = LTC3350 alert */
#define PWR_IN_BUCK_PG         4  /* PC14, LM61460 PGOOD */
#define PWR_IN_CAN_FAULT_N     5  /* PB5, TCAN1043 nFAULT */
#define PWR_IN_CAN_RXD         6  /* PB4, TCAN1043 RXD, low = wake or bus traffic */
#define PWR_IN_CAN_EN          7  /* PA15 */
#define PWR_IN_CAN_STB_N       8  /* PB3 */
#define PWR_IN_PI_5V_OFF       9  /* PB0, high = the Pi's 5 V is switched off */
#define PWR_IN_PWR_FAIL_N      10 /* PA8 ~PWR_FAIL, open drain: high = power OK to the Pi */

/* PWR_REG_DEVICES: bit numbers. */
#define PWR_DEV_INA226         0
#define PWR_DEV_LTC3350        1

/* PWR_REG_STATE. */
#define PWR_STATE_RUN          1 /* the Pi has power, the input is good */
#define PWR_STATE_DIP          2 /* the input is low; the bank carries the bus while it is judged */
#define PWR_STATE_HOLDUP       3 /* the input is gone: ~PWR_FAIL is low, waiting for the Pi to halt */
#define PWR_STATE_HOLDOFF      4 /* the Pi is off; waiting for the CAN bus to go quiet */
#define PWR_STATE_PARKED       5 /* the Pi is off; watching for a wake */
#define PWR_STATE_CYCLE        6 /* the Pi is off for a moment, then on again */

/* PWR_REG_WAKE. */
#define PWR_WAKE_NONE          0
#define PWR_WAKE_RESET         1 /* the MCU started: 12 V applied, a reflash or its own watchdog */
#define PWR_WAKE_CAN           2 /* traffic on the vehicle's bus */
#define PWR_WAKE_ALTERNATOR    3 /* the battery rose to charging voltage */
#define PWR_WAKE_BUTTON        4 /* SW1 */
#define PWR_WAKE_INPUT         5 /* the 12 V input came back after an unplug */
#define PWR_WAKE_EXTERNAL      6 /* the Pi is running from its own USB-C */
#define PWR_WAKE_CYCLE         7 /* the end of a power cycle */

/* PWR_REG_OFF_CAUSE. */
#define PWR_OFF_NONE           0
#define PWR_OFF_SHUTDOWN       1 /* the Pi said it was going down */
#define PWR_OFF_HALTED         2 /* the Pi's 3.3 V went away unannounced */
#define PWR_OFF_UNPLUGGED      3 /* the 12 V input went to zero */
#define PWR_OFF_LONG_DIP       4 /* the input stayed low longer than a crank */
#define PWR_OFF_BANK_LOW       5 /* the bank ran down to the shutdown reserve */
#define PWR_OFF_WATCHDOG       6 /* heartbeats stopped */
#define PWR_OFF_NO_START       7 /* the Pi's 3.3 V never came up */
#define PWR_OFF_BROWNOUT       8 /* the Pi died in a dip and did not come back by itself */

/* PWR_REG_FLAGS: bit numbers. */
#define PWR_FLAG_BATTERY_LOW   0 /* resting below the wake floor for minutes, or a wake refused */
#define PWR_FLAG_INPUT_GONE    1 /* no 12 V at the input */
#define PWR_FLAG_CAN_DEAF      2 /* the CAN wake line was stuck low while last parked: only voltage and SW1 wake */
#define PWR_FLAG_PI_BUS_STUCK  3 /* the Pi's I2C lines are held low: the watchdog is suspended */
#define PWR_FLAG_NO_VIN        4 /* no battery reading: voltage rules are off */

#endif /* PWR_REGS_H */
