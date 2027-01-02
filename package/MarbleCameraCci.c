// SPDX-License-Identifier: BSD-2-Clause-Patent
#include "MarbleCameraCci.h"

/*
 * SM7475 CCI I2C master and sensor chip-ID probe state machine.
 *
 * Register/command semantics follow LineageOS cam_cci_hwreg.h/cam_cci_dev.h
 * and the marble_live.dts 400 kHz timing block. All MMIO is abstracted via
 * struct marble_camera_cci_io so the driver is host-testable without libc.
 */

#define CCI_POLL_STEPS 150u
#define CCI_POLL_DELAY_US 10u
#define CCI_MAX_WRITE_PAYLOAD 10u
#define CCI_READ_DRAIN_MAX_WORDS 80u

static int cci_io_valid(const struct marble_camera_cci *c)
{
    return c != 0 && c->io != 0 && c->io->read != 0 &&
           c->io->write != 0 && c->io->delay_us != 0;
}

static uint32_t cci_read32(const struct marble_camera_cci *c, uint32_t reg)
{
    return c->io->read(c->io->context, reg);
}

static void cci_write32(const struct marble_camera_cci *c, uint32_t reg,
                        uint32_t value)
{
    c->io->write(c->io->context, reg, value);
}

static void cci_delay(const struct marble_camera_cci *c, unsigned us)
{
    c->io->delay_us(c->io->context, us);
}

static void cci_program_timing(const struct marble_camera_cci *c)
{
    uint8_t m = c->master;

    /* Register packing follows cam_cci_set_clk_param():
     *   SCL_CTL     = thigh << 16 | tlow
     *   SDA_CTL_0   = tsu_sto << 16 | tsu_sta
     *   SDA_CTL_1   = thd_dat << 16 | thd_sta
     *   SDA_CTL_2   = tbuf
     *   MISC_CTL    = scl_stretch_en << 8 | trdhld << 4 | tsp */
    cci_write32(c, MARBLE_CCI_SCL_CTL(m),
                ((uint32_t)MARBLE_CCI_400K_THIGH << 16) |
                (uint32_t)MARBLE_CCI_400K_TLOW);
    cci_write32(c, MARBLE_CCI_SDA_CTL_0(m),
                ((uint32_t)MARBLE_CCI_400K_TSU_STO << 16) |
                (uint32_t)MARBLE_CCI_400K_TSU_STA);
    cci_write32(c, MARBLE_CCI_SDA_CTL_1(m),
                ((uint32_t)MARBLE_CCI_400K_THD_DAT << 16) |
                (uint32_t)MARBLE_CCI_400K_THD_STA);
    cci_write32(c, MARBLE_CCI_SDA_CTL_2(m),
                (uint32_t)MARBLE_CCI_400K_TBUF);
    cci_write32(c, MARBLE_CCI_MISC_CTL(m),
                ((uint32_t)MARBLE_CCI_400K_SCL_STRETCH_EN << 8) |
                ((uint32_t)MARBLE_CCI_400K_TRDHLD << 4) |
                (uint32_t)MARBLE_CCI_400K_TSP);
    cci_write32(c, MARBLE_CCI_RD_THRESHOLD(m), 0x30u);

    /* Enable IRQ status bits for this master and clear stale status. */
    if (m == 0u) {
        cci_write32(c, MARBLE_CCI_IRQ_MASK_0,
                    MARBLE_CCI_RD_DONE_M0 | MARBLE_CCI_Q0_REPORT_M0 |
                    MARBLE_CCI_Q1_REPORT_M0 | MARBLE_CCI_NACK_Q0_M0 |
                    MARBLE_CCI_NACK_Q1_M0 | MARBLE_CCI_HALT_ACK_M0 |
                    MARBLE_CCI_RST_DONE_ACK);
    } else {
        cci_write32(c, MARBLE_CCI_IRQ_MASK_0,
                    MARBLE_CCI_RD_DONE_M1 | MARBLE_CCI_Q0_REPORT_M1 |
                    MARBLE_CCI_Q1_REPORT_M1 | MARBLE_CCI_NACK_Q0_M1 |
                    MARBLE_CCI_NACK_Q1_M1 | MARBLE_CCI_HALT_ACK_M1 |
                    MARBLE_CCI_RST_DONE_ACK);
    }
    cci_write32(c, MARBLE_CCI_IRQ_MASK_1, 0u);
}

static uint32_t cci_irq_status(const struct marble_camera_cci *c)
{
    return cci_read32(c, MARBLE_CCI_IRQ_STATUS_0);
}

