/* Receiver version 3: injector flow for the real manifold pressure (W12.F8 step 2).
 *
 * An injector flows by the pressure across it: rail less manifold. Nissan's program works
 * the manifold out from airflow and has no number above ambient, so under boost it gives
 * too little fuel. CANary sends the measured pressure on the CAN bus every 10 ms. This runs
 * in place of Nissan's routine that makes the injector-flow word, calls it first, and then
 * adjusts the word it left.
 *
 *   over      = barometer x (measured ratio - 1)
 *   L         = sqrt(P / (P - over)), P the rail's 350 kPa above ambient
 *   shortfall = L / Nissan's own factor
 *   m         = 1 + gain x (shortfall / reference - 1), inside a small limit
 *   word      = Nissan's word x m
 *
 * `reference` is the shortfall the tune already carries, by rpm and load, so that m is 1 on
 * the truck the tune was made on and moves only for weather, altitude, heat and boost.
 *
 * What it promises:
 *   - Without a good, recent message the word is Nissan's own, bit for bit. So it is with a
 *     gain of 0, which is how it is built; what it would have done is still worked out and
 *     left in RAM to be read.
 *   - The word is never more than the limit in flash away from Nissan's.
 *   - Nissan's routine does its work every second call. In the other one nothing is touched,
 *     or the correction would be applied twice.
 *   - Nissan's store and ours are one step to an interrupt.
 *   - It writes its own 48 bytes of RAM, that one word, and the age of its receive slot. A
 *     CANary that is off is normal, and an old slot would set a trouble code.
 *
 * Every address and number is data, written by src/analysis/flow_correction.py. Receiver
 * versions 1 and 2 are ../receiver.c, which is in this one unchanged.
 */

typedef unsigned char u8;
typedef unsigned short u16;
typedef unsigned long u32;

struct flow_config {
    u32 magic;
    u32 next;      /* Nissan's routine, which this stands in for */
    u32 flags;     /* u8: bit `skip` is clear after a call that did the work */
    u32 word;      /* u16: injector flow x pressure factor, what the fuel is made with */
    u32 factor;    /* u8: Nissan's pressure factor, 256 x sqrt(P / (P + vacuum)) */
    u32 barometer; /* u16, 1/512 kPa */
    u32 load, rpm; /* u16: base fuel schedule; 12.5 rpm */
    u32 tick;      /* u32, 1.024 ms */
    u32 slot;      /* the receive slot: status, age, data */
    u32 gain;      /* u16, 1024 = all of it. A live table: receiver.c changes it. */
    u32 state;
    u32 rail;      /* P, 1/512 kPa */
    u16 skip;
    u16 min_rpm, min_barometer, max_barometer, min_factor, min_ratio, max_ratio;
    u16 less, more;                       /* the limit on m, 1/32768 */
    u16 checksum_start, measured;
    u16 silence, hold_off, timeout, jump; /* ticks, and counts of the message's counter */
    u16 rpm_first, rpm_last, load_last;   /* the first node, and the numbers of the last */
    u16 reference[]; /* 1/32768, a row for each rpm */
};

/* Read as one block: 48 bytes, written together. */
struct flow_state {
    u16 reason;     /* why the word is Nissan's; 0 when it was free to differ */
    u16 heard;
    u16 ratio;      /* the measurement in use, or NONE */
    u16 shortfall, reference, would, applied; /* 1/32768 */
    u16 nissan, word;
    u16 runs, corrected;
    u16 taken, bad_checksum, not_measured, out_of_range, silences;
    u16 counter;    /* the last message's, or NONE */
    u16 spare;
    u32 heard_at, taken_at, use_from;
};

#define CONFIG ((const struct flow_config *)0x000DFC00)
#define NONE 0xFFFF
#define ONE 32768
#define WHOLE_GAIN 1024
#define LENGTH 7
/* The nodes' distance: 64 counts of 12.5 rpm, and 8,192 of load from 0. */
#define RPM_SHIFT 6
#define LOAD_SHIFT 13

enum { SILENT = 0, WAITING = 1, LISTENING = 2 };
enum { FREE = 0, NO_MESSAGE = 1, SLOW = 2, BAROMETER = 3, FACTOR = 4, GAIN = 5 };

