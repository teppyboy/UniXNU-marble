"""Host ASan/UBSan checks for the SM7475 camera CCI, power and CSI drivers.

No hardware, network or external source tree is required. The C harness models
the CCI MMIO queue engine, PMIC/clock/GPIO callbacks, CSIPHY/CSID/VFE register
windows and a DMA ring, then feeds an emitted RWFRAME1 record through
scripts/capture_marble_camera.c.
"""
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

repo = Path(__file__).resolve().parents[2]
flags = ['clang', '-std=gnu11', '-Wall', '-Wextra', '-Werror',
         '-fsanitize=address,undefined', '-I', str(repo / 'package'),
         '-I', str(repo / 'hal')]

CCI_POWER_C = r'''
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "MarbleCameraRegs.h"
#include "MarbleCameraWiring.h"
#include "MarbleCameraCci.h"
#include "MarbleCameraPower.h"

static int failures;
#define CHECK(cond, ...) do { \
    if (!(cond)) { \
        failures++; \
        fprintf(stderr, "FAIL %s:%d: ", __FILE__, __LINE__); \
        fprintf(stderr, __VA_ARGS__); \
        fputc('\n', stderr); \
    } \
} while (0)

/* ------------------------------------------------------------------ */
/* CCI MMIO mock                                                       */
/* ------------------------------------------------------------------ */

#define MOCK_MAX_SENSORS 8
#define MOCK_MAX_WORDS 64

struct mock_sensor {
    uint8_t addr7;
    uint32_t chip_reg;
    uint8_t reg_bytes;
    uint8_t data_bytes;
    uint32_t chip_id;
    bool present;
    bool timeout;
    int nack_remaining;
    uint8_t write_payload[32];
    int write_payload_len;
    int write_count;
    uint32_t last_write_reg;
};

struct mock_cci {
    struct mock_sensor sensors[MOCK_MAX_SENSORS];
    int nsensors;
    uint32_t regs[0x1000 / 4];
    uint32_t load_words[2][2][MOCK_MAX_WORDS];
    int load_count[2][2];
    int cur_count[2][2];
    uint32_t exec_count[2][2];
    uint32_t irq_status0;
    uint32_t irq_status1;
    uint32_t irq_mask0;
    uint32_t irq_mask1;
    uint32_t report_status[2][2];
    uint32_t read_fifo[2][MOCK_MAX_WORDS];
    int read_level[2];
    int read_pos[2];
    uint32_t halt_writes;
    uint32_t reset_writes;
    bool halt_never_ack;
    bool queue_stuck;
    int delay_calls;
    int write_cmd_seen;
    int set_param_seen;
    int lock_seen;
    int unlock_seen;
    int report_seen;
    int read_cmd_seen;
    int write_disable_seen;
};

static struct mock_sensor *mock_find_sensor(struct mock_cci *m, uint8_t addr7)
{
    for (int i = 0; i < m->nsensors; i++)
        if (m->sensors[i].addr7 == addr7 && m->sensors[i].present)
            return &m->sensors[i];
    return NULL;
}

static void mock_add_sensor(struct mock_cci *m, uint8_t addr7, uint32_t reg,
                            uint8_t reg_bytes, uint8_t data_bytes, uint32_t id)
{
    struct mock_sensor *s = &m->sensors[m->nsensors++];
    memset(s, 0, sizeof(*s));
    s->addr7 = addr7;
    s->chip_reg = reg;
    s->reg_bytes = reg_bytes;
    s->data_bytes = data_bytes;
    s->chip_id = id;
    s->present = true;
}

static uint32_t mock_irq_report_bit(uint8_t master, uint8_t queue)
{
    if (master == 0u)
        return queue == 0u ? MARBLE_CCI_Q0_REPORT_M0 : MARBLE_CCI_Q1_REPORT_M0;
    return queue == 0u ? MARBLE_CCI_Q0_REPORT_M1 : MARBLE_CCI_Q1_REPORT_M1;
}

static uint32_t mock_irq_nack_bit(uint8_t master, uint8_t queue)
{
    if (master == 0u)
        return queue == 0u ? MARBLE_CCI_NACK_Q0_M0 : MARBLE_CCI_NACK_Q1_M0;
    return queue == 0u ? MARBLE_CCI_NACK_Q0_M1 : MARBLE_CCI_NACK_Q1_M1;
}

static uint32_t mock_irq_rd_done_bit(uint8_t master)
{
    return master == 0u ? MARBLE_CCI_RD_DONE_M0 : MARBLE_CCI_RD_DONE_M1;
}

static void mock_fill_read(struct mock_cci *m, struct mock_sensor *s, uint8_t count)
{
    uint8_t stream[64];
    int total = 1 + (int)count;
    if (total > (int)sizeof(stream))
        total = (int)sizeof(stream);
    memset(stream, 0, sizeof(stream));
    /* The first byte of the CCI read FIFO is skipped by the driver. */
    for (int i = 0; i < count && i < s->data_bytes && i < 4; i++)
        stream[1 + i] = (uint8_t)(s->chip_id >> (8 * (s->data_bytes - 1 - i)));
    int words = (total + 3) / 4;
    for (int w = 0; w < words; w++) {
        uint32_t word = 0;
        for (int b = 0; b < 4; b++) {
            int idx = w * 4 + b;
            if (idx < total)
                word |= (uint32_t)stream[idx] << (8 * b);
        }
        m->read_fifo[0][w] = word; /* master filled below via parameter? */
    }
    (void)s;
}

static void mock_fill_read_for(struct mock_cci *m, uint8_t master,
                               struct mock_sensor *s, uint8_t count)
{
    uint8_t stream[64];
    int total = 1 + (int)count;
    if (total > (int)sizeof(stream))
        total = (int)sizeof(stream);
    memset(stream, 0, sizeof(stream));
    for (int i = 0; i < (int)count && i < (int)s->data_bytes && i < 4; i++)
        stream[1 + i] = (uint8_t)(s->chip_id >> (8 * (s->data_bytes - 1 - i)));
    int words = (total + 3) / 4;
    for (int w = 0; w < words; w++) {
        uint32_t word = 0;
        for (int b = 0; b < 4; b++) {
            int idx = w * 4 + b;
            if (idx < total)
                word |= (uint32_t)stream[idx] << (8 * b);
        }
        m->read_fifo[master][w] = word;
    }
    m->read_level[master] = words;
    m->read_pos[master] = 0;
}

static void mock_execute_queue(struct mock_cci *m, uint8_t master, uint8_t queue)
{
    if (m->queue_stuck)
        return;
    uint32_t addr7 = 0;
    uint32_t reg = 0;
    uint8_t reg_bytes = 0;
    bool nack_pending = false;
    int count = m->load_count[master][queue];
    if (count > MOCK_MAX_WORDS)
        count = MOCK_MAX_WORDS;
    int i = 0;
    while (i < count) {
        uint32_t word = m->load_words[master][queue][i];
        uint32_t cmd = word & 0xfu;
        switch (cmd) {
        case MARBLE_CCI_CMD_SET_PARAM:
            m->set_param_seen++;
            addr7 = (word >> 4) & 0x7fu;
            i++;
            break;
        case MARBLE_CCI_CMD_LOCK:
            m->lock_seen++;
            i++;
            break;
        case MARBLE_CCI_CMD_UNLOCK:
            m->unlock_seen++;
            i++;
            break;
        case MARBLE_CCI_CMD_REPORT:
            m->report_seen++;
            m->irq_status0 |= mock_irq_report_bit(master, queue);
            m->report_status[master][queue] = nack_pending ? MARBLE_CCI_REPORT_STATUS_NACK : 0u;
            i++;
            break;
        case MARBLE_CCI_CMD_WRITE: {
            m->write_cmd_seen++;
            uint8_t payload_len = (uint8_t)((word >> 4) & 0xfu);
            uint8_t bytes[32];
            memset(bytes, 0, sizeof(bytes));
            int have = 0;
            for (int b = 1; b < 4 && have < payload_len; b++)
                bytes[have++] = (uint8_t)(word >> (8 * b));
            i++;
            while (have < payload_len && i < count) {
                uint32_t w = m->load_words[master][queue][i++];
                for (int b = 0; b < 4 && have < payload_len; b++)
                    bytes[have++] = (uint8_t)(w >> (8 * b));
            }
            struct mock_sensor *s = mock_find_sensor(m, (uint8_t)addr7);
            if (!s) {
                nack_pending = true;
            } else if (s->nack_remaining > 0) {
                s->nack_remaining--;
                nack_pending = true;
            } else if (s->timeout) {
                /* leave queue without completion */
            } else {
                s->write_count++;
                s->write_payload_len = payload_len;
                memcpy(s->write_payload, bytes, payload_len);
                uint32_t r = 0;
                for (int b = 0; b < s->reg_bytes && b < payload_len; b++)
                    r = (r << 8) | bytes[b];
                s->last_write_reg = r;
            }
            break;
        }
        case MARBLE_CCI_CMD_WRITE_DISABLE_P: {
            m->write_disable_seen++;
            reg_bytes = (uint8_t)((word >> 4) & 0xfu);
            reg = 0;
            for (int b = 0; b < reg_bytes; b++)
                reg = (reg << 8) | ((word >> (8 * (b + 1))) & 0xffu);
            i++;
            break;
        }
        case MARBLE_CCI_CMD_READ: {
            m->read_cmd_seen++;
            uint8_t num = (uint8_t)((word >> 4) & 0xfu);
            i++;
            struct mock_sensor *s = mock_find_sensor(m, (uint8_t)addr7);
            if (!s || s->nack_remaining > 0) {
                if (s && s->nack_remaining > 0)
                    s->nack_remaining--;
                m->irq_status0 |= mock_irq_nack_bit(master, queue);
            } else if (s->timeout) {
                /* no completion bit: driver timeout path */
            } else if (s->chip_reg == reg || reg == 0) {
                mock_fill_read_for(m, master, s, num);
                m->irq_status0 |= mock_irq_rd_done_bit(master);
            } else {
                /* unknown register still returns chip ID bytes in this model */
                mock_fill_read_for(m, master, s, num);
                m->irq_status0 |= mock_irq_rd_done_bit(master);
            }
            break;
        }
        default:
            i++;
            break;
        }
    }
    m->load_count[master][queue] = 0;
    m->cur_count[master][queue] = 0;
    (void)mock_fill_read;
}

static int mock_queue_index(uint32_t reg, uint8_t *master, uint8_t *queue,
                            uint32_t *offset)
{
    for (uint8_t m = 0; m < 2; m++) {
        for (uint8_t q = 0; q < 2; q++) {
            uint32_t base = MARBLE_CCI_QUEUE_BASE(m, q);
            if (reg >= base && reg < base + 0x100u) {
                *master = m;
                *queue = q;
                *offset = reg - base;
                return 1;
            }
        }
    }
    return 0;
}

static uint32_t mock_cci_read(void *ctx, uint32_t reg)
{
    struct mock_cci *m = ctx;
    uint8_t master, queue;
    uint32_t off;
    if (reg == MARBLE_CCI_IRQ_STATUS_0)
        return m->irq_status0;
    if (reg == MARBLE_CCI_IRQ_STATUS_1)
        return m->irq_status1;
    if (reg == MARBLE_CCI_IRQ_MASK_0)
        return m->irq_mask0;
    if (reg == MARBLE_CCI_IRQ_MASK_1)
        return m->irq_mask1;
    if (mock_queue_index(reg, &master, &queue, &off)) {
        if (off == 0x04u)
            return (uint32_t)m->cur_count[master][queue];
        if (off == 0x0cu)
            return m->report_status[master][queue];
    }
    for (uint8_t mi = 0; mi < 2; mi++) {
        if (reg == MARBLE_CCI_READ_BUF_LEVEL(mi))
            return (uint32_t)m->read_level[mi];
        if (reg == MARBLE_CCI_READ_DATA(mi)) {
            if (m->read_pos[mi] < MOCK_MAX_WORDS)
                return m->read_fifo[mi][m->read_pos[mi]++];
            return 0;
        }
    }
    if (reg < sizeof(m->regs))
        return m->regs[reg / 4];
    return 0;
}

static void mock_cci_write(void *ctx, uint32_t reg, uint32_t value)
{
    struct mock_cci *m = ctx;
    uint8_t master, queue;
    uint32_t off;
    if (mock_queue_index(reg, &master, &queue, &off)) {
        if (off == 0x10u) {
            if (m->load_count[master][queue] < MOCK_MAX_WORDS)
                m->load_words[master][queue][m->load_count[master][queue]++] = value;
            m->cur_count[master][queue]++;
            return;
        }
        if (off == 0x00u) {
            m->exec_count[master][queue] = value;
            return;
        }
        if (off == 0x0cu) {
            m->report_status[master][queue] = value;
            return;
        }
    }
    if (reg == MARBLE_CCI_QUEUE_START) {
        for (uint8_t mi = 0; mi < 2; mi++)
            for (uint8_t q = 0; q < 2; q++)
                if (value & (1u << (mi * 2u + q)))
                    mock_execute_queue(m, mi, q);
        return;
    }
    if (reg == MARBLE_CCI_IRQ_CLEAR_0) {
        m->irq_status0 &= ~value;
        return;
    }
    if (reg == MARBLE_CCI_IRQ_CLEAR_1) {
        m->irq_status1 &= ~value;
        return;
    }
    if (reg == MARBLE_CCI_IRQ_MASK_0) {
        m->irq_mask0 = value;
        return;
    }
    if (reg == MARBLE_CCI_IRQ_MASK_1) {
        m->irq_mask1 = value;
        return;
    }
    if (reg == MARBLE_CCI_HALT_REQ) {
        m->halt_writes++;
        if (!m->halt_never_ack) {
            if (value & 1u)
                m->irq_status0 |= MARBLE_CCI_HALT_ACK_M0;
            if (value & 2u)
                m->irq_status0 |= MARBLE_CCI_HALT_ACK_M1;
        }
        return;
    }
    if (reg == MARBLE_CCI_RESET_CMD) {
        m->reset_writes++;
        if (value & (MARBLE_CCI_RESET_MASTER_M0 | MARBLE_CCI_RESET_MASTER_M1))
            m->irq_status0 |= MARBLE_CCI_RST_DONE_ACK;
        return;
    }
    if (reg < sizeof(m->regs))
        m->regs[reg / 4] = value;
}

static void mock_cci_delay(void *ctx, unsigned us)
{
    struct mock_cci *m = ctx;
    m->delay_calls++;
    (void)us;
}

static void mock_cci_init(struct mock_cci *m)
{
    memset(m, 0, sizeof(*m));
}

static struct marble_camera_cci_io mock_io(struct mock_cci *m)
{
    struct marble_camera_cci_io io = {
        .context = m,
        .read = mock_cci_read,
        .write = mock_cci_write,
        .delay_us = mock_cci_delay,
    };
    return io;
}

static void test_cci_init_timing(void)
{
    struct mock_cci m;
    mock_cci_init(&m);
    struct marble_camera_cci_io io = mock_io(&m);
    struct marble_camera_cci c;
    CHECK(marble_camera_cci_init(&c, &io, 0u) == MARBLE_CCI_OK, "cci init master0");
    uint32_t expect_scl = ((uint32_t)MARBLE_CCI_400K_THIGH << 16) | MARBLE_CCI_400K_TLOW;
    uint32_t expect_sda0 = ((uint32_t)MARBLE_CCI_400K_TSU_STO << 16) | MARBLE_CCI_400K_TSU_STA;
    uint32_t expect_sda1 = ((uint32_t)MARBLE_CCI_400K_THD_DAT << 16) | MARBLE_CCI_400K_THD_STA;
    uint32_t expect_sda2 = MARBLE_CCI_400K_TBUF;
    uint32_t expect_misc = ((uint32_t)MARBLE_CCI_400K_SCL_STRETCH_EN << 8) |
                           ((uint32_t)MARBLE_CCI_400K_TRDHLD << 4) | MARBLE_CCI_400K_TSP;
    CHECK(m.regs[MARBLE_CCI_SCL_CTL(0) / 4] == expect_scl,
          "SCL_CTL 0x%08x != 0x%08x", m.regs[MARBLE_CCI_SCL_CTL(0) / 4], expect_scl);
    CHECK(m.regs[MARBLE_CCI_SDA_CTL_0(0) / 4] == expect_sda0,
          "SDA_CTL_0 0x%08x != 0x%08x", m.regs[MARBLE_CCI_SDA_CTL_0(0) / 4], expect_sda0);
    CHECK(m.regs[MARBLE_CCI_SDA_CTL_1(0) / 4] == expect_sda1,
          "SDA_CTL_1 0x%08x != 0x%08x", m.regs[MARBLE_CCI_SDA_CTL_1(0) / 4], expect_sda1);
    CHECK(m.regs[MARBLE_CCI_SDA_CTL_2(0) / 4] == expect_sda2,
          "SDA_CTL_2 0x%08x != 0x%08x", m.regs[MARBLE_CCI_SDA_CTL_2(0) / 4], expect_sda2);
    CHECK(m.regs[MARBLE_CCI_MISC_CTL(0) / 4] == expect_misc,
          "MISC_CTL 0x%08x != 0x%08x", m.regs[MARBLE_CCI_MISC_CTL(0) / 4], expect_misc);
    CHECK(marble_camera_cci_init(&c, &io, 2u) == MARBLE_CCI_ERR_ARG, "bad master rejected");
    CHECK(marble_camera_cci_init(NULL, &io, 0u) == MARBLE_CCI_ERR_ARG, "null cci rejected");
    CHECK(marble_camera_cci_init(&c, NULL, 0u) == MARBLE_CCI_ERR_ARG, "null io rejected");
    CHECK(MARBLE_CCI_BASE(0) == 0x0ac15000u && MARBLE_CCI_BASE(1) == 0x0ac16000u,
          "CCI base addresses");
}

static const struct MarbleCameraSensor *sensor_for_slot(unsigned slot)
{
    return &marble_camera_sensors[slot];
}

static void add_sensor_from_desc(struct mock_cci *m, const struct MarbleCameraSensor *s,
                                 uint8_t addr7)
{
    mock_add_sensor(m, addr7, s->chip_reg, s->chip_reg_bytes,
                    s->chip_data_bytes, s->chip_id);
}

static void test_cci_probe_all(void)
{
    struct mock_cci m[4];
    struct marble_camera_cci c[4];
    struct marble_camera_cci_io io[4];
    static const uint8_t slot_master[4] = {1, 0, 0, 0};
    for (unsigned slot = 0; slot < 4; slot++) {
        mock_cci_init(&m[slot]);
        io[slot] = mock_io(&m[slot]);
        const struct MarbleCameraSensor *s = sensor_for_slot(slot);
        CHECK(s->lanes == (slot == 3 ? 1u : 4u), "slot %u lanes %u", slot, s->lanes);
        add_sensor_from_desc(&m[slot], s, s->i2c_7bit[0]);
        CHECK(marble_camera_cci_init(&c[slot], &io[slot], slot_master[slot]) ==
              MARBLE_CCI_OK, "slot %u cci init", slot);
    }
    for (unsigned slot = 0; slot < 4; slot++) {
        const struct MarbleCameraSensor *s = sensor_for_slot(slot);
        struct marble_camera_probe p;
        marble_camera_probe_start(&p, &c[slot], s);
        CHECK(c[slot].master == slot_master[slot], "slot %u master %u", slot,
              c[slot].master);
        int rc = marble_camera_probe_run(&p);
        CHECK(rc == 1, "slot %u (%s) probe rc %d expected 1", slot, s->name, rc);
        CHECK(p.matched_addr == s->i2c_7bit[0], "slot %u matched 0x%02x expected 0x%02x",
              slot, p.matched_addr, s->i2c_7bit[0]);
        CHECK(p.chip_id == s->chip_id, "slot %u chip_id 0x%x expected 0x%x",
              slot, p.chip_id, s->chip_id);
        CHECK(p.attempts == 1, "slot %u attempts %u expected 1", slot, p.attempts);
        CHECK(m[slot].read_cmd_seen >= 1, "slot %u read command words", slot);
        CHECK(m[slot].set_param_seen >= 1, "slot %u set_param words", slot);
        CHECK(m[slot].lock_seen >= 1 && m[slot].unlock_seen >= 1,
              "slot %u lock/unlock words", slot);
    }
}

static void test_cci_address_fallback(void)
{
    struct mock_cci m;
    mock_cci_init(&m);
    const struct MarbleCameraSensor *s = sensor_for_slot(0);
    /* Sensor answers only on the second candidate address. */
    add_sensor_from_desc(&m, s, s->i2c_7bit[1]);
    struct marble_camera_cci_io io = mock_io(&m);
    struct marble_camera_cci c;
    CHECK(marble_camera_cci_init(&c, &io, 1u) == MARBLE_CCI_OK, "cci init");
    struct marble_camera_probe p;
    marble_camera_probe_start(&p, &c, s);
    int rc = marble_camera_probe_run(&p);
    CHECK(rc == 1, "fallback probe rc %d", rc);
    CHECK(p.matched_addr == s->i2c_7bit[1], "fallback matched 0x%02x", p.matched_addr);
    CHECK(p.attempts >= 2, "fallback attempts %u", p.attempts);
    CHECK(c.nacks >= 1, "fallback nacks %u", c.nacks);
    CHECK(m.halt_writes >= 1, "fallback recovery HALT_REQ writes %u", m.halt_writes);
}

static void test_cci_nack_retry(void)
{
    struct mock_cci m;
    mock_cci_init(&m);
    const struct MarbleCameraSensor *s = sensor_for_slot(2);
    add_sensor_from_desc(&m, s, s->i2c_7bit[0]);
    m.sensors[0].nack_remaining = 1; /* first attempt NACKs, retry succeeds */
    struct marble_camera_cci_io io = mock_io(&m);
    struct marble_camera_cci c;
    CHECK(marble_camera_cci_init(&c, &io, 0u) == MARBLE_CCI_OK, "cci init");
    struct marble_camera_probe p;
    marble_camera_probe_start(&p, &c, s);
    int rc = marble_camera_probe_run(&p);
    CHECK(rc == 1, "nack-retry probe rc %d", rc);
    CHECK(p.matched_addr == s->i2c_7bit[0], "nack-retry matched 0x%02x", p.matched_addr);
    CHECK(c.nacks >= 1, "nack-retry nacks %u", c.nacks);
    CHECK(c.recoveries >= 1, "nack-retry recoveries %u", c.recoveries);
    CHECK(m.halt_writes >= 1, "nack-retry HALT_REQ writes %u", m.halt_writes);
    CHECK(p.attempts == 2, "nack-retry attempts %u expected 2", p.attempts);
}

static void test_cci_timeout_recover(void)
{
    struct mock_cci m;
    mock_cci_init(&m);
    const struct MarbleCameraSensor *s = sensor_for_slot(1);
    add_sensor_from_desc(&m, s, s->i2c_7bit[0]);
    m.sensors[0].timeout = true;
    m.halt_never_ack = true; /* force RESET_CMD fallback path */
    struct marble_camera_cci_io io = mock_io(&m);
    struct marble_camera_cci c;
    CHECK(marble_camera_cci_init(&c, &io, 0u) == MARBLE_CCI_OK, "cci init");
    uint8_t data[2] = {0, 0};
    int rc = marble_camera_cci_read(&c, s->i2c_7bit[0], s->chip_reg,
                                    s->chip_reg_bytes, data, 2);
    CHECK(rc == MARBLE_CCI_ERR_TIMEOUT, "timeout read rc %d expected %d", rc,
          MARBLE_CCI_ERR_TIMEOUT);
    CHECK(c.timeouts >= 1, "timeout count %u", c.timeouts);
    CHECK(c.recoveries >= 1, "timeout recoveries %u", c.recoveries);
    CHECK(m.halt_writes >= 1, "timeout HALT_REQ writes %u", m.halt_writes);
    CHECK(m.reset_writes >= 1, "timeout RESET_CMD writes %u", m.reset_writes);
    /* Recovery must leave the controller usable. */
    m.sensors[0].timeout = false;
    m.halt_never_ack = false;
    rc = marble_camera_cci_read(&c, s->i2c_7bit[0], s->chip_reg,
                                s->chip_reg_bytes, data, 2);
    CHECK(rc == MARBLE_CCI_OK, "post-recover read rc %d", rc);
    CHECK(((uint32_t)data[0] << 8 | data[1]) == s->chip_id,
          "post-recover chip id 0x%02x%02x", data[0], data[1]);
}

static void test_cci_malformed_and_missing(void)
{
    struct mock_cci m;
    mock_cci_init(&m);
    const struct MarbleCameraSensor *s = sensor_for_slot(0);
    add_sensor_from_desc(&m, s, s->i2c_7bit[0]);
    m.sensors[0].chip_id = 0x1234u; /* wrong chip ID on every address */
    struct marble_camera_cci_io io = mock_io(&m);
    struct marble_camera_cci c;
    CHECK(marble_camera_cci_init(&c, &io, 1u) == MARBLE_CCI_OK, "cci init");
    struct marble_camera_probe p;
    marble_camera_probe_start(&p, &c, s);
    int rc = marble_camera_probe_run(&p);
    CHECK(rc == MARBLE_CCI_ERR_ID, "wrong-id probe rc %d expected %d", rc, MARBLE_CCI_ERR_ID);
    CHECK(p.attempts >= s->addr_count, "wrong-id attempts %u expected >= %u", p.attempts,
          s->addr_count);
    CHECK(p.matched_addr == 0, "wrong-id matched_addr %u", p.matched_addr);
    CHECK(p.chip_id == 0x1234u, "wrong-id reported chip_id 0x%x", p.chip_id);

    struct mock_cci m2;
    mock_cci_init(&m2);
    struct marble_camera_cci_io io2 = mock_io(&m2);
    struct marble_camera_cci c2;
    CHECK(marble_camera_cci_init(&c2, &io2, 0u) == MARBLE_CCI_OK, "cci init 2");
    const struct MarbleCameraSensor *s2 = sensor_for_slot(2);
    struct marble_camera_probe p2;
    marble_camera_probe_start(&p2, &c2, s2);
    rc = marble_camera_probe_run(&p2);
    CHECK(rc == MARBLE_CCI_ERR_NO_DEVICE, "no-device probe rc %d expected %d", rc,
          MARBLE_CCI_ERR_NO_DEVICE);
    CHECK(p2.matched_addr == 0, "no-device matched_addr %u", p2.matched_addr);
}

static void test_cci_write(void)
{
    struct mock_cci m;
    mock_cci_init(&m);
    const struct MarbleCameraSensor *s = sensor_for_slot(0);
    add_sensor_from_desc(&m, s, s->i2c_7bit[0]);
    struct marble_camera_cci_io io = mock_io(&m);
    struct marble_camera_cci c;
    CHECK(marble_camera_cci_init(&c, &io, 1u) == MARBLE_CCI_OK, "cci init");
    const uint8_t payload[2] = {0x12u, 0x34u};
    int rc = marble_camera_cci_write(&c, s->i2c_7bit[0], 0x0100u, 2u, payload, 2u);
    CHECK(rc == MARBLE_CCI_OK, "cci write rc %d", rc);
    CHECK(m.write_cmd_seen >= 1, "WRITE_CMD word decoded (got %d)", m.write_cmd_seen);
    CHECK(m.sensors[0].write_count == 1, "sensor write count %d", m.sensors[0].write_count);
    if (m.sensors[0].write_count == 1) {
        CHECK(m.sensors[0].write_payload_len == 4, "write payload len %d",
              m.sensors[0].write_payload_len);
        CHECK(m.sensors[0].last_write_reg == 0x0100u, "write reg 0x%x",
              m.sensors[0].last_write_reg);
        CHECK(m.sensors[0].write_payload[2] == 0x12u &&
              m.sensors[0].write_payload[3] == 0x34u, "write data bytes");
    }
    /* Argument validation. */
    CHECK(marble_camera_cci_write(&c, 0x80u, 0x100u, 2u, payload, 2u) == MARBLE_CCI_ERR_ARG,
          "write bad addr");
    CHECK(marble_camera_cci_write(&c, 0x10u, 0x100u, 0u, payload, 2u) == MARBLE_CCI_ERR_ARG,
          "write bad reg_bytes");
    CHECK(marble_camera_cci_write(&c, 0x10u, 0x100u, 2u, NULL, 2u) == MARBLE_CCI_ERR_ARG,
          "write null data");
}

/* ------------------------------------------------------------------ */
/* Power mock                                                          */
/* ------------------------------------------------------------------ */

enum ev_type {
    EV_GDSC = 1,
    EV_RAIL,
    EV_MCLK,
    EV_PINMUX,
    EV_GPIO,
    EV_DELAY,
};

struct pwr_event {
    int type;
    int a;
    int b;
    int c;
    bool failed;
};

#define MAX_EVENTS 256

struct power_mock {
    struct pwr_event events[MAX_EVENTS];
    int nevents;
    bool gdsc;
    bool rails[MARBLE_RAIL_COUNT];
    bool mclk_on[8];
    uint32_t mclk_hz[8];
    uint8_t pinmux[256];
    bool gpio[256];
    int call_count;
    int fail_at_call;
};

static void pwr_log(struct power_mock *m, int type, int a, int b, int c, bool failed)
{
    if (m->nevents < MAX_EVENTS)
        m->events[m->nevents++] = (struct pwr_event){type, a, b, c, failed};
}

static bool pwr_should_fail(struct power_mock *m)
{
    bool fail = m->call_count == m->fail_at_call;
    m->call_count++;
    return fail;
}

static int mock_gdsc_set(void *ctx, bool on)
{
    struct power_mock *m = ctx;
    bool fail = pwr_should_fail(m);
    pwr_log(m, EV_GDSC, on ? 1 : 0, 0, 0, fail);
    if (fail)
        return -1;
    m->gdsc = on;
    return 0;
}

static int mock_rail_set(void *ctx, enum marble_camera_rail rail, bool on)
{
    struct power_mock *m = ctx;
    bool fail = pwr_should_fail(m);
    pwr_log(m, EV_RAIL, (int)rail, on ? 1 : 0, 0, fail);
    if (fail)
        return -1;
    if (rail < MARBLE_RAIL_COUNT)
        m->rails[rail] = on;
    return 0;
}

static int mock_mclk_set(void *ctx, uint8_t idx, uint32_t hz, bool on)
{
    struct power_mock *m = ctx;
    bool fail = pwr_should_fail(m);
    pwr_log(m, EV_MCLK, idx, on ? 1 : 0, (int)hz, fail);
    if (fail)
        return -1;
    if (idx < 8) {
        m->mclk_on[idx] = on;
        m->mclk_hz[idx] = hz;
    }
    return 0;
}

static int mock_pinmux_set(void *ctx, uint8_t gpio, uint8_t function)
{
    struct power_mock *m = ctx;
    bool fail = pwr_should_fail(m);
    pwr_log(m, EV_PINMUX, gpio, function, 0, fail);
    if (fail)
        return -1;
    m->pinmux[gpio] = function;
    return 0;
}

static int mock_gpio_set(void *ctx, uint8_t gpio, bool high)
{
    struct power_mock *m = ctx;
    bool fail = pwr_should_fail(m);
    pwr_log(m, EV_GPIO, gpio, high ? 1 : 0, 0, fail);
    if (fail)
        return -1;
    m->gpio[gpio] = high;
    return 0;
}

static void mock_delay_us(void *ctx, unsigned us)
{
    struct power_mock *m = ctx;
    pwr_log(m, EV_DELAY, (int)us, 0, 0, false);
}

static struct marble_camera_power_io power_io_for(struct power_mock *m)
{
    struct marble_camera_power_io io = {
        .context = m,
        .gdsc_set = mock_gdsc_set,
        .rail_set = mock_rail_set,
        .mclk_set = mock_mclk_set,
        .pinmux_set = mock_pinmux_set,
        .gpio_set = mock_gpio_set,
        .delay_us = mock_delay_us,
    };
    return io;
}

static void power_mock_init(struct power_mock *m)
{
    memset(m, 0, sizeof(*m));
    m->fail_at_call = -1;
}

static const enum marble_camera_rail expected_slot_rails[4][4] = {
    { MARBLE_RAIL_L4H, MARBLE_RAIL_CAMERA_W_AVDD,
      MARBLE_RAIL_CAMERA_W_DVDD, MARBLE_RAIL_L6J },
    { MARBLE_RAIL_L4H, MARBLE_RAIL_L7J, MARBLE_RAIL_L1J, MARBLE_RAIL_COUNT },
    { MARBLE_RAIL_L4H, MARBLE_RAIL_L3J, MARBLE_RAIL_L2J, MARBLE_RAIL_COUNT },
    { MARBLE_RAIL_L5J, MARBLE_RAIL_L4J, MARBLE_RAIL_COUNT, MARBLE_RAIL_COUNT },
};
static const uint8_t expected_slot_rail_count[4] = {4, 3, 3, 2};

static void check_events_equal(const struct power_mock *m,
                               const struct pwr_event *expect, int nexpect,
                               const char *label)
{
    int j = 0;
    for (int i = 0; i < m->nevents; i++) {
        if (m->events[i].type == EV_DELAY)
            continue;
        if (j >= nexpect) {
            CHECK(false, "%s: extra event type=%d a=%d b=%d c=%d", label,
                  m->events[i].type, m->events[i].a, m->events[i].b, m->events[i].c);
            return;
        }
        const struct pwr_event *e = &m->events[i];
        const struct pwr_event *x = &expect[j];
        CHECK(e->type == x->type && e->a == x->a && e->b == x->b && e->c == x->c,
              "%s: event %d got type=%d a=%d b=%d c=%d expected type=%d a=%d b=%d c=%d",
              label, j, e->type, e->a, e->b, e->c, x->type, x->a, x->b, x->c);
        j++;
    }
    CHECK(j == nexpect, "%s: saw %d events expected %d", label, j, nexpect);
}

static void build_expected_on(unsigned slot, const struct MarbleCameraRoute *r,
                              struct pwr_event *ev, int *n)
{
    int k = 0;
    ev[k++] = (struct pwr_event){EV_GDSC, 1, 0, 0, false};
    ev[k++] = (struct pwr_event){EV_PINMUX, r->reset_gpio, 0, 0, false};
    ev[k++] = (struct pwr_event){EV_GPIO, r->reset_gpio, 0, 0, false};
    for (uint8_t i = 0; i < expected_slot_rail_count[slot]; i++)
        ev[k++] = (struct pwr_event){EV_RAIL, (int)expected_slot_rails[slot][i], 1, 0, false};
    ev[k++] = (struct pwr_event){EV_PINMUX, r->mclk_gpio, 1, 0, false};
    ev[k++] = (struct pwr_event){EV_MCLK, r->mclk, 1, (int)r->mclk_hz, false};
    ev[k++] = (struct pwr_event){EV_GPIO, r->reset_gpio, 1, 0, false};
    *n = k;
}

static void build_expected_off(unsigned slot, const struct MarbleCameraRoute *r,
                               struct pwr_event *ev, int *n)
{
    int k = 0;
    ev[k++] = (struct pwr_event){EV_GPIO, r->reset_gpio, 0, 0, false};
    ev[k++] = (struct pwr_event){EV_MCLK, r->mclk, 0, (int)r->mclk_hz, false};
    ev[k++] = (struct pwr_event){EV_PINMUX, r->reset_gpio, 0, 0, false};
    ev[k++] = (struct pwr_event){EV_PINMUX, r->mclk_gpio, 0, 0, false};
    for (int i = (int)expected_slot_rail_count[slot] - 1; i >= 0; i--)
        ev[k++] = (struct pwr_event){EV_RAIL, (int)expected_slot_rails[slot][i], 0, 0, false};
    ev[k++] = (struct pwr_event){EV_GDSC, 0, 0, 0, false};
    *n = k;
}

static void test_power_sequence(void)
{
    for (unsigned slot = 0; slot < 4; slot++) {
        struct power_mock m;
        power_mock_init(&m);
        struct marble_camera_power_io io = power_io_for(&m);
        struct marble_camera_power p;
        marble_camera_power_init(&p, &io);
        const struct MarbleCameraRoute *r = &marble_camera_routes[slot];
        CHECK(marble_camera_power_on(&p, (uint8_t)slot) == 0, "slot %u on", slot);
        CHECK(marble_camera_power_is_on(&p, (uint8_t)slot), "slot %u is_on", slot);
        CHECK(m.gdsc && m.mclk_on[r->mclk] && m.mclk_hz[r->mclk] == r->mclk_hz,
              "slot %u mclk/gdsc state", slot);
        for (uint8_t i = 0; i < expected_slot_rail_count[slot]; i++)
            CHECK(m.rails[expected_slot_rails[slot][i]], "slot %u rail %d on", slot,
                  expected_slot_rails[slot][i]);
        CHECK(m.pinmux[r->mclk_gpio] == 1 && m.pinmux[r->reset_gpio] == 0,
              "slot %u pinmux", slot);
        CHECK(m.gpio[r->reset_gpio], "slot %u reset high", slot);
        struct pwr_event expect[32];
        int ne = 0;
        build_expected_on(slot, r, expect, &ne);
        char label[64];
        snprintf(label, sizeof(label), "slot %u on order", slot);
        check_events_equal(&m, expect, ne, label);

        /* Repeating on is a no-op. */
        int before = m.nevents;
        CHECK(marble_camera_power_on(&p, (uint8_t)slot) == 0, "slot %u second on", slot);
        CHECK(m.nevents == before, "slot %u second on emitted events", slot);

        m.nevents = 0;
        CHECK(marble_camera_power_off(&p, (uint8_t)slot) == 0, "slot %u off", slot);
        CHECK(!marble_camera_power_is_on(&p, (uint8_t)slot), "slot %u off state", slot);
        CHECK(!m.gdsc && !m.mclk_on[r->mclk] && !m.gpio[r->reset_gpio],
              "slot %u off hw state", slot);
        for (uint8_t i = 0; i < expected_slot_rail_count[slot]; i++)
            CHECK(!m.rails[expected_slot_rails[slot][i]], "slot %u rail %d off", slot,
                  expected_slot_rails[slot][i]);
        ne = 0;
        build_expected_off(slot, r, expect, &ne);
        snprintf(label, sizeof(label), "slot %u off order", slot);
        check_events_equal(&m, expect, ne, label);
        CHECK(p.gdsc_users == 0, "slot %u gdsc_users %u", slot, p.gdsc_users);

        /* Off is idempotent. */
        before = m.nevents;
        CHECK(marble_camera_power_off(&p, (uint8_t)slot) == 0, "slot %u second off", slot);
        CHECK(m.nevents == before, "slot %u second off emitted events", slot);
    }
    /* Invalid slot. */
    struct power_mock m;
    power_mock_init(&m);
    struct marble_camera_power_io io = power_io_for(&m);
    struct marble_camera_power p;
    marble_camera_power_init(&p, &io);
    CHECK(marble_camera_power_on(&p, 4) < 0, "invalid slot on rejected");
    CHECK(marble_camera_power_off(&p, 4) < 0, "invalid slot off rejected");
    CHECK(!marble_camera_power_is_on(&p, 4), "invalid slot is_on false");
}

static void test_power_shared_l4h(void)
{
    struct power_mock m;
    power_mock_init(&m);
    struct marble_camera_power_io io = power_io_for(&m);
    struct marble_camera_power p;
    marble_camera_power_init(&p, &io);
    CHECK(marble_camera_power_on(&p, 0) == 0, "shared on 0");
    CHECK(marble_camera_power_on(&p, 1) == 0, "shared on 1");
    CHECK(marble_camera_power_on(&p, 2) == 0, "shared on 2");
    CHECK(p.rail_users[MARBLE_RAIL_L4H] == 3, "L4H users %u expected 3",
          p.rail_users[MARBLE_RAIL_L4H]);
    CHECK(p.gdsc_users == 3, "gdsc_users %u expected 3", p.gdsc_users);
    int l4h_on = 0, l4h_off = 0, gdsc_on = 0, gdsc_off = 0;
    for (int i = 0; i < m.nevents; i++) {
        if (m.events[i].type == EV_RAIL && m.events[i].a == MARBLE_RAIL_L4H) {
            if (m.events[i].b) l4h_on++; else l4h_off++;
        }
        if (m.events[i].type == EV_GDSC) {
            if (m.events[i].a) gdsc_on++; else gdsc_off++;
        }
    }
    CHECK(l4h_on == 1 && l4h_off == 0, "L4H enable transitions %d/%d", l4h_on, l4h_off);
    CHECK(gdsc_on == 1 && gdsc_off == 0, "GDSC transitions %d/%d", gdsc_on, gdsc_off);
    CHECK(marble_camera_power_off(&p, 0) == 0, "shared off 0");
    CHECK(marble_camera_power_off(&p, 1) == 0, "shared off 1");
    CHECK(m.rails[MARBLE_RAIL_L4H], "L4H remains on after slot 0/1 off");
    CHECK(p.rail_users[MARBLE_RAIL_L4H] == 1, "L4H users %u after two offs",
          p.rail_users[MARBLE_RAIL_L4H]);
    CHECK(m.gdsc, "GDSC remains on after slot 0/1 off");
    CHECK(marble_camera_power_off(&p, 2) == 0, "shared off 2");
    CHECK(!m.rails[MARBLE_RAIL_L4H], "L4H off after slot 2 off");
    CHECK(!m.gdsc, "GDSC off after slot 2 off");
    CHECK(p.rail_users[MARBLE_RAIL_L4H] == 0, "L4H users zero");
    CHECK(p.gdsc_users == 0, "gdsc_users zero");
}

static void test_power_rollback(void)
{
    /* Count non-delay calls for a successful slot 0 power-on. */
    struct power_mock m;
    power_mock_init(&m);
    struct marble_camera_power_io io = power_io_for(&m);
    struct marble_camera_power p;
    marble_camera_power_init(&p, &io);
    CHECK(marble_camera_power_on(&p, 0) == 0, "rollback baseline on");
    int total_calls = m.call_count;
    CHECK(total_calls == 10, "slot0 on non-delay calls %d expected 10", total_calls);

    const struct MarbleCameraRoute *r = &marble_camera_routes[0];
    for (int fail_call = 0; fail_call < total_calls; fail_call++) {
        power_mock_init(&m);
        m.fail_at_call = fail_call;
        io = power_io_for(&m);
        marble_camera_power_init(&p, &io);
        int rc = marble_camera_power_on(&p, 0);
        CHECK(rc < 0, "rollback fail_call %d rc %d expected negative", fail_call, rc);
        CHECK(!marble_camera_power_is_on(&p, 0), "rollback fail_call %d slot still on",
              fail_call);
        CHECK(p.gdsc_users == 0, "rollback fail_call %d gdsc_users %u", fail_call,
              p.gdsc_users);
        CHECK(p.slot_on == 0, "rollback fail_call %d slot_on 0x%x", fail_call, p.slot_on);
        for (int i = 0; i < MARBLE_RAIL_COUNT; i++)
            CHECK(p.rail_users[i] == 0, "rollback fail_call %d rail %d users %u",
                  fail_call, i, p.rail_users[i]);
        CHECK(!m.gdsc, "rollback fail_call %d gdsc still on", fail_call);
        CHECK(!m.mclk_on[r->mclk], "rollback fail_call %d mclk still on", fail_call);
        CHECK(!m.gpio[r->reset_gpio], "rollback fail_call %d reset still high", fail_call);
        CHECK(m.pinmux[r->mclk_gpio] == 0, "rollback fail_call %d mclk pinmux %u",
              fail_call, m.pinmux[r->mclk_gpio]);
        for (int i = 0; i < MARBLE_RAIL_COUNT; i++)
            CHECK(!m.rails[i], "rollback fail_call %d rail %d still on", fail_call, i);

        /* Rollback events after the failed callback must unwind in reverse. */
        int fail_idx = -1;
        for (int i = 0; i < m.nevents; i++)
            if (m.events[i].failed)
                fail_idx = i;
        CHECK(fail_idx >= 0, "rollback fail_call %d missing failed event", fail_call);
        int enabled_rails = 0;
        bool saw_gdsc_off = false;
        bool gdsc_was_on = false;
        for (int i = 0; i < fail_idx; i++) {
            if (m.events[i].type == EV_GDSC && m.events[i].a == 1)
                gdsc_was_on = true;
            if (m.events[i].type == EV_RAIL && m.events[i].b == 1)
                enabled_rails++;
        }
        int expect_rail_idx = enabled_rails - 1;
        for (int i = fail_idx + 1; i < m.nevents; i++) {
            const struct pwr_event *e = &m.events[i];
            if (e->type == EV_DELAY)
                continue;
            CHECK(!saw_gdsc_off, "rollback fail_call %d event after gdsc off", fail_call);
            if (e->type == EV_RAIL && e->b == 0) {
                CHECK(expect_rail_idx >= 0 &&
                      e->a == (int)expected_slot_rails[0][expect_rail_idx],
                      "rollback fail_call %d rails not reverse order: got %d expected %d",
                      fail_call, e->a,
                      expect_rail_idx >= 0 ? (int)expected_slot_rails[0][expect_rail_idx] : -1);
                expect_rail_idx--;
            }
            if (e->type == EV_GDSC && e->a == 0)
                saw_gdsc_off = true;
        }
        CHECK(expect_rail_idx == -1, "rollback fail_call %d left rail refs (next idx %d)",
              fail_call, expect_rail_idx);
        if (gdsc_was_on)
            CHECK(saw_gdsc_off, "rollback fail_call %d missing gdsc off", fail_call);
    }
}

int main(void)
{
    test_cci_init_timing();
    test_cci_probe_all();
    test_cci_address_fallback();
    test_cci_nack_retry();
    test_cci_timeout_recover();
    test_cci_malformed_and_missing();
    test_cci_write();
    test_power_sequence();
    test_power_shared_l4h();
    test_power_rollback();
    if (failures) {
        fprintf(stderr, "CCI/power harness: %d failure(s)\n", failures);
        return 1;
    }
    puts("CCI/power harness: PASS");
    return 0;
}
'''

