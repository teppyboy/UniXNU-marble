# marble 蜂窝数据路径与验证

## 实机和构建状态

- 第三版实机读回 EP2 STATUS 0x22b、EP23 TX 实例 1、AGGR 0x8050d1、DEAGGR 0x1a。上下行在 AP 侧聚合与拆包，MPSS WDA 回读依然为下行 1/63、上行 1/2048。发送 32 槽、接收 112 槽。PDP 将同接口的报文链一次交给 ifnet_input。带宽请求按 250 ms 窗口统计，空闲约 2 秒撤回，已观察到 0 和 SVS2 之间切换。
- 实机初次协商 QMAPv5 时，SET 和 GET 一致返回下行 8/63、上行 8/4096。旧的长度判断会拒绝 63，随后重新请求单包。现在只在双方确认 QMAPv5 时对多包接受该值。IPA 的软上限与 DMA 槽长独立检查。实机已在 DAP 9 下完成 55,381 包接收，解析与硬件错误均为零。
- 开发版按原厂 Waipio 配置请求下行 63 包 / 64,844 字节，上行 32 包 / 16,384 字节。EP23 使用 48 个 64 KiB 槽，末字节作边界检查，聚合软上限 62 KiB、63 包或 500 微秒。EP2 使用 32 个 16 KiB 槽。普通数据事件环采用原厂计时值 16、计数值 20。PDP 通过 DLIL v2 把整链交给 IP 层。工作线程每轮最多发 4 批，每批最多 32 个 IP 包，独立处理控制事件。
- MAPv5 的四字节校验扩展头不计入 QMAP 长度。仅在硬件标记有效且直接承载未分片 TCP/UDP 时传递传输层校验结果。IPv4 头、可选头、扩展头和出站校验交由协议栈处理。首轮 4,466 包均命中硬件校验路径。未启用 RSC 和 ULSO。
- 流量达到 250 ms 内 512 KiB 或一秒统计窗口内接收 128 KiB 时，可通过独立 NAS 端口读取 0x31 的扩展信道和带宽列表，间隔至少 10 秒。只记录 RAT、频段、信道和原始带宽编码，列表项数不能直接解释为聚合载波数。
- 安卓实机为 SM7475 / UKEE，NR SA、默认 rmnet_data2、MTU 1400。负载时观察到信道 633984 和载波聚合标志变化，物理信道上报未给出有效带宽与频段。rmnet_ipa0 暴露两个 RX 队列和一个 TX 队列。rmnet_data0 暴露一个 RX 和 32 个 TX 队列。原厂 netmgr_config.xml 的 waipio 和 waipio_vt 都声明协议 9、下行 63/64844、上行 32/16384，普通入口 500 微秒、INT_MODT 16 / MODC 20，开启校验和与 ULSO。系统属性又列出协议 5、下行 10/4096。不能用配置文件代替实际 WDA 回读。
- 同卡同域名四路各 6 MB 的阿里云短测，安卓两次约 61 Mbps，第三版约 20 和 48 Mbps。安卓用 curl，第三版用 Network.framework。客户端、计时和无线环境不同。第三版从安卓返回后的这轮，15 次 FQ_CODEL 采样均为空，接口零丢包。此结果只覆盖该短测。
- 仅手动执行 `/usr/libexec/marble-cellular --download-parallel` 时才发起五路 HTTPS 范围请求，最多约 120 MB 正文，12 秒上限。绑定蜂窝接口，统计整体、2 秒预热后的持续速度和约 1 秒窗口的峰值。只接受 HTTP 206，丢弃正文。与 speedtest.im 的节点池和开销修正不同。短于有效窗口会报告 window=short。用 `netstat -ibn` 和 `netstat -I pdp_ip0 -q` 核对流量及排队状况。

### 实机验证记录

