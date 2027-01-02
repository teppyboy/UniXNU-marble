// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "MarbleCameraPm8008.h"

// Freestanding C11 (no libc, no allocation). Host-testable through the io
// vtable. Protocol follows the vendor qcom_pm8008-regulator driver:
//   chip enable: MISC_BASE 0x900 + 0x50 = 0x950, bit 0
//   LDO base:    0x4000 + (n - 1) * 0x100
//   VSET:        base + 0x40, 16-bit little-endian millivolts (rounded up to
//                an 8 mV step), VSET_VALID readable at base + 0x42
//   MODE_CTL1:   base + 0x45, bits 2:0 = 7 (normal power mode)
//   ENABLE:      base + 0x46, bit 7
//   STATUS1:     base + 0x08, bit 7 = VREG_READY
// Enable waits 20 us + VREG ramp time and retries VREG_READY ten times.
// Live hardware verification pending.

#define MARBLE_PM8008_STARTUP_DELAY_US 20u
#define MARBLE_PM8008_STEPPER_RATE 38400u /* uV/us, DEFAULT_VOLTAGE_STEPPER_RATE */
#define MARBLE_PM8008_READY_ATTEMPTS 10u
#define MARBLE_PM8008_VSET_STEP_MV 8u
#define MARBLE_PM8008_VSET_MAX_MV 3400u
#define MARBLE_PM8008_VSET_MIN_MV 528u

static int pm_write(struct marble_camera_pm8008 *p, uint8_t addr, uint16_t reg,
                    const uint8_t *data, uint8_t len)
{
    if (!p->io.write)
        return MARBLE_PM8008_ERR_IO;
    return p->io.write(p->io.context, addr, reg, data, len) == 0
               ? MARBLE_PM8008_OK
               : MARBLE_PM8008_ERR_IO;
}

static int pm_read(struct marble_camera_pm8008 *p, uint8_t addr, uint16_t reg,
                   uint8_t *data, uint8_t len)
{
    if (!p->io.read)
        return MARBLE_PM8008_ERR_IO;
    return p->io.read(p->io.context, addr, reg, data, len) == 0
               ? MARBLE_PM8008_OK
               : MARBLE_PM8008_ERR_IO;
}

static int pm_write8(struct marble_camera_pm8008 *p, uint8_t addr, uint16_t reg,
                     uint8_t value)
{
    return pm_write(p, addr, reg, &value, 1);
}

static int pm_update8(struct marble_camera_pm8008 *p, uint8_t addr, uint16_t reg,
                      uint8_t mask, uint8_t value)
{
    uint8_t current = 0;
    const int rc = pm_read(p, addr, reg, &current, 1);
    if (rc != MARBLE_PM8008_OK)
        return rc;
    const uint8_t next = (uint8_t)((current & (uint8_t)~mask) | (value & mask));
    return pm_write8(p, addr, reg, next);
}

static void pm_delay(struct marble_camera_pm8008 *p, unsigned us)
{
    if (p->io.delay_us)
        p->io.delay_us(p->io.context, us);
}

void marble_camera_pm8008_init(struct marble_camera_pm8008 *p,
                               const struct marble_camera_pm8008_io *io)
{
    if (!p)
        return;
    if (io)
        p->io = *io;
    else
        p->io = (struct marble_camera_pm8008_io){0};
    p->ldo_on = 0;
    p->chip_on = false;
}

int marble_camera_pm8008_chip_enable(struct marble_camera_pm8008 *p)
{
    if (!p)
        return MARBLE_PM8008_ERR_IO;
    if (p->chip_on)
        return MARBLE_PM8008_OK;
    const int rc = pm_update8(p, MARBLE_PM8008_ADDR_CHIP, MARBLE_PM8008_REG_CHIP_EN,
                              MARBLE_PM8008_CHIP_ENABLE_BIT, MARBLE_PM8008_CHIP_ENABLE_BIT);
    if (rc != MARBLE_PM8008_OK)
        return rc;
    /* MFD probe waits 1..2 ms after chip enable before touching a peripheral. */
    pm_delay(p, 2000u);
    p->chip_on = true;
    return MARBLE_PM8008_OK;
}

int marble_camera_pm8008_chip_disable(struct marble_camera_pm8008 *p)
{
    if (!p)
        return MARBLE_PM8008_ERR_IO;
    if (!p->chip_on)
        return MARBLE_PM8008_OK;
    const int rc = pm_update8(p, MARBLE_PM8008_ADDR_CHIP, MARBLE_PM8008_REG_CHIP_EN,
                              MARBLE_PM8008_CHIP_ENABLE_BIT, 0u);
    if (rc != MARBLE_PM8008_OK)
        return rc;
    p->chip_on = false;
    return MARBLE_PM8008_OK;
}

bool marble_camera_pm8008_ldo_is_on(const struct marble_camera_pm8008 *p,
                                    enum marble_pm8008_ldo ldo)
{
    if (!p || (unsigned)ldo >= MARBLE_PM8008_LDO_COUNT)
        return false;
    return (p->ldo_on & (1u << (unsigned)ldo)) != 0;
}

