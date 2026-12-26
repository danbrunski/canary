/*
 * CANary-PWR rev 1.0 supervisor firmware: the hardware around supervisor.c.
 *
 * Reads the INA226 (Pi 5 V volts and amps) and the LTC3350 (input, bank, cells,
 * currents, temperature) on the private I2C bus, the MCU's own ADC (VIN_SENSE,
 * Pi 3V3) and the status pins, hands them to the supervisor, and drives what it
 * decides: PB0 (PI_5V_OFF, high = the Pi's 5 V off), PA8 (~PWR_FAIL) and the CAN
 * transceiver's mode. While the Pi is off the MCU spends its time in Stop 1.
 * Everything is served to the Pi as the register map in regs.h.
 *
 * Default-on (PWR spec §P7): PB0 is released, never driven low, to switch the
 * Pi on, so a reset, a fault or the bootloader leaves the board's pull-down
 * holding the buck enabled. The independent watchdog turns a hang into a reset.
 * The LTC3350 is only read.
 */
#include <stddef.h>
#include <stdint.h>

#include "board.h"
#include "regs.h"
#include "supervisor.h"
#include "stm32g031xx.h"

#ifndef BUILD_ID
#define BUILD_ID 0u
#endif

/* Private bus (I2C2 on PA11/PA12, 4.7k to +3V3_AON). */
#define INA226_ADDR    0x40u
#define LTC3350_ADDR   0x09u
#define INA226_MFG_ID  0x5449u
/* Continuous shunt and bus, 332 us each, no averaging: about 1.5 bus readings
 * per millisecond, fast enough for the minimum tracker to see a dip. */
#define INA226_CONFIG  0x4097u
#define INA226_OFF     0x4090u /* the same with the mode bits clear: power-down */

/* I2CCLK = PCLK = 16 MHz. RM0444's 16 MHz examples: 100 kHz for the private
 * bus; the 400 kHz value's setup and hold delays for the target, which uses
 * only those (the Pi sets the clock). */
#define I2C_TIMING_100K 0x30420F13u
#define I2C_TIMING_400K 0x10320309u

#define VREFINT_CAL_ADDR 0x1FFF75AAu

struct pwr_regs {
    char magic[4];
    uint8_t fw_major;
    uint8_t fw_minor;
    uint8_t board_major;
    uint8_t board_minor;
    uint32_t build_id;
    uint32_t uptime_ms;
    uint32_t optr;
    uint32_t reset_flags;
    uint16_t inputs;
    uint16_t button_presses;
    uint16_t devices;
    uint16_t bus_errors;
    uint16_t ina_bus;
    int16_t ina_shunt;
    uint16_t ina_bus_min;
    uint16_t ina_bus_max;
    int16_t ina_shunt_max;
    uint16_t ina_id;
    uint32_t ina_samples;
    uint16_t adc_vin;
    uint16_t adc_pi3v3;
    uint16_t adc_vrefint;
    uint16_t vrefint_cal;
    uint16_t adc_vin_min;
    uint16_t adc_vin_max;
    uint16_t loop_hz;
    uint16_t reserved;
    uint16_t ltc[PWR_LTC_COUNT];
    uint8_t gap[PWR_GAP_COUNT];
    uint8_t state;
    uint8_t wake;
    uint8_t off_cause;
    uint8_t flags;
    uint32_t state_s;
    uint32_t parked_s;
    uint16_t on_count;
    uint16_t watchdog_cuts;
    uint16_t dip_count;
    uint16_t refused_wakes;
    uint16_t watchdog_s;
    uint16_t watchdog_left;
    uint16_t vin_mv;
    uint16_t vin_parked_min;
    uint16_t pi3v3_mv;
    uint16_t can_quiet_s;
    uint16_t crank_count;
    uint16_t history_count;
    uint16_t cranks[PWR_CRANK_WORDS];
    uint32_t history_s;
    uint16_t history[PWR_HISTORY_COUNT];
    uint32_t crank_age_s;
};

#define AT(field, reg) _Static_assert(offsetof(struct pwr_regs, field) == (reg), #field " offset")
AT(magic, PWR_REG_MAGIC);
AT(fw_major, PWR_REG_FW_MAJOR);
AT(fw_minor, PWR_REG_FW_MINOR);
AT(board_major, PWR_REG_BOARD_MAJOR);
AT(board_minor, PWR_REG_BOARD_MINOR);
AT(build_id, PWR_REG_BUILD_ID);
AT(uptime_ms, PWR_REG_UPTIME_MS);
AT(optr, PWR_REG_OPTR);
AT(reset_flags, PWR_REG_RESET_FLAGS);
AT(inputs, PWR_REG_INPUTS);
AT(button_presses, PWR_REG_BUTTON_PRESSES);
AT(devices, PWR_REG_DEVICES);
AT(bus_errors, PWR_REG_BUS_ERRORS);
AT(ina_bus, PWR_REG_INA_BUS);
AT(ina_shunt, PWR_REG_INA_SHUNT);
AT(ina_bus_min, PWR_REG_INA_BUS_MIN);
AT(ina_bus_max, PWR_REG_INA_BUS_MAX);
AT(ina_shunt_max, PWR_REG_INA_SHUNT_MAX);
AT(ina_id, PWR_REG_INA_ID);
AT(ina_samples, PWR_REG_INA_SAMPLES);
AT(adc_vin, PWR_REG_ADC_VIN);
AT(adc_pi3v3, PWR_REG_ADC_PI3V3);
AT(adc_vrefint, PWR_REG_ADC_VREFINT);
AT(vrefint_cal, PWR_REG_VREFINT_CAL);
AT(adc_vin_min, PWR_REG_ADC_VIN_MIN);
AT(adc_vin_max, PWR_REG_ADC_VIN_MAX);
AT(loop_hz, PWR_REG_LOOP_HZ);
AT(reserved, PWR_REG_RESERVED);
AT(ltc, PWR_REG_LTC);
AT(gap, PWR_REG_GAP);
AT(state, PWR_REG_STATE);
AT(wake, PWR_REG_WAKE);
AT(off_cause, PWR_REG_OFF_CAUSE);
AT(flags, PWR_REG_FLAGS);
AT(state_s, PWR_REG_STATE_S);
AT(parked_s, PWR_REG_PARKED_S);
AT(on_count, PWR_REG_ON_COUNT);
AT(watchdog_cuts, PWR_REG_WATCHDOG_CUTS);
AT(dip_count, PWR_REG_DIP_COUNT);
AT(refused_wakes, PWR_REG_REFUSED_WAKES);
AT(watchdog_s, PWR_REG_WATCHDOG_S);
AT(watchdog_left, PWR_REG_WATCHDOG_LEFT);
AT(vin_mv, PWR_REG_VIN_MV);
AT(vin_parked_min, PWR_REG_VIN_PARKED_MIN);
AT(pi3v3_mv, PWR_REG_PI3V3_MV);
AT(can_quiet_s, PWR_REG_CAN_QUIET_S);
AT(crank_count, PWR_REG_CRANK_COUNT);
AT(history_count, PWR_REG_HISTORY_COUNT);
AT(cranks, PWR_REG_CRANKS);
AT(history_s, PWR_REG_HISTORY_S);
AT(history, PWR_REG_HISTORY);
AT(crank_age_s, PWR_REG_CRANK_AGE_S);
_Static_assert(sizeof(struct pwr_regs) == PWR_REG_SIZE, "register map size");
_Static_assert(PWR_CRANK_WORDS == PWR_CRANK_COUNT * 4, "four words per crank");

