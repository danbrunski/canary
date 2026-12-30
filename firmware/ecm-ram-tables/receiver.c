/* CANary's RAM-table receiver for the N50 Xterra's SH7058 ECM (W12.B).
 *
 * Runs inside Nissan's factory program. At every start it copies the tuning tables from
 * their flash addresses to RAM, where the program's own pointers have been moved to. It
 * then answers one CAN service, 0xBA, that can change them while the vehicle is parked.
 *
 * What it promises, whatever CANary sends:
 *   - Nothing goes live but a whole, checked set. Data is staged in a second buffer that
 *     only takes cells inside their limits, and only `USE` moves it, after the sum of all
 *     of it matches what CANary expects.
 *   - The limits are in the configuration block and measured from the cell in FLASH, so
 *     small steps cannot add up past them.
 *   - No change unless road speed reads zero and the engine is off or idling.
 *   - It writes only its own 2.5 KB of RAM. It has no way to write flash or EEPROM.
 *   - A restart always returns to the flashed tables: the copy has no "already loaded"
 *     marker to skip it. (The factory main loop can also re-initialize itself without
 *     restarting. That clears none of our RAM and does not pass here: tables stay.)
 *   - No request takes long. The factory program answers CAN from its 1 ms task, so a slow
 *     answer holds up the engine's other work. That is why a cell is checked when it
 *     arrives rather than all of them in `USE`, and why a message is limited to MOST bytes.
 * An accepted table stays when CANary goes quiet: the operator approved it.
 *
 * The limits and addresses are data, written by src/analysis/ecm_receiver.py from the
 * same file CANary's own checks use. Protocol: README.md. Builds with build.sh.
 */

typedef unsigned char u8;
typedef unsigned short u16;
typedef unsigned long u32;

struct table {
    u32 flash;     /* the flashed cells, and what the limits are measured from */
    u16 offset;    /* in the live and staged buffers */
    u16 cells;
    u16 width;     /* bytes per cell: 1 or 2 */
    u16 mask;      /* the bits that are the value; no other bit may change */
    u16 minimum, maximum;
    u16 up, down;  /* furthest from the flashed cell */
    u16 relative;  /* 1: up and down are 1/1024ths of the flashed cell, not counts */
    u16 rising;    /* 1: a curve the engine interpolates; no cell below the one before */
};

struct config {
    u32 magic;
    u16 version, count;
    u32 live, staged, state;
    u16 size, max_rpm_counts;
    u32 rpm, speed;          /* u16 of 12.5 rpm; u8 of 2 km/h */
    u32 next_start_up;       /* the factory routine our start-up hook displaced */
    u32 channel, refuse, reply;
    struct table table[16];
};

struct state {
    u32 magic;
    u16 changes;      /* sets accepted since start */
    u16 refused_at;   /* offset of the last cell refused, or NONE */
    u8 staging;
    u8 spare[3];
};

#define CONFIG ((const struct config *)0x000DE800)
#define NONE 0xFFFF
#define MOST 64 /* bytes of cells in one message */

/* BEGIN stages a copy of what is running; FLASHED stages what is in flash. */
enum { STATUS = 1, BEGIN = 2, STAGE = 3, USE = 4, FLASHED = 5 };
enum { OK = 0, NO_SUBFUNCTION = 0x12, BAD_LENGTH = 0x13, NOT_PARKED = 0x22,
       NOT_BEGUN = 0x24, OUT_OF_RANGE = 0x31, BAD_SUM = 0x72 };

/* Over 32-bit words. Every step can be undone, so one changed word always changes it.
 * Multiplying carries a change upward only; the fold brings it back down, so that two
 * changed words do not cancel in the top byte. */
static u32 sum_of(u32 at)
{
    const volatile u32 *p = (const volatile u32 *)at;
    u32 sum = 0x811C9DC5, n = CONFIG->size / 4;
    do {
        sum = (sum ^ *p++) * 0x01000193;
        sum ^= sum >> 16;
    } while (--n);
    return sum;
}

/* A word at a time, so the engine never reads half of a two-byte cell. */
static void copy_words(u32 to, u32 from)
{
    volatile u32 *d = (volatile u32 *)to;
    const volatile u32 *s = (const volatile u32 *)from;
    u32 n = CONFIG->size / 4;
    do
        *d++ = *s++;
    while (--n);
}

/* The flashed tables, into the STAGED buffer: they sit at odd addresses, so this goes byte
 * by byte, four in a turn. They are in the block in order of offset; the gaps between them
 * read 0xFF. */
static void stage_flashed(void)
{
    const struct config *c = CONFIG;
    const struct table *t = c->table;
    volatile u8 *to = (volatile u8 *)c->staged;
    volatile u8 *const end = to + c->size;
    u16 left = c->count;
    do {
        const volatile u8 *from = (const volatile u8 *)t->flash;
        volatile u8 *const start = (volatile u8 *)c->staged + t->offset;
        u32 n = (u32)t->cells * t->width;
        while (to < start)
            *to++ = 0xFF;
        for (; n >= 4; n -= 4) {
            to[0] = from[0];
            to[1] = from[1];
            to[2] = from[2];
            to[3] = from[3];
            to += 4;
            from += 4;
        }
        for (; n; n--)
            *to++ = *from++;
        t++;
    } while (--left);
    while (to < end)
        *to++ = 0xFF;
}

/* The start-up hook: called once, after the factory RAM clear, interrupts masked. */
void start_up(void)
{
    const struct config *c = CONFIG;
    struct state *s = (struct state *)c->state;
    stage_flashed();
    copy_words(c->live, c->staged);
    s->magic = c->magic;
    s->changes = 0;
    s->refused_at = NONE;
    s->staging = 0;
    ((void (*)(void))c->next_start_up)();
}

