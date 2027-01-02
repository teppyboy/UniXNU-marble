// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "MarbleCameraCsi.h"

/*
 * Register offsets below are local to this driver; the physical block bases
 * (CSIPHY/CSID/CSID_TOP/VFE) are selected by the caller's window routing.
 *
 * Sources (Qualcomm camera-kernel, m16t/SM8450-class CSIPHY 2.1.3 + 680 ISP):
 *   drivers/cam_sensor_module/cam_csiphy/include/cam_csiphy_2_1_3_hwreg.h
 *     - csiphy_common_reg_2_1_3, csiphy_reset_enter_reg_2_1_3,
 *       csiphy_reset_exit_reg_2_1_3, csiphy_irq_reg_2_1_3,
 *       csiphy_2ph_v2_1_3_reg_m16t, csiphy_v2_1_3
 *   drivers/cam_sensor_module/cam_csiphy/cam_csiphy_core.c
 *     - cam_csiphy_config_dev: common regs, per-lane table (5 lane blocks),
 *       IRQ mask config, reset release (0x1000=2 for 2-phase D-PHY)
 *     - cam_csiphy_get_lane_enable: DPHY_CLK_LN=bit7, LANE_n bits 0/2/4/6
 *   drivers/cam_isp/isp_hw_mgr/isp_hw/ife_csid_hw/cam_ife_csid680.h
 *     - cam_ife_csid_680_cmn_reg_info / csi2_reg_info / rdi_0_reg_info /
 *       top_reg_info and cam_ife_csid_ver2_enable_csi2/config_path
 *   drivers/cam_isp/isp_hw_mgr/isp_hw/vfe_hw/vfe17x/cam_vfe680.h
 *     - vfe680_top_common_reg, vfe680_bus_hw_info, BUS Client 24 RDI0
 *       (comp_group = CAM_VFE_BUS_VER3_COMP_GRP_14)
 *   drivers/cam_isp/isp_hw_mgr/isp_hw/vfe_hw/vfe_bus/cam_vfe_bus_ver3.c
 *     - start_wm: burst_limit=0xf, image_cfg_0, packer_cfg, mmu_prefetch,
 *       cfg enable=1; config_rdi_wm: PACKER_FMT_VER3_MIPI10 for MIPI RAW10;
 *       comp done bit = comp_group + bufdone_shift + comp_done_shift
 *       (bufdone_shift=0, comp_done_shift=0 -> bit 14 for RDI0).
 */

/* ---- CSIPHY 2.1.3-m16t offsets ---------------------------------------- */
#define CSIPHY_COMMON_LANE_ENABLE 0x1014u
#define CSIPHY_COMMON_CFG_1084    0x1084u
#define CSIPHY_COMMON_CFG_1018    0x1018u
#define CSIPHY_COMMON_CFG_101C    0x101Cu
#define CSIPHY_RESET_CMD          0x1000u
#define CSIPHY_IRQ_CMD            0x1028u
#define CSIPHY_IRQ_CLEAR0         0x1058u

/* D-PHY lane enable bits from cam_csiphy_dev.h. */
#define CSIPHY_DPHY_LANE_0 0x01u
#define CSIPHY_DPHY_LANE_1 0x04u
#define CSIPHY_DPHY_LANE_2 0x10u
#define CSIPHY_DPHY_LANE_3 0x40u
#define CSIPHY_DPHY_CLK_LN 0x80u

/* m16t lane blocks: data lanes 0..3 at 0x0000/0x0400/0x0800/0x0c00 and the
 * dedicated clock lane block at 0x0e00 (csiphy_2ph_clock_lane = 0x1). */
#define CSIPHY_LANE_BLOCK_0 0x0000u
#define CSIPHY_LANE_BLOCK_1 0x0400u
#define CSIPHY_LANE_BLOCK_2 0x0800u
#define CSIPHY_LANE_BLOCK_3 0x0C00u
#define CSIPHY_CLOCK_BLOCK  0x0E00u

/* Nominal settle count written to the SETTLE_CNT_LOWER_BYTE entries; live
 * tuning should replace this with settle_time / 200 ns like cam_csiphy_core.c. */
#define CSIPHY_SETTLE_CNT_LOWER 0x10u