static const uint8_t ltc_regs[PWR_LTC_COUNT] = PWR_LTC_REGS;

static volatile uint32_t ms;

/* Written by the main loop, copied by the I2C interrupt when a read starts.
 * Every field is naturally aligned, so no single store can tear. */
static struct pwr_regs live;
static struct sup sup;

/* I2C target state, owned by the interrupt. A write's bytes after the pointer
 * go to cmd_buf; on STOP the interrupt hands them to the main loop through
 * cmd_ready, and drops new writes until the main loop has taken them. */
static uint32_t snapshot[PWR_REG_SIZE / 4u];
static volatile uint8_t reg_ptr;
static volatile uint8_t rx_count;
static volatile uint8_t write_reg;
static volatile uint8_t cmd_ready;
static volatile uint8_t cmd_reg;
static volatile uint8_t cmd_len;
static volatile uint8_t cmd_buf[8];

#define barrier() __asm volatile("" ::: "memory")

void SysTick_Handler(void)
{
    ms++;
}

static void delay_us(uint32_t us)
{
    for (volatile uint32_t i = 0; i < us * 4u; i++) {
    }
}

/* ---- GPIO ------------------------------------------------------------- */

enum { MODE_INPUT = 0, MODE_OUTPUT = 1, MODE_AF = 2, MODE_ANALOG = 3 };
enum { PULL_NONE = 0, PULL_UP = 1 };

static void pin_mode(GPIO_TypeDef *port, unsigned pin, unsigned mode)
{
    port->MODER = (port->MODER & ~(3u << (pin * 2u))) | (mode << (pin * 2u));
}

static void pin_pull(GPIO_TypeDef *port, unsigned pin, unsigned pull)
{
    port->PUPDR = (port->PUPDR & ~(3u << (pin * 2u))) | (pull << (pin * 2u));
}

static void pin_input(GPIO_TypeDef *port, unsigned pin, unsigned pull)
{
    pin_pull(port, pin, pull);
    pin_mode(port, pin, MODE_INPUT);
}

static void pin_i2c(GPIO_TypeDef *port, unsigned pin)
{
    port->OTYPER |= 1u << pin;
    pin_pull(port, pin, PULL_NONE);
    port->AFR[pin >> 3] = (port->AFR[pin >> 3] & ~(0xFu << ((pin & 7u) * 4u))) |
                          (6u << ((pin & 7u) * 4u)); /* AF6: I2C1 on PB6/PB7, I2C2 on PA11/PA12 */
    pin_mode(port, pin, MODE_AF);
}

static void gpio_init(void)
{
    RCC->IOPENR |= RCC_IOPENR_GPIOAEN | RCC_IOPENR_GPIOBEN | RCC_IOPENR_GPIOCEN;

    GPIOA->BRR = (1u << 6) | (1u << 7);
    pin_mode(GPIOA, 6, MODE_OUTPUT); /* LED_STATUS, green */
    pin_mode(GPIOA, 7, MODE_OUTPUT); /* LED_BANK, red */

    pin_input(GPIOA, 5, PULL_UP);  /* BUTTON */
    pin_input(GPIOB, 8, PULL_UP);  /* LTC_PFO, open drain */
    pin_input(GPIOB, 9, PULL_UP);  /* LTC_SMBALERT, open drain */
    pin_input(GPIOC, 14, PULL_UP); /* BUCK_PG, open drain */
    pin_input(GPIOB, 5, PULL_UP);  /* CAN_FAULT_N, open drain */
    pin_input(GPIOB, 4, PULL_UP);  /* CAN_RXD */

    /* The transceiver starts in standby, as its own pull-downs have it. */
    GPIOA->BRR = 1u << 15;
    GPIOB->BRR = 1u << 3;
    pin_mode(GPIOA, 15, MODE_OUTPUT); /* CAN_EN */
    pin_mode(GPIOB, 3, MODE_OUTPUT);  /* CAN_STB_N */

    pin_input(GPIOB, 0, PULL_NONE);   /* PI_5V_OFF: 100k pull-down keeps the buck on */
    GPIOA->OTYPER |= 1u << 8;         /* ~PWR_FAIL: open drain, 10k pull-up to the Pi's 3V3 */
    GPIOA->BSRR = 1u << 8;
    pin_mode(GPIOA, 8, MODE_OUTPUT);
}

/* On = released: the pull-down does it, as it does in reset. */
static void pi_5v(int on)
{
    if (on) {
        pin_input(GPIOB, 0, PULL_NONE);
        pin_pull(GPIOC, 14, PULL_UP);
    } else {
        pin_pull(GPIOC, 14, PULL_NONE); /* BUCK_PG sits low with the buck off */
        GPIOB->BSRR = 1u << 0;
        pin_mode(GPIOB, 0, MODE_OUTPUT);
    }
}

