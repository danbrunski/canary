/*
 * The supervisor's decisions, with no hardware in them (PWR spec §P7).
 *
 * main.c samples the pins, calls sup_step() every 10 ms while awake and once
 * per wake-up while parked, and drives the pins from what it returns. The same
 * file is compiled for the laptop by tests/test_pwr_supervisor.py, so what is
 * tested is what runs on the board.
 */
#ifndef PWR_SUPERVISOR_H
#define PWR_SUPERVISOR_H

#include <stdint.h>

#include "regs.h"

/* The Pi's 3.3 V rail: above UP it runs, below DOWN it is off. */
#define SUP_PI_UP_MV          2800u
#define SUP_PI_DOWN_MV        1000u
/* A halt nobody announced must outlast the gap a reboot makes. */
#define SUP_HALT_MS           5000u
/* After an announced shutdown the file systems are already unmounted. A Pi 5
 * keeps its 3.3 V up in halt unless POWER_OFF_ON_HALT=1, so its current and
 * then plain time also end the wait. */
#define SUP_NOTICE_DOWN_MS    500u
#define SUP_NOTICE_IDLE_MA    350u
#define SUP_NOTICE_IDLE_MS    3000u
#define SUP_NOTICE_MAX_MS     30000u
#define SUP_REBOOT_MS         60000u
/* 5 V stays off this long, so the Pi's regulators see a real power cycle. */
#define SUP_MIN_OFF_MS        3000u
#define SUP_CYCLE_MAX_MS      15000u
#define SUP_NO_START_MS       60000u
#define SUP_NO_START_TRIES    3u

/* Input. 8.95 V falling is the LTC3350's PFI threshold; the MCU's own reading
 * sits just under it so the comparator normally leads. */
#define SUP_VIN_LOW_MV        8800u
#define SUP_VIN_GOOD_MV       10000u
#define SUP_VIN_GONE_MV       3000u
#define SUP_GONE_MS           300u
#define SUP_DIP_ENTER_MS      20u
#define SUP_DIP_END_MS        100u
/* The bank gives about 25 s at 8 W; a shutdown is budgeted 15 s at 10 W (§P4).
 * What is left over is what a dip may use. */
#define SUP_DIP_MAX_MS        5000u
#define SUP_BANK_FULL_MV      9300u
#define SUP_BANK_RESERVE_MV   9000u
#define SUP_INPUT_BACK_MS     2000u
#define SUP_EXPECT_HALT_MS    120000u
#define SUP_LOW_RECENT_MS     10000u

/* Wake. Measured on the Xterra (193 sessions, 2026-12-25): after key-off the
 * bus comes back in 242 bursts, most of 0-2 s or 5-6 s, 231 of them within
 * 60 s of the traffic before. */
#define SUP_CAN_GAP_MS        1000u
#define SUP_CAN_WAKE_MS       3000u
/* Longer than SUP_CAN_WAKE_MS: traffic may hold the line low without an edge. */
#define SUP_CAN_STUCK_MS      3500u
#define SUP_CAN_QUIET_MS      60000u
#define SUP_ALT_MV            13200u
#define SUP_ALT_ARM_MV        13000u
#define SUP_ALT_MS            3000u
#define SUP_INPUT_RETURN_MV   11000u
#define SUP_INPUT_RETURN_MS   1000u
#define SUP_EXTERNAL_AFTER_S  10u
#define SUP_EXTERNAL_MS       1000u
#define SUP_BATTERY_FLOOR_MV  11800u
#define SUP_BATTERY_OK_MV     12200u
#define SUP_BATTERY_LOW_MS    300000u

/* Cranks, from 10 ms samples of a pin the board filters at about 12 Hz. */
#define SUP_CRANK_DROP_MV     1200u
#define SUP_CRANK_END_MV      500u
#define SUP_CRANK_MIN_MS      150u
#define SUP_CRANK_MAX_MS      15000u
#define SUP_CRANK_RECOVER_MS  10000u

#define SUP_HISTORY_S         900u

#define SUP_UNKNOWN           0xFFFFu

struct sup_in {
    uint32_t now;        /* ms, wraps */
    uint16_t vin;        /* mV, averaged; SUP_UNKNOWN when the ADC failed */
    uint16_t vin_fast;   /* mV, this sample */
    uint16_t pi3v3;      /* mV, SUP_UNKNOWN when the ADC failed */
    uint16_t pi_ma;      /* SUP_UNKNOWN when the INA226 is silent */
    uint16_t bank;       /* mV across the stack, SUP_UNKNOWN when the LTC3350 is silent */
    uint8_t pfo_low;     /* the LTC3350 says its input is below 8.95 V */
    uint8_t can_edge;    /* RXD fell since the last step */
    uint8_t can_low;     /* RXD is low now */
    uint8_t button;      /* debounced, 1 = pressed */
    uint8_t bus_stuck;   /* the Pi's I2C lines are held low */
};

struct sup_out {
    uint8_t pi_off;      /* PB0 high */
    uint8_t power_fail;  /* ~PWR_FAIL low */
    uint8_t may_sleep;   /* nothing needs the next few seconds */
};

struct sup {
    uint8_t state, wake, off_cause, flags;
    uint8_t pi_seen, pi_down, pi_was_down;
    uint8_t vin_is_low, vin_is_good, gone_timing, gone, low_recent;
    uint8_t dip_bank, expect_halt, fail_cause;
    uint8_t notice, idle_timing, rebooting;
    uint8_t can_busy, can_stuck_timing, can_high_seen, can_quiet;
    uint8_t alt_armed, alt_timing, back_timing, refused, no_starts;
    uint8_t button_was, button_wake;
    uint8_t batt_timing, ext_timing;
    uint8_t crank_phase, history_n;
    uint32_t last, since, second_acc, state_s, parked_s;
    uint32_t on_at, off_at, pi_down_at, low_at, good_at, gone_at, low_last, dip_at;
    uint32_t back_at, expect_at, notice_at, idle_at, reboot_at, wd_at;
    uint32_t can_first, can_last, can_low_at, quiet_ms, alt_at, return_at, batt_at, ext_at;
    uint32_t crank_at, crank_end_at, crank_ms, crank_age_s, history_s, history_next;
    uint32_t rest16, plateau16;
    uint16_t crank_low, wd_s;
    uint16_t on_count, wd_cuts, dips, refusals, cranks, vin_min;
    uint16_t crank[PWR_CRANK_COUNT][4];
    uint16_t history[PWR_HISTORY_COUNT];
};

void sup_init(struct sup *s, uint32_t now);
void sup_step(struct sup *s, const struct sup_in *in, struct sup_out *out);
void sup_heartbeat(struct sup *s, uint32_t now, uint16_t seconds);
void sup_going_down(struct sup *s, uint32_t now, uint8_t kind);
uint16_t sup_watchdog_left(const struct sup *s, uint32_t now);

#endif /* PWR_SUPERVISOR_H */