PM8008_C = r'''
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "MarbleCameraPm8008.h"

static int failures;
#define CHECK(cond, ...) do { \
    if (!(cond)) { \
        failures++; \
        fprintf(stderr, "FAIL %s:%d: ", __FILE__, __LINE__); \
        fprintf(stderr, __VA_ARGS__); \
        fputc('\n', stderr); \
    } \
} while (0)

struct pm_txn {
    uint8_t addr;
    uint16_t reg;
    uint8_t len;
    uint8_t data[4];
    bool write;
};

struct pm_mock {
    struct pm_txn log[64];
    int nlog;
    uint8_t chip_en;
    uint8_t ldo_en[7];
    uint8_t mode[7];
    uint16_t vset[7];
    uint8_t status[7];
    unsigned delay_total;
    int delays;
    bool fail_write;
};

static int pm_ldo_index(uint16_t reg)
{
    if (reg >= 0x4000u && reg < 0x4700u)
        return (int)((reg - 0x4000u) / 0x100u);
    return -1;
}

static struct pm_txn *pm_record(struct pm_mock *m, uint8_t addr, uint16_t reg,
                                const uint8_t *data, uint8_t len, bool write)
{
    struct pm_txn *t = &m->log[m->nlog++];
    memset(t, 0, sizeof(*t));
    t->addr = addr;
    t->reg = reg;
    t->len = len;
    t->write = write;
    if (data)
        for (uint8_t i = 0; i < len && i < 4u; ++i)
            t->data[i] = data[i];
    return t;
}

static int pm_mock_write(void *ctx, uint8_t addr, uint16_t reg, const uint8_t *data, uint8_t len)
{
    struct pm_mock *m = ctx;
    pm_record(m, addr, reg, data, len, true);
    if (m->fail_write)
        return -1;
    if (addr == MARBLE_PM8008_ADDR_CHIP && reg == MARBLE_PM8008_REG_CHIP_EN && len == 1u)
        m->chip_en = data[0];
    const int idx = pm_ldo_index(reg);
    if (addr == MARBLE_PM8008_ADDR_LDO && idx >= 0) {
        if (reg == (uint16_t)(0x4000u + (unsigned)idx * 0x100u + MARBLE_PM8008_LDO_MODE_CTL1) && len == 1u)
            m->mode[idx] = data[0];
        if (reg == (uint16_t)(0x4000u + (unsigned)idx * 0x100u + MARBLE_PM8008_LDO_ENABLE) && len == 1u)
            m->ldo_en[idx] = data[0];
        if (reg == (uint16_t)(0x4000u + (unsigned)idx * 0x100u + MARBLE_PM8008_LDO_VSET) && len == 2u)
            m->vset[idx] = (uint16_t)(data[0] | ((uint16_t)data[1] << 8));
    }
    return 0;
}

static int pm_mock_read(void *ctx, uint8_t addr, uint16_t reg, uint8_t *data, uint8_t len)
{
    struct pm_mock *m = ctx;
    pm_record(m, addr, reg, NULL, len, false);
    memset(data, 0, len);
    if (addr == MARBLE_PM8008_ADDR_CHIP && reg == MARBLE_PM8008_REG_CHIP_EN && len == 1u)
        data[0] = m->chip_en;
    const int idx = pm_ldo_index(reg);
    if (addr == MARBLE_PM8008_ADDR_LDO && idx >= 0 && len == 1u) {
        switch (reg & 0xffu) {
        case MARBLE_PM8008_LDO_MODE_CTL1: data[0] = m->mode[idx]; break;
        case MARBLE_PM8008_LDO_ENABLE: data[0] = m->ldo_en[idx]; break;
        case MARBLE_PM8008_LDO_STATUS1: data[0] = m->status[idx]; break;
        default: break;
        }
    }
    return 0;
}

static void pm_mock_delay(void *ctx, unsigned us)
{
    struct pm_mock *m = ctx;
    m->delay_total += us;
    m->delays++;
}

static struct marble_camera_pm8008_io pm_io_for(struct pm_mock *m)
{
    struct marble_camera_pm8008_io io = {
        .context = m,
        .write = pm_mock_write,
        .read = pm_mock_read,
        .delay_us = pm_mock_delay,
    };
    return io;
}

static void test_pm8008_enable_disable(void)
{
    struct pm_mock m;
    memset(&m, 0, sizeof(m));
    m.status[0] = MARBLE_PM8008_VREG_READY_BIT;
    struct marble_camera_pm8008_io io = pm_io_for(&m);
    struct marble_camera_pm8008 p;
    marble_camera_pm8008_init(&p, &io);

    CHECK(marble_camera_pm8008_ldo_enable(&p, MARBLE_PM8008_LDO_L1J, 1000u) == 0,
          "L1J enable");
    CHECK(m.chip_en == MARBLE_PM8008_CHIP_ENABLE_BIT, "chip enable 0x%02x", m.chip_en);
    CHECK(m.vset[0] == 1000u, "L1J vset %u", m.vset[0]);
    CHECK(m.mode[0] == MARBLE_PM8008_MODE_NPM, "L1J mode 0x%02x", m.mode[0]);
    CHECK(m.ldo_en[0] == MARBLE_PM8008_ENABLE_BIT, "L1J enable 0x%02x", m.ldo_en[0]);
    CHECK(marble_camera_pm8008_ldo_is_on(&p, MARBLE_PM8008_LDO_L1J), "L1J on");

    /* Wire format: chip at 0x0c, LDOs at 0x0d, 16-bit BE register address. */
    CHECK(m.nlog == 8, "txn count %d", m.nlog);
    CHECK(m.log[0].write == false && m.log[0].addr == 0x0cu && m.log[0].reg == 0x950u,
          "chip read 0x%04x", m.log[0].reg);
    CHECK(m.log[1].write && m.log[1].addr == 0x0cu && m.log[1].reg == 0x950u &&
          m.log[1].data[0] == 0x01u, "chip write");
    CHECK(m.log[2].write && m.log[2].addr == 0x0du && m.log[2].reg == 0x4040u &&
          m.log[2].len == 2u && m.log[2].data[0] == 0xe8u && m.log[2].data[1] == 0x03u,
          "L1J VSET write 0x%02x%02x", m.log[2].data[1], m.log[2].data[0]);
    /* 20 us + 1000 mV * 1000 / 38400 = 47 us. */
    CHECK(m.delay_total == 2000u + 47u, "delay total %u", m.delay_total);

    /* Second enable is a no-op. */
    int before = m.nlog;
    CHECK(marble_camera_pm8008_ldo_enable(&p, MARBLE_PM8008_LDO_L1J, 1000u) == 0, "repeat enable");
    CHECK(m.nlog == before, "repeat enable emitted %d", m.nlog - before);

    CHECK(marble_camera_pm8008_ldo_disable(&p, MARBLE_PM8008_LDO_L1J) == 0, "L1J disable");
    CHECK(m.ldo_en[0] == 0u, "L1J enable reg 0x%02x", m.ldo_en[0]);
    CHECK(m.chip_en == 0u, "chip disabled with last LDO 0x%02x", m.chip_en);
    CHECK(!marble_camera_pm8008_ldo_is_on(&p, MARBLE_PM8008_LDO_L1J), "L1J off");
    CHECK(marble_camera_pm8008_ldo_disable(&p, MARBLE_PM8008_LDO_L1J) == 0, "repeat disable");
}

static void test_pm8008_voltage_rounding_and_ready(void)
{
    struct pm_mock m;
    memset(&m, 0, sizeof(m));
    m.status[2] = MARBLE_PM8008_VREG_READY_BIT;
    struct marble_camera_pm8008_io io = pm_io_for(&m);
    struct marble_camera_pm8008 p;
    marble_camera_pm8008_init(&p, &io);

    /* 1002 mV rounds up to the 1008 mV stepper grid. */
    CHECK(marble_camera_pm8008_ldo_enable(&p, MARBLE_PM8008_LDO_L3J, 1002u) == 0,
          "L3J enable");
    CHECK(m.vset[2] == 1008u, "L3J vset %u", m.vset[2]);
    CHECK(m.log[2].reg == 0x4240u, "L3J VSET reg 0x%04x", m.log[2].reg);

    /* Invalid arguments are rejected before any transfer. */
    int before = m.nlog;
    CHECK(marble_camera_pm8008_ldo_enable(&p, MARBLE_PM8008_LDO_COUNT, 1000u) == MARBLE_PM8008_ERR_LDO,
          "invalid ldo");
    CHECK(marble_camera_pm8008_ldo_enable(&p, MARBLE_PM8008_LDO_L5J, 100u) == MARBLE_PM8008_ERR_VOLTAGE,
          "low voltage");
    CHECK(marble_camera_pm8008_ldo_enable(&p, MARBLE_PM8008_LDO_L5J, 4000u) == MARBLE_PM8008_ERR_VOLTAGE,
          "high voltage");
    CHECK(m.nlog == before, "rejected calls emitted %d", m.nlog - before);
}

static void test_pm8008_ready_timeout(void)
{
    struct pm_mock m;
    memset(&m, 0, sizeof(m)); /* STATUS1 never reports VREG_READY */
    struct marble_camera_pm8008_io io = pm_io_for(&m);
    struct marble_camera_pm8008 p;
    marble_camera_pm8008_init(&p, &io);

    CHECK(marble_camera_pm8008_ldo_enable(&p, MARBLE_PM8008_LDO_L2J, 1200u) ==
          MARBLE_PM8008_ERR_READY, "ready timeout rc");
    CHECK(m.ldo_en[1] == 0u, "L2J left enabled 0x%02x", m.ldo_en[1]);
    CHECK(m.chip_en == 0u, "chip left enabled 0x%02x", m.chip_en);
    CHECK(!marble_camera_pm8008_ldo_is_on(&p, MARBLE_PM8008_LDO_L2J), "L2J off");
    /* 2000 us chip delay + 10 attempts * (20 + 1200 * 1000 / 38400 = 52 us). */
    CHECK(m.delays == 11, "delays %d", m.delays);
    CHECK(m.delay_total == 2000u + 10u * 52u, "delay total %u", m.delay_total);

    /* A write error is reported and the chip stays off. */
    memset(&m, 0, sizeof(m));
    m.fail_write = true;
    io = pm_io_for(&m);
    marble_camera_pm8008_init(&p, &io);
    CHECK(marble_camera_pm8008_ldo_enable(&p, MARBLE_PM8008_LDO_L1J, 1000u) ==
          MARBLE_PM8008_ERR_IO, "write error rc");
    CHECK(!p.chip_on, "chip_on after write error");
}

int main(void)
{
    test_pm8008_enable_disable();
    test_pm8008_voltage_rounding_and_ready();
    test_pm8008_ready_timeout();
    if (failures) {
        fprintf(stderr, "PM8008 harness: %d failure(s)\n", failures);
        return 1;
    }
    puts("PM8008 harness: PASS");
    return 0;
}
'''


