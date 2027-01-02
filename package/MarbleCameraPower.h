// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdbool.h>
#include <stdint.h>

// Per-slot SM7475 camera power sequencing: PMIC rails, CAMCC MCLK, TLMM reset GPIO.
// Rail lists follow regulator-names order in
// LineageOS/android_kernel_xiaomi_sm8450-devicetrees@27ed19d911349c27e341de5590cb405d7a1b1697
// qcom/camera/marble-sm7475-camera-sensor.dtsi (Xiaomi miboard-id 0x0f, 0).
// Live hardware verification pending.

enum marble_camera_rail {
    MARBLE_RAIL_L4H = 0,
    MARBLE_RAIL_L5J,
    MARBLE_RAIL_L1J,
    MARBLE_RAIL_L2J,
    MARBLE_RAIL_L3J,
    MARBLE_RAIL_L4J,
    MARBLE_RAIL_L6J,
    MARBLE_RAIL_L7J,
    MARBLE_RAIL_CAMERA_W_AVDD,
    MARBLE_RAIL_CAMERA_W_DVDD,
    MARBLE_RAIL_COUNT
};

struct marble_camera_power_io {
    void *context;
    int (*gdsc_set)(void *context, bool on);
    int (*rail_set)(void *context, enum marble_camera_rail rail, bool on);
    int (*mclk_set)(void *context, uint8_t mclk_index, uint32_t hz, bool on);
    int (*pinmux_set)(void *context, uint8_t gpio, uint8_t function); /* 0 = gpio, 1 = cam_mclk */
    int (*gpio_set)(void *context, uint8_t gpio, bool high);
    void (*delay_us)(void *context, unsigned us);
};

struct marble_camera_power {
    struct marble_camera_power_io io;
    uint8_t rail_users[MARBLE_RAIL_COUNT];
    uint32_t slot_on;
    uint8_t gdsc_users;
};

// Negative return codes identify the failing step.
enum marble_camera_power_error {
    MARBLE_CAMERA_POWER_OK = 0,
    MARBLE_CAMERA_POWER_ERR_GDSC = -1,
    MARBLE_CAMERA_POWER_ERR_RAIL = -2,
    MARBLE_CAMERA_POWER_ERR_MCLK_PINMUX = -3,
    MARBLE_CAMERA_POWER_ERR_RESET_PINMUX = -4,
    MARBLE_CAMERA_POWER_ERR_RESET_LOW = -5,
    MARBLE_CAMERA_POWER_ERR_MCLK_ON = -6,
    MARBLE_CAMERA_POWER_ERR_RESET_HIGH = -7,
    MARBLE_CAMERA_POWER_ERR_SLOT = -8
};

void marble_camera_power_init(struct marble_camera_power *p,
                              const struct marble_camera_power_io *io);
int marble_camera_power_on(struct marble_camera_power *p, uint8_t slot);
int marble_camera_power_off(struct marble_camera_power *p, uint8_t slot);
bool marble_camera_power_is_on(const struct marble_camera_power *p, uint8_t slot);