struct csiphy_lane_reg {
    uint16_t offset;
    uint8_t value;
    uint8_t is_settle; /* 1 -> write CSIPHY_SETTLE_CNT_LOWER instead */
};

/* csiphy_2ph_v2_1_3_reg_m16t data-lane entries (DNP and SKEW_CAL omitted). */
static const struct csiphy_lane_reg csiphy_data_lane_regs[] = {
    {0x0094, 0x00, 0}, {0x00A0, 0x00, 0}, {0x0090, 0x0F, 0}, {0x0098, 0x08, 0},
    {0x0094, 0x07, 0}, {0x0030, 0x00, 0}, {0x0000, 0x92, 0}, {0x0038, 0xFE, 0},
    {0x002C, 0x01, 0}, {0x0034, 0x0F, 0}, {0x001C, 0x0A, 0}, {0x0014, 0x00, 0},
    {0x003C, 0xB8, 0}, {0x0004, 0x0D, 0}, {0x0020, 0x00, 0},
    {0x0008, 0x10, 1}, {0x0010, 0x62, 0},
};

/* csiphy_2ph_v2_1_3_reg_m16t clock-lane block (0x0e00, DNP/SKEW_CAL omitted). */
static const struct csiphy_lane_reg csiphy_clock_lane_regs[] = {
    {0x0094, 0x00, 0}, {0x00A0, 0x00, 0}, {0x0090, 0x0F, 0}, {0x0098, 0x08, 0},
    {0x0094, 0x07, 0}, {0x0030, 0x00, 0}, {0x0028, 0x04, 0}, {0x0000, 0x80, 0},
    {0x000C, 0xFF, 0}, {0x0038, 0x1F, 0}, {0x002C, 0x01, 0}, {0x0034, 0x0F, 0},
    {0x001C, 0x0A, 0}, {0x0014, 0x00, 0}, {0x003C, 0xB8, 0}, {0x0004, 0x0D, 0},
    {0x0020, 0x00, 0}, {0x0008, 0x10, 1}, {0x0010, 0x62, 0},
};

struct csiphy_irq_mask {
    uint16_t offset;
    uint8_t value;
};

/* csiphy_irq_reg_2_1_3 (the last entry has a 100 us vendor delay). */
static const struct csiphy_irq_mask csiphy_irq_masks[] = {
    {0x102C, 0xFF}, {0x1030, 0xFF}, {0x1034, 0xFB}, {0x1038, 0xFF},
    {0x103C, 0x7F}, {0x1040, 0xFF}, {0x1044, 0xFF}, {0x1048, 0xEF},
    {0x104C, 0xFF}, {0x1050, 0xFF}, {0x1054, 0xFF},
};

/* ---- CSID680_110 offsets ---------------------------------------------- */
#define CSID_CMN_RESET_CFG      0x0Cu
#define CSID_CMN_RESET_CMD      0x10u
#define CSID_CMN_IRQ_CMD        0x14u
#define CSID_CMN_TOP_IRQ_STATUS 0x7Cu
#define CSID_CMN_TOP_IRQ_MASK   0x80u
#define CSID_CMN_TOP_IRQ_CLEAR  0x84u
#define CSID_CMN_BUF_DONE_STAT  0x8Cu
#define CSID_CMN_BUF_DONE_MASK  0x90u
#define CSID_CMN_BUF_DONE_CLR   0x94u
#define CSID_CSI2_IRQ_STATUS    0x9Cu
#define CSID_CSI2_IRQ_MASK      0xA0u
#define CSID_CSI2_IRQ_CLEAR     0xA4u
#define CSID_CSI2_CFG0          0x200u
#define CSID_CSI2_CFG1          0x204u
#define CSID_CSI2_CAPTURE_CTRL  0x208u
#define CSID_RDI0_IRQ_STATUS    0xECu
#define CSID_RDI0_IRQ_MASK      0xF0u
#define CSID_RDI0_IRQ_CLEAR     0xF4u
#define CSID_RDI0_CFG0          0x500u
#define CSID_RDI0_CTRL          0x504u
#define CSID_RDI0_CFG1          0x510u
#define CSID_TOP_IO_PATH_CFG0   0x00u /* per-CSID: 0x0, 0x4, 0x8 */
#define CSID_TOP_DUAL_CFG0      0x0Cu /* per-CSID: 0xc, 0x10, 0x14 */

