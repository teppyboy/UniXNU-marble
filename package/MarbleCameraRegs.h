// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

/*
 * SM7475 / Xiaomi marble camera register map and CCI command constants.
 *
 * Sources:
 *  - firmware/inputs/marble_live.dts (marble-sm7475 camera device tree:
 *    cam_cci0/1, cam_csiphy0..3, cam_csid, cam_vfe, i2c_freq_400Khz timing)
 *  - LineageOS android_kernel_xiaomi_sm8450
 *    drivers/media/platform/qcom/cameras/cam_cci/cam_cci_hwreg.h and
 *    cam_cci_dev.h (register offsets, IRQ masks, command enum)
 *  - Linux drivers/clk/qcom/camcc-sm8450.c (CAMCC GDSC/clock offsets)
 *  - MTK ov64b40 / s5k3p9 sensor drivers, Linux imx355.c, GC02M1
 *    datasheet / armbian gc02m1 driver (chip IDs and register widths)
 */

/* ------------------------------------------------------------------------- */
/* Subsystem base addresses (verified from marble_live.dts)                   */
/* ------------------------------------------------------------------------- */

#define MARBLE_CCI_BASE(n) \
    ((uint32_t)((n) == 0u ? 0x0ac15000u : 0x0ac16000u))

#define MARBLE_CSIPHY_BASE(n) \
    ((uint32_t)(0x0ace4000u + ((uint32_t)(n) * 0x2000u)))

#define MARBLE_CSID_BASE(n) \
    ((uint32_t)(0x0acb7000u + ((uint32_t)(n) * 0x2000u)))

#define MARBLE_CSID_TOP_BASE 0x0acb6000u

#define MARBLE_VFE_BASE(n) \
    ((uint32_t)(0x0ac62000u + ((uint32_t)(n) * 0xf000u)))

#define MARBLE_CAMCC_BASE 0x0ade0000u
#define MARBLE_CAMCC_SIZE 0x00020000u

#define MARBLE_TLMM_BASE 0x0f000000u
#define MARBLE_TLMM_SIZE 0x01000000u

/* ------------------------------------------------------------------------- */
/* CAMCC offsets (Linux drivers/clk/qcom/camcc-sm8450.c)                      */
/* ------------------------------------------------------------------------- */

#define MARBLE_CAMCC_TITAN_TOP_GDSC 0x131dcu

#define MARBLE_CAMCC_MCLK0_SRC 0x15000u
#define MARBLE_CAMCC_MCLK0_BRANCH 0x15018u
#define MARBLE_CAMCC_MCLK1_SRC 0x1501cu
#define MARBLE_CAMCC_MCLK1_BRANCH 0x15034u
#define MARBLE_CAMCC_MCLK2_SRC 0x15038u
#define MARBLE_CAMCC_MCLK2_BRANCH 0x15050u
#define MARBLE_CAMCC_MCLK5_SRC 0x1508cu
#define MARBLE_CAMCC_MCLK5_BRANCH 0x150a4u

#define MARBLE_CAMCC_CCI0_SRC 0x1312cu
#define MARBLE_CAMCC_CCI0_BRANCH 0x13144u
#define MARBLE_CAMCC_CCI1_SRC 0x13148u
#define MARBLE_CAMCC_CCI1_BRANCH 0x13160u

#define MARBLE_CAMCC_CSI0PHYTIMER_SRC 0x150e0u
#define MARBLE_CAMCC_CSI0PHYTIMER_BRANCH 0x150f8u
#define MARBLE_CAMCC_CSI1_SRC 0x15104u
#define MARBLE_CAMCC_CSI1_BRANCH 0x1511cu
#define MARBLE_CAMCC_CSI2_SRC 0x15124u
#define MARBLE_CAMCC_CSI2_BRANCH 0x1513cu
#define MARBLE_CAMCC_CSI3_SRC 0x1514cu
#define MARBLE_CAMCC_CSI3_BRANCH 0x15164u

