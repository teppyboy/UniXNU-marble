// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include "../MarbleQrtr.c"

void marble_adsp_wake_ssc(void) {}
void marble_motion_notify(void) {}
static unsigned writes;
static int sendPacket(void *ctx, const uint8_t *packet, uint32_t length)
{
    (void)ctx;
    assert(length > QCOM_QRTR_HEADER && packet[QCOM_QRTR_HEADER] == 0);
    ++writes;
    return 0;
}
static void reply(uint16_t txn, int failed)
{
    const uint8_t data[] = {2, txn & 255, txn >> 8, 32, 0, 7, 0, 2, 4, 0, failed, 0, 0, 0};
    ssc_receive(NULL, &gQrtr, 2, peer_node, peer_port, data, sizeof data);
    marble_ssc_sync_display();
}
int main(void)
{
    qcom_qrtr_init(&gQrtr, 1, sendPacket, NULL);
    gQrtr.remote_count = 1;
    gQrtr.remote[0].service = MARBLE_SSC_SERVICE;
    gQrtr.remote[0].node = peer_node = 90;
    gQrtr.remote[0].port = peer_port = 42;
    marble_ssc_enable_capture();
    gSensors[0].suid.low = 1;
    gSensors[0].requested = gSensors[0].displayOn = 1;
    marble_ssc_display_power(0);
    marble_ssc_sync_display();
    assert(!accelPaused && writes == 1);
    pickup.suid.low = 7;
    marble_ssc_sync_display();
    assert(pickupPending && !accelPaused);
    reply(pickupTxn + 1, 0);
    assert(!accelPaused);
    reply(pickupTxn, 0);
    assert(accelPaused);
    unsigned stable = writes;
    for (unsigned i=0; i<100; ++i) marble_ssc_sync_display();
    assert(writes == stable);
    const uint8_t lift[] = {13,0,0,128,63};
    ssc_event(NULL,pickup.suid,1024,123,lift,sizeof lift);
    ssc_event(NULL,pickup.suid,1024,123,lift,sizeof lift);
    assert(marble_pickup_stats[4] == 1);
    marble_ssc_display_power(1);
    marble_ssc_sync_display();
    assert(!accelPaused && !pickup.requested);
    marble_ssc_display_power(0);
    marble_ssc_sync_display();
    reply(pickupTxn, 1);
    assert(!accelPaused && pickupFailed);
    clear_queries();
    assert(!pickupPending && !pickupReady && !pickupFailed && !pickup.suid.low);
    peer_node = 90; peer_port = 42; gQrtr.hello_received = 1;
    // Empty SUID lookup responses are retried a bounded number of times.
    const MarbleSscSuid lookup = {MARBLE_SSC_SUID_LOOKUP_LOW, MARBLE_SSC_SUID_LOOKUP_HIGH};
    const uint8_t emptyPickup[] = {0x0a, 6, 'p', 'i', 'c', 'k', 'u', 'p'};
    gSensors[0].requested = 1; gSensors[0].displayOn = 0;
    pickup.asked = 1;
    ssc_event(NULL, lookup, MARBLE_SSC_MSG_SUID_EVENT, 0, emptyPickup, sizeof emptyPickup);
    assert(pickup.asked == 0 && pickupRetries == 1 && !pickupFailed);
    const unsigned before = writes;
    ssc_send_queries();
    assert(pickup.asked == 1 && writes > before);
    uint8_t validPickup[28] = {0x0a, 6, 'p', 'i', 'c', 'k', 'u', 'p', 0x12, 18, 0x09};
    for (unsigned i = 0; i < 8; ++i) validPickup[11 + i] = (uint8_t)(i == 0 ? 7 : 0);
    validPickup[19] = 0x11;
    ssc_event(NULL, lookup, MARBLE_SSC_MSG_SUID_EVENT, 0, validPickup, sizeof validPickup);
    assert(pickup.suid.low == 7 && pickupRetries == 0 && !pickupFailed);
    // Subscription errors retry up to kPickupMaxRetries, then stay on fallback.
    pickup.requested = 0; pickupPending = 0;
    pickupError();
    assert(pickupRetries == 1 && pickup.requested == 0);
    const unsigned retryWrites = writes;
    marble_ssc_sync_display();
    assert(writes > retryWrites && pickup.requested);
    pickup.requested = 0; pickupPending = 0;
    pickupError(); pickupError();
    assert(pickupRetries == kPickupMaxRetries && pickupFailed);
    const unsigned fallbackWrites = writes;
    marble_ssc_sync_display();
    assert(writes == fallbackWrites && !pickup.requested);
    puts("pickup fallback, acknowledgement, duplicate, restore, reset and bounded retry passed");
}