static void cci_irq_clear(const struct marble_camera_cci *c, uint32_t status)
{
    cci_write32(c, MARBLE_CCI_IRQ_CLEAR_0, status);
}

static uint32_t cci_report_bit(uint8_t master, uint8_t queue)
{
    if (master == 0u)
        return queue == 0u ? MARBLE_CCI_Q0_REPORT_M0
                           : MARBLE_CCI_Q1_REPORT_M0;
    return queue == 0u ? MARBLE_CCI_Q0_REPORT_M1
                       : MARBLE_CCI_Q1_REPORT_M1;
}

static uint32_t cci_nack_bit(uint8_t master, uint8_t queue)
{
    if (master == 0u)
        return queue == 0u ? MARBLE_CCI_NACK_Q0_M0
                           : MARBLE_CCI_NACK_Q1_M0;
    return queue == 0u ? MARBLE_CCI_NACK_Q0_M1
                       : MARBLE_CCI_NACK_Q1_M1;
}

static uint32_t cci_rd_done_bit(uint8_t master)
{
    return master == 0u ? MARBLE_CCI_RD_DONE_M0 : MARBLE_CCI_RD_DONE_M1;
}

static uint32_t cci_halt_ack_bit(uint8_t master)
{
    return master == 0u ? MARBLE_CCI_HALT_ACK_M0 : MARBLE_CCI_HALT_ACK_M1;
}

static uint32_t cci_error_bits(uint8_t master)
{
    return master == 0u ? MARBLE_CCI_ERROR_M0 : MARBLE_CCI_ERROR_M1;
}

/* Returns 0 on desired bit, -1 on NACK/error, 1 on timeout. */
static int cci_poll_irq(const struct marble_camera_cci *c, uint32_t want,
                        uint32_t nack, uint32_t *status_out)
{
    uint32_t i;
    uint32_t status = 0u;
    uint32_t errors = cci_error_bits(c->master);

    for (i = 0u; i < CCI_POLL_STEPS; i++) {
        status = cci_irq_status(c);
        if (status & nack) {
            *status_out = status;
            return -1;
        }
        if (status & errors) {
            *status_out = status;
            return -1;
        }
        if (status & want) {
            *status_out = status;
            return 0;
        }
        cci_delay(c, CCI_POLL_DELAY_US);
    }
    *status_out = status;
    return 1;
}

static void cci_load_words(const struct marble_camera_cci *c, uint8_t queue,
                           const uint32_t *words, uint8_t count)
{
    uint8_t i;
    uint32_t reg = MARBLE_CCI_QUEUE_LOAD_DATA(c->master, queue);
    for (i = 0u; i < count; i++)
        cci_write32(c, reg, words[i]);
}

static void cci_start_queue(const struct marble_camera_cci *c, uint8_t queue,
                            uint32_t exec_words)
{
    uint32_t bit = 1u << ((uint32_t)c->master * 2u + (uint32_t)queue);
    cci_write32(c, MARBLE_CCI_QUEUE_EXEC_WORD_CNT(c->master, queue),
                exec_words);
    cci_write32(c, MARBLE_CCI_QUEUE_START, bit);
}

static void cci_reset_queue_state(const struct marble_camera_cci *c)
{
    uint8_t q;
    for (q = 0u; q < 2u; q++) {
        cci_write32(c, MARBLE_CCI_QUEUE_EXEC_WORD_CNT(c->master, q), 0u);
    }
}

int marble_camera_cci_recover(struct marble_camera_cci *c)
{
    uint32_t i;
    uint32_t status;
    uint32_t ack;
    int ok = 0;

    if (c == 0 || !cci_io_valid(c))
        return MARBLE_CCI_ERR_ARG;
    if (!c->initialized)
        return MARBLE_CCI_ERR_STATE;

    /* Request halt of this master. */
    cci_write32(c, MARBLE_CCI_HALT_REQ, 1u << c->master);

    ack = cci_halt_ack_bit(c->master);
    for (i = 0u; i < CCI_POLL_STEPS; i++) {
        status = cci_irq_status(c);
        if (status & ack) {
            ok = 1;
            break;
        }
        cci_delay(c, CCI_POLL_DELAY_US);
    }

    if (!ok) {
        uint32_t reset_mask = c->master == 0u
                                  ? MARBLE_CCI_RESET_MASTER_M0
                                  : MARBLE_CCI_RESET_MASTER_M1;
        cci_write32(c, MARBLE_CCI_RESET_CMD, reset_mask);
        for (i = 0u; i < CCI_POLL_STEPS; i++) {
            status = cci_irq_status(c);
            if (status & MARBLE_CCI_RST_DONE_ACK) {
                ok = 1;
                break;
            }
            cci_delay(c, CCI_POLL_DELAY_US);
        }
    }

    status = cci_irq_status(c);
    cci_irq_clear(c, status);
    cci_program_timing(c);
    cci_reset_queue_state(c);
    c->pending_queue = 0u;
    c->pending_kind = 0u;
    c->pending_status = 0u;
    c->recoveries++;

    return ok ? MARBLE_CCI_OK : MARBLE_CCI_ERR_TIMEOUT;
}