static void power_fail(int failed)
{
    GPIOA->BSRR = failed ? (1u << 8) << 16 : 1u << 8;
}

/* ---- CAN transceiver (TCAN1043H, TXD tied high: it cannot transmit) ------ */

/* Normal mode clears the wake request, and only it does while VCC is up; Silent
 * then leaves RXD following the bus with the driver off. Needs the buck's 5 V. */
static void can_listen(void)
{
    GPIOA->BSRR = 1u << 15;
    GPIOB->BSRR = 1u << 3;
    delay_us(300); /* tUV_RE-ENABLE 200 us, tMODE 20 us */
    GPIOA->BRR = 1u << 15;
}

/* Call before the 5 V goes: Normal (clears the request), then EN high with
 * nSTB low for tGo_To_Sleep (50 us max), then EN low against its pull-down. */
static void can_to_sleep(void)
{
    can_listen();
    GPIOA->BSRR = 1u << 15;
    delay_us(50);
    GPIOB->BRR = 1u << 3;
    delay_us(100);
    GPIOA->BRR = 1u << 15;
}

/* RXD and SW1 latch their falling edges in EXTI. The pending bits are only set
 * for lines unmasked in IMR1 (RM0444 §13.3.1), so they stay unmasked; the NVIC
 * line is opened only around Stop, and no handler ever runs: traffic would
 * raise it thousands of times a second. */
#define EDGE_RXD    (1u << 4)
#define EDGE_BUTTON (1u << 5)

static void edges_init(void)
{
    EXTI->EXTICR[1] = (EXTI->EXTICR[1] & ~0xFFFFu) | (1u << 0) | (0u << 8); /* PB4, PA5 */
    EXTI->FTSR1 |= EDGE_RXD | EDGE_BUTTON;
    EXTI->FPR1 = EDGE_RXD | EDGE_BUTTON;
    EXTI->IMR1 |= EDGE_RXD | EDGE_BUTTON | EXTI_IMR1_IM29; /* 29: LPTIM1 */
}

static uint16_t read_inputs(uint8_t button_pressed)
{
    uint32_t a = GPIOA->IDR, b = GPIOB->IDR, c = GPIOC->IDR;
    uint16_t in = 0;
    in |= (uint16_t)(button_pressed ? 1u : 0u) << PWR_IN_BUTTON;
    in |= (uint16_t)((a >> 14) & 1u) << PWR_IN_BOOT0;
    in |= (uint16_t)((b >> 8) & 1u) << PWR_IN_LTC_PFO;
    in |= (uint16_t)((b >> 9) & 1u) << PWR_IN_LTC_SMBALERT;
    in |= (uint16_t)((c >> 14) & 1u) << PWR_IN_BUCK_PG;
    in |= (uint16_t)((b >> 5) & 1u) << PWR_IN_CAN_FAULT_N;
    in |= (uint16_t)((b >> 4) & 1u) << PWR_IN_CAN_RXD;
    in |= (uint16_t)((a >> 15) & 1u) << PWR_IN_CAN_EN;
    in |= (uint16_t)((b >> 3) & 1u) << PWR_IN_CAN_STB_N;
    in |= (uint16_t)((b >> 0) & 1u) << PWR_IN_PI_5V_OFF;
    in |= (uint16_t)((a >> 8) & 1u) << PWR_IN_PWR_FAIL_N;
    return in;
}

/* ---- Clock ------------------------------------------------------------ */

/* HSI16 straight through, no PLL. The bootloader's Go command arrives with
 * the core on a 24 MHz PLL and one flash wait state, so set every field. */
static void clock_init(void)
{
    RCC->CR |= RCC_CR_HSION;
    while ((RCC->CR & RCC_CR_HSIRDY) == 0u) {
    }
    RCC->CR &= ~RCC_CR_HSIDIV;
    RCC->CFGR &= ~(RCC_CFGR_SW | RCC_CFGR_HPRE | RCC_CFGR_PPRE);
    while ((RCC->CFGR & RCC_CFGR_SWS) != 0u) {
    }
    RCC->CR &= ~RCC_CR_PLLON;
    FLASH->ACR = (FLASH->ACR & ~FLASH_ACR_LATENCY) | FLASH_ACR_ICEN | FLASH_ACR_PRFTEN;
    SysTick_Config(16000u);
}

/* ---- I2C1: the Pi's target ------------------------------------------- */

static uint8_t pi_bus_on;

/* With the Pi's 3.3 V down the bus sits low, held by its own dead pull-ups. */
static void pi_bus_stop(void)
{
    NVIC_DisableIRQ(I2C1_IRQn);
    I2C1->CR1 = 0;
    pin_mode(GPIOB, 6, MODE_ANALOG);
    pin_mode(GPIOB, 7, MODE_ANALOG);
    rx_count = 0;
    cmd_ready = 0;
    pi_bus_on = 0;
}

static void pi_bus_init(void)
{
    pi_bus_on = 1;
    RCC->APBRSTR1 |= RCC_APBRSTR1_I2C1RST;
    RCC->APBRSTR1 &= ~RCC_APBRSTR1_I2C1RST;
    RCC->APBENR1 |= RCC_APBENR1_I2C1EN;
    pin_i2c(GPIOB, 6);
    pin_i2c(GPIOB, 7);
    I2C1->TIMINGR = I2C_TIMING_400K;
    I2C1->OAR1 = 0;
    I2C1->OAR1 = I2C_OAR1_OA1EN | ((uint32_t)PWR_I2C_ADDR << 1);
    I2C1->CR1 = I2C_CR1_ADDRIE | I2C_CR1_RXIE | I2C_CR1_TXIE | I2C_CR1_STOPIE | I2C_CR1_NACKIE |
                I2C_CR1_ERRIE | I2C_CR1_PE;
    NVIC_SetPriority(I2C1_IRQn, 0);
    NVIC_EnableIRQ(I2C1_IRQn);
}

