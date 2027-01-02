// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#include <stdint.h>

#include "MarbleCameraRegs.h"

/*
 * Freestanding SM7475 CCI I2C master + sensor chip-ID probe state machine.
 * No libc, no dynamic allocation; all MMIO goes through the ops vtable so
 * the driver is fully host-testable.
 */

struct marble_camera_cci_io {
    void *context;
    uint32_t (*read)(void *, uint32_t reg);
    void (*write)(void *, uint32_t reg, uint32_t value);
    void (*delay_us)(void *, unsigned us);
};

enum {
    MARBLE_CCI_OK = 0,
    MARBLE_CCI_PENDING = 1,
    MARBLE_CCI_ERR_ARG = -1,
    MARBLE_CCI_ERR_STATE = -2,
    MARBLE_CCI_ERR_NACK = -3,
    MARBLE_CCI_ERR_TIMEOUT = -4,
    MARBLE_CCI_ERR_ID = -5,
    MARBLE_CCI_ERR_NO_DEVICE = -6
};

struct marble_camera_cci {
    const struct marble_camera_cci_io *io;
    uint8_t master;
    uint8_t initialized;
    uint32_t nacks;
    uint32_t recoveries;
    uint32_t timeouts;
    /* Pending transaction state. */
    uint8_t pending_queue;
    uint8_t pending_kind;
    uint32_t pending_status;
};

int marble_camera_cci_init(struct marble_camera_cci *c,
                           const struct marble_camera_cci_io *io,
                           uint8_t master);
int marble_camera_cci_read(struct marble_camera_cci *c, uint8_t addr7,
                           uint32_t reg, uint8_t reg_bytes, uint8_t *data,
                           uint8_t count);
int marble_camera_cci_write(struct marble_camera_cci *c, uint8_t addr7,
                            uint32_t reg, uint8_t reg_bytes,
                            const uint8_t *data, uint8_t count);
int marble_camera_cci_recover(struct marble_camera_cci *c);

struct marble_camera_probe {
    const struct MarbleCameraSensor *sensor;
    struct marble_camera_cci *cci;
    uint8_t addr_index;
    uint8_t retries;
    uint8_t phase;
    uint8_t matched_addr;
    uint32_t chip_id;
    uint32_t attempts;
    int result;
    /* Internal bookkeeping (not part of the public contract). */
    uint8_t saw_response;
};

void marble_camera_probe_start(struct marble_camera_probe *p,
                               struct marble_camera_cci *c,
                               const struct MarbleCameraSensor *sensor);
int marble_camera_probe_step(struct marble_camera_probe *p);
int marble_camera_probe_run(struct marble_camera_probe *p);
