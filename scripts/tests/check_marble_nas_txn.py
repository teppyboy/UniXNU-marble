#!/usr/bin/env python3
"""Host-test NAS transaction id wrap after UINT16_MAX saturation."""
import subprocess
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parents[2]
source = (root / 'package/MarbleNas.inc').read_text()
start = source.index('static void nasPoll() {')
poll = source[start:source.index('\n}', start) + 2]

harness = r'''
#include <cassert>
#include <cstdint>
#include <cstring>
#include <errno.h>

constexpr uint32_t kNasPort = 0x4210;
constexpr unsigned QCOM_QRTR_DATA = 1;
struct XiguaNasControlOwner { uint64_t epoch, lifetime; unsigned admitted, uim3, uim56; };
struct Peer { uint32_t node, port; };
static Peer radioPeers[3] = {{0,0},{0,0},{7,0x4210}};
static uint64_t xiguaEpoch = 9;
static bool xiguaAdmitted = true;
static uint32_t gTxCount = 0;
static uint32_t nowMs = 1000;
static uint32_t mft_ms() { return nowMs; }
static bool xigua_nas_control_ready(const XiguaNasControlOwner &, uint32_t) { return true; }
static void wr16(uint8_t *p, uint16_t v) { p[0] = uint8_t(v); p[1] = uint8_t(v >> 8); }
static void nasRetire() {}
static unsigned marble_nas_lte(uint16_t txn, uint16_t, uint8_t *p, unsigned room) {
    if (!txn || room < 10) return 0;
    memset(p, 0, 10); p[1] = uint8_t(txn); p[2] = uint8_t(txn >> 8); p[3] = 0x33;
    return 10;
}
static unsigned marble_nas_subscribe(uint16_t txn, bool, uint8_t *p, unsigned room) {
    if (!txn || room < 10) return 0;
    memset(p, 0, 10); p[1] = uint8_t(txn); p[2] = uint8_t(txn >> 8); p[3] = 3;
    return 10;
}
static unsigned xigua_nas_build_plmn_name_req(uint16_t txn, uint16_t, uint16_t, uint8_t,
                                               uint8_t *p, unsigned room) {
    if (!txn || room < 10) return 0;
    memset(p, 0, 10); p[1] = uint8_t(txn); p[2] = uint8_t(txn >> 8); p[3] = 0x44;
    return 10;
}
struct Emitted { uint8_t data[32]; unsigned size; uint32_t port, node; };
static Emitted emitted[4];
static unsigned emittedCount;
static int qrtrEmit(unsigned, uint32_t port, uint32_t node, uint32_t, const uint8_t *data, unsigned size) {
    assert(emittedCount < 4);
    emitted[emittedCount++] = { {}, size, port, node };
    memcpy(emitted[emittedCount - 1].data, data, size);
    return 0;
}

struct MarbleNas {
    uint64_t epoch;
    uint32_t node, port, next, deadline;
    uint16_t txn, waiting, mcc, mnc;
    uint8_t pcs, phase, retries, prefRetries;
    bool subscribed, havePlmn;
};
static MarbleNas nas;
static volatile uint32_t native_xigua_nas[24];
static volatile int32_t native_xigua_pref[8];
static volatile int32_t native_xigua_lte[8];
static volatile uint32_t native_xigua_uim[8];
static volatile int32_t native_radio_status[2][8];
static volatile int32_t native_radio_online[8];
''' + poll + r'''

static uint16_t requestTxn(const Emitted &e) {
    return uint16_t(e.data[1] | (e.data[2] << 8));
}

int main() {
    native_xigua_nas[0] = 1;
    native_xigua_uim[3] = 1;
    native_xigua_uim[5] = 1;
    native_xigua_uim[6] = 2;
    native_radio_status[0][1] = 1;
    native_radio_online[1] = 1;
    nas.port = radioPeers[2].port;
    nas.node = radioPeers[2].node;
    nas.epoch = xiguaEpoch;
    nas.phase = 1;
    nas.next = 0;
    nas.waiting = 0;
    nas.txn = 0xffff;

    nasPoll();
    assert(emittedCount == 1);
    assert(nas.txn == 0x7801);
    assert(requestTxn(emitted[0]) == 0x7801 && requestTxn(emitted[0]) != 0);
    assert(emitted[0].size >= 4 && emitted[0].data[3] == 0x4d);
    assert(nas.waiting == 0x4d);
    assert(native_xigua_nas[1] == 1);

    // Normal increment still works below the saturation point.
    nas.waiting = 0;
    nas.next = nowMs;
    nas.txn = 0x1234;
    nasPoll();
    assert(emittedCount == 2 && nas.txn == 0x1235 && requestTxn(emitted[1]) == 0x1235);
}
'''

with tempfile.TemporaryDirectory() as tmp:
    exe = Path(tmp) / 'nas_txn'
    subprocess.run(['c++', '-std=c++17', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-fno-sanitize-recover=all',
                    '-x', 'c++', '-', '-o', exe],
                   input=harness, text=True, check=True)
    subprocess.run([exe], check=True, timeout=60)
print('PASS: NAS transaction ids wrap at UINT16_MAX and continue emitting requests')