void I2C1_IRQHandler(void)
{
    uint32_t isr = I2C1->ISR;

    if (isr & I2C_ISR_ADDR) {
        if (isr & I2C_ISR_DIR) {
            /* The Pi reads: freeze a copy, so a multi-byte read is coherent.
             * The clock is stretched meanwhile, so copy words. */
            const uint32_t *src = (const uint32_t *)(const void *)&live;
            for (unsigned i = 0; i < PWR_REG_SIZE / 4u; i++) {
                snapshot[i] = src[i];
            }
            I2C1->ISR = I2C_ISR_TXE; /* drop a byte left over from the last read */
        } else {
            rx_count = 0;
        }
        I2C1->ICR = I2C_ICR_ADDRCF;
    }
    if (isr & I2C_ISR_RXNE) {
        uint8_t byte = (uint8_t)I2C1->RXDR;
        if (rx_count == 0u) {
            reg_ptr = byte;
            write_reg = byte;
        } else if (!cmd_ready && rx_count - 1u < sizeof cmd_buf) {
            cmd_buf[rx_count - 1u] = byte;
        }
        if (rx_count < 255u) {
            rx_count++;
        }
    }
    if (isr & I2C_ISR_TXIS) {
        uint8_t p = reg_ptr;
        I2C1->TXDR = p < PWR_REG_SIZE ? ((const uint8_t *)snapshot)[p] : 0xFFu;
        if (p < 255u) {
            reg_ptr = (uint8_t)(p + 1u);
        }
    }
    if (isr & I2C_ISR_NACKF) {
        I2C1->ICR = I2C_ICR_NACKCF;
    }
    if (isr & I2C_ISR_STOPF) {
        I2C1->ICR = I2C_ICR_STOPCF;
        if (rx_count > 1u && !cmd_ready) {
            cmd_reg = write_reg;
            cmd_len = (uint8_t)(rx_count - 1u > sizeof cmd_buf ? sizeof cmd_buf : rx_count - 1u);
            cmd_ready = 1;
        }
        rx_count = 0;
    }
    if (isr & (I2C_ISR_BERR | I2C_ISR_ARLO | I2C_ISR_OVR)) {
        I2C1->ICR = I2C_ICR_BERRCF | I2C_ICR_ARLOCF | I2C_ICR_OVRCF;
    }
}

/* ---- I2C2: the private bus -------------------------------------------- */

static void priv_bus_init(void)
{
    RCC->APBRSTR1 |= RCC_APBRSTR1_I2C2RST;
    RCC->APBRSTR1 &= ~RCC_APBRSTR1_I2C2RST;
    RCC->APBENR1 |= RCC_APBENR1_I2C2EN;

    /* A reset mid-transfer can leave a target holding SDA low: clock it
     * free, then send a STOP, before handing the pins to the peripheral. */
    GPIOA->OTYPER |= (1u << 11) | (1u << 12);
    GPIOA->BSRR = (1u << 11) | (1u << 12);
    pin_pull(GPIOA, 11, PULL_NONE);
    pin_pull(GPIOA, 12, PULL_NONE);
    pin_mode(GPIOA, 11, MODE_OUTPUT);
    pin_mode(GPIOA, 12, MODE_OUTPUT);
    for (unsigned i = 0; i < 9u && (GPIOA->IDR & (1u << 12)) == 0u; i++) {
        GPIOA->BRR = 1u << 11;
        delay_us(5);
        GPIOA->BSRR = 1u << 11;
        delay_us(5);
    }
    GPIOA->BRR = 1u << 12;
    delay_us(5);
    GPIOA->BSRR = 1u << 12;
    delay_us(5);

    pin_i2c(GPIOA, 11);
    pin_i2c(GPIOA, 12);
    I2C2->TIMINGR = I2C_TIMING_100K;
    I2C2->CR1 = I2C_CR1_PE;
}

static void priv_reset_peripheral(void)
{
    I2C2->CR1 &= ~I2C_CR1_PE;
    while (I2C2->CR1 & I2C_CR1_PE) {
    }
    delay_us(2);
    I2C2->CR1 |= I2C_CR1_PE;
}

enum { XFER_OK = 0, XFER_NACK = -1, XFER_BUS = -2, XFER_TIMEOUT = -3 };

static int priv_wait(uint32_t flag, uint32_t t0)
{
    for (;;) {
        uint32_t isr = I2C2->ISR;
        if (isr & flag) {
            return XFER_OK;
        }
        if (isr & I2C_ISR_NACKF) {
            return XFER_NACK;
        }
        if (isr & (I2C_ISR_BERR | I2C_ISR_ARLO)) {
            return XFER_BUS;
        }
        if ((uint32_t)(ms - t0) > 3u) {
            return XFER_TIMEOUT;
        }
    }
}

/* Write wn bytes then (repeated start) read rn bytes. */
static int priv_xfer(uint8_t addr, const uint8_t *w, uint32_t wn, uint8_t *r, uint32_t rn)
{
    uint32_t t0 = ms;
    int rc = XFER_OK;

    while (I2C2->ISR & I2C_ISR_BUSY) {
        if ((uint32_t)(ms - t0) > 3u) {
            rc = XFER_TIMEOUT;
            goto fail;
        }
    }
    I2C2->ICR = I2C_ICR_STOPCF | I2C_ICR_NACKCF | I2C_ICR_BERRCF | I2C_ICR_ARLOCF;
    if (wn) {
        I2C2->CR2 = ((uint32_t)addr << 1) | (wn << I2C_CR2_NBYTES_Pos) |
                    (rn ? 0u : I2C_CR2_AUTOEND) | I2C_CR2_START;
        for (uint32_t i = 0; i < wn; i++) {
            if ((rc = priv_wait(I2C_ISR_TXIS, t0)) != XFER_OK) {
                goto fail;
            }
            I2C2->TXDR = w[i];
        }
        if ((rc = priv_wait(rn ? I2C_ISR_TC : I2C_ISR_STOPF, t0)) != XFER_OK) {
            goto fail;
        }
    }
    if (rn) {
        I2C2->CR2 = ((uint32_t)addr << 1) | I2C_CR2_RD_WRN | (rn << I2C_CR2_NBYTES_Pos) |
                    I2C_CR2_AUTOEND | I2C_CR2_START;
        for (uint32_t i = 0; i < rn; i++) {
            if ((rc = priv_wait(I2C_ISR_RXNE, t0)) != XFER_OK) {
                goto fail;
            }
            r[i] = (uint8_t)I2C2->RXDR;
        }
        if ((rc = priv_wait(I2C_ISR_STOPF, t0)) != XFER_OK) {
            goto fail;
        }
    }
    I2C2->ICR = I2C_ICR_STOPCF;
    return XFER_OK;

fail:
    if (rc == XFER_NACK) {
        /* The controller sends STOP on its own after a NACK. */
        (void)priv_wait(I2C_ISR_STOPF, ms);
        I2C2->ICR = I2C_ICR_NACKCF | I2C_ICR_STOPCF;
    } else {
        priv_reset_peripheral();
    }
    if (live.bus_errors < 0xFFFFu) {
        live.bus_errors++;
    }
    return rc;
}