void start_up(void);

static inline u32 mask(void)
{
    u32 before;
    __asm__ volatile("stc sr,%0" : "=r"(before) : : "memory");
    __asm__ volatile("ldc %0,sr" : : "r"(before | 0xF0) : "memory", "t");
    return before;
}

static inline void restore(u32 before)
{
    __asm__ volatile("ldc %0,sr" : : "r"(before) : "memory", "t");
}

/* n / d with `bits` after the point, rounded down. For n below 2d, and d below 2^31. */
static u32 ratio(u32 n, u32 d, int bits)
{
    u32 q = 0;
    if (n >= d) {
        n -= d;
        q = 1;
    }
    do {
        n <<= 1;
        q <<= 1;
        if (n >= d) {
            n -= d;
            q |= 1;
        }
    } while (--bits);
    return q;
}

static u32 square_root(u32 x)
{
    u32 root = 0, bit = 1ul << 30;
    do {
        u32 trial = root + bit;
        root >>= 1;
        if (x >= trial) {
            x -= trial;
            root += bit;
        }
    } while (bit >>= 2);
    return root;
}

/* CRC-8 SAE J1850 of the id, which is where it starts, and the bytes before the checksum. */
static u8 checksum(const u8 *m)
{
    u32 crc = CONFIG->checksum_start;
    int n = LENGTH - 1, k;
    do {
        crc ^= *m++;
        k = 8;
        do {
            crc <<= 1;
            if (crc & 0x100)
                crc ^= 0x11D;
        } while (--k);
    } while (--n);
    return (u8)~crc;
}

/* The rule of `reader` in measurement_feed.yaml, by this ECM's clock. */
static void listen(void)
{
    const struct flow_config *c = CONFIG;
    struct flow_state *s = (struct flow_state *)c->state;
    volatile u8 *slot = (volatile u8 *)c->slot;
    u8 m[LENGTH];
    u32 now, before = mask();
    u16 raw;
    int k;
    for (k = 0; k < LENGTH; k++)
        m[k] = slot[2 + k];
    now = *(volatile u32 *)c->tick;
    slot[1] = 0;
    restore(before);

    if (s->heard != SILENT && now - s->heard_at > c->silence)
        s->heard = SILENT;
    if (s->ratio != NONE && now - s->taken_at > c->timeout)
        s->ratio = NONE;
    if (!m[4]) /* no status is 0: a slot nothing has come into */
        return;
    if (checksum(m) != m[6]) {
        s->bad_checksum++;
        return;
    }
    if (m[5] == s->counter)
        return;
    /* A frame nobody acknowledged is repeated until a module wakes. It can be hours old. */
    if (s->heard == SILENT || (u8)(m[5] - s->counter) > c->jump) {
        s->heard = WAITING;
        s->use_from = now + c->hold_off;
        s->silences++;
    }
    s->counter = m[5];
    s->heard_at = now;
    if (m[4] != c->measured) {
        s->not_measured++;
        s->ratio = NONE;
        return;
    }
    raw = (u16)((m[0] << 8) | m[1]);
    if (raw < c->min_ratio || raw > c->max_ratio) {
        s->out_of_range++;
        s->ratio = NONE;
        return;
    }
    if (s->heard == WAITING) {
        if ((long)(now - s->use_from) < 0)
            return;
        s->heard = LISTENING;
    }
    s->ratio = raw;
    s->taken_at = now;
    s->taken++;
}

