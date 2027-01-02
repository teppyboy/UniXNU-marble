// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdbool.h>
#include <stdint.h>

// PM8008J camera PMIC (qupv3_se5_i2c @ 0x994000): chip control at 0x0c, the
// seven camera LDOs L1J..L7J at 0x0d. Register protocol follows the vendor
// qcom_pm8008-regulator driver and marble_live.dts:
//   pm8008j@c: pm8008-chip@900, qcom,revid@100, TLMM GPIO11 chip enable
//   pm8008j@d: regulator@4000..4600 (L1J..L7J)
// Registers are 16-bit big-endian on the wire; values are 8-bit, except VSET
// which is a 16-bit little-endian millivolt value at LDO base + 0x40.
// Live hardware verification pending.

#define MARBLE_PM8008_ADDR_CHIP 0x0cu
#define MARBLE_PM8008_ADDR_LDO 0x0du

#define MARBLE_PM8008_REG_CHIP_EN 0x950u /* MISC_BASE 0x900 + 0x50, bit 0 */
#define MARBLE_PM8008_REG_REVID 0x100u
#define MARBLE_PM8008_CHIP_ENABLE_BIT 0x01u

#define MARBLE_PM8008_LDO_BASE(n) (0x4000u + ((uint32_t)(n) * 0x100u))
#define MARBLE_PM8008_LDO_STATUS1 0x08u
#define MARBLE_PM8008_LDO_VSET 0x40u
#define MARBLE_PM8008_LDO_MODE_CTL1 0x45u
#define MARBLE_PM8008_LDO_ENABLE 0x46u

#define MARBLE_PM8008_VREG_READY_BIT 0x80u
#define MARBLE_PM8008_ENABLE_BIT 0x80u
#define MARBLE_PM8008_MODE_MASK 0x07u
#define MARBLE_PM8008_MODE_NPM 0x07u

#define MARBLE_PM8008_LDO_COUNT 7u

enum marble_pm8008_ldo {
    MARBLE_PM8008_LDO_L1J = 0,
    MARBLE_PM8008_LDO_L2J,
    MARBLE_PM8008_LDO_L3J,
    MARBLE_PM8008_LDO_L4J,
    MARBLE_PM8008_LDO_L5J,
    MARBLE_PM8008_LDO_L6J,
    MARBLE_PM8008_LDO_L7J,
};

struct marble_camera_pm8008_io {
    void *context;
    // One I2C transfer to addr: write 1..4 bytes to a 16-bit register, or read
    // 1..4 bytes from it. Return 0 on success.
    int (*write)(void *context, uint8_t addr, uint16_t reg, const uint8_t *data, uint8_t len);
    int (*read)(void *context, uint8_t addr, uint16_t reg, uint8_t *data, uint8_t len);
    void (*delay_us)(void *context, unsigned us);
};

struct marble_camera_pm8008 {
    struct marble_camera_pm8008_io io;
    uint32_t ldo_on; /* bit per enum marble_pm8008_ldo */
    bool chip_on;
};

enum marble_camera_pm8008_error {
    MARBLE_PM8008_OK = 0,
    MARBLE_PM8008_ERR_IO = -1,
    MARBLE_PM8008_ERR_LDO = -2,
    MARBLE_PM8008_ERR_VOLTAGE = -3,
    MARBLE_PM8008_ERR_READY = -4,
};

void marble_camera_pm8008_init(struct marble_camera_pm8008 *p,
                               const struct marble_camera_pm8008_io *io);
int marble_camera_pm8008_chip_enable(struct marble_camera_pm8008 *p);
int marble_camera_pm8008_chip_disable(struct marble_camera_pm8008 *p);
int marble_camera_pm8008_ldo_enable(struct marble_camera_pm8008 *p,
                                    enum marble_pm8008_ldo ldo, uint32_t mv);
int marble_camera_pm8008_ldo_disable(struct marble_camera_pm8008 *p,
                                     enum marble_pm8008_ldo ldo);
bool marble_camera_pm8008_ldo_is_on(const struct marble_camera_pm8008 *p,
                                    enum marble_pm8008_ldo ldo);