static void device_seen(unsigned bit, int ok)
{
    if (ok) {
        live.devices |= (uint16_t)(1u << bit);
    } else {
        live.devices &= (uint16_t)~(1u << bit);
    }
}

/* INA226: big-endian 16-bit registers. */
static int ina_read(uint8_t reg, uint16_t *value)
{
    uint8_t b[2];
    int rc = priv_xfer(INA226_ADDR, &reg, 1, b, 2);
    if (rc == XFER_OK) {
        *value = (uint16_t)((b[0] << 8) | b[1]);
    }
    return rc;
}

static int ina_write(uint8_t reg, uint16_t value)
{
    uint8_t b[3] = {reg, (uint8_t)(value >> 8), (uint8_t)value};
    return priv_xfer(INA226_ADDR, b, 3, NULL, 0);
}

/* LTC3350: SMBus words, low byte first. */
static int ltc_read(uint8_t reg, uint16_t *value)
{
    uint8_t b[2];
    int rc = priv_xfer(LTC3350_ADDR, &reg, 1, b, 2);
    if (rc == XFER_OK) {
        *value = (uint16_t)(b[0] | (b[1] << 8));
    }
    return rc;
}

static uint8_t ina_ready;
static uint8_t ina_read_shunt;
static uint32_t ina_retry_at;

static void ina_poll(uint32_t now)
{
    uint16_t v;
    if (!ina_ready) {
        if ((int32_t)(now - ina_retry_at) < 0) {
            return;
        }
        ina_retry_at = now + 1000u;
        int ok = ina_read(0xFE, &v) == XFER_OK && v == INA226_MFG_ID &&
                 ina_write(0x00, INA226_CONFIG) == XFER_OK;
        device_seen(PWR_DEV_INA226, ok);
        if (ok) {
            live.ina_id = v;
            ina_ready = 1;
        }
        return;
    }
    if (ina_read_shunt) {
        int ok = ina_read(0x01, &v) == XFER_OK;
        if (ok) {
            int16_t shunt = (int16_t)v;
            live.ina_shunt = shunt;
            if (shunt > live.ina_shunt_max) {
                live.ina_shunt_max = shunt;
            }
        }
        device_seen(PWR_DEV_INA226, ok);
        ina_ready = (uint8_t)ok;
    } else {
        int ok = ina_read(0x02, &v) == XFER_OK;
        if (ok) {
            live.ina_bus = v;
            if (v < live.ina_bus_min) {
                live.ina_bus_min = v;
            }
            if (v > live.ina_bus_max) {
                live.ina_bus_max = v;
            }
            if (live.ina_samples < 0xFFFFFFFFu) {
                live.ina_samples++;
            }
        }
        device_seen(PWR_DEV_INA226, ok);
        ina_ready = (uint8_t)ok;
    }
    ina_read_shunt ^= 1u;
}

static unsigned ltc_index;

static void ltc_poll_one(void)
{
    uint16_t v;
    int ok = ltc_read(ltc_regs[ltc_index], &v) == XFER_OK;
    if (ok) {
        live.ltc[ltc_index] = v;
    }
    device_seen(PWR_DEV_LTC3350, ok);
    ltc_index = (ltc_index + 1u) % PWR_LTC_COUNT;
}

/* ---- ADC ---------------------------------------------------------------- */

static void adc_init(void)
{
    RCC->APBRSTR2 |= RCC_APBRSTR2_ADCRST;
    RCC->APBRSTR2 &= ~RCC_APBRSTR2_ADCRST;
    RCC->APBENR2 |= RCC_APBENR2_ADCEN;

    ADC1->CFGR2 = ADC_CFGR2_CKMODE_0; /* PCLK / 2 = 8 MHz */
    ADC1->CR = ADC_CR_ADVREGEN;
    delay_us(50);                     /* tADCVREG_STUP is 20 us */
    ADC1->CR |= ADC_CR_ADCAL;
    while (ADC1->CR & ADC_CR_ADCAL) {
    }
    delay_us(5);
    ADC1->CFGR1 = 0;   /* 12-bit, right-aligned, single sequence, ascending */
    ADC1->SMPR = 7u;   /* 160.5 cycles (20 us): VIN_SENSE is a 130k source, VREFINT needs 4 us */
    ADC1_COMMON->CCR |= ADC_CCR_VREFEN;
    ADC1->ISR = ADC_ISR_ADRDY;
    ADC1->CR |= ADC_CR_ADEN;
    while ((ADC1->ISR & ADC_ISR_ADRDY) == 0u) {
    }
    ADC1->ISR = ADC_ISR_CCRDY;
    ADC1->CHSELR = ADC_CHSELR_CHSEL0 | ADC_CHSELR_CHSEL4 | ADC_CHSELR_CHSEL13;
    while ((ADC1->ISR & ADC_ISR_CCRDY) == 0u) {
    }
    live.vrefint_cal = *(const volatile uint16_t *)VREFINT_CAL_ADDR;
}

static void adc_stop(void)
{
    ADC1->CR |= ADC_CR_ADDIS;
    for (uint32_t t0 = ms; (ADC1->CR & ADC_CR_ADEN) && (uint32_t)(ms - t0) <= 2u;) {
    }
    RCC->APBRSTR2 |= RCC_APBRSTR2_ADCRST; /* regulator and VREFINT buffer off too */
    RCC->APBRSTR2 &= ~RCC_APBRSTR2_ADCRST;
    ADC1_COMMON->CCR = 0;
    RCC->APBENR2 &= ~RCC_APBENR2_ADCEN;
}