CSI_C = r"""
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "MarbleCameraRegs.h"
#include "MarbleCameraCsi.h"

static int failures;
#define CHECK(cond, ...) do { \
    if (!(cond)) { \
        failures++; \
        fprintf(stderr, "FAIL %s:%d: ", __FILE__, __LINE__); \
        fprintf(stderr, __VA_ARGS__); \
        fputc('\n', stderr); \
    } \
} while (0)

#define CSI_MAX_REGS 4096

struct csi_mock {
    uint32_t regs[4][CSI_MAX_REGS];
    uint32_t write_count[4];
    uint32_t read_count[4];
    uint32_t last_write_reg[4];
    uint32_t last_write_val[4];
    uint32_t vfe_status_reads;
    bool frame_ready;
    uint64_t iova_next;
    uint32_t flush_count;
    uint32_t invalidate_count;
    uint32_t delay_calls;
};

static uint32_t csi_mock_read(void *ctx, enum marble_camera_csi_window win, uint32_t reg)
{
    struct csi_mock *m = ctx;
    unsigned w = (unsigned)win;
    if (w >= 4)
        return 0;
    m->read_count[w]++;
    if (win == MARBLE_CSI_VFE && m->frame_ready && reg == 0xC28u) {
        m->vfe_status_reads++;
        /* VFE680 BUS Client 24 RDI0 completion bit (comp_group 14). */
        return 1u << 14;
    }
    if (reg / 4u < CSI_MAX_REGS)
        return m->regs[w][reg / 4u];
    return 0;
}

static void csi_mock_write(void *ctx, enum marble_camera_csi_window win,
                           uint32_t reg, uint32_t value)
{
    struct csi_mock *m = ctx;
    unsigned w = (unsigned)win;
    if (w >= 4)
        return;
    m->write_count[w]++;
    m->last_write_reg[w] = reg;
    m->last_write_val[w] = value;
    if (reg / 4u < CSI_MAX_REGS)
        m->regs[w][reg / 4u] = value;
}

static uint64_t csi_mock_dma_addr(void *ctx, const void *ptr)
{
    struct csi_mock *m = ctx;
    (void)ptr;
    uint64_t a = m->iova_next;
    m->iova_next += 0x1000u;
    return a;
}

static void csi_mock_dma_flush(void *ctx, const void *ptr, size_t bytes)
{
    struct csi_mock *m = ctx;
    (void)ptr;
    (void)bytes;
    m->flush_count++;
}

static void csi_mock_dma_invalidate(void *ctx, const void *ptr, size_t bytes)
{
    struct csi_mock *m = ctx;
    (void)ptr;
    (void)bytes;
    m->invalidate_count++;
}

static void csi_mock_delay(void *ctx, unsigned us)
{
    struct csi_mock *m = ctx;
    (void)us;
    m->delay_calls++;
}

static struct marble_camera_csi_io csi_io_for(struct csi_mock *m)
{
    struct marble_camera_csi_io io = {
        .context = m,
        .read = csi_mock_read,
        .write = csi_mock_write,
        .dma_addr = csi_mock_dma_addr,
        .dma_flush = csi_mock_dma_flush,
        .dma_invalidate = csi_mock_dma_invalidate,
        .delay_us = csi_mock_delay,
    };
    return io;
}

static void csi_mock_init(struct csi_mock *m)
{
    memset(m, 0, sizeof(*m));
    m->iova_next = 0x10000000u;
}

static uint32_t test_stride(uint32_t width)
{
#ifdef marble_camera_csi_stride
    return marble_camera_csi_stride(width);
#else
    uint32_t raw = (width * 10u + 7u) / 8u;
    return (raw + 15u) & ~15u;
#endif
}

static void base_config(struct marble_camera_csi_config *cfg, uint8_t *ring,
                        size_t ring_bytes, uint8_t frame_slots)
{
    memset(cfg, 0, sizeof(*cfg));
    cfg->slot = 0;
    cfg->csiphy = 2;
    cfg->csid = 0;
    cfg->vfe = 0;
    cfg->lanes = 4;
    cfg->width = 16;
    cfg->height = 12;
    cfg->stride = test_stride(cfg->width);
    cfg->bayer = 0;
    cfg->black = 64;
    cfg->ring = ring;
    cfg->ring_bytes = ring_bytes;
    cfg->frame_slots = frame_slots;
}

static void test_csi_validation(void)
{
    uint8_t ring[16 * 1024];
    memset(ring, 0x5a, sizeof(ring));
    struct csi_mock m;
    csi_mock_init(&m);
    struct marble_camera_csi_io io = csi_io_for(&m);
    struct marble_camera_csi csi;
    struct marble_camera_csi_config cfg;

    base_config(&cfg, ring, sizeof(ring), 2);
    /* Invalid slot / lanes / window selectors. */
    cfg.slot = 4;
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "bad slot accepted");
    base_config(&cfg, ring, sizeof(ring), 2);
    cfg.lanes = 0;
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "zero lanes accepted");
    base_config(&cfg, ring, sizeof(ring), 2);
    cfg.lanes = 9;
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "too many lanes accepted");
    base_config(&cfg, ring, sizeof(ring), 2);
    cfg.csiphy = 4;
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "bad csiphy accepted");
    base_config(&cfg, ring, sizeof(ring), 2);
    cfg.vfe = 4;
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "bad vfe accepted");

    /* Odd dimensions and bad stride. */
    base_config(&cfg, ring, sizeof(ring), 2);
    cfg.width = 15;
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "odd width accepted");
    base_config(&cfg, ring, sizeof(ring), 2);
    cfg.height = 11;
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "odd height accepted");
    base_config(&cfg, ring, sizeof(ring), 2);
    cfg.stride = 0;
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "zero stride accepted");
    base_config(&cfg, ring, sizeof(ring), 2);
    cfg.stride = 20; /* minimum RAW10 bytes, below 16-byte aligned stride */
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "unaligned/small stride accepted");
    base_config(&cfg, ring, sizeof(ring), 2);
    cfg.stride = 24;
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "too-small stride accepted");

    /* Ring bounds, frame slots and malformed config fields. */
    base_config(&cfg, ring, 64, 2);
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "small ring accepted");
    base_config(&cfg, ring, sizeof(ring), 0);
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "zero frame_slots accepted");
    base_config(&cfg, NULL, sizeof(ring), 2);
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "null ring accepted");
    base_config(&cfg, ring, sizeof(ring), 2);
    cfg.bayer = 4;
    CHECK(marble_camera_csi_start(&csi, &io, &cfg) < 0, "bad bayer accepted");
    base_config(&cfg, ring, sizeof(ring), 2);
    CHECK(marble_camera_csi_start(NULL, &io, &cfg) < 0, "null csi accepted");
    CHECK(marble_camera_csi_start(&csi, NULL, &cfg) < 0, "null io accepted");
    CHECK(marble_camera_csi_start(&csi, &io, NULL) < 0, "null cfg accepted");
}

static int poll_until_frame(struct marble_camera_csi *csi, int max_calls)
{
    for (int i = 0; i < max_calls; i++) {
        int rc = marble_camera_csi_poll(csi);
        if (rc == MARBLE_CSI_FRAME)
            return rc;
        if (rc != MARBLE_CSI_PENDING)
            return rc;
    }
    return MARBLE_CSI_PENDING;
}

static void check_rwframe_header(const uint8_t *out, size_t len,
                                 const struct marble_camera_csi_config *cfg,
                                 uint32_t seq, unsigned slot)
{
    CHECK(len >= 120, "record length %zu < 120", len);
    if (len < 120)
        return;
    CHECK(memcmp(out, "RWFRAME1", 8) == 0, "magic mismatch");
    uint32_t header_bytes, format, width, height, stride, bayer, black, sensor;
    uint64_t sequence;
    memcpy(&header_bytes, out + 8, 4);
    memcpy(&format, out + 12, 4);
    memcpy(&width, out + 16, 4);
    memcpy(&height, out + 20, 4);
    memcpy(&stride, out + 24, 4);
    memcpy(&bayer, out + 28, 4);
    memcpy(&black, out + 32, 4);
    memcpy(&sequence, out + 40, 8);
    memcpy(&sensor, out + 92, 4);
    CHECK(header_bytes == 120, "header_bytes %u expected 120", header_bytes);
    CHECK(format == 1, "format %u expected 1", format);
    CHECK(width == cfg->width, "width %u expected %u", width, cfg->width);
    CHECK(height == cfg->height, "height %u expected %u", height, cfg->height);
    CHECK(stride == cfg->stride, "stride %u expected %u", stride, cfg->stride);
    CHECK(bayer == cfg->bayer, "bayer %u expected %u", bayer, cfg->bayer);
    CHECK(black == cfg->black, "black %u expected %u", black, cfg->black);
    CHECK(sequence == seq, "sequence %llu expected %u", (unsigned long long)sequence, seq);
    CHECK(sensor == slot, "sensor %u expected %u", sensor, slot);
    CHECK(len == 120u + (size_t)cfg->stride * cfg->height,
          "record length %zu expected %zu", len, 120u + (size_t)cfg->stride * cfg->height);
}

static void test_csi_pipeline(const char *record_path)
{
    enum { W = 16, H = 12 };
    uint32_t stride = test_stride(W);
    size_t frame_bytes = (size_t)stride * H;
    uint8_t ring[W * H * 4];
    memset(ring, 0, sizeof(ring));
    for (size_t i = 0; i < sizeof(ring); i++)
        ring[i] = (uint8_t)(i * 37u + 11u);

    struct csi_mock m;
    csi_mock_init(&m);
    struct marble_camera_csi_io io = csi_io_for(&m);
    struct marble_camera_csi csi;
    struct marble_camera_csi_config cfg;
    base_config(&cfg, ring, frame_bytes * 2u, 2);
    cfg.width = W;
    cfg.height = H;
    cfg.stride = stride;

    int rc = marble_camera_csi_start(&csi, &io, &cfg);
    CHECK(rc == MARBLE_CSI_OK, "valid start rc %d expected %d", rc, MARBLE_CSI_OK);
    CHECK(m.write_count[MARBLE_CSI_CSIPHY] > 0, "start wrote no CSIPHY registers");
    CHECK(m.write_count[MARBLE_CSI_CSID] > 0, "start wrote no CSID registers");
    CHECK(m.write_count[MARBLE_CSI_VFE] > 0, "start wrote no VFE registers");
    CHECK(m.iova_next > 0x10000000u, "DMA addresses were not resolved");
    CHECK(m.flush_count + m.invalidate_count > 0, "DMA cache maintenance not called");

    m.frame_ready = true;
    uint8_t out[128 + 16 * 12 * 4];
    uint32_t prev_seq = 0;
    for (int frame = 0; frame < 4; frame++) {
        rc = poll_until_frame(&csi, 64);
        CHECK(rc == MARBLE_CSI_FRAME, "frame %d poll rc %d expected %d", frame, rc,
              MARBLE_CSI_FRAME);
        CHECK(m.vfe_status_reads > 0, "frame %d poll did not read VFE status", frame);
        memset(out, 0, sizeof(out));
        size_t len = marble_camera_csi_emit_rwframe1(&csi, out, sizeof(out));
        uint32_t expect_seq = frame == 0 ? 1u : prev_seq + 1u;
        /* Allow implementations that start at any nonzero sequence. */
        if (frame == 0 && len >= 48) {
            uint64_t seq = 0;
            memcpy(&seq, out + 40, 8);
            CHECK(seq != 0, "first frame sequence is zero");
            expect_seq = (uint32_t)seq;
        }
        check_rwframe_header(out, len, &cfg, expect_seq, cfg.slot);
        if (frame == 0 && len >= 120 + frame_bytes) {
            CHECK(memcmp(out + 120, ring, frame_bytes) == 0,
                  "payload does not match DMA ring contents");
        }
        uint64_t seq = 0;
        if (len >= 48)
            memcpy(&seq, out + 40, 8);
        prev_seq = (uint32_t)seq;
    }
    /* Ring must have wrapped without breaking frame emission. */
    CHECK(prev_seq == 4u, "sequence after 4 frames %u expected 4", prev_seq);

    /* Too-small output buffer must be rejected. */
    uint8_t tiny[64];
    size_t tiny_len = marble_camera_csi_emit_rwframe1(&csi, tiny, sizeof(tiny));
    CHECK(tiny_len == 0, "emit into tiny buffer returned %zu expected 0", tiny_len);

    /* Stop disables VFE and CSID blocks. */
    uint32_t vfe_before = m.write_count[MARBLE_CSI_VFE];
    uint32_t csid_before = m.write_count[MARBLE_CSI_CSID];
    rc = marble_camera_csi_stop(&csi);
    CHECK(rc == MARBLE_CSI_OK, "stop rc %d", rc);
    CHECK(m.write_count[MARBLE_CSI_VFE] > vfe_before, "stop did not write VFE");
    CHECK(m.write_count[MARBLE_CSI_CSID] > csid_before, "stop did not write CSID");
    CHECK(marble_camera_csi_emit_rwframe1(&csi, out, sizeof(out)) == 0,
          "emit after stop still returned data");

    /* Write one record for the capture_marble_camera end-to-end check. */
    if (record_path) {
        csi_mock_init(&m);
        io = csi_io_for(&m);
        base_config(&cfg, ring, frame_bytes * 2u, 2);
        cfg.width = W;
        cfg.height = H;
        cfg.stride = stride;
        CHECK(marble_camera_csi_start(&csi, &io, &cfg) == MARBLE_CSI_OK,
              "e2e start failed");
        m.frame_ready = true;
        rc = poll_until_frame(&csi, 64);
        CHECK(rc == MARBLE_CSI_FRAME, "e2e poll rc %d", rc);
        memset(out, 0, sizeof(out));
        size_t len = marble_camera_csi_emit_rwframe1(&csi, out, sizeof(out));
        CHECK(len == 120u + frame_bytes, "e2e record length %zu expected %zu", len,
              120u + frame_bytes);
        if (len == 120u + frame_bytes) {
            FILE *f = fopen(record_path, "wb");
            CHECK(f != NULL, "cannot open record output %s", record_path);
            if (f) {
                CHECK(fwrite(out, 1, len, f) == len, "short write to %s", record_path);
                fclose(f);
            }
        }
        (void)marble_camera_csi_stop(&csi);
    }
}

int main(int argc, char **argv)
{
    const char *record_path = argc > 1 ? argv[1] : NULL;
    test_csi_validation();
    test_csi_pipeline(record_path);
    if (failures) {
        fprintf(stderr, "CSI harness: %d failure(s)\n", failures);
        return 1;
    }
    puts("CSI harness: PASS");
    return 0;
}
"""

