// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <assert.h>
#include <stdio.h>
#include "../MarbleRefreshPolicy.h"

int main(void) {
    MarbleRefreshPolicy p;

    // 1. Static screen drops straight 120 -> 60 after dwell (2.5s) + 2 s hold + 4 s touch grace.
    marble_refresh_policy_init(&p, MARBLE_VRR_60_90_120, 120, 1000);
    assert(marble_refresh_policy_decide(&p, 2500, true, 5000, 0, false, 120) == 120);
    assert(marble_refresh_policy_decide(&p, 4000, true, 5000, 0, false, 120) == 120);
    assert(marble_refresh_policy_decide(&p, 4600, true, 5000, 0, false, 120) == 60);
    marble_refresh_policy_note_result(&p, 60, true, 4600);
    assert(p.current_hz == 60);

    // 2. Instant ramp-up to 120 on touch.
    assert(marble_refresh_policy_decide(&p, 4700, true, 10, 60, false, 120) == 120);
    marble_refresh_policy_note_result(&p, 120, true, 4700);

    // 3. Panel off freezes decision.
    assert(marble_refresh_policy_decide(&p, 9000, false, 9000, 0, false, 120) == 120);

    // 4. VBlank-paced swaps untouched: 120 -> 90 at 4.5 s, 90 -> 60 at 9 s, no ping-pong.
    marble_refresh_policy_init(&p, MARBLE_VRR_60_90_120, 120, 1000);
    assert(marble_refresh_policy_decide(&p, 5000, true, 4100, 120, false, 120) == 120);
    assert(marble_refresh_policy_decide(&p, 5600, true, 4600, 120, false, 120) == 90);
    marble_refresh_policy_note_result(&p, 90, true, 5600);
    assert(marble_refresh_policy_decide(&p, 8500, true, 7500, 90, false, 120) == 90);
    assert(marble_refresh_policy_decide(&p, 10100, true, 9100, 90, false, 120) == 60);
    marble_refresh_policy_note_result(&p, 60, true, 10100);
    assert(marble_refresh_policy_decide(&p, 13000, true, 12000, 60, false, 120) == 60);
    assert(marble_refresh_policy_decide(&p, 22000, true, 21000, 60, false, 120) == 60);

    // 5. Heavy GPU work triggers immediate 120 from 60.
    assert(marble_refresh_policy_decide(&p, 22100, true, 21100, 60, true, 120) == 120);
    marble_refresh_policy_note_result(&p, 120, true, 22100);

    // 6. Mode 2 skips 90 Hz (120 -> 60 directly at 4.5 s untouched).
    marble_refresh_policy_init(&p, MARBLE_VRR_60_120, 120, 1000);
    assert(marble_refresh_policy_decide(&p, 5000, true, 4100, 120, false, 120) == 120);
    assert(marble_refresh_policy_decide(&p, 5600, true, 4600, 120, false, 120) == 60);
    marble_refresh_policy_note_result(&p, 60, true, 5600);
    assert(marble_refresh_policy_decide(&p, 14000, true, 13000, 60, false, 120) == 60);

    // 7. Mode 0 stays locked at 120 Hz normally, but honors max_hz=60 (LPM / Limit Frame Rate).
    marble_refresh_policy_init(&p, MARBLE_VRR_OFF, 120, 1000);
    assert(marble_refresh_policy_decide(&p, 20000, true, 20000, 0, false, 120) == 120);
    assert(marble_refresh_policy_decide(&p, 20100, true, 10, 120, true, 60) == 60);

    // 8. max_hz=60 overrides touch & heavy GPU immediately in adaptive mode too.
    marble_refresh_policy_init(&p, MARBLE_VRR_60_90_120, 120, 1000);
    assert(marble_refresh_policy_decide(&p, 1100, true, 10, 120, true, 60) == 60);

    // 9. Failure backoff + 3-strike disable until wake; 90 Hz failure falls through to 60 Hz.
    marble_refresh_policy_init(&p, MARBLE_VRR_60_90_120, 120, 1000);
    marble_refresh_policy_note_result(&p, 90, false, 3000);
    assert(marble_refresh_policy_decide(&p, 4000, true, 5000, 120, false, 120) == 120);
    marble_refresh_policy_note_result(&p, 90, false, 7000);
    marble_refresh_policy_note_result(&p, 90, false, 11000);
    assert(!marble_refresh_rate_allowed(&p, 90));
    assert(marble_refresh_policy_decide(&p, 15000, true, 5000, 120, false, 120) == 60);
    marble_refresh_policy_wake(&p, 16000);
    assert(marble_refresh_rate_allowed(&p, 90));

    printf("PASS marble_refresh_policy: all 9 scenarios\n");
    return 0;
}
