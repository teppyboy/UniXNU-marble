# marble cellular data path and verification

## Hardware and build status

- The third hardware build reads back EP2 STATUS 0x22b, EP23 TX instance 1, AGGR 0x8050d1 and DEAGGR 0x1a. RX and TX aggregate and deaggregate on the AP side; MPSS WDA readback remains 1/63 downlink and 1/2048 uplink. TX uses 32 slots and RX uses 112 slots. PDP passes the whole packet chain for the same interface to `ifnet_input` at once. Bandwidth requests use a 250 ms window, are withdrawn after about 2 seconds idle, and switching between 0 and SVS2 has been observed.
- On first QMAPv5 negotiation the device returns downlink 8/63 and uplink 8/4096 consistently for SET and GET. The old length check rejected 63 and then re-requested a single packet. It now accepts that value for multi-packet only when both sides confirm QMAPv5. The IPA soft limit and DMA slot length are checked independently. The device completed 55,381 received packets under DAP 9 with zero parse or hardware errors.
- The development build requests vendor Waipio limits: 63 packets / 64,844 bytes downlink and 32 packets / 16,384 bytes uplink. EP23 uses 48 64 KiB slots with the last byte as a guard; aggregation soft limits are 62 KiB, 63 packets or 500 microseconds. EP2 uses 32 16 KiB slots. The normal data event ring uses vendor timing 16 and count 20. PDP passes whole chains to the IP layer through DLIL v2. The worker sends up to 4 batches per round, at most 32 IP packets per batch, and handles control events separately.
- The four-byte MAPv5 checksum extension header is not counted in the QMAP length. Transport checksum results are passed only when the hardware marker is valid and the packet directly carries unfragmented TCP/UDP. IPv4 headers, options, extension headers and outbound checksums are handled by the protocol stack. All 4,466 packets in the first round hit the hardware checksum path. RSC and ULSO are not enabled.
- When traffic reaches 512 KiB in 250 ms or 128 KiB is received in a one-second window, the extended channel and bandwidth list from NAS port 0x31 can be read with at least a 10-second interval. Only RAT, band, channel and raw bandwidth codes are recorded; list length cannot be interpreted directly as the number of aggregated carriers.
- The Android device is SM7475 / UKEE, NR SA, default `rmnet_data2`, MTU 1400. Channel 633984 and carrier aggregation flag changes were observed under load; physical channel reports did not give valid bandwidth and band. `rmnet_ipa0` exposes two RX queues and one TX queue. `rmnet_data0` exposes one RX and 32 TX queues. Vendor `netmgr_config.xml` for waipio and waipio_vt declares protocol 9, downlink 63/64844, uplink 32/16384, normal 500 microsecond ingress, INT_MODT 16 / MODC 20, checksum and ULSO enabled. System properties also list protocol 5, downlink 10/4096. Configuration files cannot replace actual WDA readback.
- For four parallel 6 MB Alibaba Cloud short tests to the same domain on the same SIM, Android measured about 61 Mbps twice while the third build measured about 20 and 48 Mbps. Android used curl and the third build used Network.framework. Client, timing and radio environment differed. In the run after returning from Android, all 15 FQ_CODEL samples were empty and the interface had zero drops. This result covers only that short test.
- Five HTTPS range requests run only when `/usr/libexec/marble-cellular --download-parallel` is invoked manually: up to about 120 MB body with a 12-second limit. Traffic is bound to the cellular interface; overall speed, sustained speed after a 2-second warmup and peak over roughly 1-second windows are reported. Only HTTP 206 is accepted and the body is discarded. Node pool and overhead correction differ from speedtest.im. Windows shorter than the valid window report `window=short`. Verify traffic and queue state with `netstat -ibn` and `netstat -I pdp_ip0 -q`.

### Hardware verification records