def compile_run(tmp, name, source, extra_sources, extra_flags=()):
    src = tmp / (name + '.c')
    exe = tmp / name
    src.write_text(source)
    subprocess.run([*flags, *extra_flags, str(src), *[str(s) for s in extra_sources],
                    '-o', str(exe)], check=True)
    subprocess.run([str(exe)], check=True)

CAMERA_ISP_STUB = r"""
#pragma once
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>
#define HAKIOS_CAMERA_MAGIC "RWFRAME1"
#define HAKIOS_CAMERA_DEVICE "/dev/hakios-camera"
struct hakios_camera_frame {
    char magic[8];
    uint32_t header_bytes, format, width, height, stride, bayer, black;
    uint32_t reserved;
    uint64_t sequence;
    uint8_t reserved2[44];
    uint32_t sensor;
    uint8_t pad[24];
};
struct isp { int unused; };
static inline void isp_init(struct isp *isp) { memset(isp, 0, sizeof(*isp)); }
static inline bool isp_frame_readable(const struct hakios_camera_frame *f) {
    return f->format == 1 && f->stride >= f->width;
}
static inline void isp_render_bgra(const struct isp *isp, const struct hakios_camera_frame *f,
                                   const uint8_t *raw, uint8_t *out, size_t out_stride,
                                   uint32_t w, uint32_t h, uint32_t x, uint32_t y) {
    (void)isp; (void)f; (void)raw; (void)x; (void)y;
    for (uint32_t row = 0; row < h; ++row)
        for (uint32_t col = 0; col < w; ++col) {
            out[row * out_stride + col * 4 + 0] = 128;
            out[row * out_stride + col * 4 + 1] = 128;
            out[row * out_stride + col * 4 + 2] = 128;
            out[row * out_stride + col * 4 + 3] = 255;
        }
}
"""