/* Between the nodes in a straight line, and the last node's value past the end. */
static u32 reference(void)
{
    const struct flow_config *c = CONFIG;
    u32 rpm = *(volatile u16 *)c->rpm, load = *(volatile u16 *)c->load;
    u32 row, col, across, along, low, high, width = c->load_last + 1;
    const u16 *at;
    rpm = rpm > c->rpm_first ? rpm - c->rpm_first : 0;
    row = rpm >> RPM_SHIFT;
    along = rpm - (row << RPM_SHIFT);
    if (row >= c->rpm_last) {
        row = c->rpm_last - 1;
        along = 1ul << RPM_SHIFT;
    }
    col = load >> LOAD_SHIFT;
    across = load - (col << LOAD_SHIFT);
    if (col >= c->load_last) {
        col = c->load_last - 1;
        across = 1ul << LOAD_SHIFT;
    }
    at = c->reference + row * width + col;
    low = (at[0] * ((1ul << LOAD_SHIFT) - across) + at[1] * across) >> LOAD_SHIFT;
    at += width;
    high = (at[0] * ((1ul << LOAD_SHIFT) - across) + at[1] * across) >> LOAD_SHIFT;
    return (low * ((1ul << RPM_SHIFT) - along) + high * along) >> RPM_SHIFT;
}

static long limited(long change)
{
    const struct flow_config *c = CONFIG;
    if (change > c->more)
        return c->more;
    return change < -(long)c->less ? -(long)c->less : change;
}

/* What the word is multiplied by, less 1, for a whole gain's `change`. Toward zero. */
static long with_gain(long change, u32 gain)
{
    return change < 0 ? -(long)(((u32)-change * gain) >> 10) : (long)(((u32)change * gain) >> 10);
}

/* In the main cycle's table where Nissan's routine was: every 10.24 ms. */
void cycle(void)
{
    const struct flow_config *c = CONFIG;
    struct flow_state *s = (struct flow_state *)c->state;
    volatile u16 *const word = (volatile u16 *)c->word;
    u32 wanted = 0, carried = 0, gain = 0, reason = NO_MESSAGE, before;
    int works;

    listen();
    works = *(volatile u8 *)c->flags & c->skip;
    if (works) {
        u32 barometer = *(volatile u16 *)c->barometer;
        gain = *(volatile u16 *)c->gain;
        carried = reference();
        if (s->ratio != NONE) {
            reason = BAROMETER;
            if (barometer >= c->min_barometer && barometer <= c->max_barometer) {
                /* CANary divided by PID 0x33, which is the same word in whole kPa. */
                u32 left = c->rail + barometer - ((s->ratio * (barometer >> 9)) >> 4);
                wanted = ratio(square_root(ratio(c->rail, left, 30)), carried, 15);
                reason = *(volatile u16 *)c->rpm < c->min_rpm ? SLOW
                         : gain > WHOLE_GAIN                  ? GAIN
                                                              : FREE;
            }
        }
    }

    before = mask();
    ((void (*)(void))c->next)();
    if (works && !(*(volatile u8 *)c->flags & c->skip)) {
        u32 nissan = *word, now = nissan, factor = *(volatile u8 *)c->factor, short_by = 0;
        long would = 0, applied = 0;
        if (wanted && factor < c->min_factor) {
            reason = FACTOR;
        } else if (wanted) {
            u32 over = ratio(wanted << 8, factor << 15, 15);
            long change = (long)over - ONE;
            short_by = (over * carried) >> 15;
            would = limited(change);
            if (reason == FREE)
                applied = limited(with_gain(change, gain));
        }
        if (applied) {
            u32 by = (nissan * (u32)(applied < 0 ? -applied : applied) + ONE / 2) >> 15;
            now = applied < 0 ? nissan - by : nissan + by;
            if (now > 0xFFFF)
                now = 0xFFFF;
            *word = (u16)now;
            s->corrected++;
        }
        s->reason = (u16)reason;
        s->shortfall = (u16)short_by;
        s->reference = (u16)carried;
        s->would = (u16)(ONE + would);
        s->applied = (u16)(ONE + applied);
        s->nissan = (u16)nissan;
        s->word = (u16)now;
        s->runs++;
    }
    restore(before);
}

/* The start-up hook, before receiver.c's own: RAM outlives this ECM's resets. */
void flow_start_up(void)
{
    struct flow_state *s = (struct flow_state *)CONFIG->state;
    u32 *at = (u32 *)s;
    int n = sizeof *s / 4;
    do
        *at++ = 0;
    while (--n);
    s->reason = NO_MESSAGE;
    s->ratio = NONE;
    s->counter = NONE;
    s->would = ONE;
    s->applied = ONE;
    start_up();
}