#define CSID_RAW10_DT           0x2Bu
#define CSID_VC                 0x00u
/* CSID decode format for RAW10; matches the MIPI DT value used by CamX. */
#define CSID_RAW10_DECODE_FMT   0x2Bu
#define CSID_PATH_ENABLE_BIT    31u

/* ---- VFE680_110 offsets ----------------------------------------------- */
#define VFE_TOP_CORE_CFG_0      0x24u
#define VFE_TOP_GLOBAL_RESET    0x30u
#define VFE_TOP_DIAG_CONFIG     0x50u
#define VFE_BUS_IRQ_MASK0       0xC18u
#define VFE_BUS_IRQ_CLEAR0      0xC20u
#define VFE_BUS_IRQ_STATUS0     0xC28u
#define VFE_BUS_IRQ_GLOBAL_CLR  0xC30u
#define VFE_BUS_OVERFLOW_CLR    0xC60u
#define VFE_BUS_CCIF_STATUS     0xC64u
#define VFE_BUS_OVERFLOW_STATUS 0xC68u
/* Bus Client 24 = RDI0 (cam_vfe680.h). */
#define VFE_RDI0_CFG            0x2600u
#define VFE_RDI0_IMAGE_ADDR     0x2604u
#define VFE_RDI0_FRAME_INCR     0x2608u
#define VFE_RDI0_IMAGE_CFG0     0x260Cu
#define VFE_RDI0_IMAGE_CFG1     0x2610u
#define VFE_RDI0_IMAGE_CFG2     0x2614u
#define VFE_RDI0_PACKER_CFG     0x2618u
#define VFE_RDI0_BURST_LIMIT    0x261Cu
#define VFE_RDI0_IRQ_SUBSAMPLE_PERIOD  0x2630u
#define VFE_RDI0_IRQ_SUBSAMPLE_PATTERN 0x2634u
#define VFE_RDI0_FRAMEDROP_PERIOD      0x2638u
#define VFE_RDI0_FRAMEDROP_PATTERN     0x263Cu
#define VFE_RDI0_MMU_PREFETCH_CFG      0x2660u
#define VFE_RDI0_MMU_PREFETCH_MAX      0x2664u

/* comp_group=14, bufdone_shift=0, comp_done_shift=0 -> BIT(14). */
#define VFE_RDI0_DONE_BIT       (1u << 14)
#define VFE_BUS_ERROR_MASK      0xD0000000u
/* PACKER_FMT_VER3_MIPI10 = 12 (cam_vfe_bus_ver3.c enum + config_rdi_wm). */
#define VFE_PACKER_FMT_MIPI10   12u

#define MARBLE_CSI_MAX_BYTES    (64u << 20)

/* ---- small freestanding helpers --------------------------------------- */
static void csi_zero(void *dst, size_t bytes)
{
    uint8_t *p = (uint8_t *)dst;
    for (size_t i = 0; i < bytes; ++i) p[i] = 0;
}

static void csi_copy(void *dst, const void *src, size_t bytes)
{
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    for (size_t i = 0; i < bytes; ++i) d[i] = s[i];
}

static void put_le32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)(v & 0xFFu);
    p[1] = (uint8_t)((v >> 8) & 0xFFu);
    p[2] = (uint8_t)((v >> 16) & 0xFFu);
    p[3] = (uint8_t)((v >> 24) & 0xFFu);
}

static void put_le64(uint8_t *p, uint64_t v)
{
    put_le32(p, (uint32_t)(v & 0xFFFFFFFFu));
    put_le32(p + 4, (uint32_t)(v >> 32));
}

static uint32_t reg_read(const struct marble_camera_csi *c, enum marble_camera_csi_window w,
                         uint32_t offset)
{
    return c->io.read(c->io.context, w, offset);
}

static void reg_write(const struct marble_camera_csi *c, enum marble_camera_csi_window w,
                      uint32_t offset, uint32_t value)
{
    c->io.write(c->io.context, w, offset, value);
}

static void csi_delay(const struct marble_camera_csi *c, unsigned us)
{
    if (c->io.delay_us) c->io.delay_us(c->io.context, us);
}

