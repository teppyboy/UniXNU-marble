/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Marble WCN6855 hw2.1 transport over the shared mac80211/control runtime. */
#include "lx_pci.h"
#include "lx_plat.h"
#include <net/mac80211.h>
#include "core.h"
#include "debug.h"
#include "pci.h"
#include "nw_qrtr.h"
#include "nw_mainline.h"
#include "nw_wifi.h"
#include "nw_board.h"
#include "nw_control_endpoint.h"
#include <linux/mhi.h>
int ath11k_pci_init(void);
void ath11k_pci_exit(void);
int mhi_init_hook(void);
int lx_init_cfg80211_init(void);
int lx_init_ieee80211_init(void);
void lx_exit_cfg80211_exit(void);
void lx_exit_ieee80211_exit(void);
extern const struct bus_type mhi_bus_type;
struct nw_wifi_stats nw_wifi_stats;
static struct ieee80211_hw *g_hw;
static bool cfg_started, mac_started, pci_started, mhi_started, qrtr_started;
static uint32_t link_info[10];
static uint8_t card_caps[32];
static int g_wmi_stuck;
static int has_substr(const char *s, const char *sub) {
  for (; *s; s++) {
    const char *a = s, *b = sub;
    while (*a && *b && *a == *b) { a++; b++; }
    if (!*b) return 1;
  }
  return 0;
}
static void dump_ce_ring(struct ath11k_base *ab, int pipe_id) {
  struct ath11k_ce_pipe *pipe = &ab->ce.ce_pipe[pipe_id];
  if (pipe->src_ring) {
    struct hal_srng *s = &ab->hal.srng_list[pipe->src_ring->hal_ring_id];
    lx_log(3, "wmi-diag: ce%d src sw=%u wr=%u hp=%u reap=%u ctp=%u tp=%u",
           pipe_id, pipe->src_ring->sw_index, pipe->src_ring->write_index,
           s->u.src_ring.hp, s->u.src_ring.reap_hp, s->u.src_ring.cached_tp,
           s->u.src_ring.tp_addr ? *(volatile u32 *)s->u.src_ring.tp_addr : 0xffffffffu);
  }
  if (pipe->dest_ring) {
    struct hal_srng *s = &ab->hal.srng_list[pipe->dest_ring->hal_ring_id];
    lx_log(3, "wmi-diag: ce%d dst sw=%u wr=%u hp=%u ctp=%u tp=%u need=%u",
           pipe_id, pipe->dest_ring->sw_index, pipe->dest_ring->write_index,
           s->u.src_ring.hp, s->u.src_ring.cached_tp,
           s->u.src_ring.tp_addr ? *(volatile u32 *)s->u.src_ring.tp_addr : 0xffffffffu,
           pipe->rx_buf_needed);
  }
  if (pipe->status_ring) {
    struct hal_srng *s = &ab->hal.srng_list[pipe->status_ring->hal_ring_id];
    lx_log(3, "wmi-diag: ce%d sts tp=%u chp=%u hp=%u",
           pipe_id, s->u.dst_ring.tp, s->u.dst_ring.cached_hp,
           s->u.dst_ring.hp_addr ? *s->u.dst_ring.hp_addr : 0xffffffffu);
  }
}
static void wmi_timeout_tap(int level, const char *line) {
  (void)level;
  if (g_wmi_stuck || !g_hw) return;
  if (!has_substr(line, "wmi command") || !has_substr(line, "timeout")) return;
  g_wmi_stuck = 1;
  struct ath11k *ar = g_hw->priv;
  struct ath11k_base *ab = ar->ab;
  enum ath11k_htc_ep_id eid = ar->wmi->eid;
  int credits = eid < ATH11K_HTC_EP_COUNT ? ab->htc.endpoint[eid].tx_credits : -1;
  struct mhi_controller *mhi = ath11k_pci_priv(ab)->mhi_ctrl;
  lx_log(3, "wmi-diag: eid=%d credits=%d flags=0x%lx ee=%d dev=%d pm=%u",
         (int)eid, credits, ab->dev_flags,
         mhi ? (int)mhi->ee : -1,
         mhi ? (int)READ_ONCE(mhi->dev_state) : -1,
         mhi ? READ_ONCE(mhi->pm_state) : 0xffffffffu);
  for (int i = 1; i <= 3; i++) dump_ce_ring(ab, i);
}
void nw_wifi_card_capabilities(uint8_t *out, size_t capacity) {
  if (!out) return;
  for (size_t i = 0; i < capacity; i++)
    out[i] = i < sizeof(card_caps) ? __atomic_load_n(&card_caps[i], __ATOMIC_ACQUIRE) : 0;
}
void nw_wifi_link_info_get(struct nw_wifi_link_info *out) {
  if (!out) return;
  uint32_t *words=(uint32_t *)out;
  for (unsigned i=0;i<10;i++) words[i]=__atomic_load_n(&link_info[i],__ATOMIC_ACQUIRE);
}
void nw_wifi_hw_ready(struct ieee80211_hw *hw) {
  unsigned modes=1;
  uint8_t caps[32]={0};
  g_hw=hw;
  #define SET_CAP(bit) (caps[(bit)/8]|=(uint8_t)(1u<<((bit)%8)))
  SET_CAP(9); SET_CAP(10);
  if (hw->queues>=4) SET_CAP(17);
  if (ieee80211_hw_check(hw,SUPPORTS_PS)) SET_CAP(6);
  bool ccmp=false, pmf=false;
  for (unsigned i=0;i<hw->wiphy->n_cipher_suites;i++) {
    const u32 cipher=hw->wiphy->cipher_suites[i];
    if (cipher==WLAN_CIPHER_SUITE_CCMP) ccmp=true;
    if (cipher==WLAN_CIPHER_SUITE_AES_CMAC) pmf=true;
  }
  bool he_supported=false;
  for (unsigned band=0;band<NUM_NL80211_BANDS;band++) {
    const struct ieee80211_supported_band *b=hw->wiphy->bands[band];
    if (!b) continue;
    if (band==NL80211_BAND_2GHZ) modes|=4|8;
    if (band==NL80211_BAND_5GHZ) modes|=2;
    if (b->ht_cap.ht_supported) modes|=16;
    if (b->vht_cap.vht_supported) modes|=128;
    if (ieee80211_get_he_iftype_cap(b,NL80211_IFTYPE_STATION)) { modes|=256; he_supported=true; }
    if (b->ht_cap.cap&IEEE80211_HT_CAP_SGI_20) SET_CAP(19);
    if (b->ht_cap.cap&IEEE80211_HT_CAP_SGI_40) SET_CAP(18);
  }
  if (ccmp) { SET_CAP(2); SET_CAP(3); SET_CAP(14); }
  /* byte 2 bit 0: PMF; byte 5 bit 3: WPA3-SAE; byte 17 bit 7: HE (WCL reads these on 24C101). */
  if (ccmp && pmf) { SET_CAP(16); SET_CAP(43); }
  if (he_supported) SET_CAP(143);
  #undef SET_CAP
  __atomic_store_n(&link_info[0],1,__ATOMIC_RELEASE);
  __atomic_store_n(&link_info[1],modes,__ATOMIC_RELEASE);
  for (size_t i=0;i<sizeof(card_caps);i++) __atomic_store_n(&card_caps[i],caps[i],__ATOMIC_RELEASE);
}
static void link_ps(void *data,u8 *mac,struct ieee80211_vif *vif) {
  (void)mac;
  if (vif->type==NL80211_IFTYPE_STATION) {
    struct ath11k_vif *arvif=(void *)vif->drv_priv;
    *(uint32_t *)data=arvif->ps ? 1 : 0;
  }
}
int mhi_init_mmio(struct mhi_controller *controller);
void nw_mhi_pre_load(struct mhi_controller *controller) { mhi_init_mmio(controller); }
void nw_wifi_tx_reasons(char *text, int size) {
  struct nw_buffer_stats stats; nw_wifi_buffer_stats_get(&stats);
  snprintf(text,size,"skb alloc %llu free %llu copied %llu",stats.skb_allocations,stats.skb_frees,stats.copied_bytes);
}
void nw_wifi_link_state(char *text, int size) {
  struct nw_wifi_status state; nw_wifi_status_get(&state);
  text[0]=0;
  if (!g_hw) return;
  struct ath11k *ar=g_hw->priv;
  uint32_t ps=0;
  ieee80211_iterate_active_interfaces_atomic(g_hw,IEEE80211_IFACE_ITER_NORMAL,link_ps,&ps);
  struct mhi_controller *mhi=ath11k_pci_priv(ar->ab)->mhi_ctrl;
  __atomic_store_n(&link_info[5],ps,__ATOMIC_RELEASE);
  __atomic_store_n(&link_info[6],!!(g_hw->conf.flags&IEEE80211_CONF_PS),__ATOMIC_RELEASE);
  __atomic_store_n(&link_info[7],mhi ? READ_ONCE(mhi->dev_state) : UINT32_MAX,__ATOMIC_RELEASE);
  __atomic_store_n(&link_info[8],mhi ? READ_ONCE(mhi->pm_state) : UINT32_MAX,__ATOMIC_RELEASE);
  __atomic_fetch_add(&link_info[9],1,__ATOMIC_RELAXED);
  if (state.state != NW_STA_UP) {
    for (unsigned i=2;i<=4;i++) __atomic_store_n(&link_info[i],0,__ATOMIC_RELEASE);
    return;
  }
  rcu_read_lock();
  struct ieee80211_sta *sta=ieee80211_find_sta_by_ifaddr(g_hw,state.bssid,NULL);
  if (sta) {
    const struct ieee80211_link_sta *link=&sta->deflink;
    unsigned mode=link->he_cap.has_he ? 256 : link->vht_cap.vht_supported ? 128 :
                  link->ht_cap.ht_supported ? 16 : state.freq_mhz>=4000 ? 2 : 8;
    __atomic_store_n(&link_info[2],mode,__ATOMIC_RELEASE);
    __atomic_store_n(&link_info[3],20u<<min_t(unsigned,link->bandwidth,4),__ATOMIC_RELEASE);
    __atomic_store_n(&link_info[4],link->rx_nss,__ATOMIC_RELEASE);
    struct ath11k_sta *peer=(void *)sta->drv_priv;
    spin_lock_bh(&ar->data_lock);
    u32 rate=cfg80211_calculate_bitrate(&peer->txrate);
    int signal=(s8)peer->rssi_comb;
    if (signal && !test_bit(WMI_TLV_SERVICE_HW_DB2DBM_CONVERSION_SUPPORT,ar->ab->wmi_ab.svc_map))
      signal+=ATH11K_DEFAULT_NOISE_FLOOR;
    spin_unlock_bh(&ar->data_lock);
    if (rate) nw_mainline_rate_update(state.bssid,rate);
    if (signal) nw_mainline_signal_update(state.bssid,signal);
    snprintf(text,size,"freq %u rssi %d tx %u.%u Mbps bw %u phy0 %02x vht %08x",
             state.freq_mhz,signal,rate/10,rate%10,
             20u<<min_t(unsigned,link->bandwidth,4),
             link->he_cap.he_cap_elem.phy_cap_info[0],
             link->vht_cap.cap);
  }
  rcu_read_unlock();
}
void nw_wifi_irq_mode(int delivered) { lx_irq_polling(!delivered); }
void nw_wifi_poll(void) { nw_mainline_poll(); nw_wifi_control_poll(); }
void nw_wifi_irq_pending(uint32_t vectors) {
  if (!nw_board) return;
  while (vectors) {
    unsigned bit = __builtin_ctz(vectors); vectors &= vectors - 1;
    lx_irq_raise(nw_board->irq_base + bit);
  }
}
unsigned nw_wifi_wait_ms(unsigned maximum) {
  return nw_mainline_pending() || nw_wifi_control_pending() ? 0 : lx_next_wait_ms(nw_mainline_wait_ms(maximum));
}
void nw_wifi_set_platform(const struct lx_platform *p) { lx_plat = p; }
int nw_wifi_start(const struct lx_platform *p, const struct nw_board *b) {
  lx_plat = p; nw_board = b; ath11k_debug_mask = 0; /* Keep info/warnings and counters; skip HTT/WMI debug formatting in normal traffic. */
  nw_wifi_buffer_pool_configure(1024 * 1024);
  lx_root_init(); g_wmi_stuck = 0; lx_log_tap = wmi_timeout_tap; nw_qrtr_init();
  int r = nw_mainline_init(); if (r) goto fail;
  r = lx_init_cfg80211_init(); if (r) goto fail;
  cfg_started = true;
  r = lx_init_ieee80211_init(); if (r) goto fail;
  mac_started = true;
  r = mhi_init_hook(); if (r) goto fail;
  mhi_started = true;
  r = nw_qrtr_mhi_register(); if (r) goto fail;
  qrtr_started = true;
  nw_wifi_stats.stage = 1;
  r = ath11k_pci_init();
  if (r) goto fail;
  pci_started = true; nw_wifi_stats.stage = 2; return 0;
fail:
  nw_wifi_stats.last_err = r; nw_wifi_stop(); lx_log(3, "wifi: driver start failed: %d", r); return r;
}
/* Returns nonzero while traffic moves (frames arrived or frames wait to be sent): the board then calls again at once instead of sleeping.
 * lx_pump's own result is no guide, every handler is offered a look on each call. */
