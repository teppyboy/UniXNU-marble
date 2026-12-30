/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Adapted from UniXNU-fuxi 45cac2ea60b625ccc46ab4f3b1a4caed70987cf6, package/tests/charge_auth_host.c. */
/* Plays the charger DSP against MarbleChargeAuth.inc: read-only without mi-pps, a computer (no second PDO, or the USB host guard) keeps
 * its data role, and a Xiaomi adapter gets the writes in the vendor daemon's order. */
#include <assert.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>

#include "../MarbleChargeAuth.h"

static void put32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)v; p[1] = (uint8_t)(v >> 8); p[2] = (uint8_t)(v >> 16); p[3] = (uint8_t)(v >> 24);
}
static uint32_t get32(const uint8_t *p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}
static void fake_random(void *buf, uint32_t n) { memset(buf, 0x5a, n); }
static void fake_hmac(const uint8_t *k, uint32_t kl, const uint8_t *m, uint32_t ml, uint8_t out[32]) {
    (void)k; (void)kl; (void)m; (void)ml;
    memset(out, 0xa5, 32);
}

typedef struct {
    uint32_t pdo2;
    int host;          /* what the USB-C side answers in ChargeHostRole */
    uint32_t uvdm;     /* uvdm_state */
    uint32_t writes[16], values[16];
    unsigned count, swaps, bad_reply;
} Dsp;

static void run(MarbleChargeAuth *a, Dsp *d, uint64_t *now) {
    for (unsigned step = 0; step < 400; ++step) {
        uint8_t req[MARBLE_CHARGE_REQUEST_BYTES], rsp[MARBLE_CHARGE_REQUEST_BYTES] = {0};
        if (a->state == ChargeHostRole && *now >= a->due_ms) {
            if (!d->swaps) d->swaps = 1;
            a->host_ready = d->host;
        }
        const uint32_t n = marble_charge_auth_next(a, *now, req);
        if (!n) {
            const uint32_t wait = marble_charge_auth_wait_ms(a, *now);
            if (!wait) return;
            *now += wait;
            continue;
        }
        const uint32_t op = get32(req + 8), prop = get32(req + (n == 24 ? 16 : 12));
        memcpy(rsp, req, 12);
        put32(rsp + 12, prop);
        if (op == 0x51u) {
            assert(d->count < 16);
            d->writes[d->count] = prop;
            d->values[d->count++] = n == 24 ? get32(req + 20) : 0;
            if (prop >= 0x0au && prop <= 0x10u) d->uvdm = prop - 0x09u;
        } else if (n > 24) {
            memset(rsp + 16, d->bad_reply ? 0 : 0xa5, n - 16);
            assert(marble_charge_auth_receive(a, rsp, n, *now) == 1);
            continue;
        } else {
            const uint32_t value = prop == 0x03u ? 1u : prop == 0x12u ? 31u : prop == 0x14u ? 0x2717u :
                                   prop == 0x16u ? d->pdo2 : prop == 0x17u ? d->uvdm : 0u;
            put32(rsp + 16, value);
        }
        assert(marble_charge_auth_receive(a, rsp, 24, *now) == 1);
    }
    assert(!"no end");
}

int main(void) {
    const MarbleChargeCrypto crypto = { fake_random, fake_hmac };
    MarbleChargeAuth a;
    uint64_t now = 1000;

    Dsp quiet = {.pdo2 = 0x0002d12cu, .host = 1, .uvdm = 9};
    marble_charge_auth_init(&a, 0);
    marble_charge_auth_observe(&a, 1, 8, now);
    run(&a, &quiet, &now);
    assert(a.state == ChargeDone && quiet.count == 0 && quiet.swaps == 0);
    assert(a.diagnostic[ChargePdo2] == 0x0002d12c);

    Dsp mac = {.pdo2 = 0, .host = 1, .uvdm = 9};
    marble_charge_auth_init(&a, &crypto);
    marble_charge_auth_observe(&a, 1, 6, now);
    run(&a, &mac, &now);
    assert(mac.swaps == 0 && !a.adapter_verified);

    Dsp hub = {.pdo2 = 0x0002d12cu, .host = -16, .uvdm = 9};
    marble_charge_auth_init(&a, &crypto);
    marble_charge_auth_observe(&a, 1, 6, now);
    run(&a, &hub, &now);
    assert(a.state == ChargeFailed && a.result == -16 && !a.adapter_verified);
    assert(hub.count == 3 && hub.writes[2] == 0x15u && hub.values[2] == 0);

    Dsp adapter = {.pdo2 = 0x0002d12cu, .host = 1, .uvdm = 9};
    static const uint32_t order[] = {0x09, 0x0a, 0x0b, 0x0c, 0x0d, 0x0e, 0x10, 0x0f, 0x09, 0x15};
    marble_charge_auth_init(&a, &crypto);
    marble_charge_auth_observe(&a, 1, 8, now);
    run(&a, &adapter, &now);
    assert(a.state == ChargeDone && a.adapter_verified == 1);
    assert(adapter.count == sizeof order / sizeof *order);
    for (unsigned i = 0; i < adapter.count; ++i) assert(adapter.writes[i] == order[i]);
    assert(adapter.values[6] == 1 && adapter.values[7] == 1 && adapter.values[8] == 0 && adapter.values[9] == 1);

    Dsp refused = {.pdo2 = 0x0002d12cu, .host = 1, .uvdm = 9, .bad_reply = 1};
    marble_charge_auth_init(&a, &crypto);
    marble_charge_auth_observe(&a, 1, 8, now);
    run(&a, &refused, &now);
    assert(!a.adapter_verified && a.result != 0 && refused.count == 10);
    assert(!refused.values[6] && !refused.values[7] && !refused.values[9]);

    /* The cable leaves while the session is open: verify_process and pd_verifed are both set back to 0. */
    Dsp pulled = {.pdo2 = 0x0002d12cu, .host = 1, .uvdm = 9};
    marble_charge_auth_init(&a, &crypto);
    marble_charge_auth_observe(&a, 1, 8, now);
    uint8_t req[MARBLE_CHARGE_REQUEST_BYTES], rsp[24] = {0};
    while (!a.session_open) {
        const uint32_t n = marble_charge_auth_next(&a, now, req);
        assert(n == 24);
        if (a.session_open) break;
        memcpy(rsp, req, 12); put32(rsp + 12, get32(req + 16));
        put32(rsp + 16, get32(req + 16) == 0x03u);
        assert(marble_charge_auth_receive(&a, rsp, 24, now) == 1);
    }
    marble_charge_auth_observe(&a, 0, 0, now);
    marble_charge_auth_timeout(&a, now);
    run(&a, &pulled, &now);
    assert(pulled.count == 2 && pulled.writes[0] == 0x09u && pulled.writes[1] == 0x15u && !pulled.values[0] && !pulled.values[1]);

    printf("PASS: charge_auth_host\n");
    return 0;
}
