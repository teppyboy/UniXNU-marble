// SPDX-License-Identifier: BSD-2-Clause-Patent
#pragma once
#ifdef __cplusplus
extern "C" {
#endif
enum { MARBLE_WCN_WLAN=0, MARBLE_WCN_BLUETOOTH=1 };
typedef void (*marble_wcn_enable_fn)(void *context);
int marble_wcn_power_get(unsigned);
int marble_wcn_power_put(unsigned);
unsigned marble_wcn_power_owners(void);
int marble_wcn_xo_latch(unsigned radio, volatile unsigned int *tlmm,
                        marble_wcn_enable_fn enable, void *context,
                        unsigned hold_ms);
#ifdef __cplusplus
}
#endif
