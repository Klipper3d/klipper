// Support for ADS122C04 ADC Chip
//
// Copyright (C) 2024 Gareth Farrington <gareth@waves.ky>
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include <stdint.h>
#include "basecmd.h" // oid_alloc
#include "board/irq.h" // irq_disable
#include "board/gpio.h" // gpio_in_read
#include "board/misc.h" // timer_read_time
#include "command.h" // DECL_COMMAND
#include "i2ccmds.h" // i2c_dev_read
#include "sched.h" // sched_add_timer
#include "sensor_bulk.h" // sensor_bulk_report
#include "trigger_analog.h" // trigger_analog_update

// ADS122C04 registers used in internal operations
#define ADS_REG_STATUS    0x03        // Status register (reg#3, index within RREG/WREG)

// DRDY synchronization modes
enum {
    ADS_DRDY_GPIO = 0,      // External nDRDY pin — hardware gate
    ADS_DRDY_REGISTER       // Poll STATUS_REG[7] over I2C
};

struct ads122c04_adc {
    struct timer timer;
    uint32_t rest_ticks;
    struct gpio_in data_ready;
    uint8_t drdy_mode;
    struct i2cdev_s *i2c;
    uint8_t flags;
    uint8_t single_shot;
    struct sensor_bulk sb;
    struct trigger_analog *ta;
};

// Flag types
enum {
    ADS_PENDING = 1 << 0, ADS_OVERFLOW = 1 << 1
};

// Internal errors transmitted in sample reports
enum {
    SE_READ_TOO_LONG = 1,
    SE_READ_FAILED = 2
};

DECL_ENUMERATION("ads122c04_error:", "READ_TOOK_TOO_LONG",
                 SE_READ_TOO_LONG);
DECL_ENUMERATION("ads122c04_error:", "READ_FAILED", SE_READ_FAILED);

#define BYTES_PER_SAMPLE 4

static struct task_wake wake_ads122c04;

/****************************************************************
 * ADS122C04 Sensor Support
 ****************************************************************/

// Read STATUS_REG[7] via RREG command — returns 1 if data ready
static int
ads122c04_poll_status_reg(struct ads122c04_adc *adc)
{
    // RREG status: register index is 3 (STATUS_REG), so RREG cmd = 0x0 | ((reg&0x0f)<<4)
    static uint8_t rreg_status_cmd = 0x03;  // RREG for reg#3
    uint8_t status_byte = 0;
    int ret = i2c_dev_read(adc->i2c, sizeof(rreg_status_cmd),
                           &rreg_status_cmd, sizeof(status_byte), &status_byte);
    return (ret == I2C_BUS_SUCCESS && (status_byte & 0x80)) ? 1 : 0;
}

static int
ads122c04_is_data_ready(struct ads122c04_adc *ads122c04)
{
    if (ads122c04->drdy_mode == ADS_DRDY_GPIO)
        return gpio_in_read(ads122c04->data_ready) == 0;
    // Register-poll mode
    return ads122c04_poll_status_reg(ads122c04);
}

// Event handler that wakes wake_ads122c04() periodically
static uint_fast8_t
ads122c04_event(struct timer *timer)
{
    struct ads122c04_adc *ads122c04 = container_of(timer,
                struct ads122c04_adc, timer);
    uint32_t rest_ticks = ads122c04->rest_ticks;
    if (ads122c04->flags & ADS_PENDING) {
        ads122c04->sb.possible_overflows++;
        ads122c04->flags |= ADS_OVERFLOW;
        rest_ticks *= 4;
    } else if (ads122c04_is_data_ready(ads122c04)) {
        ads122c04->flags |= ADS_PENDING;
        sched_wake_task(&wake_ads122c04);
        /* In GPIO mode multiply by 8 to avoid hammering I2C;
         * register-poll does its own I2C access so a smaller
         * multiplier keeps latency tighter at the cost of bus load. */
        if (ads122c04->drdy_mode == ADS_DRDY_GPIO)
            rest_ticks *= 8;
        else
            rest_ticks *= 2;
    }
    ads122c04->timer.waketime += rest_ticks;
    return SF_RESCHEDULE;
}

// Add a measurement to the buffer
static void
add_sample(struct ads122c04_adc *ads122c04, uint8_t oid
           , uint_fast32_t counts)
{
    ads122c04->sb.data[ads122c04->sb.data_count] = counts;
    ads122c04->sb.data[ads122c04->sb.data_count + 1] = counts >> 8;
    ads122c04->sb.data[ads122c04->sb.data_count + 2] = counts >> 16;
    ads122c04->sb.data[ads122c04->sb.data_count + 3] = counts >> 24;
    ads122c04->sb.data_count += BYTES_PER_SAMPLE;

    if ((ads122c04->sb.data_count + BYTES_PER_SAMPLE) >
            ARRAY_SIZE(ads122c04->sb.data)) {
        sensor_bulk_report(&ads122c04->sb, oid);
    }
}