#define MARBLE_CAMCC_CSIPHY0_BRANCH 0x150fcu
#define MARBLE_CAMCC_CSIPHY1_BRANCH 0x15120u
#define MARBLE_CAMCC_CSIPHY2_BRANCH 0x15140u
#define MARBLE_CAMCC_CSIPHY3_BRANCH 0x15168u

#define MARBLE_CAMCC_CPHY_RX_SRC 0x1104cu

/* CPAS AHB / CAMNOC AXI / core AHB clock tree (camcc-sm8450.c). */
#define MARBLE_CAMCC_SLOW_AHB_SRC 0x10034u
#define MARBLE_CAMCC_CPAS_AHB_BRANCH 0x13164u
#define MARBLE_CAMCC_CAMNOC_AXI_SRC 0x13194u
#define MARBLE_CAMCC_CAMNOC_AXI_BRANCH 0x131acu
#define MARBLE_CAMCC_CORE_AHB_BRANCH 0x131f0u
#define MARBLE_CAMCC_GDSC_CLK_BRANCH 0x1320cu

/* GCC camera AHB/AXI branches (gcc-sm8450.c). */
#define MARBLE_GCC_BASE 0x00100000u
#define MARBLE_GCC_SIZE 0x001f4200u
#define MARBLE_GCC_CAMERA_AHB_CLK 0x36004u
#define MARBLE_GCC_CAMERA_HF_AXI_CLK 0x36010u
#define MARBLE_GCC_CAMERA_SF_AXI_CLK 0x36018u
#define MARBLE_GCC_CAMERA_XO_CLK 0x36020u
#define MARBLE_GCC_QUPV3_SE5_CLOCKS 0x62008u

/* QUPv3 SE5 I2C engine (qupv3_se5_i2c, shared with MarbleUsb). */
#define MARBLE_SE5_BASE 0x00994000u
#define MARBLE_SE5_SIZE 0x00004000u

/* ------------------------------------------------------------------------- */
/* CCI global register offsets (LineageOS cam_cci_hwreg.h)                    */
/* ------------------------------------------------------------------------- */

#define MARBLE_CCI_HW_VERSION 0x0000u
#define MARBLE_CCI_RESET_CMD 0x0004u
#define MARBLE_CCI_QUEUE_START 0x0008u
#define MARBLE_CCI_HALT_REQ 0x0034u

/* Per-master register block: 0x100 + master * 0x100. */
#define MARBLE_CCI_MASTER_OFFSET(master) (0x100u + ((uint32_t)(master) * 0x100u))
#define MARBLE_CCI_SCL_CTL(master) (MARBLE_CCI_MASTER_OFFSET(master) + 0x00u)
#define MARBLE_CCI_SDA_CTL_0(master) (MARBLE_CCI_MASTER_OFFSET(master) + 0x04u)
#define MARBLE_CCI_SDA_CTL_1(master) (MARBLE_CCI_MASTER_OFFSET(master) + 0x08u)
#define MARBLE_CCI_SDA_CTL_2(master) (MARBLE_CCI_MASTER_OFFSET(master) + 0x0cu)
#define MARBLE_CCI_MISC_CTL(master) (MARBLE_CCI_MASTER_OFFSET(master) + 0x10u)
#define MARBLE_CCI_READ_DATA(master) (MARBLE_CCI_MASTER_OFFSET(master) + 0x18u)
#define MARBLE_CCI_READ_BUF_LEVEL(master) (MARBLE_CCI_MASTER_OFFSET(master) + 0x1cu)
#define MARBLE_CCI_RD_THRESHOLD(master) (MARBLE_CCI_MASTER_OFFSET(master) + 0x20u)

/* Per-queue register block: master * 0x200 + queue * 0x100 + offset. */
#define MARBLE_CCI_QUEUE_BASE(master, queue) \
    (0x300u + ((uint32_t)(master) * 0x200u) + ((uint32_t)(queue) * 0x100u))
#define MARBLE_CCI_QUEUE_EXEC_WORD_CNT(master, queue) \
    (MARBLE_CCI_QUEUE_BASE(master, queue) + 0x00u)