uint32_t marble_camera_csi_stride(uint32_t width)
{
    uint64_t min_stride = ((uint64_t)width * 10u + 7u) / 8u;
    return (uint32_t)((min_stride + 15u) & ~(uint64_t)15u);
}

/* ---- CSIPHY 2.1.3-m16t ------------------------------------------------- */
static uint32_t csiphy_lane_enable(const struct marble_camera_csi_config *cfg)
{
    uint32_t mask = CSIPHY_DPHY_CLK_LN;
    if (cfg->lanes >= 1) mask |= CSIPHY_DPHY_LANE_0;
    if (cfg->lanes >= 2) mask |= CSIPHY_DPHY_LANE_1;
    if (cfg->lanes >= 3) mask |= CSIPHY_DPHY_LANE_2;
    if (cfg->lanes >= 4) mask |= CSIPHY_DPHY_LANE_3;
    return mask;
}

static void csiphy_program_lane(const struct marble_camera_csi *c, uint32_t base,
                                const struct csiphy_lane_reg *table, size_t count)
{
    for (size_t i = 0; i < count; ++i) {
        uint32_t value = table[i].is_settle ? CSIPHY_SETTLE_CNT_LOWER : table[i].value;
        reg_write(c, MARBLE_CSI_CSIPHY, base + table[i].offset, value);
    }
}

static void csiphy_program(const struct marble_camera_csi *c)
{
    const struct marble_camera_csi_config *cfg = &c->config;
    const uint32_t lane_enable = csiphy_lane_enable(cfg);

    /* Reset enter: common lane enable then CSIPHY reset (cam_csiphy_reset). */
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_COMMON_LANE_ENABLE, lane_enable);
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_RESET_CMD, 1u);
    csi_delay(c, 1);

    /* Common configuration (csiphy_common_reg_2_1_3). */
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_COMMON_LANE_ENABLE, lane_enable);
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_COMMON_CFG_1084, 0u);
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_COMMON_CFG_1018, 1u);
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_COMMON_CFG_101C, 0x7Au);

    /* m16t 2-phase lane tables: four data-lane blocks plus clock block. */
    csiphy_program_lane(c, CSIPHY_LANE_BLOCK_0, csiphy_data_lane_regs,
                        sizeof(csiphy_data_lane_regs) / sizeof(csiphy_data_lane_regs[0]));
    csiphy_program_lane(c, CSIPHY_LANE_BLOCK_1, csiphy_data_lane_regs,
                        sizeof(csiphy_data_lane_regs) / sizeof(csiphy_data_lane_regs[0]));
    csiphy_program_lane(c, CSIPHY_LANE_BLOCK_2, csiphy_data_lane_regs,
                        sizeof(csiphy_data_lane_regs) / sizeof(csiphy_data_lane_regs[0]));
    csiphy_program_lane(c, CSIPHY_LANE_BLOCK_3, csiphy_data_lane_regs,
                        sizeof(csiphy_data_lane_regs) / sizeof(csiphy_data_lane_regs[0]));
    csiphy_program_lane(c, CSIPHY_CLOCK_BLOCK, csiphy_clock_lane_regs,
                        sizeof(csiphy_clock_lane_regs) / sizeof(csiphy_clock_lane_regs[0]));

    /* IRQ masks (csiphy_irq_reg_2_1_3), then global clear/command. */
    for (size_t i = 0; i < sizeof(csiphy_irq_masks) / sizeof(csiphy_irq_masks[0]); ++i)
        reg_write(c, MARBLE_CSI_CSIPHY, csiphy_irq_masks[i].offset, csiphy_irq_masks[i].value);
    csi_delay(c, 100);

    /* Reset exit: 0x1000=2 selects 2-phase D-PHY (CSIPHY_2PH_REGS). */
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_RESET_CMD, 2u);
    csi_delay(c, 100);

    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_IRQ_CLEAR0, 0xFFFFFFFFu);
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_IRQ_CMD, 1u);
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_IRQ_CMD, 0u);
}