static int parked(void)
{
    const struct config *c = CONFIG;
    return *(volatile u8 *)c->speed == 0 && *(volatile u16 *)c->rpm <= c->max_rpm_counts;
}

static int cell_allowed(const struct table *t, u16 was, u16 now)
{
    u16 up = t->up, down = t->down;
    if (was == now)
        return 1;
    if ((was ^ now) & (u16)~t->mask)
        return 0;
    was &= t->mask;
    now &= t->mask;
    if (now < t->minimum || now > t->maximum)
        return 0;
    if (t->relative) {
        up = (u16)(((u32)was * up) >> 10);
        down = (u16)(((u32)was * down) >> 10);
    }
    return now > was ? now - was <= up : was - now <= down;
}

static u16 cell(const volatile u8 *p, u16 width)
{
    return width == 2 ? (u16)((p[0] << 8) | p[1]) : p[0];
}

/* Stage `n` bytes at `offset`: whole cells of one table, all of them inside their limits,
 * or nothing. */
static int stage(u16 offset, const u8 *data, u16 n)
{
    const struct config *c = CONFIG;
    const struct table *t = c->table;
    u16 left = c->count, at, k;
    while (offset < t->offset || offset + n > t->offset + t->cells * t->width) {
        if (--left == 0)
            return OUT_OF_RANGE;
        t++;
    }
    at = offset - t->offset;
    if (t->width == 2 && ((at | n) & 1))
        return OUT_OF_RANGE;
    for (k = 0; k < n; k += t->width)
        if (!cell_allowed(t, cell((const volatile u8 *)t->flash + at + k, t->width),
                          cell(data + k, t->width))) {
            ((struct state *)c->state)->refused_at = offset + k;
            return OUT_OF_RANGE;
        }
    for (k = 0; k < n; k++)
        ((volatile u8 *)c->staged)[offset + k] = data[k];
    return OK;
}

/* The first staged cell that falls where its table must rise, or NONE. A fall the flashed
 * table has too is let through, so that going back to it always works. */
static u16 falling_cell(void)
{
    const struct config *c = CONFIG;
    const struct table *t = c->table;
    u16 left = c->count;
    do {
        if (t->rising) {
            const volatile u8 *now = (const volatile u8 *)c->staged + t->offset;
            const volatile u8 *was = (const volatile u8 *)t->flash;
            u16 w = t->width, n = t->cells - 1, at = t->offset, last = cell(now, w);
            do {
                u16 next = cell(now += w, w);
                at += w;
                if (next < last && (last != cell(was, w) || next != cell(was + w, w)))
                    return at;
                was += w;
                last = next;
            } while (--n);
        }
        t++;
    } while (--left);
    return NONE;
}

static int use_staged(u32 expected)
{
    const struct config *c = CONFIG;
    struct state *s = (struct state *)c->state;
    if (!s->staging)
        return NOT_BEGUN;
    if (!parked())
        return NOT_PARKED;
    if (sum_of(c->staged) != expected)
        return BAD_SUM;
    if ((s->refused_at = falling_cell()) != NONE)
        return OUT_OF_RANGE;
    copy_words(c->live, c->staged);
    s->staging = 0;
    s->changes++;
    return OK;
}

static u8 *put16(u8 *p, u16 v)
{
    *p++ = (u8)(v >> 8);
    *p++ = (u8)v;
    return p;
}

static u8 *put32(u8 *p, u32 v)
{
    return put16(put16(p, (u16)(v >> 16)), (u16)v);
}

/* Called by the factory dispatcher. `m` holds the request after the service byte, `n`
 * its length; the reply goes back in the same buffer. */
void service(u8 *m, u16 n)
{
    const struct config *c = CONFIG;
    struct state *s = (struct state *)c->state;
    u8 channel = *(volatile u8 *)c->channel;
    int refused = OK;
    u8 *end = m;

    if (n == 0) {
        refused = BAD_LENGTH;
    } else if (m[0] == STATUS) {
        if (n != 1) {
            refused = BAD_LENGTH;
        } else {
            end = put32(m + 1, c->magic);
            end = put16(end, c->version);
            *end++ = s->staging;
            *end++ = (u8)parked();
            end = put16(end, s->changes);
            end = put16(end, s->refused_at);
            end = put32(end, sum_of(c->live));
            end = put32(end, sum_of(c->staged));
        }
    } else if (m[0] == BEGIN || m[0] == FLASHED) {
        if (n != 1) {
            refused = BAD_LENGTH;
        } else {
            if (m[0] == BEGIN)
                copy_words(c->staged, c->live);
            else
                stage_flashed();
            s->staging = 1;
            s->refused_at = NONE;
            end = put32(m + 1, sum_of(c->staged));
        }
    } else if (m[0] == STAGE) {
        if (n < 4 || n > 3 + MOST)
            refused = BAD_LENGTH;
        else if (!s->staging)
            refused = NOT_BEGUN;
        else
            refused = stage((u16)((m[1] << 8) | m[2]), m + 3, n - 3);
        end = m + 3;
    } else if (m[0] == USE) {
        if (n != 5)
            refused = BAD_LENGTH;
        else
            refused = use_staged(((u32)m[1] << 24) | ((u32)m[2] << 16) | ((u32)m[3] << 8) | m[4]);
        end = m + 5;
    } else {
        refused = NO_SUBFUNCTION;
    }

    if (refused) {
        ((void (*)(int, int))c->refuse)(channel, refused);
        end = m;
    }
    ((void (*)(int, int))c->reply)(channel, end - m);
}
