// Support for extracting the hardware chip id on rp2040
//
// Copyright (C) 2019-2024  Kevin O'Connor <kevin@koconnor.net>
//
// This file may be distributed under the terms of the GNU GPLv3 license.

#include <string.h> // memcpy, memset
#include "autoconf.h" // CONFIG_USB_SERIAL_NUMBER_CHIPID
#include "board/canserial.h" // canserial_set_uuid
#include "compiler.h" // barrier
#include "generic/usb_cdc.h" // usb_fill_serial
#include "generic/usbstd.h" // usb_string_descriptor
#include "hardware/regs/addressmap.h" // XIP_BASE
#include "hardware/structs/rosc.h" // rosc_hw
#include "internal.h" // bootrom_read_unique_id
#include "sched.h" // DECL_INIT

#define CHIP_UID_LEN 8

static struct {
    struct usb_string_descriptor desc;
    uint16_t data[CHIP_UID_LEN * 2];
} cdc_chipid;

struct usb_string_descriptor *
usbserial_get_serialid(void)
{
    return &cdc_chipid.desc;
}


/****************************************************************
 * Chip id stored in reserved flash sector
 ****************************************************************/

// The id is stored followed by its inverse in the last sector of flash
#define CHIPID_STORE_OFFSET (CONFIG_FLASH_SIZE - 4096)
#define CHIPID_STORE_LEN (CHIP_UID_LEN * 2)

static int
chipid_store_valid(const uint8_t *s)
{
    int i;
    for (i = 0; i < CHIP_UID_LEN; i++)
        if (s[i] != (uint8_t)~s[i + CHIP_UID_LEN])
            return 0;
    return 1;
}

// Return a random bit from the ring oscillator. Samples taken in quick
// succession are correlated, so wait (around 40us) between each sample.
// Von Neumann debiasing is used on each pair of samples.
static int
rosc_random_bit(void)
{
    int i, j, prev = 0;
    for (i = 0; i < 32; i++) {
        for (j = 0; j < 2048; j++)
            barrier();
        int bit = rosc_hw->randombit & 1;
        if (i & 1 && bit != prev)
            return prev;
        prev = bit;
    }
    return 0;
}

static void
chipid_from_flash_store(uint8_t *id)
{
    const uint8_t *s = (void*)(XIP_BASE + CHIPID_STORE_OFFSET);
    if (!chipid_store_valid(s)) {
        // Only write to blank flash
        int i;
        for (i = 0; i < CHIPID_STORE_LEN; i++)
            if (s[i] != 0xff)
                return;
        // Generate a random id (mixed with the flash chip id)
        static uint8_t page[256] __aligned(4);
        memset(page, 0xff, sizeof(page));
        memcpy(page, id, CHIP_UID_LEN);
        for (i = 0; i < CHIP_UID_LEN * 8; i++)
            page[i / 8] ^= rosc_random_bit() << (i % 8);
        for (i = 0; i < CHIP_UID_LEN; i++)
            page[i + CHIP_UID_LEN] = ~page[i];
        bootrom_flash_program(CHIPID_STORE_OFFSET, page, sizeof(page));
        barrier();
        if (!chipid_store_valid(s))
            // Write failed - use flash chip id
            return;
    }
    memcpy(id, s, CHIP_UID_LEN);
}

void
chipid_init(void)
{
    if (!(CONFIG_USB_SERIAL_NUMBER_CHIPID || CONFIG_CANBUS))
        return;

    uint8_t data[CHIP_UID_LEN] = {};
    bootrom_read_unique_id(data, sizeof(data));
    if (CONFIG_RP2040_CHIPID_FLASH_SECTOR)
        chipid_from_flash_store(data);

    if (CONFIG_USB_SERIAL_NUMBER_CHIPID)
        usb_fill_serial(&cdc_chipid.desc, ARRAY_SIZE(cdc_chipid.data), data);
    if (CONFIG_CANBUS)
        canserial_set_uuid(data, CHIP_UID_LEN);
}
DECL_INIT(chipid_init);