def compile_run(tmp, name, source, extra_sources, extra_flags=(), args=()):
    src = tmp / (name + '.c')
    exe = tmp / name
    src.write_text(source)
    subprocess.run([*flags, *extra_flags, str(src), *[str(s) for s in extra_sources],
                    '-o', str(exe)], check=True)
    subprocess.run([str(exe), *args], check=True)


def check_capture_end_to_end(tmp, record_path):
    (tmp / 'camera_isp.h').write_text(CAMERA_ISP_STUB)
    exe = tmp / 'capture_camera'
    subprocess.run([*flags, '-I', str(tmp), str(repo / 'scripts/capture_marble_camera.c'),
                    '-o', str(exe)], check=True)
    record = record_path.read_bytes()
    result = subprocess.run([str(exe), '-'], input=record, capture_output=True)
    assert result.returncode == 0, result.stderr
    # 16x12 RAW10 frame -> 8x6 BGRA preview.
    assert len(result.stdout) == 8 * 6 * 4, len(result.stdout)
    assert all(result.stdout[i] == 255 for i in range(3, len(result.stdout), 4)), \
        'alpha channel is not 255'

    def header(width=16, height=12, stride=32, magic=b'RWFRAME1',
               header_bytes=120, fmt=1, sequence=1, sensor=0):
        h = bytearray(120)
        struct.pack_into('<8s7I4xQ', h, 0, magic, header_bytes, fmt, width, height,
                         stride, 0, 64, sequence)
        struct.pack_into('<I', h, 92, sensor)
        return bytes(h)

    payload = bytes(32 * 12)
    bad_cases = [
        header() + payload[:-1],              # truncated payload
        header(width=15) + payload,           # odd width
        header(height=11) + payload,          # odd height
        header(stride=0) + payload,           # zero stride
        header(magic=b'XWFRAME1') + payload,  # bad magic
        header()[:-1],                        # truncated header
    ]
    for case in bad_cases:
        r = subprocess.run([str(exe), '-'], input=case, capture_output=True)
        assert r.returncode == 1, (r.returncode, r.stderr)
        assert not r.stdout