int marble_camera_cci_init(struct marble_camera_cci *c,
                           const struct marble_camera_cci_io *io,
                           uint8_t master)
{
    if (c == 0 || io == 0 || io->read == 0 || io->write == 0 ||
        io->delay_us == 0 || master > 1u)
        return MARBLE_CCI_ERR_ARG;

    c->io = io;
    c->master = master;
    c->initialized = 0u;
    c->nacks = 0u;
    c->recoveries = 0u;
    c->timeouts = 0u;
    c->pending_queue = 0u;
    c->pending_kind = 0u;
    c->pending_status = 0u;

    cci_irq_clear(c, cci_irq_status(c));
    cci_program_timing(c);
    cci_reset_queue_state(c);

    c->initialized = 1u;
    return MARBLE_CCI_OK;
}

int marble_camera_cci_write(struct marble_camera_cci *c, uint8_t addr7,
                            uint32_t reg, uint8_t reg_bytes,
                            const uint8_t *data, uint8_t count)
{
    uint32_t words[6];
    uint8_t bytes[1 + CCI_MAX_WRITE_PAYLOAD];
    uint8_t nwords = 0u;
    uint8_t payload_len;
    uint8_t total;
    uint8_t i;
    uint8_t w;
    uint32_t cur;
    uint32_t status = 0u;
    uint32_t report;
    int rc;

    if (c == 0 || !cci_io_valid(c))
        return MARBLE_CCI_ERR_ARG;
    if (!c->initialized)
        return MARBLE_CCI_ERR_STATE;
    if (addr7 > 0x7fu || reg_bytes == 0u || reg_bytes > 4u)
        return MARBLE_CCI_ERR_ARG;
    if (count > 0u && data == 0)
        return MARBLE_CCI_ERR_ARG;
    if ((uint32_t)reg_bytes + (uint32_t)count > CCI_MAX_WRITE_PAYLOAD)
        return MARBLE_CCI_ERR_ARG;
    if (reg_bytes < 4u && (reg >> (8u * reg_bytes)) != 0u)
        return MARBLE_CCI_ERR_ARG;

    c->pending_queue = 0u;
    c->pending_kind = 1u;

    /* SET_PARAM: cmd | sid << 4 | retries << 16 | id_map << 18. */
    words[nwords++] = (uint32_t)MARBLE_CCI_CMD_SET_PARAM |
                      ((uint32_t)addr7 << 4);

    /* WRITE command byte + payload (reg address MSB..LSB, then data). */
    payload_len = (uint8_t)(reg_bytes + count);
    bytes[0] = (uint8_t)((uint32_t)MARBLE_CCI_CMD_WRITE |
                         ((uint32_t)payload_len << 4));
    for (i = 0u; i < reg_bytes; i++) {
        bytes[1u + i] = (uint8_t)(reg >> (8u * (reg_bytes - 1u - i)));
    }
    for (i = 0u; i < count; i++)
        bytes[1u + reg_bytes + i] = data[i];
    total = (uint8_t)(1u + payload_len);

    for (w = 0u; w * 4u < total; w++) {
        uint32_t word = 0u;
        uint8_t b;
        for (b = 0u; b < 4u; b++) {
            uint8_t idx = (uint8_t)(w * 4u + b);
            if (idx < total)
                word |= ((uint32_t)bytes[idx]) << (8u * b);
        }
        words[nwords++] = word;
    }

    /* REPORT_CMD: cmd 8 | report-cycle flags | report_id << 4. */
    report = (uint32_t)MARBLE_CCI_CMD_REPORT | 0x100u | 0x200u;
    words[nwords++] = report;

    cci_load_words(c, 0u, words, nwords);

    cur = cci_read32(c, MARBLE_CCI_QUEUE_CUR_WORD_CNT(c->master, 0u));
    (void)cur;
    /* All words, including REPORT_CMD, were loaded above. */
    cci_start_queue(c, 0u, (uint32_t)nwords);

    rc = cci_poll_irq(c, cci_report_bit(c->master, 0u),
                      cci_nack_bit(c->master, 0u), &status);
    cci_irq_clear(c, status);
    c->pending_status = status;

    if (rc < 0) {
        c->nacks++;
        (void)marble_camera_cci_recover(c);
        return MARBLE_CCI_ERR_NACK;
    }
    if (rc > 0) {
        c->timeouts++;
        (void)marble_camera_cci_recover(c);
        return MARBLE_CCI_ERR_TIMEOUT;
    }

    if (cci_read32(c, MARBLE_CCI_QUEUE_REPORT_STATUS(c->master, 0u)) &
        MARBLE_CCI_REPORT_STATUS_NACK) {
        c->nacks++;
        (void)marble_camera_cci_recover(c);
        return MARBLE_CCI_ERR_NACK;
    }

    c->pending_kind = 0u;
    return MARBLE_CCI_OK;
}

