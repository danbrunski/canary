/*
 * CANary-PWR supervisor: when the Pi has power (PWR spec §P7).
 *
 *   PARKED --wake--> RUN --Pi halted--> HOLDOFF --CAN quiet 60 s--> PARKED
 *                     |  \--silent Pi--> CYCLE --> RUN
 *                     +--input low--> DIP --back--> RUN
 *                                      +--gone or too long--> HOLDUP --Pi halted--> HOLDOFF
 *
 * Every rule errs toward the Pi having power: the MCU starts in RUN, and a
 * reset of any kind floats PI_5V_OFF, which switches the buck on.
 *
 * Times are differences of a wrapping millisecond count. A condition that may
 * last longer than the count (49 days) is a flag set and cleared by an event,
 * never a comparison with an old time stamp.
 */
#include "supervisor.h"

#define SINCE(t) ((uint32_t)(in->now - (t)))

static void set_flag(struct sup *s, unsigned bit, int on)
{
    if (on) {
        s->flags |= (uint8_t)(1u << bit);
    } else {
        s->flags &= (uint8_t)~(1u << bit);
    }
}

static void bump(uint16_t *counter)
{
    if (*counter < 0xFFFFu) {
        (*counter)++;
    }
}

static void enter(struct sup *s, uint8_t state)
{
    s->state = state;
    s->state_s = 0;
    s->second_acc = 0;
}

static int is_off(uint8_t state)
{
    return state == PWR_STATE_HOLDOFF || state == PWR_STATE_PARKED || state == PWR_STATE_CYCLE;
}

static void switch_on(struct sup *s, uint32_t now, uint8_t wake)
{
    enter(s, PWR_STATE_RUN);
    s->wake = wake;
    s->on_at = now;
    s->pi_seen = 0;
    s->notice = 0;
    s->idle_timing = 0;
    s->rebooting = 0;
    s->expect_halt = 0;
    s->low_recent = 0;
    s->wd_s = 0;
    s->batt_timing = 0;
    set_flag(s, PWR_FLAG_BATTERY_LOW, 0);
    bump(&s->on_count);
}

static void switch_off(struct sup *s, uint32_t now, uint8_t cause, uint8_t state)
{
    enter(s, state);
    s->off_cause = cause;
    s->off_at = now;
    s->pi_was_down = 0;
    s->notice = 0;
    s->wd_s = 0;
    s->rebooting = 0;
    s->alt_armed = 0;
    s->alt_timing = 0;
    s->back_timing = 0;
    s->ext_timing = 0;
    s->button_wake = 0;
    s->can_quiet = 0;
    s->quiet_ms = 0;
    s->refused = 0;
    s->parked_s = 0;
    s->vin_min = SUP_UNKNOWN;
    s->history_n = 0;
    s->history_s = SUP_HISTORY_S;
    s->history_next = 0;
    if (cause == PWR_OFF_WATCHDOG) {
        bump(&s->wd_cuts);
    }
}

void sup_init(struct sup *s, uint32_t now)
{
    uint8_t *p = (uint8_t *)s;
    for (unsigned i = 0; i < sizeof *s; i++) {
        p[i] = 0;
    }
    s->last = now;
    s->can_last = now;
    s->can_high_seen = 1;
    s->vin_min = SUP_UNKNOWN;
    s->history_s = SUP_HISTORY_S;
    switch_on(s, now, PWR_WAKE_RESET);
}

/* Only a running Pi can arm it, and only until the Pi is switched off. */
void sup_heartbeat(struct sup *s, uint32_t now, uint16_t seconds)
{
    if (is_off(s->state) || s->notice || s->rebooting) {
        return;
    }
    s->wd_s = seconds;
    s->wd_at = now;
}