/* ---- CSID680_110 ------------------------------------------------------- */
static void csid_program(const struct marble_camera_csi *c)
{
    const struct marble_camera_csi_config *cfg = &c->config;
    const uint32_t csid_idx = cfg->csid & 0x3u;
    const uint32_t top_path_off = CSID_TOP_IO_PATH_CFG0 + csid_idx * 4u;
    const uint32_t top_dual_off = CSID_TOP_DUAL_CFG0 + csid_idx * 4u;

    /* Hardware reset: complete CSID, immediate mode (reset_cfg = 0x11),
     * then HW reset command value 1 (cam_ife_csid_ver2_internal_reset). */
    reg_write(c, MARBLE_CSI_CSID, CSID_CMN_RESET_CFG, (1u << 4) | 1u);
    reg_write(c, MARBLE_CSI_CSID, CSID_CMN_RESET_CMD, 1u);
    csi_delay(c, 100);

    /* CSID top wrapper: out_ife_en = bit8, input_core_type = bits[3:0]. */
    reg_write(c, MARBLE_CSI_CSID_TOP, top_path_off, (1u << 8));
    reg_write(c, MARBLE_CSI_CSID_TOP, top_dual_off, 0u);

    /* Clear all relevant IRQs and issue the IRQ command. */
    reg_write(c, MARBLE_CSI_CSID, CSID_CMN_TOP_IRQ_CLEAR, 1u);
    reg_write(c, MARBLE_CSI_CSID, CSID_CSI2_IRQ_CLEAR, 0x0FFFFFFFu);
    reg_write(c, MARBLE_CSI_CSID, CSID_RDI0_IRQ_CLEAR, 0x7FFFu);
    reg_write(c, MARBLE_CSI_CSID, CSID_CMN_BUF_DONE_CLR, 0x2000u);
    reg_write(c, MARBLE_CSI_CSID, CSID_CMN_IRQ_CMD, 1u);

    /* CSI2 RX cfg0: lane_num-1 at bit0, lane_cfg at bit4 (0 for the default
     * single-port D-PHY mapping), D-PHY type 0 at bit24, PHY index at bit20. */
    {
        uint32_t lane_cfg = 0u;
        uint32_t rx_cfg0 = ((uint32_t)(cfg->lanes - 1u) & 0xFu) |
                           ((lane_cfg & 0xFu) << 4) |
                           (((uint32_t)cfg->csiphy & 0xFu) << 20);
        reg_write(c, MARBLE_CSI_CSID, CSID_CSI2_CFG0, rx_cfg0);
    }
    /* CSI2 RX cfg1: ECC correction bit0, VC full-width mode bit2, MISR bit6. */
    reg_write(c, MARBLE_CSI_CSID, CSID_CSI2_CFG1, 0x45u);

    /* Long-packet capture: enable bit0, DT=0x2b at bit4, VC=0 at bit10. */
    reg_write(c, MARBLE_CSI_CSID, CSID_CSI2_CAPTURE_CTRL,
              1u | ((uint32_t)CSID_RAW10_DT << 4) | ((uint32_t)CSID_VC << 10));

    /* RDI0 cfg0: VC bits[24:22], DT bits[21:16], decode format bits[15:12],
     * path enable bit31 (cmn_reg path_en_shift_val = 31). */
    reg_write(c, MARBLE_CSI_CSID, CSID_RDI0_CFG0,
              ((uint32_t)CSID_VC << 22) |
              ((uint32_t)CSID_RAW10_DT << 16) |
              ((uint32_t)CSID_RAW10_DECODE_FMT << 12) |
              (1u << CSID_PATH_ENABLE_BIT));

    /* RDI0 start control: 0 selects sync-none internal start. */
    reg_write(c, MARBLE_CSI_CSID, CSID_RDI0_CTRL, 0u);
    /* RDI0 cfg1: plain packing format; VFE RDI0 applies MIPI RAW10 packing. */
    reg_write(c, MARBLE_CSI_CSID, CSID_RDI0_CFG1, 0u);

    /* Polling path only: leave CSID IRQ masks disabled. */
    reg_write(c, MARBLE_CSI_CSID, CSID_CSI2_IRQ_MASK, 0u);
    reg_write(c, MARBLE_CSI_CSID, CSID_RDI0_IRQ_MASK, 0u);
    reg_write(c, MARBLE_CSI_CSID, CSID_CMN_TOP_IRQ_MASK, 0u);
    reg_write(c, MARBLE_CSI_CSID, CSID_CMN_BUF_DONE_MASK, 0u);
}