- Under DAP 9 hardware readback gives WDA downlink 63/63 and uplink 32/16384. EP23 AGGR reads 0xfe57d1. Maximum observed RX slot length is 64,895 bytes. Baseband WDS statistics and `pdp_ip0` both show 56,332 packets and 78,363,732 bytes when one download completes. WDS error and overflow fields report 0xffffffff and are treated as no valid count.
- In the same boot, NAS 0x31 reported n8 channel 190350 at 10 MHz and n78 channel 633984 at 100 MHz. QMI IPA 0x44 reports modem peak hints in kbit/s and cannot be treated as measured download rate. After switching back to n78, read-only USB sampling of `pdp_ip0` showed up to about 514 Mbps receive growth over 1 second and 481 Mbps over 10 seconds, including IP headers and all process traffic.
- IPA 5.1 IP0 core clock, DDR, LLCC and configuration bus are voted separately. According to the IPA_V5_0_CLK_RATE table in ipa_utils.c and clk-rpmh.c CMD DB unit conversion, active rates are 120, 240, 500 and 600 MHz, with startup enable retained when idle. Hardware CMD DB IP0 units are 40 kHz; active votes 3000 and 6000 and idle vote 1 have been recorded. After re-enabling interrupts both completion rings are rechecked to avoid sleeping until the next timeout.
- A2NOC uses the board vendor device tree `aggre2_noc` base 0x01700000, the `qxm_ipa` offset 0x10000 from [waipio.c](https://github.com/LineageOS/android_kernel_xiaomi_sm8450/blob/lineage-24.0/drivers/interconnect/qcom/waipio.c) and the MAINCTL_LO offset 8 from [qnoc-qos.c](https://github.com/LineageOS/android_kernel_xiaomi_sm8450/blob/lineage-24.0/drivers/interconnect/qcom/qnoc-qos.c). On build 45 MAINCTL_LO changed from 0x08 to 0x28 and read back 0x28. Firmware already enabled urgent forwarding; this change adds priority 2.
- Check frequency and bandwidth separately. IPA QMI 0x20 registers 0x44 peak notifications through 0x14; 0x10 is uplink and 0x11 is downlink. Vendor embedded and shared network clients are both in IPA_PM_GROUP_MODEM. The host calculates tiers from their sum and local throughput separately, takes the higher value while active, and does not retain peak votes when idle. Build 46 applies the raise request in the same modem event handler and wakes the CPU frequency thread responsible for RPMh. Lowering keeps the 250 ms sample and withdraws the vote after 2 seconds without traffic.
- On n1 channel 428910 at 20 MHz, four parallel flows together measured about 10 Mbps, with high-water RX 1/48 and TX 1/32. A short download cannot replace a browser speedtest.im result. Only windows with matching access type, carrier, load and test endpoint are comparable.

- Build 45 first measured about 10.7 Mbps for a single 6 MB download on n1, then about 486 Mbps IPA receive peak for nearly 1 second on n78 channel 633984 at 100 MHz. The latter includes QMAP overhead; receive completion ring peak was 37/48, in-flight TX peak 3/32 and parse errors 0. The two runs used different traffic sources.

### RX batching and timing

After four consecutive packets arrive on the same interface, MarblePdp.cpp allocates batches of 4, 8 and 16 2 KiB buffers with `mbuf_allocpacket_list`. A full 32-packet batch uses 7 allocation calls. Each packet is removed from the reserve chain before being added to the delivery chain. The reserve chain is released on interface switch, completed delivery batch, end of completion-ring processing and error return. If batch allocation fails it falls back to per-packet allocation; final failure is counted as an interface error.

In MarbleWAN load, `highRX` is the number of events not yet processed when the completion ring pointer is read, and `highTX` is the number of in-flight TX slots. `irqWaitUs` is the maximum interval from GSI interrupt to the worker starting RX ring processing, including control messages and TX completion handling. `drainUs` is the maximum duration of one RX ring pass, including memory allocation, copy and delivery. Both take the maximum within the window and may come from different batches; they cannot be added as single-packet latency.

### 5G registered but no data connection

The device once received error 14 at WDS Start Network Interface, call end 1016, verbose 6/31; the driver logged QmMalformed, uncertain and closed and did not publish `pdp_ip0`. 5G registration stayed active and Safari reported cellular data could not be activated. The previous retry branch recognized only CM RAT change.

For an explicit 6/31 rejection, first query connection state with the original WDS client and a new transaction number. Only on a matching successful disconnected response re-run binding, subscription, configuration and connection checks, with at most two backoff retries. Keep original handling for connected, timeout, client change and other rejections. Unit tests use constructed failure replies (with placeholder handle) covering four states, plus old transaction, timeout, existing handle, authentication failure and retry limit. Only decoded results were captured on site; raw QMI messages were not saved.

## Baseline before the changes

The following records differences before the changes and the verification plan at that time. With Wi-Fi off the user measured about 140 Mbps with speedtest.im. A separate earlier development boot log recorded `MarbleWAN irq=5635 empty=0 attach=0 rx=14836 tx=3687 bad=0 err=0`, proving GSI interrupts and bidirectional completion worked. No synchronized sampling occurred during the speed test, so throughput ceiling, loss rate and bottleneck cannot be concluded from it. Signal and carrier name are updated by NAS / CommCenter; check registration state at the same time separately.

### Comparison scope

- marble uses the local vendor `firmware/marble_live.dts` lines 11424–11494 and 11952–12026, plus the current build's `MarbleModem.d` and `coachz_baseband.d`. The actual compiled code is the local WAN driver and exported SDX70 CommCenter / PDP code. Export rules are in [marble_xigua.py](../scripts/marble_xigua.py).
- [fuxi a2ae5f2](https://github.com/UniXNU/UniXNU-fuxi/tree/a2ae5f28de703db93ce8814cf8e02590a8b55b02) driver pins are [QcomSdx70Baseband e177c44](https://github.com/UniXNU/QcomSdx70Baseband/tree/e177c44b1c79b9c2d82dd8776ed8acca91cc8973). The ipa, transport and commcenter directories below refer to that version.
- Android references are [dataipa](https://github.com/LineageOS/android_kernel_xiaomi_sm8450-modules/tree/693f77559445e116475437689350e4c90669643a/qcom/opensource/dataipa/drivers/platform/msm/ipa/ipa_v3), [datarmnet](https://github.com/LineageOS/android_kernel_xiaomi_sm8450-modules/tree/693f77559445e116475437689350e4c90669643a/qcom/opensource/datarmnet/core) and [Waipio ICC](https://github.com/LineageOS/android_kernel_xiaomi_sm8450/blob/lineage-24.0/drivers/interconnect/qcom/waipio.c). Device trees confirm board switches; public code confirms implementation and defaults. User-space parameters, actual votes and endpoint registers have not yet been read while HyperOS is online.

### IPA 5.1 and GSI

In [MarbleGsi.h](../package/MarbleGsi.h), WAN uplink EP2 / CH11 and downlink EP23 / CH1 both match the IPA_5_1 non-APQ table in ipa_utils.c; both channels use smart prefetch with threshold 3. fuxi IPA 5.5 uses downlink EP24. marble's [DPM endpoint override](../package/MarbleDataPort.h) must be kept. EP2 and EP23 are both in vendor table IPA_v5_0_GROUP_UL; resource groups cannot be guessed from direction.

[MarbleWan.inc](../package/MarbleWan.inc) checks DMA ownership, WDA readback, filter rule generation and notifications before publishing, writing and reading back each endpoint item. Qtime and receive HOLB timeouts are configured. RX and TX share GIC 464 and event rings 2 and 3. After masking the interrupt it wakes the MPSS worker thread, recycles TX first, then processes RX, refills buffers and restores the interrupt. Normal mode has a 50 ms fallback wait; when interrupts are unavailable it polls at 1 or 5 ms depending on whether TX is in flight.

Vendor firmware also has an EP22 / CH4 coalesced receive pipe and low-latency pipes EP4, 10, 32, 33. marble currently uses four ring pairs for command, LAN and normal WAN RX/TX; these extra pipes are not established. The vendor device tree declares rmnet control, low latency, uC HOLB monitoring and GPI event read-pointer writeback to DDR. Current WAN and fuxi both read MMIO from event context +0x10. Endpoint HOLB timers and uC continuous monitoring are two separate features.

### Two precisely located endpoint differences

| Field | Current marble write | Android 5.1 reference configuration | fuxi 5.5 |
|---|---|---|---|
| EP2 ENDP_STATUS | +0x40 writes 0 | +0x40 writes 0x22b; abnormal packets go to Q6 EP21, normal packets suppress status header | 0x22d, target Q6 EP22 |
| WAN consumer TX instance | EP23 not explicitly written | EP23 +0x68 writes 1, selecting DL instance | EP24 +0x6c writes 1 |

The first comes from ipa_dp.c:4917–4937, ipa_utils.c IPA_5_1 / Q6_WAN_CONS and ipahal_reg.c:664–681; bit fields are 1 | (21 << 1) | (1 << 9). It handles uplink abnormal packets, opposite direction from host handling of downlink QMAP command. The second is consumer configuration at ipa_utils.c:8765–8776 and register inheritance at ipahal_reg.c:4525–4527, 4710–4717. Resource group and TX instance are independent fields; group 0 can still select DL instance 1.

This board should separately check actual values at IPA config base-relative offsets 0x1140 and 0x1be8. The second may already have a firmware initial value. There is no evidence these differences determine measured speed. If adding consumer writeback verification, update the register-count cases in scripts/test_marble_wan.py at the same time.

### Aggregation and offload

1. Negotiation. Both commcenter/XiguaBasebandDataProfile.h files define 1 packet / 2048 bytes each direction before coachz_bb_data.h, MTU 1500. The generic header default of 32 packets / 32768 bytes did not take effect. WDA SET 0x15, 0x16 and 0x1b, 0x1c send downlink and uplink limits respectively. [Readback check](../package/QcomModemDataPort.h) and [mwReady](../package/MarbleWan.h) also require single packet, as does fuxi ipa/QcomIpaWan.h.
2. Hardware. Both AGGR registers in the [endpoint table](../package/MarbleWanRegisters.h) write 0, and uplink DEAGGR also writes 0. They correspond to ipahal/ipahal_reg.c 0x1024 and 0x1034, stride 0x80. Android ipa_dp.c:5000 and rmnet_ipa.c:1974, 2333 configure bytes, packets, time and deaggregation by pipe and user-space parameters. The current receive loop can walk multiple normal QMAP frames; multi-packet transmission is not actually enabled.
3. Format. The parser currently rejects 0x40 extension headers; TX uses normal QMAP. Android checksum metadata, coalesced packet reconstruction, ULSO, SG transmit and rmnet_map_tx_aggregate are not connected. Vendor has SG, ULSO and related workaround switches; this does not imply offload is enabled on every connection.
4. Flow control. Both baseband_input paths set ENOTSUP on a successfully parsed command frame and then stop WAN publication. Android rmnet_map_command.c has per-mux pause, resume and acknowledgement logic. First confirm which channel carries control frames; they cannot simply be dropped or ACKed synthetically. Current logs give no evidence linking signal loss to this.

### RX/TX queues

| Item | marble and fuxi | Android reference |
|---|---|---|
| RX pool | 16 slots, 65536 bytes each, submit length 65535, trailing guard byte | ipa_i.h:81 default 224; ipa.c:9940 reads override; vendor tree does not specify wan-rx-ring-size |
| In-flight TX | 8 slots of 2048 bytes shared by muxes | rmnet_ipa.c defaults normal high-water 256, low-water 128, control high-water 288. These are software flow-control thresholds, not hardware ring depth |
| RX handling | Read completion pointer once per round, allocate mbuf and copy per frame, hand to ifnet_input, refill slots after the round | rmnet-ipa node enables ipa-napi-enable, IPA node enables wan-use-skb-page. ipa_dp.c:5000–5036 has page recycling and async refill; rmnet_ipa.c:6734 has budgeted polling |
| TX handling | MarblePdp.cpp dequeues multiple packets, copies into staging then encapsulates into DMA slots. One TRE per packet, one doorbell per batch | Pause/resume queues by in-flight amount; conditional aggregation and segmentation offload |

Each 4 KiB ring has 256 entries with one reserved to distinguish full from empty. Actual buffers handed to hardware are bounded by MwRxCount and MwTxCount. On first submission marble cleans the whole RX slot; on reuse it performs cache maintenance by completion length and guard byte. fuxi mwPostRx cleans the whole slot every time.

Assuming 1500 bytes per packet and one completion per packet, 140 Mbps is about 11,700 packets/s, so 16 slots cover about 1.37 ms of continuous arrival. Small packets and bursts shorten that window. This estimate only shows why refill latency is worth measuring. Current mwDrain reads a snapshot and delivers synchronously; MPSS also handles control messages serially. Record per-round completion count, refill interval, minimum free slots, TX full time and mbuf failures before judging exhaustion.

Before enlarging RX, handle the MwArena 2 MiB limit, mappings and guard bytes. Before enlarging TX, limit each capacity passed to bb_pdp_drain to XiguaBasebandTxBatch: pending, packets and staging each have only 8 elements. Changing counts alone introduces out-of-bounds risk.

### Bandwidth votes

[MarbleModem.cpp](../package/MarbleModem.cpp) requests CX and MSS during startup and releases the MSS tier after handoff. IP0 writes 0x60000001 to enable the IPA core clock. No three-path ICC requests with IPA as client were found, nor fuxi's MSS startup DDR request. CPU adjusts memory tiers by load, touch, GPU and temperature; GMU has its own bandwidth table. Neither includes WAN demand in an independent floor.

fuxi transport/QcomSdx70Mpss.cpp:624–739 requests MSS DDR between startup and handoff, plus 0/1300000 and 0/76800 for IPA DDR and configuration path. When the framework is unavailable it also votes CN0, MC0 and IP0 directly. Its SVS2 device-tree IPA-to-LLCC value is zero. marble's value is nonzero and the configuration path endpoint also changed from 530 to 528.

Vendor marble uses average / peak per cell and keeps kB/s values passed to icc_set_bw from the device tree. Nodes decode per [Waipio bindings](https://github.com/LineageOS/android_kernel_xiaomi_sm8450/blob/lineage-24.0/include/dt-bindings/interconnect/qcom,waipio.h).

| Tier | IPA → LLCC (44→565) | LLCC → EBI1 (3→512) | APSS → IPA CFG (2→528) |
|---|---:|---:|---:|
| No request | 0/0 | 0/0 | 0/0 |
| SVS2 | 590000/0 | 590000/1900000 | 0/76800 |
| SVS | 1200000/0 | 1200000/2800000 | 0/150000 |
| Nominal | 2400000/0 | 2400000/5500000 | 0/400000 |
| Turbo | 3600000/0 | 3600000/5500000 | 0/400000 |

- Tracking links and BCM members in waipio.c, IPA goes through A2NOC, SNOC SF and LLCC, involving SN3, SN0 and SH0. EBI1 involves MC0 and ACV. The configuration path goes through GEM_NOC_CNOC, involving SH1 and CN0. Some BCMs only use enable_mask; table values cannot be written directly to RPMh.
- qxm_ipa_qos also configures A2NOC offset 0x10000, priority 2, urgent forwarding enabled. No equivalent port initialization was found locally. Readback is needed to know whether boot firmware already set it. GSI channel prefetch configuration does not cover this.
- ipa_pm.c:368–388 calculates throughput and selects tiers by active clients; ipa.c:6926–6984 couples clocks and paths. Device-tree thresholds are 2000, 4000 and 8000; web speed-test values cannot be used directly to select tiers.

### Verification order

1. At the same location, with the same test endpoint and fixed concurrency, record uplink and downlink, idle and loaded latency, `pdp_ip0` bytes, retransmits, RF and temperature separately. Align queue counters and bandwidth readback to the same time window.
2. First verify A2NOC QoS and active BCMs, merge IPA and other client requests according to this board's topology, and verify idle vote withdrawal and temperature rise. Test RX batched delivery, early refill and TX watermarks separately while keeping existing fallback mechanisms.
3. While Android is online with the same SIM, capture WDA SET/GET, rmnet parameters, endpoint AGGR, active pipes and ICC summary, then integrate dual-side aggregation. Verify mixed IPv4/IPv6, IMS isolation, abnormal lengths, flow control, reconnect after disconnect and standby recovery. Verify offload and dedicated pipes separately.