void sup_going_down(struct sup *s, uint32_t now, uint8_t kind)
{
    if (is_off(s->state)) {
        return;
    }
    s->wd_s = 0;
    if (kind == PWR_DOWN_REBOOT) {
        s->rebooting = 1;
        s->reboot_at = now;
    } else if (!s->notice) {
        s->notice = 1;
        s->notice_at = now;
        s->idle_timing = 0;
    }
}

uint16_t sup_watchdog_left(const struct sup *s, uint32_t now)
{
    uint32_t limit = (uint32_t)s->wd_s * 1000u, used = now - s->wd_at;
    return s->wd_s == 0u || used >= limit ? 0u : (uint16_t)((limit - used + 999u) / 1000u);
}

/* ---- What the inputs mean ------------------------------------------------ */

static void track_clock(struct sup *s, const struct sup_in *in)
{
    uint32_t dt = in->now - s->last;
    s->last = in->now;
    s->second_acc += dt;
    uint32_t whole = s->second_acc / 1000u;
    s->second_acc -= whole * 1000u;
    s->state_s += whole;
    s->crank_age_s += whole;
    if (is_off(s->state)) {
        s->parked_s += whole;
    }
    s->quiet_ms = s->quiet_ms > 0xF0000000u ? s->quiet_ms : s->quiet_ms + dt;
}

static void track_input(struct sup *s, const struct sup_in *in)
{
    int known = in->vin_fast != SUP_UNKNOWN;
    set_flag(s, PWR_FLAG_NO_VIN, !known);
    /* PFO alone is not believed against a healthy battery reading. */
    int low = known ? in->vin_fast < SUP_VIN_LOW_MV ||
                          (in->pfo_low && in->vin_fast < SUP_VIN_GOOD_MV)
                    : in->pfo_low;
    if (low) {
        if (!s->vin_is_low) {
            s->vin_is_low = 1;
            s->low_at = in->now;
        }
        s->vin_is_good = 0;
        s->low_recent = 1;
        s->low_last = in->now;
    } else {
        s->vin_is_low = 0;
        if (!s->vin_is_good) {
            s->vin_is_good = 1;
            s->good_at = in->now;
        }
        if (s->low_recent && SINCE(s->low_last) >= SUP_LOW_RECENT_MS) {
            s->low_recent = 0;
        }
    }
    if (known && in->vin_fast < SUP_VIN_GONE_MV) {
        if (!s->gone_timing) {
            s->gone_timing = 1;
            s->gone_at = in->now;
        }
        if (SINCE(s->gone_at) >= SUP_GONE_MS) {
            s->gone = 1;
        }
    } else {
        s->gone_timing = 0;
        if (known && !low) {
            s->gone = is_off(s->state) ? s->gone : 0u; /* off, INPUT wake clears it */
        }
    }
    set_flag(s, PWR_FLAG_INPUT_GONE, s->gone);
}

static void track_pi(struct sup *s, const struct sup_in *in)
{
    if (in->pi3v3 == SUP_UNKNOWN) {
        s->pi_down = 0; /* unmeasured is not off: never cut a Pi for a dead ADC */
    } else if (in->pi3v3 > SUP_PI_UP_MV) {
        s->pi_down = 0;
        s->pi_seen = 1;
        s->no_starts = 0;
    } else if (in->pi3v3 < SUP_PI_DOWN_MV) {
        if (!s->pi_down) {
            s->pi_down = 1;
            s->pi_down_at = in->now;
        }
        s->pi_was_down = 1;
    }
    set_flag(s, PWR_FLAG_PI_BUS_STUCK, in->bus_stuck && !is_off(s->state));
}

/* Bus traffic. With the transceiver's 5 V on, RXD follows the bus. With it off,
 * a wake pattern pulls RXD low until the undervoltage timer clears the request
 * 159-340 ms later (TCAN1043 tUV), and each new pattern restarts that timer: so
 * steady traffic is a run of edges, or one long low. A line low for longer than
 * any wake needs is latched, and says nothing until it rises. */