#define MARBLE_CCI_QUEUE_CUR_WORD_CNT(master, queue) \
    (MARBLE_CCI_QUEUE_BASE(master, queue) + 0x04u)
#define MARBLE_CCI_QUEUE_REPORT_STATUS(master, queue) \
    (MARBLE_CCI_QUEUE_BASE(master, queue) + 0x0cu)
#define MARBLE_CCI_QUEUE_LOAD_DATA(master, queue) \
    (MARBLE_CCI_QUEUE_BASE(master, queue) + 0x10u)

/* IRQ global registers. */
#define MARBLE_CCI_IRQ_CLEAR_GLOBAL 0x0c00u
#define MARBLE_CCI_IRQ_MASK_0 0x0c04u
#define MARBLE_CCI_IRQ_CLEAR_0 0x0c08u
#define MARBLE_CCI_IRQ_STATUS_0 0x0c0cu
#define MARBLE_CCI_IRQ_MASK_1 0x0c10u
#define MARBLE_CCI_IRQ_CLEAR_1 0x0c14u
#define MARBLE_CCI_IRQ_STATUS_1 0x0c18u

/* ------------------------------------------------------------------------- */
/* CCI reset / halt / report masks                                            */
/* ------------------------------------------------------------------------- */

#define MARBLE_CCI_RESET_MASTER_M0 0x3f1u
#define MARBLE_CCI_RESET_MASTER_M1 0x3f001u
#define MARBLE_CCI_RESET_ALL 0x0f73f3f7u
#define MARBLE_CCI_RST_DONE_ACK 0x1000000u

#define MARBLE_CCI_HALT_REQ_M0 0x1u
#define MARBLE_CCI_HALT_REQ_M1 0x2u
#define MARBLE_CCI_HALT_ACK_M0 0x2000000u
#define MARBLE_CCI_HALT_ACK_M1 0x4000000u

#define MARBLE_CCI_RD_DONE_M0 0x1u
#define MARBLE_CCI_RD_DONE_M1 0x1000u

#define MARBLE_CCI_Q0_REPORT_M0 0x10u
#define MARBLE_CCI_Q0_REPORT_M1 0x10000u
#define MARBLE_CCI_Q1_REPORT_M0 0x20u
#define MARBLE_CCI_Q1_REPORT_M1 0x20000u

#define MARBLE_CCI_NACK_Q0_M0 0x8000000u
#define MARBLE_CCI_NACK_Q0_M1 0x20000000u
#define MARBLE_CCI_NACK_Q1_M0 0x10000000u
#define MARBLE_CCI_NACK_Q1_M1 0x40000000u

/* Error bits in IRQ_STATUS_0 (command/queue error indications). */
#define MARBLE_CCI_ERROR_M0 0x78000000u
#define MARBLE_CCI_ERROR_M1 0x78000000u

/* REPORT_STATUS bit indicating a NACK was captured for the report. */
#define MARBLE_CCI_REPORT_STATUS_NACK 0x1u

/* ------------------------------------------------------------------------- */
/* CCI command enum (LineageOS cam_cci_dev.h)                                 */
/* ------------------------------------------------------------------------- */

enum marble_cci_cmd {
    MARBLE_CCI_CMD_SET_PARAM = 1,
    MARBLE_CCI_CMD_WAIT = 2,
    MARBLE_CCI_CMD_WAIT_SYNC = 3,
    MARBLE_CCI_CMD_WAIT_GPIO = 4,
    MARBLE_CCI_CMD_TRIG = 5,
    MARBLE_CCI_CMD_LOCK = 6,
    MARBLE_CCI_CMD_UNLOCK = 7,
    MARBLE_CCI_CMD_REPORT = 8,
    MARBLE_CCI_CMD_WRITE = 9,
    MARBLE_CCI_CMD_READ = 10,
    MARBLE_CCI_CMD_WRITE_DISABLE_P = 11,
    MARBLE_CCI_CMD_READ_DISABLE_P = 12
};