/* One sequence: PA0 (VIN_SENSE), PA4 (PI_3V3_SENSE), VREFINT. */
static int adc_sample(uint16_t out[3])
{
    ADC1->ISR = ADC_ISR_EOC | ADC_ISR_EOS | ADC_ISR_OVR;
    ADC1->CR |= ADC_CR_ADSTART;
    for (unsigned i = 0; i < 3u; i++) {
        uint32_t t0 = ms;
        while ((ADC1->ISR & ADC_ISR_EOC) == 0u) {
            if ((uint32_t)(ms - t0) > 2u) {
                return 0;
            }
        }
        out[i] = (uint16_t)ADC1->DR;
    }
    return 1;
}

/* VREFINT against its factory reading gives VDDA; everything scales with it. */
static uint16_t to_mv(uint32_t raw, uint32_t vref, uint32_t num, uint32_t den)
{
    if (vref == 0u) {
        return SUP_UNKNOWN;
    }
    uint32_t vdda = 3000u * live.vrefint_cal / vref;
    if (vdda < 2800u || vdda > 3700u) {
        return SUP_UNKNOWN; /* the reference or the ADC is not to be trusted */
    }
    return (uint16_t)(raw * vdda / 4095u * num / den);
}

#define VIN_NUM 23u /* R3 1M over R4 150k: 1150 / 150 */
#define VIN_DEN 3u

static uint32_t adc_sum[3];
static unsigned adc_count;
static uint8_t adc_failures;
static uint16_t vin_fast;

static void adc_forget(void)
{
    adc_sum[0] = adc_sum[1] = adc_sum[2] = 0;
    adc_count = 0;
}

static void adc_poll(void)
{
    uint16_t s[3];
    if (!adc_sample(s)) {
        if (adc_failures < 20u) {
            adc_failures++;
        } else {
            vin_fast = SUP_UNKNOWN;
            live.vin_mv = SUP_UNKNOWN;
            live.pi3v3_mv = SUP_UNKNOWN;
        }
        return;
    }
    adc_failures = 0;
    if (s[0] < live.adc_vin_min) {
        live.adc_vin_min = s[0];
    }
    if (s[0] > live.adc_vin_max) {
        live.adc_vin_max = s[0];
    }
    vin_fast = to_mv(s[0], s[2], VIN_NUM, VIN_DEN);
    live.pi3v3_mv = to_mv(s[1], s[2], 1, 1);
    for (unsigned i = 0; i < 3u; i++) {
        adc_sum[i] += s[i];
    }
    if (++adc_count == PWR_ADC_MEAN) {
        live.adc_vin = (uint16_t)(adc_sum[0] / PWR_ADC_MEAN);
        live.adc_pi3v3 = (uint16_t)(adc_sum[1] / PWR_ADC_MEAN);
        live.adc_vrefint = (uint16_t)(adc_sum[2] / PWR_ADC_MEAN);
        live.vin_mv = to_mv(live.adc_vin, live.adc_vrefint, VIN_NUM, VIN_DEN);
        adc_forget();
    }
}

/* A full mean at once: at start, and at each wake-up while parked. */
static void adc_read_now(void)
{
    adc_forget();
    for (unsigned i = 0; i < PWR_ADC_MEAN; i++) {
        adc_poll();
    }
}

/* ---- Stop 1 and the watchdog -------------------------------------------- */

/* LSI / 64 is about 500 Hz, so 4000 counts are about 8 s: four parked naps.
 * It keeps counting in Stop (OPTR IWDG_STOP is 1, the factory setting). */
static void iwdg_start(void)
{
    IWDG->KR = 0xCCCCu;
    IWDG->KR = 0x5555u;
    IWDG->PR = 4u;
    IWDG->RLR = 4000u;
    for (uint32_t t0 = ms; IWDG->SR != 0u && (uint32_t)(ms - t0) < 100u;) {
    }
    IWDG->KR = 0xAAAAu;
}

static void iwdg_feed(void)
{
    IWDG->KR = 0xAAAAu;
}

#define NAP_MS 2000u

static void nap_init(void)
{
    RCC->APBENR1 |= RCC_APBENR1_PWREN | RCC_APBENR1_LPTIM1EN;
    RCC->CSR |= RCC_CSR_LSION;
    while ((RCC->CSR & RCC_CSR_LSIRDY) == 0u) {
    }
    RCC->CCIPR = (RCC->CCIPR & ~RCC_CCIPR_LPTIM1SEL) | RCC_CCIPR_LPTIM1SEL_0; /* LSI */
    PWR->CR1 = (PWR->CR1 & ~PWR_CR1_LPMS) | PWR_CR1_LPMS_0;                   /* Stop 1 */
}

/* Stop 1 until RXD or SW1 falls, or NAP_MS passes. SysTick stops with the
 * clocks, so LPTIM1 (LSI / 32, about 1 kHz) says how long it was. */