static void track_can(struct sup *s, const struct sup_in *in)
{
    int stuck = 0;
    if (in->can_low) {
        if (!s->can_stuck_timing || in->can_edge) {
            s->can_stuck_timing = 1;
            s->can_low_at = in->now;
        }
        stuck = SINCE(s->can_low_at) >= SUP_CAN_STUCK_MS;
    } else {
        if (s->can_stuck_timing) {
            s->quiet_ms = 0; /* it was still being held until now */
        }
        s->can_stuck_timing = 0;
        s->can_high_seen = 1;
    }
    if (in->can_edge || (in->can_low && !stuck)) {
        if (!s->can_busy) {
            s->can_busy = 1;
            s->can_first = in->now;
        }
        s->can_last = in->now;
        s->quiet_ms = 0;
    } else if (s->can_busy && SINCE(s->can_last) >= SUP_CAN_GAP_MS) {
        s->can_busy = 0;
        s->refused = 0;
    }
    if (s->quiet_ms >= SUP_CAN_QUIET_MS) {
        s->can_quiet = 1;
    }
}

static int can_wake(const struct sup *s)
{
    return s->can_busy && s->can_last - s->can_first >= SUP_CAN_WAKE_MS;
}

static void crank_record(struct sup *s, uint16_t recover_ms)
{
    uint16_t *c = s->crank[s->cranks % PWR_CRANK_COUNT];
    c[0] = (uint16_t)(s->rest16 >> 4);
    c[1] = s->crank_low;
    c[2] = (uint16_t)s->crank_ms;
    c[3] = recover_ms;
    /* The slot is the count modulo the ring, so it may wrap but not saturate. */
    s->cranks++;
    s->crank_age_s = 0;
    s->crank_phase = 0;
}

/* A drop well below the resting voltage that ends again: phase 1 is the drop,
 * phase 2 waits to see whether the alternator takes over. */
static void track_crank(struct sup *s, const struct sup_in *in)
{
    if (in->vin_fast == SUP_UNKNOWN || is_off(s->state)) {
        s->crank_phase = 0;
        s->rest16 = 0;
        return;
    }
    uint32_t v16 = (uint32_t)in->vin_fast << 4;
    if (s->rest16 == 0u) {
        s->rest16 = v16;
    }
    uint32_t rest = s->rest16 >> 4;
    switch (s->crank_phase) {
    case 0:
        if (rest < SUP_ALT_ARM_MV && rest > SUP_VIN_LOW_MV &&
            in->vin_fast + SUP_CRANK_DROP_MV < rest) {
            s->crank_phase = 1;
            s->crank_at = in->now;
            s->plateau16 = v16;
            s->crank_low = in->vin_fast;
        } else if (v16 > s->rest16) {
            s->rest16 += (v16 - s->rest16 + 63u) >> 6;
        } else {
            s->rest16 -= (s->rest16 - v16) >> 6;
        }
        break;
    case 1: {
        s->plateau16 = (s->plateau16 * 3u + v16) >> 2;
        uint16_t plateau = (uint16_t)(s->plateau16 >> 4);
        if (plateau < s->crank_low) {
            s->crank_low = plateau;
        }
        uint32_t ms = SINCE(s->crank_at);
        if (in->vin_fast < SUP_VIN_GONE_MV || ms > SUP_CRANK_MAX_MS) {
            s->crank_phase = 0; /* an unplug, or a load that stayed on */
            s->rest16 = v16;
        } else if (in->vin_fast + SUP_CRANK_END_MV >= rest) {
            s->crank_ms = ms;
            s->crank_end_at = in->now;
            s->crank_phase = ms >= SUP_CRANK_MIN_MS ? 2 : 0;
        }
        break;
    }
    default:
        if (in->vin_fast >= SUP_ALT_ARM_MV) {
            crank_record(s, (uint16_t)SINCE(s->crank_end_at));
            s->rest16 = v16;
        } else if (SINCE(s->crank_end_at) >= SUP_CRANK_RECOVER_MS) {
            crank_record(s, SUP_UNKNOWN);
            s->rest16 = v16;
        }
        break;
    }
}

