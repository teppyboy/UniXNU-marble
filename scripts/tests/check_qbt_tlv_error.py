#!/usr/bin/env python3
"""Host test: nonzero TLV status completes the waiting command promptly with error."""
import subprocess
import tempfile
from pathlib import Path

DEVICE = Path(__file__).resolve().parents[2]
QBT = DEVICE / 'shared/sources/QcaBluetooth'

HEADERS = r'''
#include <assert.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "qbt_internal.h"
struct fixture {
    struct qbt *q;
    uint64_t now, event_at;
    uint8_t tx[300]; unsigned tx_len;
    uint8_t event[16]; unsigned event_len;
    bool event_pending, event_delivered;
    unsigned allocations, frees;
    uint8_t tlv_status;
};
static void *allocate(void *c, size_t n) { struct fixture *f = c; f->allocations++; return calloc(1, n); }
static void release(void *c, void *p, size_t n) { (void)n; ((struct fixture *)c)->frees++; free(p); }
static uint64_t now(void *c) { return ((struct fixture *)c)->now; }
static size_t write_uart(void *c, const uint8_t *p, size_t n) {
    struct fixture *f = c;
    assert(f->tx_len + n <= sizeof(f->tx));
    memcpy(f->tx + f->tx_len, p, n); f->tx_len += (unsigned)n;
    if (f->tx_len >= 4 && f->tx[0] == 1) {
        unsigned length = f->tx[3];
        if (f->tx_len >= 4 + length) {
            unsigned op = f->tx[1] | (unsigned)f->tx[2] << 8;
            assert(op == 0xfc00 && length == 1 && f->tx[4] == 0x1e);
            f->event[0] = 0x04; f->event[1] = 0x0e; f->event[2] = 5; f->event[3] = 1;
            f->event[4] = 0x00; f->event[5] = 0xfc;
            f->event[6] = f->tlv_status; f->event[7] = 0x1e;
            f->event_len = 8; f->event_at = f->now + 1000;
            f->event_pending = true; f->event_delivered = false;
            f->tx_len = 0;
        }
    }
    return n;
}
static bool drained(void *c) { (void)c; return true; }
static int speed(void *c, uint32_t n) { (void)c; (void)n; return 0; }
static int flow(void *c, bool on) { (void)c; (void)on; return 0; }
static int clock_vote(void *c, bool on) { (void)c; (void)on; return 0; }
static void pump(void *c) {
    struct fixture *f = c;
    if (f->event_pending && !f->event_delivered && f->now >= f->event_at) {
        assert(qbt_receive(f->q, f->event, f->event_len) == f->event_len);
        f->event_delivered = true; f->event_pending = false;
    }
}
static void wait_until(void *c, uint64_t deadline) {
    struct fixture *f = c;
    uint64_t next = deadline;
    if (f->event_pending && !f->event_delivered && f->event_at < next) next = f->event_at;
    if (next > f->now) f->now = next;
}
static size_t receive(void *c, const uint8_t *p, size_t n) { (void)c; (void)p; (void)n; return n; }
static int firmware_get(void *c, const char *name, const uint8_t **p, size_t *n) {
    (void)c; (void)name; (void)p; (void)n; return -ENOENT;
}
static void firmware_put(void *c, const uint8_t *p, size_t n) { (void)c; (void)p; (void)n; }
'''

MAIN = r'''
int main(void) {
    struct fixture f = {0};
    f.now = 1000000000ULL;
    struct qbt_platform p = {.context = &f, .allocate = allocate, .release = release,
        .now_ns = now, .uart_write = write_uart, .uart_drained = drained, .uart_speed = speed,
        .uart_flow = flow, .clock = clock_vote, .pump = pump, .wait_until = wait_until,
        .receive = receive, .firmware_get = firmware_get, .firmware_put = firmware_put};
    f.q = qbt_create(&p); assert(f.q);
    const uint8_t param[] = {0x1e};
    uint8_t reply[16]; size_t length;
    /* Status 0 answers the wait normally. */
    f.tlv_status = 0; length = sizeof(reply);
    assert(!qbt_command(f.q, 0xfc00, param, 1, 0, reply, &length));
    assert(length == 2 && reply[0] == 0 && reply[1] == 0x1e);
    /* Nonzero status completes the active wait with the error reply immediately. */
    f.tlv_status = 0x10; length = sizeof(reply);
    uint64_t start = f.now;
    assert(!qbt_command(f.q, 0xfc00, param, 1, 0, reply, &length));
    assert(length == 2 && reply[0] == 0x10 && reply[1] == 0x1e);
    assert(f.now - start < QBT_COMMAND_TIMEOUT / 10);
    /* A nonzero report with no active wait stays an earlier-segment report. */
    f.tlv_status = 0x11; f.q->complete = false; f.q->waiting = false;
    uint8_t stale[] = {0x04, 0x0e, 5, 1, 0x00, 0xfc, 0x11, 0x1e};
    assert(qbt_receive(f.q, stale, sizeof(stale)) == sizeof(stale));
    assert(!f.q->complete);
    qbt_destroy(f.q); assert(f.allocations == f.frees);
    puts("TLV error status completes the active wait promptly; status 0 and stale reports preserved");
    return 0;
}
'''

def main():
    with tempfile.TemporaryDirectory(prefix='qbt-tlv-') as tmp:
        source = Path(tmp) / 'check.c'
        exe = Path(tmp) / 'check'
        source.write_text(HEADERS + MAIN)
        subprocess.run(['clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
                        '-Wno-unused-parameter', '-Wno-sign-compare',
                        '-fsanitize=address,undefined', '-I' + str(QBT / 'include'),
                        '-I' + str(QBT / 'src'), str(QBT / 'src/qbt_core.c'), str(source),
                        '-o', str(exe)], check=True)
        subprocess.run([str(exe)], check=True)
    print('PASS: qbt TLV nonzero status returns promptly with error')


if __name__ == '__main__':
    main()