/* ------------------------------------------------------------------------- */
/* 400 kHz CCI timing constants (marble_live.dts i2c_freq_400Khz_cci0/1)      */
/* ------------------------------------------------------------------------- */

#define MARBLE_CCI_400K_THIGH 0x26u
#define MARBLE_CCI_400K_TLOW 0x38u
#define MARBLE_CCI_400K_TSU_STO 0x28u
#define MARBLE_CCI_400K_TSU_STA 0x28u
#define MARBLE_CCI_400K_THD_DAT 0x16u
#define MARBLE_CCI_400K_THD_STA 0x23u
#define MARBLE_CCI_400K_TBUF 0x3eu
#define MARBLE_CCI_400K_SCL_STRETCH_EN 0x0u
#define MARBLE_CCI_400K_TRDHLD 0x6u
#define MARBLE_CCI_400K_TSP 0x3u
#define MARBLE_CCI_CLK_SRC_HZ 37500000u

/* ------------------------------------------------------------------------- */
/* Sensor descriptors                                                         */
/* ------------------------------------------------------------------------- */

struct MarbleCameraSensor {
    const char *name;
    uint32_t chip_reg;          /* chip ID register address */
    uint8_t chip_reg_bytes;     /* address width in bytes */
    uint8_t chip_data_bytes;    /* chip ID width in bytes */
    uint32_t chip_id;           /* expected chip ID value */
    uint32_t chip_id_mask;      /* mask applied before comparison */
    uint8_t lanes;              /* MIPI CSI lanes */
    uint8_t addr_count;         /* number of valid 7-bit addresses */
    uint8_t i2c_7bit[3];        /* candidate 7-bit I2C addresses */
};

/*
 * Order matches package/MarbleCameraWiring.h marble_camera_routes[]:
 *   slot 0: main wide (CCI0 master 1, CSIPHY2, MCLK2)
 *   slot 1: front     (CCI0 master 0, CSIPHY3, MCLK5)
 *   slot 2: ultra-wide(CCI0 master 0, CSIPHY0, MCLK1)
 *   slot 3: macro     (CCI1 master 0, CSIPHY1, MCLK0)
 *
 * Marble camera blobs list S5K3P9SP04 as the front sensor, not OV16A1Q.
 */
static const struct MarbleCameraSensor marble_camera_sensors[] = {
    /* slot 0: OmniVision OV64B40 (MTK ov64b40 driver) */
    { "OV64B40", 0x300bu, 2u, 2u, 0x6442u, 0xffffu, 4u, 3u, { 0x36u, 0x10u, 0x1au } },
    /* slot 1: Samsung S5K3P9SP04 (MTK s5k3p9 driver) */
    { "S5K3P9SP04", 0x0000u, 2u, 2u, 0x3109u, 0xffffu, 4u, 2u, { 0x2du, 0x10u, 0u } },
    /* slot 2: Sony IMX355 (Linux imx355.c) */
    { "IMX355", 0x0016u, 2u, 2u, 0x0355u, 0xffffu, 4u, 1u, { 0x1au, 0u, 0u } },
    /* slot 3: GalaxyCore GC02M1 (GC02M1 datasheet / armbian driver) */
    { "GC02M1", 0x00f0u, 1u, 2u, 0x02e0u, 0xffffu, 1u, 2u, { 0x37u, 0x10u, 0u } },
};

#define MARBLE_CAMERA_SENSOR_COUNT \
    ((uint8_t)(sizeof(marble_camera_sensors) / sizeof(marble_camera_sensors[0])))

/*
 * Reference-only descriptor for OmniVision OV16A1Q. Marble blobs list
 * S5K3P9SP04 as the front sensor; OV16A1Q is NOT part of the marble route
 * table and is documented here only for completeness.
 */
static const struct MarbleCameraSensor marble_camera_sensor_ov16a1q_ref = {
    "OV16A1Q", 0x300au, 3u, 3u, 0x561641u, 0xffffffu, 4u, 2u, { 0x36u, 0x10u, 0u }
};