static void track_parked_battery(struct sup *s, const struct sup_in *in)
{
    if (!is_off(s->state) || in->vin == SUP_UNKNOWN) {
        return;
    }
    if (in->vin < s->vin_min) {
        s->vin_min = in->vin;
    }
    if (s->parked_s < s->history_next) {
        return;
    }
    if (s->history_n == PWR_HISTORY_COUNT) {
        /* Full: keep every second entry and halve the rate, so any length of
         * park fits and the first entry stays the first. */
        for (unsigned i = 0; i < PWR_HISTORY_COUNT / 2u; i++) {
            s->history[i] = s->history[2u * i];
        }
        s->history_n = PWR_HISTORY_COUNT / 2u;
        s->history_s *= 2u;
        s->history_next = (uint32_t)s->history_n * s->history_s;
        if (s->parked_s < s->history_next) {
            return;
        }
    }
    s->history[s->history_n++] = in->vin;
    s->history_next += s->history_s;
}

static void track_running_battery(struct sup *s, const struct sup_in *in)
{
    if (in->vin == SUP_UNKNOWN || in->vin >= SUP_BATTERY_OK_MV) {
        s->batt_timing = 0;
        set_flag(s, PWR_FLAG_BATTERY_LOW, 0);
    } else if (in->vin >= SUP_BATTERY_FLOOR_MV || s->gone) {
        s->batt_timing = 0;
    } else if (!s->batt_timing) {
        s->batt_timing = 1;
        s->batt_at = in->now;
    } else if (SINCE(s->batt_at) >= SUP_BATTERY_LOW_MS) {
        set_flag(s, PWR_FLAG_BATTERY_LOW, 1);
    }
}

/* ---- States --------------------------------------------------------------- */

/* The Pi has finished shutting down, as far as the board can tell. */
static int pi_halted(struct sup *s, const struct sup_in *in, uint32_t unannounced_ms)
{
    uint32_t down = s->pi_down ? SINCE(s->pi_down_at) : 0u;
    if (!s->notice) {
        return s->pi_seen && s->pi_down && down >= unannounced_ms;
    }
    if (s->pi_down && down >= SUP_NOTICE_DOWN_MS) {
        return 1;
    }
    if (in->pi_ma != SUP_UNKNOWN && in->pi_ma < SUP_NOTICE_IDLE_MA) {
        if (!s->idle_timing) {
            s->idle_timing = 1;
            s->idle_at = in->now;
        }
        if (SINCE(s->idle_at) >= SUP_NOTICE_IDLE_MS) {
            return 1;
        }
    } else {
        s->idle_timing = 0;
    }
    return SINCE(s->notice_at) >= SUP_NOTICE_MAX_MS;
}

