// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

// Board routing only, indexed by camera cell-index. Not a sensor power sequence.
// LineageOS/android_kernel_xiaomi_sm8450-devicetrees@27ed19d911349c27e341de5590cb405d7a1b1697
// qcom/camera/marble-sm7475-camera-sensor.dtsi (Xiaomi miboard-id 0x0f, 0).
struct MarbleCameraRoute {
    uint8_t cci, master, csiphy, mclk, mclk_gpio, reset_gpio;
    uint32_t mclk_hz;
};

static const struct MarbleCameraRoute marble_camera_routes[] = {
    {0, 1, 2, 2, 102, 126, 19200000},
    {0, 0, 3, 5, 105, 127, 19200000},
    {0, 0, 0, 1, 101,  24, 19200000},
    {1, 0, 1, 0, 100, 128, 19200000},
};