- DAP 9 实机读回 WDA 下行 63/63、上行 32/16384。EP23 AGGR 读回 0xfe57d1。接收槽最大观测长度 64,895 字节。基带 WDS 统计和 pdp_ip0 在一次下载完成时均为 56,332 包、78,363,732 字节。WDS 错误与溢出字段上报 0xffffffff，按无有效计数处理。
- 同一启动中，NAS 0x31 曾报告 n8 信道 190350、10 MHz，也曾报告 n78 信道 633984、100 MHz。QMI IPA 0x44 以 kbit/s 表示调制解调器的峰值提示。不能当作实测下载速率。切回 n78 后，USB 只读采样的 pdp_ip0 接收增量最高约 514 Mbps（1 秒窗口）和 481 Mbps（10 秒窗口），包含 IP 头和所有进程流量。
- IPA 5.1 的 IP0 核心时钟与 DDR、LLCC、配置总线分开投票。按 ipa_utils.c 的 IPA_V5_0_CLK_RATE 表和 clk-rpmh.c 读取的 CMD DB 单位换算，活动档位为 120、240、500、600 MHz，空闲保留启动使能。实机 CMD DB 的 IP0 单位为 40 kHz，已记录到活动投票 3000、6000 和空闲投票 1。中断重开后复查两条完成环，避免睡到下一次超时。
- A2NOC 使用本板原厂设备树 aggre2_noc 的基址 0x01700000、[waipio.c](https://github.com/LineageOS/android_kernel_xiaomi_sm8450/blob/lineage-24.0/drivers/interconnect/qcom/waipio.c) 的 qxm_ipa 偏移 0x10000 和 [qnoc-qos.c](https://github.com/LineageOS/android_kernel_xiaomi_sm8450/blob/lineage-24.0/drivers/interconnect/qcom/qnoc-qos.c) 的 MAINCTL_LO 偏移 8。第 45 版启动时 MAINCTL_LO 从 0x08 更新为 0x28，读回 0x28。固件已经开启 urgent forwarding，本次补上优先级 2。
- 频率和带宽应分开核对。IPA QMI 0x20 通过 0x14 注册 0x44 峰值通知，0x10 为上行、0x11 为下行。原厂嵌入与共享网络客户端都属于 IPA_PM_GROUP_MODEM。主机按二者之和与本地吞吐分别计算档位，活动期间取较高值，空闲不保留峰值投票。第 46 版在同一轮调制解调器事件处理中应用升档请求，唤醒负责 RPMh 的 CPU 调频线程。降档沿用 250 ms 采样，2 秒无流量撤票。
- n1 信道 428910、20 MHz 下曾观察到四路合计约 10 Mbps，期间高水位 RX 1/48、TX 1/32。短下载不能替代浏览器的 speedtest.im 结果。只有接入方式、载波、负载和测速端一致的窗口才适合对照。

- 第 45 版先在 n1 测得 6 MB 单路下载约 10.7 Mbps，随后在 n78 信道 633984、100 MHz 记录到近 1 秒的 IPA 接收峰值约 486 Mbps。后者包含 QMAP 开销，接收完成环峰值 37/48，发送在途峰值 3/32，解析错误为 0。两次使用的流量源不同。

### 接收批处理与计时

MarblePdp.cpp 在同一接口连续收到 4 包后，用 mbuf_allocpacket_list 按 4、8、16 个 2 KiB 缓冲区分批申请。满 32 包共调用 7 次分配接口。每个包从备用链摘下后再加入交付链。接口切换、交付满批、完成环处理结束和错误返回时释放备用链。批量申请失败时逐包申请，最终失败计入接口错误。

MarbleWAN load 中 highRX 是读取完成环指针时尚未处理的事件数，highTX 是在途发送槽数。irqWaitUs 为 GSI 中断到工作线程开始处理接收环的最大间隔，包含控制消息和发送完成处理。drainUs 为一次接收环处理的最长耗时，包含内存分配、拷贝和交付。两项分别取窗口最大值，可能来自不同批次，不能相加当成单包延迟。

### 5G 注册成功但没有数据连接

实机曾在 WDS Start Network Interface 收到错误 14，call end 1016，verbose 6/31，驱动记录 QmMalformed、uncertain 和 closed，未发布 pdp_ip0。5G 注册继续有效，Safari 报蜂窝数据无法激活。原先的重试分支只识别 CM RAT change。

对 6/31 的明确拒绝，先用原 WDS 客户端和新事务号查询连接状态。只有收到匹配且成功的 disconnected 才重走绑定、订阅、配置和连接检查，最多两次退避重试。保留已连接、超时、客户端变化和其他拒绝的原处理。单测使用构造的失败回包（含占位 handle）覆盖四种状态，以及旧事务、超时、已有句柄、认证失败和次数上限。现场只采到解码结果，没有保存原始 QMI 报文。

## 改动前的基线

下文记录改动前的差异和当时的验证计划。用户在关闭 Wi-Fi 时用 speedtest.im 测得约 140 Mbps。此前一次独立的开发版启动日志记录了 `MarbleWAN irq=5635 empty=0 attach=0 rx=14836 tx=3687 bad=0 err=0`。它证明 GSI 中断和双向完成路径工作过。测速期间没有同步采样，不能据此断定吞吐上限、丢包率或瓶颈。信号和运营商名称由 NAS / CommCenter 更新，需另看同一时刻的注册状态。

### 对照范围

- marble 用本地原厂 `firmware/marble_live.dts` 的 11424–11494、11952–12026 行，以及当前构建的 `MarbleModem.d`、`coachz_baseband.d`。实际编译的是本地 WAN 驱动和导出的 SDX70 CommCenter / PDP 代码。导出规则见 [marble_xigua.py](../scripts/marble_xigua.py)。
- [fuxi a2ae5f2](https://github.com/UniXNU/UniXNU-fuxi/tree/a2ae5f28de703db93ce8814cf8e02590a8b55b02) 的驱动指针为 [QcomSdx70Baseband e177c44](https://github.com/UniXNU/QcomSdx70Baseband/tree/e177c44b1c79b9c2d82dd8776ed8acca91cc8973)。下文引用该版本的 ipa、transport 和 commcenter 目录。
- Android 参考 [dataipa](https://github.com/LineageOS/android_kernel_xiaomi_sm8450-modules/tree/693f77559445e116475437689350e4c90669643a/qcom/opensource/dataipa/drivers/platform/msm/ipa/ipa_v3)、[datarmnet](https://github.com/LineageOS/android_kernel_xiaomi_sm8450-modules/tree/693f77559445e116475437689350e4c90669643a/qcom/opensource/datarmnet/core) 和 [Waipio ICC](https://github.com/LineageOS/android_kernel_xiaomi_sm8450/blob/lineage-24.0/drivers/interconnect/qcom/waipio.c)。设备树能确认板级开关，公开代码能确认实现和默认值。尚未在 HyperOS 联网时读取用户态下发的参数、实际投票和端点寄存器。

### IPA 5.1 和 GSI

[MarbleGsi.h](../package/MarbleGsi.h) 的 WAN 上行 EP2 / CH11、下行 EP23 / CH1 都符合 ipa_utils.c 的 IPA_5_1 非 APQ 表，两个通道均使用 smart prefetch，阈值 3。fuxi 的 IPA 5.5 使用下行 EP24。marble 的 [DPM 端点覆盖](../package/MarbleDataPort.h) 要保留。EP2 和 EP23 同属厂商表的 IPA_v5_0_GROUP_UL，不能根据收发方向猜资源组。

[MarbleWan.inc](../package/MarbleWan.inc) 在发布前检查 DMA 所有权、WDA 回读、过滤规则代次和通知，逐项写入并回读端点。已配置 Qtime 和接收端 HOLB 超时。收发共用 GIC 464，事件环 2、3。中断屏蔽后唤醒 MPSS 工作线程，先回收 TX，再处理 RX、补充缓冲、恢复中断。正常模式有 50 ms 兜底等待，中断不可用时按 TX 是否在途改用 1 或 5 ms 轮询。

原厂另有 EP22 / CH4 合并接收管道，低延迟管道 EP4、10、32、33。marble 当前四对环为命令、LAN 和普通 WAN 收发，未建立这些额外管道。原厂设备树声明 rmnet 控制、低延迟、uC HOLB 监测和 GPI 事件读指针写回 DDR。当前 WAN 和 fuxi 均从事件上下文 +0x10 读 MMIO。端点 HOLB 定时器与 uC 持续监测是两项功能。

### 两处可精确定位的端点差异

| 字段 | marble 当前写入 | Android 5.1 参考配置 | fuxi 5.5 |
|---|---|---|---|
| EP2 的 ENDP_STATUS | +0x40 写 0 | +0x40 写 0x22b，异常包发给 Q6 EP21，普通包抑制状态头 | 0x22d，目标为 Q6 EP22 |
| WAN 消费端的 TX 实例 | EP23 未显式写入 | EP23 +0x68 写 1，选择 DL 实例 | EP24 +0x6c 写 1 |

第一项由 ipa_dp.c:4917–4937、ipa_utils.c 的 IPA_5_1 / Q6_WAN_CONS 和 ipahal_reg.c:664–681 得出，位域为 1 | (21 << 1) | (1 << 9)。这里处理上行异常包，与主机收到下行 QMAP command 时的处理方向不同。第二项见 ipa_utils.c:8765–8776 的消费端配置和 ipahal_reg.c:4525–4527、4710–4717 的寄存器继承。资源组和 TX 实例是两个独立字段，组 0 仍可选 DL 实例 1。

本板应分别核对 IPA 配置基址相对偏移 0x1140、0x1be8 的实际值。第二项可能已有固件初值。尚无证据表明这些差异决定了实测速度。若增加消费端写回校验，需同步更新 scripts/test_marble_wan.py 的寄存器计数用例。

### 聚合和卸载

1. 协商。两边的 commcenter/XiguaBasebandDataProfile.h 都在 coachz_bb_data.h 之前定义了上下行各 1 包、2048 字节，MTU 1500。通用头的 32 包 / 32768 字节默认值没有生效。WDA SET 的 0x15、0x16 和 0x1b、0x1c 分别发送下行和上行限制。[回读检查](../package/QcomModemDataPort.h) 与 [mwReady](../package/MarbleWan.h) 也要求单包，fuxi 的 ipa/QcomIpaWan.h 同样如此。
2. 硬件。[端点表](../package/MarbleWanRegisters.h) 的两个 AGGR 寄存器均写 0，上行 DEAGGR 也写 0。对应 ipahal/ipahal_reg.c 的 0x1024 和 0x1034，步长 0x80。Android 的 ipa_dp.c:5000 和 rmnet_ipa.c:1974、2333 按管道及用户态参数配置字节、包数、时间和解聚合。当前接收循环能遍历多个普通 QMAP 帧，实际未启用多包传输。
3. 格式。当前解析器拒绝 0x40 扩展头，发送使用普通 QMAP。没有接通 Android 的校验和元数据、合并报文还原、ULSO、SG 发送及 rmnet_map_tx_aggregate。原厂有 SG、ULSO 和对应 workaround 开关，不能由此推定每条连接都启用卸载。
4. 流控。两边的 baseband_input 遇到解析成功的 command 帧都会设置 ENOTSUP，随后停止 WAN 发布。Android 的 rmnet_map_command.c 有按 mux 暂停、恢复和应答逻辑。需先确认控制帧实际走哪条通道，不能直接丢弃或伪造 ACK。现有日志没有证据将掉信号归因于此。

### 收发队列

| 项目 | marble 和 fuxi | Android 参考实现 |
|---|---|---|
| 接收池 | 16 个槽，每槽 65536 字节，提交长度 65535，尾字节保护 | ipa_i.h:81 默认 224，ipa.c:9940 读取覆盖项，原厂树未指定 wan-rx-ring-size |
| 发送在途 | 8 个 2048 字节槽，多个 mux 共享 | rmnet_ipa.c 默认普通高水位 256、低水位 128、控制高水位 288。这是软件流控阈值，不能当作硬件环深度 |
| RX 处理 | 每轮读取一次完成指针，逐帧申请 mbuf、复制、交给 ifnet_input，整轮结束后补槽 | rmnet-ipa 节点启用 ipa-napi-enable，IPA 节点启用 wan-use-skb-page。ipa_dp.c:5000–5036 有按页回收和异步补充，rmnet_ipa.c:6734 有预算轮询 |
| TX 处理 | MarblePdp.cpp 多包出队，先复制到暂存区，再封装至 DMA 槽。一包一条 TRE，一批敲一次门铃 | 按在途量停启队列，支持条件式聚合和分段卸载 |

每个 4 KiB 环有 256 项，保留一项区分满空。实际能同时交给硬件的缓冲由 MwRxCount 和 MwTxCount 决定。marble 首次提交清理整个 RX 槽，复用时按完成长度及保护字节做缓存维护。fuxi 的 mwPostRx 每次清理整个槽。

若按每包 1500 字节、每次完成一包计算，140 Mbps 对应约 1.17 万包/秒，16 个槽可覆盖约 1.37 ms 连续到达。小包和突发会缩短窗口。这个估算仅说明为什么值得量补槽延迟。当前 mwDrain 读取快照后同步交付，MPSS 还串行处理控制消息。应记录每轮完成数、补槽间隔、最少剩余槽、TX 满载时间和 mbuf 失败数，再判断是否耗尽。

扩大 RX 前须处理 MwArena 的 2 MiB 上限、映射和保护字节。扩大 TX 前须把每次传给 bb_pdp_drain 的容量限制在 XiguaBasebandTxBatch 以内，pending、packets、暂存区都只有 8 个元素。只改计数会引入越界风险。

### 带宽投票

[MarbleModem.cpp](../package/MarbleModem.cpp) 在启动阶段请求 CX、MSS，交接后释放 MSS 档位。IP0 写 0x60000001 用来使能 IPA 核心时钟。当前没有发现以 IPA 为客户端的三路 ICC 请求，也没有 fuxi 的 MSS 启动 DDR 请求。CPU 按负载、触摸、GPU 和温度调整内存档位，GMU 另有带宽表，均未将 WAN 需求计入独立下限。

fuxi 的 transport/QcomSdx70Mpss.cpp:624–739 在启动至交接间请求 MSS DDR，另为 IPA DDR 和配置路径请求 0/1300000 和 0/76800。框架不可用时另有 CN0、MC0、IP0 直接投票。其设备树 SVS2 的 IPA 到 LLCC 为零。marble 对应值非零，配置路径终点也从 530 变成 528。

原厂 marble 每格为平均值 / 峰值，保留设备树交给 icc_set_bw 的 kB/s 数值。节点按 [Waipio 绑定](https://github.com/LineageOS/android_kernel_xiaomi_sm8450/blob/lineage-24.0/include/dt-bindings/interconnect/qcom,waipio.h) 解码。

| 档位 | IPA → LLCC (44→565) | LLCC → EBI1 (3→512) | APSS → IPA CFG (2→528) |
|---|---:|---:|---:|
| 无请求 | 0/0 | 0/0 | 0/0 |
| SVS2 | 590000/0 | 590000/1900000 | 0/76800 |
| SVS | 1200000/0 | 1200000/2800000 | 0/150000 |
| Nominal | 2400000/0 | 2400000/5500000 | 0/400000 |
| Turbo | 3600000/0 | 3600000/5500000 | 0/400000 |

- 由 waipio.c 的 links 和 BCM 成员表追踪，IPA 经过 A2NOC、SNOC SF、LLCC，涉及 SN3、SN0、SH0。EBI1 涉及 MC0、ACV。配置路径经过 GEM_NOC_CNOC，涉及 SH1、CN0。部分 BCM 只用 enable_mask，表中数值不能直接写进 RPMh。
- qxm_ipa_qos 还配置 A2NOC 偏移 0x10000、优先级 2、urgent forwarding 开启。本地未找到等效端口初始化。启动固件是否已经设置需回读。GSI 的通道预取配置不覆盖此项。
- ipa_pm.c:368–388 按活跃客户端计算吞吐并选档，ipa.c:6926–6984 联动时钟和各路径。设备树阈值为 2000、4000、8000，不能直接用网页测速值选档。

### 验证顺序

1. 同一地点、同一测速节点、固定并发，分开记录上下行、空载和负载延迟、pdp_ip0 字节、重传、射频与温度。将队列计数和带宽回读对齐到同一时间窗。
2. 先核验 A2NOC QoS 和活动 BCM，按本板拓扑合并 IPA 与其他客户端请求，验证空闲撤票和温升。单独测试 RX 分批交付、提前补槽及 TX 水位，保留原先的回退机制。
3. 在 Android 同卡联网时采 WDA SET/GET、rmnet 参数、端点 AGGR、活动管道和 ICC 汇总，再联调双端聚合。验证混合 IPv4/IPv6、IMS 隔离、异常长度、流控、断线重拨和待机恢复。卸载和专用管道分开验证。