/* ---- VFE680_110 -------------------------------------------------------- */
static void vfe_program(const struct marble_camera_csi *c)
{
    const struct marble_camera_csi_config *cfg = &c->config;
    const uint32_t frame_bytes = c->frame_bytes;
    const uint32_t image_cfg0 = (cfg->height << 16) | (cfg->width & 0xFFFFu);

    /* Global reset pulse and release (global_reset_cmd bit0). */
    reg_write(c, MARBLE_CSI_VFE, VFE_TOP_GLOBAL_RESET, 1u);
    csi_delay(c, 10);
    reg_write(c, MARBLE_CSI_VFE, VFE_TOP_GLOBAL_RESET, 0u);

    /* Top common configuration (vfe680_110_top_common_reg). */
    reg_write(c, MARBLE_CSI_VFE, VFE_TOP_CORE_CFG_0, 0u);
    reg_write(c, MARBLE_CSI_VFE, VFE_TOP_DIAG_CONFIG, 1u);

    /* Bus overflow/IRQ state clear. */
    reg_write(c, MARBLE_CSI_VFE, VFE_BUS_OVERFLOW_CLR, 0xFFFFFFFFu);
    reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_GLOBAL_CLR, 1u);
    reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_CLEAR0, VFE_RDI0_DONE_BIT);
    reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_MASK0, VFE_RDI0_DONE_BIT);

    /* RDI0 client: keep disabled while programming its registers. */
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_CFG, 0u);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_IMAGE_ADDR, (uint32_t)c->ring_iova);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_FRAME_INCR, frame_bytes);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_IMAGE_CFG0, image_cfg0);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_IMAGE_CFG1, 0u);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_IMAGE_CFG2, cfg->stride);
    /* MIPI RAW10 packed output (PACKER_FMT_VER3_MIPI10). */
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_PACKER_CFG, VFE_PACKER_FMT_MIPI10);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_BURST_LIMIT, 0xFu);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_IRQ_SUBSAMPLE_PERIOD, 0u);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_IRQ_SUBSAMPLE_PATTERN, 0u);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_FRAMEDROP_PERIOD, 0u);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_FRAMEDROP_PATTERN, 0u);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_MMU_PREFETCH_CFG, 1u);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_MMU_PREFETCH_MAX, 0xFFFFFFFFu);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_CFG, 1u);
}

static void vfe_arm_slot(const struct marble_camera_csi *c, uint32_t slot)
{
    const uint64_t addr = c->ring_iova + (uint64_t)slot * c->frame_bytes;
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_IMAGE_ADDR, (uint32_t)addr);
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_FRAME_INCR, c->frame_bytes);
}