static void step_run(struct sup *s, const struct sup_in *in)
{
    track_running_battery(s, in);
    if (s->expect_halt && SINCE(s->expect_at) >= SUP_EXPECT_HALT_MS) {
        s->expect_halt = 0;
    }
    if (s->rebooting && SINCE(s->reboot_at) >= SUP_REBOOT_MS) {
        s->rebooting = 0;
    }
    if (s->vin_is_low && SINCE(s->low_at) >= SUP_DIP_ENTER_MS) {
        enter(s, PWR_STATE_DIP);
        s->dip_at = s->low_at;
        s->dip_bank = in->bank != SUP_UNKNOWN && in->bank >= SUP_BANK_FULL_MV;
        return;
    }
    if (!s->pi_seen && s->pi_down && SINCE(s->on_at) >= SUP_NO_START_MS) {
        /* Try again, then stop feeding a Pi that will not run. */
        s->no_starts++;
        switch_off(s, in->now, PWR_OFF_NO_START,
                   s->no_starts < SUP_NO_START_TRIES ? PWR_STATE_CYCLE : PWR_STATE_HOLDOFF);
        return;
    }
    /* A reboot may hold the rail down longer than an unannounced halt does. */
    if (pi_halted(s, in, s->rebooting ? SUP_REBOOT_MS / 2u : SUP_HALT_MS)) {
        if (s->expect_halt) {
            /* The input failed, the Pi obeyed, and the input is back. */
            switch_off(s, in->now, s->fail_cause, PWR_STATE_CYCLE);
        } else if (s->notice) {
            switch_off(s, in->now, PWR_OFF_SHUTDOWN, PWR_STATE_HOLDOFF);
        } else if (s->low_recent || s->rebooting) {
            switch_off(s, in->now, PWR_OFF_BROWNOUT, PWR_STATE_CYCLE);
        } else {
            switch_off(s, in->now, PWR_OFF_HALTED, PWR_STATE_HOLDOFF);
        }
        return;
    }
    if (in->bus_stuck && s->wd_s) {
        s->wd_at = in->now; /* the Pi cannot be heard: not proof that it hung */
    }
    if (s->wd_s && SINCE(s->wd_at) >= (uint32_t)s->wd_s * 1000u) {
        switch_off(s, in->now, PWR_OFF_WATCHDOG, PWR_STATE_CYCLE);
    }
}

static void holdup(struct sup *s, uint8_t cause)
{
    enter(s, PWR_STATE_HOLDUP);
    s->fail_cause = cause;
    s->wd_s = 0;
}

static void step_dip(struct sup *s, const struct sup_in *in)
{
    if (s->vin_is_good && SINCE(s->good_at) >= SUP_DIP_END_MS) {
        enter(s, PWR_STATE_RUN);
        bump(&s->dips);
        if (s->wd_s) {
            s->wd_at = in->now;
        }
    } else if (s->gone) {
        holdup(s, PWR_OFF_UNPLUGGED);
    } else if (SINCE(s->dip_at) >= SUP_DIP_MAX_MS) {
        holdup(s, PWR_OFF_LONG_DIP);
    } else if (s->dip_bank && in->bank != SUP_UNKNOWN && in->bank < SUP_BANK_RESERVE_MV) {
        holdup(s, PWR_OFF_BANK_LOW);
    }
}

static void step_holdup(struct sup *s, const struct sup_in *in)
{
    if (pi_halted(s, in, SUP_INPUT_BACK_MS)) {
        switch_off(s, in->now, s->fail_cause,
                   s->vin_is_good ? PWR_STATE_CYCLE : PWR_STATE_HOLDOFF);
    } else if (s->vin_is_good && SINCE(s->good_at) >= SUP_INPUT_BACK_MS) {
        /* ~PWR_FAIL was low for at least this long, so the Pi has seen it and
         * is on its way down. Bring it back when it gets there. */
        enter(s, PWR_STATE_RUN);
        s->expect_halt = 1;
        s->expect_at = in->now;
    }
}

static void step_cycle(struct sup *s, const struct sup_in *in)
{
    uint32_t off = SINCE(s->off_at);
    if (s->gone) {
        enter(s, PWR_STATE_HOLDOFF);
    } else if (off >= SUP_MIN_OFF_MS && s->vin_is_good &&
               (s->pi_down || off >= SUP_CYCLE_MAX_MS)) {
        switch_on(s, in->now, PWR_WAKE_CYCLE);
    }
}

/* HOLDOFF and PARKED: what may switch the Pi on. HOLDOFF ignores the vehicle
 * (CAN and the alternator), which is still winding down or was left running. */