int marble_camera_pm8008_ldo_enable(struct marble_camera_pm8008 *p,
                                    enum marble_pm8008_ldo ldo, uint32_t mv)
{
    if (!p || (unsigned)ldo >= MARBLE_PM8008_LDO_COUNT)
        return MARBLE_PM8008_ERR_LDO;
    if (mv < MARBLE_PM8008_VSET_MIN_MV || mv > MARBLE_PM8008_VSET_MAX_MV)
        return MARBLE_PM8008_ERR_VOLTAGE;
    if (marble_camera_pm8008_ldo_is_on(p, ldo))
        return MARBLE_PM8008_OK;

    const uint16_t base = (uint16_t)MARBLE_PM8008_LDO_BASE((unsigned)ldo);
    /* VSET is a millivolt setpoint rounded up to the 8 mV stepper grid. */
    const uint32_t set_mv = ((mv + MARBLE_PM8008_VSET_STEP_MV - 1u) / MARBLE_PM8008_VSET_STEP_MV) *
                            MARBLE_PM8008_VSET_STEP_MV;
    const uint8_t vset[2] = {(uint8_t)(set_mv & 0xffu), (uint8_t)((set_mv >> 8) & 0xffu)};
    int rc;

    rc = marble_camera_pm8008_chip_enable(p);
    if (rc != MARBLE_PM8008_OK)
        return rc;

    rc = pm_write(p, MARBLE_PM8008_ADDR_LDO, (uint16_t)(base + MARBLE_PM8008_LDO_VSET),
                  vset, 2u);
    if (rc != MARBLE_PM8008_OK)
        return rc;

    rc = pm_update8(p, MARBLE_PM8008_ADDR_LDO, (uint16_t)(base + MARBLE_PM8008_LDO_MODE_CTL1),
                    MARBLE_PM8008_MODE_MASK, MARBLE_PM8008_MODE_NPM);
    if (rc != MARBLE_PM8008_OK)
        return rc;

    rc = pm_update8(p, MARBLE_PM8008_ADDR_LDO, (uint16_t)(base + MARBLE_PM8008_LDO_ENABLE),
                    MARBLE_PM8008_ENABLE_BIT, MARBLE_PM8008_ENABLE_BIT);
    if (rc != MARBLE_PM8008_OK)
        return rc;

    const unsigned ramp_us = MARBLE_PM8008_STARTUP_DELAY_US +
                             (unsigned)((set_mv * 1000u + MARBLE_PM8008_STEPPER_RATE - 1u) /
                                        MARBLE_PM8008_STEPPER_RATE);
    bool ready = false;
    for (unsigned attempt = 0; attempt < MARBLE_PM8008_READY_ATTEMPTS; ++attempt) {
        uint8_t status = 0;
        pm_delay(p, ramp_us);
        rc = pm_read(p, MARBLE_PM8008_ADDR_LDO, (uint16_t)(base + MARBLE_PM8008_LDO_STATUS1),
                     &status, 1u);
        if (rc != MARBLE_PM8008_OK)
            break;
        if (status & MARBLE_PM8008_VREG_READY_BIT) {
            ready = true;
            break;
        }
    }
    if (!ready) {
        /* Leave the rail disabled so a failed enable never stays voted on. */
        (void)pm_update8(p, MARBLE_PM8008_ADDR_LDO,
                         (uint16_t)(base + MARBLE_PM8008_LDO_ENABLE),
                         MARBLE_PM8008_ENABLE_BIT, 0u);
        if (p->ldo_on == 0)
            (void)marble_camera_pm8008_chip_disable(p);
        return rc != MARBLE_PM8008_OK ? rc : MARBLE_PM8008_ERR_READY;
    }

    p->ldo_on |= (1u << (unsigned)ldo);
    return MARBLE_PM8008_OK;
}

int marble_camera_pm8008_ldo_disable(struct marble_camera_pm8008 *p,
                                     enum marble_pm8008_ldo ldo)
{
    if (!p || (unsigned)ldo >= MARBLE_PM8008_LDO_COUNT)
        return MARBLE_PM8008_ERR_LDO;
    if (!marble_camera_pm8008_ldo_is_on(p, ldo))
        return MARBLE_PM8008_OK;
    const uint16_t base = (uint16_t)MARBLE_PM8008_LDO_BASE((unsigned)ldo);
    const int rc = pm_update8(p, MARBLE_PM8008_ADDR_LDO,
                              (uint16_t)(base + MARBLE_PM8008_LDO_ENABLE),
                              MARBLE_PM8008_ENABLE_BIT, 0u);
    if (rc != MARBLE_PM8008_OK)
        return rc;
    p->ldo_on &= ~(1u << (unsigned)ldo);
    if (p->ldo_on == 0)
        (void)marble_camera_pm8008_chip_disable(p);
    return MARBLE_PM8008_OK;
}
