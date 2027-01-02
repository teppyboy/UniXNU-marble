// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stddef.h>
#include <stdint.h>

/*
 * SM7475 (marble) first-light RAW10 capture path:
 * CSIPHY 2.1.3-m16t -> CSID680_110 -> VFE680_110 RDI0 -> bounded DMA ring.
 *
 * Freestanding C11: no libc, no allocation. All register and DMA access goes
 * through the caller supplied MMIO/DMA vtable so the state machine can be
 * exercised on a host.
 *
 * The register set is an explicit hardware-unverified bring-up set derived
 * from the Qualcomm camera-kernel headers named in MarbleCameraCsi.c. Analog
 * calibration, settle time and data-rate tables still need live tuning.
 */

enum marble_camera_csi_window {
    MARBLE_CSI_CSIPHY = 0,
    MARBLE_CSI_CSID,
    MARBLE_CSI_CSID_TOP,
    MARBLE_CSI_VFE
};

struct marble_camera_csi_io {
    void *context;
    uint32_t (*read)(void *context, enum marble_camera_csi_window window, uint32_t offset);
    void (*write)(void *context, enum marble_camera_csi_window window, uint32_t offset, uint32_t value);
    uint64_t (*dma_addr)(void *context, const void *buffer);
    void (*dma_flush)(void *context, const void *buffer, size_t bytes);
    void (*dma_invalidate)(void *context, const void *buffer, size_t bytes);
    void (*delay_us)(void *context, unsigned us);
};

struct marble_camera_csi_config {
    uint8_t slot, csiphy, csid, vfe, lanes;
    uint32_t width, height, stride;
    uint8_t bayer, black;
    uint8_t *ring;
    size_t ring_bytes;
    uint8_t frame_slots; /* 1..4 slots; each slot holds stride*height bytes */
};

enum {
    MARBLE_CSI_OK = 0,
    MARBLE_CSI_PENDING = 1,
    MARBLE_CSI_FRAME = 2,
    MARBLE_CSI_ERR_ARG = -1,
    MARBLE_CSI_ERR_STATE = -2,
    MARBLE_CSI_ERR_DMA = -3,
    MARBLE_CSI_ERR_TIMEOUT = -4,
    MARBLE_CSI_ERR_HW = -5,
    MARBLE_CSI_ERR_DIM = -6
};

/* Values stored in marble_camera_csi.state. */
enum {
    MARBLE_CSI_STATE_STOPPED = 0,
    MARBLE_CSI_STATE_RUNNING = 1
};

/* Bits stored in marble_camera_csi.error_flags. */
enum {
    MARBLE_CSI_ERROR_OVERFLOW = 1u << 0,
    MARBLE_CSI_ERROR_BUS = 1u << 1,
    MARBLE_CSI_ERROR_DMA = 1u << 2,
    MARBLE_CSI_ERROR_TIMEOUT = 1u << 3
};

struct marble_camera_csi {
    struct marble_camera_csi_io io;
    struct marble_camera_csi_config config;
    uint32_t current_slot; /* slot holding the most recent completed frame */
    uint32_t next_slot;    /* slot armed in VFE for the next frame */
    uint32_t sequence;
    uint32_t frame_count;
    uint32_t drop_count;
    uint32_t error_flags;
    uint32_t state;
    uint32_t frame_bytes;
    uint64_t ring_iova;
    uint8_t has_frame;
};

/* 16-byte aligned RAW10 MIPI packed stride: align16(ceil(width*10/8)). */
uint32_t marble_camera_csi_stride(uint32_t width);

int marble_camera_csi_start(struct marble_camera_csi *c, const struct marble_camera_csi_io *io,
                            const struct marble_camera_csi_config *cfg);

/* MARBLE_CSI_PENDING, MARBLE_CSI_FRAME, or a negative MARBLE_CSI_ERR_* value.
 * Advances the DMA ring slot and re-arms VFE RDI0 when a frame completes. */
int marble_camera_csi_poll(struct marble_camera_csi *c);

int marble_camera_csi_stop(struct marble_camera_csi *c);

const uint8_t *marble_camera_csi_frame(const struct marble_camera_csi *c, uint32_t *sequence,
                                       uint32_t *sensor_slot, uint32_t *width, uint32_t *height,
                                       uint32_t *stride);

/* Copies the 120-byte RWFRAME1 header plus stride*height payload of the most
 * recent frame. Returns total bytes copied, or 0 if no frame or too small. */
size_t marble_camera_csi_emit_rwframe1(const struct marble_camera_csi *c, uint8_t *out,
                                       size_t capacity);