static void nap(void)
{
    adc_stop();
    RCC->APBRSTR1 |= RCC_APBRSTR1_LPTIM1RST; /* start clean: a stale flag would end the nap */
    RCC->APBRSTR1 &= ~RCC_APBRSTR1_LPTIM1RST;
    LPTIM1->CFGR = LPTIM_CFGR_PRESC_2 | LPTIM_CFGR_PRESC_0;
    LPTIM1->IER = LPTIM_IER_ARRMIE;
    LPTIM1->CR = LPTIM_CR_ENABLE;
    LPTIM1->ARR = NAP_MS - 1u;
    for (uint32_t t0 = ms; (LPTIM1->ISR & LPTIM_ISR_ARROK) == 0u && (uint32_t)(ms - t0) < 5u;) {
    }
    LPTIM1->CR = LPTIM_CR_ENABLE | LPTIM_CR_SNGSTRT;

    /* With PRIMASK set a pending interrupt still ends WFI, but no handler runs. */
    __disable_irq();
    SysTick->CTRL &= ~SysTick_CTRL_ENABLE_Msk;
    SCB->ICSR = SCB_ICSR_PENDSTCLR_Msk;
    NVIC_ClearPendingIRQ(EXTI4_15_IRQn);
    NVIC_ClearPendingIRQ(LPTIM1_IRQn);
    NVIC_EnableIRQ(EXTI4_15_IRQn);
    NVIC_EnableIRQ(LPTIM1_IRQn);
    if ((EXTI->FPR1 & (EDGE_RXD | EDGE_BUTTON)) == 0u) {
        SCB->SCR |= SCB_SCR_SLEEPDEEP_Msk;
        __DSB();
        __WFI();
        __ISB();
        SCB->SCR &= ~SCB_SCR_SLEEPDEEP_Msk;
    }
    uint32_t slept = NAP_MS;
    if ((LPTIM1->ISR & LPTIM_ISR_ARRM) == 0u) {
        uint32_t a, b = LPTIM1->CNT; /* another clock domain: read until two agree */
        do {
            a = b;
            b = LPTIM1->CNT;
        } while (a != b);
        slept = a;
    }
    NVIC_DisableIRQ(EXTI4_15_IRQn);
    NVIC_DisableIRQ(LPTIM1_IRQn);
    RCC->APBRSTR1 |= RCC_APBRSTR1_LPTIM1RST;
    RCC->APBRSTR1 &= ~RCC_APBRSTR1_LPTIM1RST;
    NVIC_ClearPendingIRQ(LPTIM1_IRQn);
    ms += slept;
    SysTick->CTRL |= SysTick_CTRL_ENABLE_Msk;
    __enable_irq();
    adc_init();
}

/* ---- Commands from the Pi --------------------------------------------- */

static void trackers_clear(void)
{
    live.ina_bus_min = 0xFFFFu;
    live.ina_bus_max = 0;
    live.ina_shunt_max = INT16_MIN;
    live.ina_samples = 0;
    live.adc_vin_min = 0xFFFFu;
    live.adc_vin_max = 0;
    live.button_presses = 0;
}

static void enter_bootloader(void)
{
    /* Let go of the Pi's bus first, so it sees 0x2E vanish before 0x56
     * appears. startup.c makes the jump after the reset. */
    I2C1->CR1 = 0;
    NVIC_DisableIRQ(I2C1_IRQn);
    pwr_boot_request = PWR_BOOT_REQUEST_MAGIC;
    __DSB();
    NVIC_SystemReset();
}

static void handle_command(void)
{
    if (!cmd_ready) {
        return;
    }
    uint8_t buf[sizeof cmd_buf];
    uint8_t len = cmd_len;
    for (unsigned i = 0; i < len; i++) {
        buf[i] = cmd_buf[i];
    }
    uint8_t reg = cmd_reg;
    cmd_ready = 0;

    if (reg != PWR_REG_COMMAND || len == 0u) {
        return;
    }
    if (buf[0] == PWR_CMD_CLEAR_TRACKERS) {
        trackers_clear();
    } else if (buf[0] == PWR_CMD_BOOTLOADER && len == 4u) {
        static const char key[] = PWR_CMD_BOOTLOADER_KEY;
        if (buf[1] == (uint8_t)key[0] && buf[2] == (uint8_t)key[1] && buf[3] == (uint8_t)key[2]) {
            enter_bootloader();
        }
    } else if (buf[0] == PWR_CMD_HEARTBEAT && len == 3u) {
        sup_heartbeat(&sup, ms, (uint16_t)(buf[1] | (buf[2] << 8)));
    } else if (buf[0] == PWR_CMD_GOING_DOWN && len == 5u && buf[1] <= PWR_DOWN_REBOOT) {
        static const char key[] = PWR_CMD_GOING_DOWN_KEY;
        if (buf[2] == (uint8_t)key[0] && buf[3] == (uint8_t)key[1] && buf[4] == (uint8_t)key[2]) {
            sup_going_down(&sup, ms, buf[1]);
        }
    }
}

/* ---- Main ---------------------------------------------------------------- */

static uint16_t ltc_mirror(uint8_t reg)
{
    for (unsigned i = 0; i < PWR_LTC_COUNT; i++) {
        if (ltc_regs[i] == reg) {
            return live.ltc[i];
        }
    }
    return 0;
}

static void publish(uint32_t now)
{
    live.state = sup.state;
    live.wake = sup.wake;
    live.off_cause = sup.off_cause;
    live.flags = sup.flags;
    live.state_s = sup.state_s;
    live.parked_s = sup.parked_s;
    live.on_count = sup.on_count;
    live.watchdog_cuts = sup.wd_cuts;
    live.dip_count = sup.dips;
    live.refused_wakes = sup.refusals;
    live.watchdog_s = sup.wd_s;
    live.watchdog_left = sup_watchdog_left(&sup, now);
    live.vin_parked_min = sup.vin_min;
    live.can_quiet_s = (uint16_t)(sup.quiet_ms / 1000u > 0xFFFFu ? 0xFFFFu : sup.quiet_ms / 1000u);
    live.crank_count = sup.cranks;
    live.crank_age_s = sup.crank_age_s;
    live.history_count = sup.history_n;
    live.history_s = sup.history_s;
    for (unsigned i = 0; i < PWR_CRANK_WORDS; i++) {
        live.cranks[i] = sup.crank[i / 4u][i % 4u];
    }
    for (unsigned i = 0; i < PWR_HISTORY_COUNT; i++) {
        live.history[i] = sup.history[i];
    }
}

/* The Pi's bus held low for this long, with the Pi running, is a wedged bus. */
#define BUS_STUCK_MS 5000u

static uint32_t bus_free_at;
static uint8_t pi_is_off, can_listening;
static uint32_t pi_on_at;