int marble_camera_cci_read(struct marble_camera_cci *c, uint8_t addr7,
                           uint32_t reg, uint8_t reg_bytes, uint8_t *data,
                           uint8_t count)
{
    uint32_t words[5];
    uint8_t nwords = 0u;
    uint32_t write_disable;
    uint32_t cur;
    uint32_t status = 0u;
    uint32_t level;
    uint32_t i;
    uint8_t collected = 0u;
    uint8_t first = 1u;
    int rc;

    if (c == 0 || !cci_io_valid(c))
        return MARBLE_CCI_ERR_ARG;
    if (!c->initialized)
        return MARBLE_CCI_ERR_STATE;
    if (addr7 > 0x7fu || reg_bytes == 0u || reg_bytes > 3u)
        return MARBLE_CCI_ERR_ARG;
    if (count > 0u && data == 0)
        return MARBLE_CCI_ERR_ARG;
    if (count == 0u)
        return MARBLE_CCI_OK;
    if (reg_bytes < 4u && (reg >> (8u * reg_bytes)) != 0u)
        return MARBLE_CCI_ERR_ARG;

    c->pending_queue = 1u;
    c->pending_kind = 2u;

    words[nwords++] = (uint32_t)MARBLE_CCI_CMD_SET_PARAM |
                      ((uint32_t)addr7 << 4);
    words[nwords++] = (uint32_t)MARBLE_CCI_CMD_LOCK;

    /* WRITE_DISABLE_P: cmd | reg_bytes << 4 | address bytes inline. */
    write_disable = (uint32_t)MARBLE_CCI_CMD_WRITE_DISABLE_P |
                    ((uint32_t)reg_bytes << 4);
    for (i = 0u; i < reg_bytes; i++) {
        uint8_t b = (uint8_t)(reg >> (8u * (reg_bytes - 1u - i)));
        write_disable |= ((uint32_t)b) << (8u * (i + 1u));
    }
    words[nwords++] = write_disable;

    words[nwords++] = (uint32_t)MARBLE_CCI_CMD_READ |
                      ((uint32_t)count << 4);
    words[nwords++] = (uint32_t)MARBLE_CCI_CMD_UNLOCK;

    cci_load_words(c, 1u, words, nwords);

    cur = cci_read32(c, MARBLE_CCI_QUEUE_CUR_WORD_CNT(c->master, 1u));
    if (cur == 0u)
        cur = (uint32_t)nwords;
    cci_start_queue(c, 1u, cur);

    rc = cci_poll_irq(c, cci_rd_done_bit(c->master),
                      cci_nack_bit(c->master, 1u), &status);
    cci_irq_clear(c, status);
    c->pending_status = status;

    if (rc < 0) {
        c->nacks++;
        (void)marble_camera_cci_recover(c);
        return MARBLE_CCI_ERR_NACK;
    }
    if (rc > 0) {
        c->timeouts++;
        (void)marble_camera_cci_recover(c);
        return MARBLE_CCI_ERR_TIMEOUT;
    }

    level = cci_read32(c, MARBLE_CCI_READ_BUF_LEVEL(c->master));
    if (level > CCI_READ_DRAIN_MAX_WORDS)
        level = CCI_READ_DRAIN_MAX_WORDS;

    for (i = 0u; i < level && collected < count; i++) {
        uint32_t word = cci_read32(c, MARBLE_CCI_READ_DATA(c->master));
        uint8_t b;
        for (b = 0u; b < 4u && collected < count; b++) {
            if (first && b == 0u)
                continue;
            data[collected++] = (uint8_t)(word >> (8u * b));
        }
        first = 0u;
    }

    if (collected < count) {
        c->timeouts++;
        (void)marble_camera_cci_recover(c);
        return MARBLE_CCI_ERR_TIMEOUT;
    }

    c->pending_kind = 0u;
    return MARBLE_CCI_OK;
}