def main():
    required = [repo / 'package' / name for name in (
        'MarbleCameraRegs.h', 'MarbleCameraCci.h', 'MarbleCameraCci.c',
        'MarbleCameraPower.h', 'MarbleCameraPower.c',
        'MarbleCameraPm8008.h', 'MarbleCameraPm8008.c',
        'MarbleCameraCsi.h', 'MarbleCameraCsi.c')]
    missing = [str(p) for p in required if not p.exists()]
    if missing:
        print('ISSUES: missing worker files: ' + ', '.join(missing))
        return 1
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        compile_run(tmp, 'cci_power', CCI_POWER_C,
                    [repo / 'package/MarbleCameraCci.c',
                     repo / 'package/MarbleCameraPower.c'])
        compile_run(tmp, 'pm8008', PM8008_C,
                    [repo / 'package/MarbleCameraPm8008.c'])
        record_path = tmp / 'frame.rwframe'
        compile_run(tmp, 'csi', CSI_C,
                    [repo / 'package/MarbleCameraCsi.c'], args=(str(record_path),))
        check_capture_end_to_end(tmp, record_path)
    print('PASS marble camera driver host tests (CCI probe/recover, power '
          'sequencing/rollback, PM8008J LDO protocol, CSI pipeline/RWFRAME1, '
          'capture end-to-end)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