/* One supervisor step: sample, decide, drive the pins. Returns may_sleep. */
static int supervise(uint32_t now, uint8_t button)
{
    struct sup_in in;
    struct sup_out out;
    uint32_t edges = EXTI->FPR1 & (EDGE_RXD | EDGE_BUTTON);
    EXTI->FPR1 = edges; /* clear first, then look: a later edge stays latched */

    if (!pi_bus_on || (GPIOB->IDR & (3u << 6)) == (3u << 6)) {
        bus_free_at = now;
    }
    in.now = now;
    in.vin = live.vin_mv;
    in.vin_fast = vin_fast;
    in.pi3v3 = live.pi3v3_mv;
    in.pi_ma = SUP_UNKNOWN;
    if (live.devices & (1u << PWR_DEV_INA226)) { /* 2.5 uV over 5 mOhm: 0.5 mA per count */
        in.pi_ma = live.ina_shunt < 0 ? 0u : (uint16_t)(live.ina_shunt / 2);
    }
    in.bank = SUP_UNKNOWN;
    if (live.devices & (1u << PWR_DEV_LTC3350)) { /* meas_vcap, 1.476 mV per count */
        uint32_t mv = (uint32_t)ltc_mirror(0x26) * 1476u / 1000u;
        in.bank = (uint16_t)(mv > 60000u ? 0u : mv);
    }
    in.pfo_low = (GPIOB->IDR & (1u << 8)) == 0u;
    in.can_edge = (edges & EDGE_RXD) != 0u;
    in.can_low = (GPIOB->IDR & (1u << 4)) == 0u;
    in.button = button;
    in.bus_stuck = (uint32_t)(now - bus_free_at) >= BUS_STUCK_MS;

    sup_step(&sup, &in, &out);

    power_fail(out.power_fail);
    if (out.pi_off && !pi_is_off) {
        pi_bus_stop();
        can_to_sleep();
        (void)ina_write(0x00, INA226_OFF);
        ina_ready = 0;
        device_seen(PWR_DEV_INA226, 0);
        pi_5v(0);
    } else if (!out.pi_off && pi_is_off) {
        pi_5v(1);
        pi_on_at = now;
        can_listening = 0;
        ina_retry_at = now;
        ina_read_shunt = 0;
    }
    pi_is_off = out.pi_off;

    if (!pi_is_off) {
        /* The transceiver runs from the buck: wake it once that is up. */
        if (!can_listening && (GPIOC->IDR & (1u << 14)) && (uint32_t)(now - pi_on_at) >= 50u) {
            can_listen();
            can_listening = 1;
        }
        if (!pi_bus_on && live.pi3v3_mv != SUP_UNKNOWN && live.pi3v3_mv > SUP_PI_UP_MV) {
            pi_bus_init();
        } else if (pi_bus_on && live.pi3v3_mv < SUP_PI_DOWN_MV) {
            pi_bus_stop();
        }
    }
    publish(now);
    return out.may_sleep;
}

int main(void)
{
    clock_init();

    live.reset_flags = RCC->CSR;
    RCC->CSR |= RCC_CSR_RMVF;

    /* The option-byte loader set PROGEMPTY when it found the flash blank; it
     * stays set until the next OBL, and with it a pin reset with BOOT0 low
     * still lands in the bootloader (AN2606 pattern 11). Clear it so a reset
     * comes back here. */
    if (FLASH->ACR & FLASH_ACR_PROGEMPTY) {
        FLASH->ACR &= ~FLASH_ACR_PROGEMPTY;
    }

    live.magic[0] = 'C';
    live.magic[1] = 'P';
    live.magic[2] = 'W';
    live.magic[3] = 'R';
    live.fw_major = PWR_FW_MAJOR;
    live.fw_minor = PWR_FW_MINOR;
    live.board_major = PWR_BOARD_MAJOR;
    live.board_minor = PWR_BOARD_MINOR;
    live.build_id = BUILD_ID;
    live.optr = FLASH->OPTR;
    trackers_clear();

    gpio_init();
    edges_init();
    adc_init();
    adc_read_now();
    priv_bus_init();
    pi_bus_init();
    nap_init();
    iwdg_start();
    sup_init(&sup, ms);
    pi_on_at = ms;
    bus_free_at = ms;

    uint32_t last_ltc = 0, last_10ms = 0, last_second = 0, passes = 0;
    uint8_t button_stable = 0, button_count = 0;

    for (;;) {
        uint32_t now = ms;
        int may_sleep = 0;
        iwdg_feed();

        if (!pi_is_off) {
            ina_poll(now);
        }
        if (now - last_ltc >= 5u) {
            last_ltc = now;
            ltc_poll_one();
        }
        if (now - last_10ms >= 10u) {
            last_10ms = now;
            adc_poll();
            uint8_t pressed = (GPIOA->IDR & (1u << 5)) == 0u;
            if (pressed != button_stable) {
                if (++button_count >= 3u) {
                    button_stable = pressed;
                    button_count = 0;
                    if (pressed && live.button_presses < 0xFFFFu) {
                        live.button_presses++;
                    }
                }
            } else {
                button_count = 0;
            }
            may_sleep = supervise(now, button_stable) && button_count == 0u;
        }
        live.inputs = read_inputs(button_stable);

        passes++;
        if (now - last_second >= 1000u) {
            last_second = now;
            live.loop_hz = (uint16_t)(passes > 0xFFFFu ? 0xFFFFu : passes);
            passes = 0;
        }
        live.uptime_ms = now;

        /* LEDs: both on for the first second (lamp test); then green blinks
         * 100 ms a second, or stays on while the button is held, and red is
         * on while the input has failed or the INA226 or LTC3350 is not
         * answering. With the Pi off, green is on only while the MCU is awake:
         * a faint wink every nap. */
        uint32_t all = (1u << PWR_DEV_INA226) | (1u << PWR_DEV_LTC3350);
        int lamp_test = now < 1000u;
        int green = lamp_test || button_stable || pi_is_off || (now % 1000u) < 100u;
        int red = lamp_test || sup.state == PWR_STATE_DIP || sup.state == PWR_STATE_HOLDUP ||
                  (!pi_is_off && (live.devices & all) != all);
        GPIOA->BSRR = (green ? (1u << 6) : (1u << (6 + 16))) | (red ? (1u << 7) : (1u << (7 + 16)));

        barrier();
        handle_command();

        if (may_sleep) {
            GPIOA->BRR = (1u << 6) | (1u << 7);
            nap();
            adc_read_now();
        }
    }
}