void marble_camera_probe_start(struct marble_camera_probe *p,
                               struct marble_camera_cci *c,
                               const struct MarbleCameraSensor *sensor)
{
    if (p == 0)
        return;
    p->sensor = sensor;
    p->cci = c;
    p->addr_index = 0u;
    p->retries = 0u;
    p->phase = 0u;
    p->matched_addr = 0u;
    p->chip_id = 0u;
    p->attempts = 0u;
    p->result = 0;
    p->saw_response = 0u;
}

static int marble_camera_probe_finish(struct marble_camera_probe *p)
{
    p->phase = 2u;
    p->result = p->saw_response ? MARBLE_CCI_ERR_ID
                                : MARBLE_CCI_ERR_NO_DEVICE;
    return p->result;
}

int marble_camera_probe_step(struct marble_camera_probe *p)
{
    const struct MarbleCameraSensor *s;
    uint8_t addr7;
    uint8_t buf[4];
    uint32_t id = 0u;
    uint8_t i;
    int rc;

    if (p == 0 || p->sensor == 0 || p->cci == 0)
        return MARBLE_CCI_ERR_ARG;
    if (!p->cci->initialized)
        return MARBLE_CCI_ERR_STATE;
    if (p->result != 0)
        return p->result;

    s = p->sensor;
    if (s->addr_count == 0u)
        return marble_camera_probe_finish(p);
    if (s->chip_data_bytes == 0u || s->chip_data_bytes > 4u)
        return MARBLE_CCI_ERR_ARG;
    if (p->addr_index >= s->addr_count)
        return marble_camera_probe_finish(p);

    addr7 = s->i2c_7bit[p->addr_index];
    for (i = 0u; i < 4u; i++)
        buf[i] = 0u;

    rc = marble_camera_cci_read(p->cci, addr7, s->chip_reg,
                                s->chip_reg_bytes, buf, s->chip_data_bytes);
    p->attempts++;
    p->phase = 1u;

    if (rc == MARBLE_CCI_OK) {
        for (i = 0u; i < s->chip_data_bytes; i++)
            id = (id << 8) | (uint32_t)buf[i];
        p->chip_id = id;
        if ((id & s->chip_id_mask) == (s->chip_id & s->chip_id_mask)) {
            p->matched_addr = addr7;
            p->phase = 2u;
            p->result = 1;
            return 1;
        }
        p->saw_response = 1u;
        p->addr_index++;
        p->retries = 0u;
        if (p->addr_index >= s->addr_count)
            return marble_camera_probe_finish(p);
        return 0;
    }

    if (rc == MARBLE_CCI_ERR_NACK) {
        (void)marble_camera_cci_recover(p->cci);
        if (p->retries == 0u) {
            p->retries = 1u;
            return 0;
        }
        p->retries = 0u;
        p->addr_index++;
        if (p->addr_index >= s->addr_count)
            return marble_camera_probe_finish(p);
        return 0;
    }

    if (rc == MARBLE_CCI_ERR_TIMEOUT) {
        (void)marble_camera_cci_recover(p->cci);
        p->addr_index++;
        p->retries = 0u;
        if (p->addr_index >= s->addr_count)
            return marble_camera_probe_finish(p);
        return 0;
    }

    /* Other errors: advance to next candidate. */
    p->addr_index++;
    p->retries = 0u;
    if (p->addr_index >= s->addr_count)
        return marble_camera_probe_finish(p);
    return 0;
}

int marble_camera_probe_run(struct marble_camera_probe *p)
{
    uint32_t i;
    int rc;

    if (p == 0)
        return MARBLE_CCI_ERR_ARG;

    for (i = 0u; i < 1024u; i++) {
        rc = marble_camera_probe_step(p);
        if (rc != 0)
            return rc;
        if (p->cci != 0 && p->cci->io != 0 &&
            p->cci->io->delay_us != 0)
            p->cci->io->delay_us(p->cci->io->context, CCI_POLL_DELAY_US);
    }
    return MARBLE_CCI_ERR_TIMEOUT;
}
