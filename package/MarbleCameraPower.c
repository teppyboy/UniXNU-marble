// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "MarbleCameraPower.h"
#include "MarbleCameraWiring.h"

// Freestanding C11 (no libc, no allocation). Host-testable through the pure ops
// vtable. Hardware behavior is modeled from the vendor DTSI:
// LineageOS/android_kernel_xiaomi_sm8450-devicetrees@27ed19d911349c27e341de5590cb405d7a1b1697
// qcom/camera/marble-sm7475-camera-sensor.dtsi (Xiaomi miboard-id 0x0f, 0).
// Regulator order per slot follows regulator-names:
//   slot0 (wide):  L4H (vio), CAMERA_W_AVDD (GPIO64 fixed 2.8V),
//                  CAMERA_W_DVDD (GPIO2 fixed 1.1V), L6J (vaf)
//   slot1 (front): L4H (vio), L7J (vana), L1J (vdig)
//   slot2 (ultra): L4H (vio), L3J (vana), L2J (vdig)
//   slot3 (macro): L5J (vio), L4J (vana)
// Live hardware verification pending.

#define MARBLE_CAMERA_SLOT_COUNT 4u

static const enum marble_camera_rail slot0_rails[] = {
    MARBLE_RAIL_L4H, MARBLE_RAIL_CAMERA_W_AVDD,
    MARBLE_RAIL_CAMERA_W_DVDD, MARBLE_RAIL_L6J,
};
static const enum marble_camera_rail slot1_rails[] = {
    MARBLE_RAIL_L4H, MARBLE_RAIL_L7J, MARBLE_RAIL_L1J,
};
static const enum marble_camera_rail slot2_rails[] = {
    MARBLE_RAIL_L4H, MARBLE_RAIL_L3J, MARBLE_RAIL_L2J,
};
static const enum marble_camera_rail slot3_rails[] = {
    MARBLE_RAIL_L5J, MARBLE_RAIL_L4J,
};

struct marble_rail_list {
    const enum marble_camera_rail *rails;
    uint8_t count;
};

static const struct marble_rail_list slot_rails[MARBLE_CAMERA_SLOT_COUNT] = {
    {slot0_rails, (uint8_t)(sizeof(slot0_rails) / sizeof(slot0_rails[0]))},
    {slot1_rails, (uint8_t)(sizeof(slot1_rails) / sizeof(slot1_rails[0]))},
    {slot2_rails, (uint8_t)(sizeof(slot2_rails) / sizeof(slot2_rails[0]))},
    {slot3_rails, (uint8_t)(sizeof(slot3_rails) / sizeof(slot3_rails[0]))},
};

static int rail_set(struct marble_camera_power *p, enum marble_camera_rail rail, bool on)
{
    if (!p->io.rail_set)
        return -1;
    return p->io.rail_set(p->io.context, rail, on);
}

static int pinmux_set(struct marble_camera_power *p, uint8_t gpio, uint8_t function)
{
    if (!p->io.pinmux_set)
        return -1;
    return p->io.pinmux_set(p->io.context, gpio, function);
}

static int gpio_set(struct marble_camera_power *p, uint8_t gpio, bool high)
{
    if (!p->io.gpio_set)
        return -1;
    return p->io.gpio_set(p->io.context, gpio, high);
}

static int mclk_set(struct marble_camera_power *p, uint8_t index, uint32_t hz, bool on)
{
    if (!p->io.mclk_set)
        return -1;
    return p->io.mclk_set(p->io.context, index, hz, on);
}

static int gdsc_set(struct marble_camera_power *p, bool on)
{
    if (!p->io.gdsc_set)
        return -1;
    return p->io.gdsc_set(p->io.context, on);
}

static void delay_us(struct marble_camera_power *p, unsigned us)
{
    if (p->io.delay_us)
        p->io.delay_us(p->io.context, us);
}

static void rollback_rails(struct marble_camera_power *p, uint8_t slot,
                           uint8_t enabled_count, bool *newly_enabled)
{
    const struct marble_rail_list *list = &slot_rails[slot];
    while (enabled_count > 0) {
        enabled_count--;
        enum marble_camera_rail rail = list->rails[enabled_count];
        /* Release this slot's reference even when another slot already owned
         * the rail; only the 0 -> 1 transition enables it. */
        if (p->rail_users[rail] > 0)
            p->rail_users[rail]--;
        if (newly_enabled[enabled_count] && p->rail_users[rail] == 0)
            (void)rail_set(p, rail, false);
    }
}

void marble_camera_power_init(struct marble_camera_power *p,
                              const struct marble_camera_power_io *io)
{
    if (!p)
        return;
    if (io)
        p->io = *io;
    else
        p->io = (struct marble_camera_power_io){0};
    for (unsigned i = 0; i < (unsigned)MARBLE_RAIL_COUNT; i++)
        p->rail_users[i] = 0;
    p->slot_on = 0;
    p->gdsc_users = 0;
}

bool marble_camera_power_is_on(const struct marble_camera_power *p, uint8_t slot)
{
    if (!p || slot >= MARBLE_CAMERA_SLOT_COUNT)
        return false;
    return (p->slot_on & (1u << slot)) != 0;
}