static void step_off(struct sup *s, const struct sup_in *in)
{
    int parked = s->state == PWR_STATE_PARKED;
    int settled = s->parked_s > SUP_MIN_OFF_MS / 1000u || SINCE(s->off_at) >= SUP_MIN_OFF_MS;

    if (in->button && !s->button_was) {
        s->button_wake = 1;
    }
    if (!settled) {
        return;
    }
    if (s->button_wake) { /* the operator outranks the battery floor */
        switch_on(s, in->now, PWR_WAKE_BUTTON);
        return;
    }
    if (s->gone) {
        if (in->vin_fast != SUP_UNKNOWN && in->vin_fast >= SUP_INPUT_RETURN_MV) {
            if (!s->back_timing) {
                s->back_timing = 1;
                s->return_at = in->now;
            } else if (SINCE(s->return_at) >= SUP_INPUT_RETURN_MS) {
                s->gone = 0;
                switch_on(s, in->now, PWR_WAKE_INPUT);
            }
        } else {
            s->back_timing = 0;
        }
        return;
    }
    if (s->pi_was_down && !s->pi_down && s->parked_s >= SUP_EXTERNAL_AFTER_S) {
        if (!s->ext_timing) {
            s->ext_timing = 1;
            s->ext_at = in->now;
        } else if (SINCE(s->ext_at) >= SUP_EXTERNAL_MS) {
            switch_on(s, in->now, PWR_WAKE_EXTERNAL);
            return;
        }
    } else {
        s->ext_timing = 0;
    }
    if (!parked) {
        /* Quiet, or a wake line that is latched and can say nothing more. */
        if (s->can_quiet) {
            s->can_high_seen = !in->can_low;
            s->can_busy = 0;
            enter(s, PWR_STATE_PARKED);
        }
        return;
    }
    set_flag(s, PWR_FLAG_CAN_DEAF, !s->can_high_seen);

    if (in->vin == SUP_UNKNOWN) {
        s->alt_timing = 0;
    } else if (in->vin < SUP_ALT_ARM_MV) {
        s->alt_armed = 1; /* a rise, not a surface charge or a maintainer left on */
        s->alt_timing = 0;
    } else if (in->vin < SUP_ALT_MV || !s->alt_armed) {
        s->alt_timing = 0;
    } else if (!s->alt_timing) {
        s->alt_timing = 1;
        s->alt_at = in->now;
    } else if (SINCE(s->alt_at) >= SUP_ALT_MS) {
        switch_on(s, in->now, PWR_WAKE_ALTERNATOR);
        return;
    }
    if (can_wake(s)) {
        if (in->vin == SUP_UNKNOWN || in->vin >= SUP_BATTERY_FLOOR_MV) {
            switch_on(s, in->now, PWR_WAKE_CAN);
        } else if (!s->refused) {
            s->refused = 1;
            bump(&s->refusals);
            set_flag(s, PWR_FLAG_BATTERY_LOW, 1);
        }
    }
}

void sup_step(struct sup *s, const struct sup_in *in, struct sup_out *out)
{
    track_clock(s, in);
    track_input(s, in);
    track_pi(s, in);
    track_can(s, in);
    track_crank(s, in);
    track_parked_battery(s, in);

    switch (s->state) {
    case PWR_STATE_DIP:
        step_dip(s, in);
        break;
    case PWR_STATE_HOLDUP:
        step_holdup(s, in);
        break;
    case PWR_STATE_CYCLE:
        step_cycle(s, in);
        break;
    case PWR_STATE_HOLDOFF:
    case PWR_STATE_PARKED:
        step_off(s, in);
        break;
    default:
        step_run(s, in);
        break;
    }
    s->button_was = in->button;

    out->pi_off = (uint8_t)is_off(s->state);
    out->power_fail = s->state == PWR_STATE_HOLDUP;
    out->may_sleep = (s->state == PWR_STATE_HOLDOFF || s->state == PWR_STATE_PARKED) &&
                     s->parked_s > SUP_MIN_OFF_MS / 1000u && !s->can_busy && !in->button &&
                     !s->button_wake &&
                     !(in->can_low && SINCE(s->can_low_at) < SUP_CAN_STUCK_MS);
}