/* ---- public API -------------------------------------------------------- */
int marble_camera_csi_start(struct marble_camera_csi *c, const struct marble_camera_csi_io *io,
                            const struct marble_camera_csi_config *cfg)
{
    if (!c || !io || !cfg) return MARBLE_CSI_ERR_ARG;
    if (c->state == MARBLE_CSI_STATE_RUNNING) return MARBLE_CSI_ERR_STATE;

    if (!io->read || !io->write || !io->dma_addr) return MARBLE_CSI_ERR_ARG;
    if (!cfg->ring) return MARBLE_CSI_ERR_ARG;
    if (cfg->slot >= 4u || cfg->csiphy >= 4u || cfg->csid >= 3u || cfg->vfe >= 3u)
        return MARBLE_CSI_ERR_ARG;
    if (cfg->width < 4u || cfg->width > 8192u || (cfg->width & 1u)) return MARBLE_CSI_ERR_DIM;
    if (cfg->height < 4u || cfg->height > 8192u || (cfg->height & 1u)) return MARBLE_CSI_ERR_DIM;
    if (cfg->lanes < 1u || cfg->lanes > 4u) return MARBLE_CSI_ERR_ARG;
    if (cfg->frame_slots < 1u || cfg->frame_slots > 4u) return MARBLE_CSI_ERR_ARG;
    if (cfg->bayer > 3u) return MARBLE_CSI_ERR_ARG;
    /* cfg->black is uint8_t, so it is always below the 1023 record limit. */

    {
        const uint64_t min_stride = ((uint64_t)cfg->width * 10u + 7u) / 8u;
        const uint64_t frame_bytes = (uint64_t)cfg->stride * cfg->height;
        if ((uint64_t)cfg->stride < min_stride) return MARBLE_CSI_ERR_ARG;
        /* VFE bus stride must be 16-byte aligned (cam_vfe_bus_ver3). */
        if ((cfg->stride & 15u) != 0u) return MARBLE_CSI_ERR_ARG;
        if (frame_bytes == 0u || frame_bytes > MARBLE_CSI_MAX_BYTES) return MARBLE_CSI_ERR_DIM;
        if (frame_bytes > (uint64_t)cfg->ring_bytes / cfg->frame_slots)
            return MARBLE_CSI_ERR_DMA;
        if (frame_bytes * cfg->frame_slots > cfg->ring_bytes) return MARBLE_CSI_ERR_DMA;

        csi_zero(c, sizeof(*c));
        c->io = *io;
        c->config = *cfg;
        c->frame_bytes = (uint32_t)frame_bytes;
        c->current_slot = 0u;
        c->next_slot = 0u;
        c->sequence = 0u;
        c->frame_count = 0u;
        c->drop_count = 0u;
        c->error_flags = 0u;
        c->has_frame = 0u;
    }

    if (c->io.dma_flush) c->io.dma_flush(c->io.context, c->config.ring, c->config.ring_bytes);
    c->ring_iova = c->io.dma_addr(c->io.context, c->config.ring);
    if (c->ring_iova > UINT64_MAX - (uint64_t)c->frame_bytes * c->config.frame_slots)
        return MARBLE_CSI_ERR_DMA;

    csiphy_program(c);
    csid_program(c);
    vfe_program(c);

    c->state = MARBLE_CSI_STATE_RUNNING;
    return MARBLE_CSI_OK;
}

int marble_camera_csi_poll(struct marble_camera_csi *c)
{
    uint32_t status, overflow, ccif;

    if (!c) return MARBLE_CSI_ERR_ARG;
    if (c->state != MARBLE_CSI_STATE_RUNNING) return MARBLE_CSI_ERR_STATE;

    status = reg_read(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_STATUS0);
    overflow = reg_read(c, MARBLE_CSI_VFE, VFE_BUS_OVERFLOW_STATUS);
    ccif = reg_read(c, MARBLE_CSI_VFE, VFE_BUS_CCIF_STATUS);

    if (overflow != 0u || ccif != 0u) {
        c->error_flags |= MARBLE_CSI_ERROR_OVERFLOW;
        reg_write(c, MARBLE_CSI_VFE, VFE_BUS_OVERFLOW_CLR, 0xFFFFFFFFu);
        reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_CLEAR0, VFE_RDI0_DONE_BIT);
        reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_GLOBAL_CLR, 1u);
        return MARBLE_CSI_ERR_HW;
    }

    if (status & VFE_BUS_ERROR_MASK) {
        c->error_flags |= MARBLE_CSI_ERROR_BUS;
        reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_CLEAR0, status);
        reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_GLOBAL_CLR, 1u);
        return MARBLE_CSI_ERR_HW;
    }

    if ((status & VFE_RDI0_DONE_BIT) == 0u) return MARBLE_CSI_PENDING;

    /* Frame complete: acknowledge the bus done bit, invalidate the CPU cache
     * for the completed slot, then advance and re-arm the ring. */
    reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_CLEAR0, VFE_RDI0_DONE_BIT);
    reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_GLOBAL_CLR, 1u);

    {
        const uint32_t slot = c->next_slot;
        uint8_t *buffer = c->config.ring + (size_t)slot * c->frame_bytes;

        if (c->io.dma_invalidate)
            c->io.dma_invalidate(c->io.context, buffer, c->frame_bytes);

        if (c->has_frame && slot == c->current_slot)
            c->drop_count++;

        c->current_slot = slot;
        c->sequence++;
        c->frame_count++;
        c->has_frame = 1u;

        c->next_slot = (slot + 1u) % c->config.frame_slots;
        vfe_arm_slot(c, c->next_slot);
    }

    return MARBLE_CSI_FRAME;
}