int marble_camera_power_on(struct marble_camera_power *p, uint8_t slot)
{
    if (!p || slot >= MARBLE_CAMERA_SLOT_COUNT)
        return MARBLE_CAMERA_POWER_ERR_SLOT;
    if (p->slot_on & (1u << slot))
        return MARBLE_CAMERA_POWER_OK;

    const struct marble_rail_list *list = &slot_rails[slot];
    const struct MarbleCameraRoute *route = &marble_camera_routes[slot];
    bool newly_enabled[MARBLE_RAIL_COUNT] = {false};
    uint8_t enabled_count = 0;
    bool gdsc_acquired = false;
    bool mclk_pinmux_done = false;
    bool reset_pinmux_done = false;
    bool mclk_on = false;
    bool reset_raised = false;
    int rc;

    // 1. Camera GDSC (CAMCC power domain), enabled once for all camera users.
    if (p->gdsc_users == 0) {
        rc = gdsc_set(p, true);
        if (rc != 0)
            return MARBLE_CAMERA_POWER_ERR_GDSC;
        gdsc_acquired = true;
    }
    p->gdsc_users++;

    // 2. Reset GPIO pinmux to gpio (function 0), held low before rails ramp.
    // OV64B40 and S5K3P9SP04 require XSHUTDOWN/RSTN low while supplies come up.
    rc = pinmux_set(p, route->reset_gpio, 0);
    if (rc != 0) {
        rc = MARBLE_CAMERA_POWER_ERR_RESET_PINMUX;
        goto fail;
    }
    reset_pinmux_done = true;
    rc = gpio_set(p, route->reset_gpio, false);
    if (rc != 0) {
        rc = MARBLE_CAMERA_POWER_ERR_RESET_LOW;
        goto fail;
    }
    delay_us(p, 1000);

    // 3. PMIC rails in regulator-names order, refcounted across slots.
    for (uint8_t i = 0; i < list->count; i++) {
        enum marble_camera_rail rail = list->rails[i];
        if (p->rail_users[rail] == 0) {
            rc = rail_set(p, rail, true);
            if (rc != 0) {
                rc = MARBLE_CAMERA_POWER_ERR_RAIL;
                goto fail;
            }
            newly_enabled[i] = true;
        }
        p->rail_users[rail]++;
        enabled_count = (uint8_t)(i + 1);
        delay_us(p, 1000);
    }

    // 4. MCLK GPIO pinmux to cam_mclk (function 1).
    rc = pinmux_set(p, route->mclk_gpio, 1);
    if (rc != 0) {
        rc = MARBLE_CAMERA_POWER_ERR_MCLK_PINMUX;
        goto fail;
    }
    mclk_pinmux_done = true;

    // 5. MCLK on, settle, then release reset, settle.
    rc = mclk_set(p, route->mclk, route->mclk_hz, true);
    if (rc != 0) {
        rc = MARBLE_CAMERA_POWER_ERR_MCLK_ON;
        goto fail;
    }
    mclk_on = true;
    delay_us(p, 2000);
    rc = gpio_set(p, route->reset_gpio, true);
    if (rc != 0) {
        rc = MARBLE_CAMERA_POWER_ERR_RESET_HIGH;
        goto fail;
    }
    reset_raised = true;
    /* OV64B40/S5K3P9SP04 require >= 5 ms after XSHUTDOWN rises before I2C. */
    delay_us(p, 10000);

    p->slot_on |= (1u << slot);
    return MARBLE_CAMERA_POWER_OK;

fail:
    // Reverse-order rollback; do not leave refcounts or slot bit set.
    if (reset_raised)
        (void)gpio_set(p, route->reset_gpio, false);
    if (mclk_on)
        (void)mclk_set(p, route->mclk, route->mclk_hz, false);
    if (mclk_pinmux_done)
        (void)pinmux_set(p, route->mclk_gpio, 0);
    rollback_rails(p, slot, enabled_count, newly_enabled);
    if (reset_pinmux_done)
        (void)pinmux_set(p, route->reset_gpio, 0);
    if (p->gdsc_users > 0)
        p->gdsc_users--;
    if (gdsc_acquired && p->gdsc_users == 0)
        (void)gdsc_set(p, false);
    return rc;
}

int marble_camera_power_off(struct marble_camera_power *p, uint8_t slot)
{
    if (!p || slot >= MARBLE_CAMERA_SLOT_COUNT)
        return MARBLE_CAMERA_POWER_ERR_SLOT;
    if (!(p->slot_on & (1u << slot)))
        return MARBLE_CAMERA_POWER_OK;

    const struct marble_rail_list *list = &slot_rails[slot];
    const struct MarbleCameraRoute *route = &marble_camera_routes[slot];
    int first_error = MARBLE_CAMERA_POWER_OK;
    int rc;

    // Reverse of power-on: reset low, MCLK off, pinmux back to gpio, rails off.
    rc = gpio_set(p, route->reset_gpio, false);
    if (rc != 0 && first_error == 0)
        first_error = rc;

    rc = mclk_set(p, route->mclk, route->mclk_hz, false);
    if (rc != 0 && first_error == 0)
        first_error = rc;

    rc = pinmux_set(p, route->reset_gpio, 0);
    if (rc != 0 && first_error == 0)
        first_error = rc;

    rc = pinmux_set(p, route->mclk_gpio, 0);
    if (rc != 0 && first_error == 0)
        first_error = rc;

    for (uint8_t i = list->count; i > 0; i--) {
        enum marble_camera_rail rail = list->rails[i - 1];
        if (p->rail_users[rail] > 0)
            p->rail_users[rail]--;
        if (p->rail_users[rail] == 0) {
            rc = rail_set(p, rail, false);
            if (rc != 0 && first_error == 0)
                first_error = rc;
        }
    }

    if (p->gdsc_users > 0)
        p->gdsc_users--;
    if (p->gdsc_users == 0) {
        rc = gdsc_set(p, false);
        if (rc != 0 && first_error == 0)
            first_error = rc;
    }

    p->slot_on &= ~(1u << slot);
    return first_error;
}