// ADS122C04 ADC query
static void
ads122c04_read_adc(struct ads122c04_adc *ads122c04, uint8_t oid)
{
    // RDATA command: read 24 bit conversion result (MSB first)
    static const uint8_t RDATA_CMD = 0x10;
    uint8_t msg[3] = {0, 0, 0};
    int ret = i2c_dev_read(ads122c04->i2c, sizeof(RDATA_CMD),
                           (uint8_t *)&RDATA_CMD, sizeof(msg), msg);
    uint8_t flags = ads122c04->flags;
    ads122c04->flags &= ~(ADS_PENDING | ADS_OVERFLOW);
    barrier();

    uint32_t counts;
    if (ret != I2C_BUS_SUCCESS) {
        // I2C transfer failed; report an error status instead of using
        // possibly-invalid sample data
        trigger_analog_note_error(ads122c04->ta, SE_READ_FAILED);
        counts = (uint32_t)SE_READ_FAILED << 24;
    } else if (flags & ADS_OVERFLOW) {
        // Previous sample took too long to read
        trigger_analog_note_error(ads122c04->ta, SE_READ_TOO_LONG);
        counts = (uint32_t)SE_READ_TOO_LONG << 24;
    } else {
        // create 24 bit int from bytes
        counts = ((uint32_t)msg[0] << 16)
               | ((uint32_t)msg[1] << 8)
               | ((uint32_t)msg[2]);

        // extend 2's complement 24 bits to 32bits
        if (counts & 0x800000)
            counts |= 0xFF000000;

        // endstop is optional, report if enabled and no errors
        trigger_analog_update(ads122c04->ta, counts);
    }

    // In single-shot mode the ADC returns to standby after each conversion;
    // issue START/SYNC so the next DRDY edge produces the next conversion.
    if (ads122c04->single_shot) {
        static const uint8_t START_SYNC_CMD = 0x08;
        int wret = i2c_dev_write(ads122c04->i2c, sizeof(START_SYNC_CMD),
                                 (uint8_t *)&START_SYNC_CMD);
        if (wret != I2C_BUS_SUCCESS)
            trigger_analog_note_error(ads122c04->ta, SE_READ_FAILED);
    }

    add_sample(ads122c04, oid, counts);
}

// Create an ads122c04 sensor
void
command_config_ads122c04(uint32_t *args)
{
    struct ads122c04_adc *ads122c04 = oid_alloc(args[0]
                , command_config_ads122c04, sizeof(*ads122c04));
    ads122c04->timer.func = ads122c04_event;
    ads122c04->flags = 0;
    ads122c04->i2c = i2cdev_oid_lookup(args[1]);
    ads122c04->data_ready = gpio_in_setup(args[2], 0);
    ads122c04->drdy_mode = (uint8_t)(args[4] != 0);
    ads122c04->single_shot = args[3];
}
DECL_COMMAND(command_config_ads122c04, "config_ads122c04 oid=%c"
    " i2c_oid=%c data_ready_pin=%u single_shot=%c drdy_mode=%c");

void
ads122c04_attach_trigger_analog(uint32_t *args)
{
    uint8_t oid = args[0];
    struct ads122c04_adc *ads122c04 = oid_lookup(oid,
                command_config_ads122c04);
    ads122c04->ta = trigger_analog_oid_lookup(args[1]);
}
#if CONFIG_WANT_TRIGGER_ANALOG
DECL_COMMAND(ads122c04_attach_trigger_analog,
    "ads122c04_attach_trigger_analog oid=%c trigger_analog_oid=%c");
#endif

// start/stop capturing ADC data
void
command_query_ads122c04(uint32_t *args)
{
    uint8_t oid = args[0];
    struct ads122c04_adc *ads122c04 = oid_lookup(oid,
                command_config_ads122c04);
    sched_del_timer(&ads122c04->timer);
    ads122c04->flags = 0;
    ads122c04->rest_ticks = args[1];
    if (!ads122c04->rest_ticks) {
        // End measurements
        return;
    }
    // Start new measurements
    sensor_bulk_reset(&ads122c04->sb);
    irq_disable();
    ads122c04->timer.waketime = (timer_read_time()
                                 + ads122c04->rest_ticks);
    sched_add_timer(&ads122c04->timer);
    irq_enable();
}
DECL_COMMAND(command_query_ads122c04,
             "query_ads122c04 oid=%c rest_ticks=%u");

void
command_query_ads122c04_status(const uint32_t *args)
{
    uint8_t oid = args[0];
    struct ads122c04_adc *ads122c04 = oid_lookup(oid,
                command_config_ads122c04);
    irq_disable();
    const uint32_t start_t = timer_read_time();
    uint8_t is_data_ready = ads122c04_is_data_ready(ads122c04);
    irq_enable();
    uint8_t pending_bytes = is_data_ready ? BYTES_PER_SAMPLE : 0;
    sensor_bulk_status(&ads122c04->sb, oid, start_t, 0, pending_bytes);
}
DECL_COMMAND(command_query_ads122c04_status,
             "query_ads122c04_status oid=%c");

// Background task that performs measurements
void
ads122c04_capture_task(void)
{
    if (!sched_check_wake(&wake_ads122c04))
        return;
    uint8_t oid;
    struct ads122c04_adc *ads122c04;
    foreach_oid(oid, ads122c04, command_config_ads122c04) {
        if (ads122c04->flags & ADS_PENDING)
            ads122c04_read_adc(ads122c04, oid);
    }
}
DECL_TASK(ads122c04_capture_task);