int nw_wifi_step(void) {
  static unsigned last_frames; nw_wifi_control_poll(); lx_pump(); nw_mainline_run();
  static u64 next_signal;
  if (g_hw && lx_now_ms() >= next_signal) {
    struct nw_wifi_status station; nw_wifi_status_get(&station);
    /* Associated links refresh signal each second; an idle radio needs no 1 Hz wake. */
    next_signal = lx_now_ms() + (station.state == NW_STA_UP ? 1000 : 10000);
    nw_mainline_refresh_channels(g_hw->wiphy);
    char link[128]; nw_wifi_link_state(link, sizeof(link));
    static unsigned last_freq, last_bw, last_state;
    unsigned bw = __atomic_load_n(&link_info[3], __ATOMIC_ACQUIRE);
    if (station.state == NW_STA_UP && link[0] &&
        (station.state != last_state || station.freq_mhz != last_freq || bw != last_bw))
      lx_log(4, "wifi: link %s", link);
    last_state = station.state; last_freq = station.freq_mhz; last_bw = bw;
  }
  const unsigned f = nw_wifi_stats.frames; const int moved = f != last_frames; last_frames = f;
  return moved || nw_mainline_pending() || nw_wifi_control_pending() || lx_next_wait_ms(1000) == 0; }
void nw_wifi_stop(void) {
  nw_mainline_shutdown(); nw_wifi_control_shutdown();
  if (pci_started) { ath11k_pci_exit(); pci_started = false; }
  if (qrtr_started) { nw_qrtr_mhi_unregister(); qrtr_started = false; }
  if (mhi_started) { bus_unregister(&mhi_bus_type); mhi_started = false; }
  if (mac_started) { lx_exit_ieee80211_exit(); mac_started = false; }
  if (cfg_started) { lx_exit_cfg80211_exit(); cfg_started = false; }
  lx_log_tap = NULL; g_hw = NULL; nw_wifi_buffer_pool_configure(0);
}