int marble_camera_csi_stop(struct marble_camera_csi *c)
{
    if (!c) return MARBLE_CSI_ERR_ARG;

    /* Disable VFE RDI0 client and clear its bus IRQ/overflow state. */
    reg_write(c, MARBLE_CSI_VFE, VFE_RDI0_CFG, 0u);
    reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_MASK0, 0u);
    reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_CLEAR0, VFE_RDI0_DONE_BIT);
    reg_write(c, MARBLE_CSI_VFE, VFE_BUS_IRQ_GLOBAL_CLR, 1u);
    reg_write(c, MARBLE_CSI_VFE, VFE_BUS_OVERFLOW_CLR, 0xFFFFFFFFu);

    /* Disable CSID RDI0 path and clear its IRQs. */
    reg_write(c, MARBLE_CSI_CSID, CSID_RDI0_CFG0, 0u);
    reg_write(c, MARBLE_CSI_CSID, CSID_RDI0_CTRL, 0u);
    reg_write(c, MARBLE_CSI_CSID, CSID_RDI0_IRQ_CLEAR, 0x7FFFu);
    reg_write(c, MARBLE_CSI_CSID, CSID_CSI2_IRQ_CLEAR, 0x0FFFFFFFu);
    reg_write(c, MARBLE_CSI_CSID, CSID_CMN_TOP_IRQ_CLEAR, 1u);
    reg_write(c, MARBLE_CSI_CSID, CSID_CMN_TOP_IRQ_MASK, 0u);
    reg_write(c, MARBLE_CSI_CSID, CSID_CMN_IRQ_CMD, 1u);

    /* Put CSIPHY back into reset and mask its IRQs. */
    for (size_t i = 0; i < sizeof(csiphy_irq_masks) / sizeof(csiphy_irq_masks[0]); ++i)
        reg_write(c, MARBLE_CSI_CSIPHY, csiphy_irq_masks[i].offset, 0u);
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_IRQ_CLEAR0, 0xFFFFFFFFu);
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_IRQ_CMD, 1u);
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_IRQ_CMD, 0u);
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_COMMON_LANE_ENABLE, 0u);
    reg_write(c, MARBLE_CSI_CSIPHY, CSIPHY_RESET_CMD, 1u);

    c->has_frame = 0u;
    c->state = MARBLE_CSI_STATE_STOPPED;
    return MARBLE_CSI_OK;
}

const uint8_t *marble_camera_csi_frame(const struct marble_camera_csi *c, uint32_t *sequence,
                                       uint32_t *sensor_slot, uint32_t *width, uint32_t *height,
                                       uint32_t *stride)
{
    if (!c || !c->has_frame) return NULL;
    if (sequence) *sequence = c->sequence;
    if (sensor_slot) *sensor_slot = c->config.slot;
    if (width) *width = c->config.width;
    if (height) *height = c->config.height;
    if (stride) *stride = c->config.stride;
    return c->config.ring + (size_t)c->current_slot * c->frame_bytes;
}

size_t marble_camera_csi_emit_rwframe1(const struct marble_camera_csi *c, uint8_t *out,
                                       size_t capacity)
{
    const size_t header_bytes = 120u;
    size_t payload, total;
    uint8_t *header;

    if (!c || !out || !c->has_frame) return 0u;
    payload = c->frame_bytes;
    if (payload > MARBLE_CSI_MAX_BYTES - header_bytes) return 0u;
    total = header_bytes + payload;
    if (capacity < total) return 0u;

    header = out;
    csi_zero(header, header_bytes);
    csi_copy(header, "RWFRAME1", 8u);
    put_le32(header + 8, (uint32_t)header_bytes);
    put_le32(header + 12, 1u); /* format = RAW10 frame record */
    put_le32(header + 16, c->config.width);
    put_le32(header + 20, c->config.height);
    put_le32(header + 24, c->config.stride);
    put_le32(header + 28, c->config.bayer);
    put_le32(header + 32, c->config.black);
    put_le32(header + 36, 0u); /* reserved */
    put_le64(header + 40, (uint64_t)c->sequence);
    put_le64(header + 48, (uint64_t)c->sequence); /* time: monotonic stub */
    /* 56..88: exposure/line_ns/gain/frame line fields left zero. */
    put_le32(header + 92, c->config.slot);
    /* 96..119: pad left zero. */

    csi_copy(out + header_bytes,
             c->config.ring + (size_t)c->current_slot * c->frame_bytes, payload);
    return total;
}
