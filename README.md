# marble 开发指南

设备为 Redmi Note 12 Turbo 或 POCO F5，平台 SM7475，GPU Adreno 725。设备仓与 [NativeMetal](https://github.com/FoXLinne/NativeMetal) 使用 `os27` 分支。`board.toml` 默认使用 RootStage 常驻 USB（`rootstage-runtime-usb=3`、`cpus=7`），固件占用亲和编号 `0x100` 的核心，XNU 使用七核。改为 `rootstage-runtime-usb=1` 与 `cpus=8` 后由 XNU 接管 Apple USB，使用八核。

设备上游为 [UniXNU-fuxi](https://github.com/UniXNU/UniXNU-fuxi)。对照 Xiaomi 13 的 iOS 驱动时使用 `upstream/main`，本地源码位于 `work/upstream/UniXNU-fuxi`。Adreno 740 的图形与显示实现可供对照，marble 使用 SM7475 的硬件配置。上游版本记录见 [upstream_revisions.json](upstream_revisions.json)。

在设备仓配置 Git 远程时执行以下命令。

```sh
git remote add upstream https://github.com/UniXNU/UniXNU-fuxi.git
git fetch --no-tags upstream
```

## 构建

在工作区根目录执行以下命令。

```sh
./marble build
./marble
```

| 路径 | 用途 |
| --- | --- |
| `work/UniXNU-marble` | 设备代码、板级配置、固件及补丁 |
| `work/upstream/NativeMetal` | Metal、AIR、IR3、PM4 与 XNU 提交代码 |
| `outputs/UniXNU_marble/inputs` | 本机内核 SDK、系统卷、固件、设备身份和运行资源 |
| `outputs/UniXNU_marble/build` | 编译中间文件、着色器缓存、打包目录 |
| `outputs/UniXNU_marble/development/marble.img` | Fastboot 启动与刷写镜像 |
| `outputs/UniXNU_marble/development/kernel.macho` | 同版内核，供符号解析与故障定位 |
| `outputs/UniXNU_marble/development/image.json` | 镜像、启动参数、系统卷和硬件信息 |

### Linux 独立编译检查

在设备仓运行 `bash scripts/build_xnu_objects.sh /tmp/marble-objects`，输出目录必须不存在。需要 UniXNU Linux 工具链（默认 `/opt/unixnu-linux`）、同级 `UniXNU` 源码仓，以及 `../upstream` 中的 Apple 开源 Git 仓（可用绝对路径 `MARBLE_REFER` 指定）。

仓名为 `xnu-12377.121.6`、`xnu-8796.101.5`、`AvailabilityVersions`、`libdispatch`、`libplatform`。前两个需要包含脚本中固定的提交，不要求同名标签，后三个使用 UniXNU 固定版本的 `feeds.toml` 中对应的提交。缺少蓝牙或视频依赖时会下载并校验锁定的 Linux 源码。

该命令从源码安装 XNU 头文件，检查 16 KiB 页配置，编译并检查 23 个独立的 arm64e 对象。它不生成内核归档、运行资源或可启动镜像，也不会填充正式 SDK。

### Apple 参考文件

运行 `python3 scripts/prepare_apple_inputs.py` 从 Apple 下载并校验 24B119 内核参考集合与 24C101 设备树、静态信任缓存。该命令不会下载系统卷或生成设备身份。已存在的输入必须与配置中的 SHA-256 一致。

### 本机输入

常规构建在准备板级源码时也会检查 QcomIris 的 Linux 依赖。缓存缺失或校验不符时需要联网下载，下载内容按 `shared/sources/QcomIris/tools/source-lock.json` 校验。

构建主机使用 macOS、Xcode 与 iPhoneOS SDK、Python 3.11 或以上、Homebrew LLVM、LLD、dtc、mtools、Rust 1.98.0 和 rust-src。USB 工具使用工作区 `tools/marble-build/venv`、libusb 与 Android Platform Tools。固件构建由 `scripts/prepare_firmware.py` 把 `clang`、`lld-link`、`llvm-lib`、`llvm-objcopy` 与 `llvm-rc` 链接到工作区 `tools/marble-build/bin`，并用 `make` 编译 Mu_Basecore 的 BaseTools。`scripts/build_firmware.py` 用同一套工具编译 `MarblePkg/MarbleBoot.dsc` 的引导程序与 `marblePkg/marble.dsc` 的 `SILICIUM_UEFI.fd`，打包时直接使用这些产物。构建依赖设备配套输入，克隆两个代码仓后需配置下列本机资源。

| inputs 下的路径 | 内容 |
| --- | --- |
| `sdk/` | XNU 源码与发布构建树、导出表、内核集合、板级编译记录、传感器注册表 |
| `kernel/` | XNU 的 `core.a` 与可选的板级初始静态库（缺失时由编译记录生成 `libMarbleBoot.a`） |
| `system/ipsw/` | 系统磁盘、设备树与系统信任缓存 |
| `system/os`、`system/cryptex` | 指向挂载卷根目录的链接 |
| `system/libraries.json`、`system/dyld-pins.json` | 系统 Metal 库索引与动态链接缓存数据 |
| `runtime/` | 配套的 `runtime.gpuaddon`、`owner.trustcache`、`report.json` |
| `mesa-source`、`mesa-build`、`mesa-host` | Mesa 源码、设备编译库与主机编译库 |
| `firmware/` | `adsp2.mbn` 和 `slpi2.mbn` |
| `board.json`、`identity.adt` | 安装数据与本机身份 |

系统清单的 `OS.sealed` 记录本机封存的 OS 卷、元数据、根哈希、快照名与测量出的零区段；打包器先校验未封存的 Apple 输入，再按哈希绑定封存镜像与元数据、检查根哈希，并把根哈希与快照名写入设备树的 `/chosen` 属性。

CommCenter 桥接、QRTR 流控与发送队列使用 fuxi 集成分支的 [QcomSdx70Baseband](https://github.com/UniXNU/QcomSdx70Baseband/tree/e177c44b1c79b9c2d82dd8776ed8acca91cc8973)。构建从 `work/upstream/QcomSdx70Baseband`（可用 `MARBLE_SDX70` 指定）导出固定提交，无需切换工作分支。首次配置在工作区根目录执行以下命令。

```sh
git clone https://github.com/UniXNU/QcomSdx70Baseband.git work/upstream/QcomSdx70Baseband
git -C work/upstream/QcomSdx70Baseband fetch origin e177c44b1c79b9c2d82dd8776ed8acca91cc8973
```

marble 使用 Mav23 固件和 SM7475 的 WAN 管道 23。板级 IPA、音频和 IMS 仍使用 `work/upstream/QcomBaseband-marble` 与 `work/upstream/unixnu-xigua`，可用 `MARBLE_QCOM_BASEBAND` 与 `MARBLE_XIGUA` 指向其他路径。语音校准来自 `cache/marble-voice-local/packs`（可用 `MARBLE_VOICE_DIR` 指定，同级 `vendor_acdb/` 存放 `Forte_acdb_cal.acdb`），界面设备树来自 `cache/device-identity/d37`。设备专属输入、签名材料与调试日志存放在本机。

## 蜂窝数据与信号诊断

[IPA、数据聚合、带宽投票和收发队列对照](docs/ipa-wan.md)列出了原厂设备树、Android 参考驱动和 fuxi 的差异。

SM7475 使用 IPA 5.1。原厂设备树的 GSI 中断为 SPI 432，GIC ID 为 464。收发事件环 2、3 共用该中断。启动初期的内核日志 `MarbleWAN` 记录中断、空中断、收发完成、无效帧和错误计数。中断挂接失败或反复空触发时，驱动改用轮询。

设备上运行 `/usr/libexec/marble-cellular --radio` 可查看 CoreTelephony 当前制式。关闭 Wi-Fi 后可手动运行同一程序的 `--download-test-cn` 或 `--download-test`，分别向阿里云 Ubuntu 镜像请求 6 MB 范围或向 Cloudflare 请求 6 MB 测试数据。测试会使用蜂窝流量，耗时包含建连。用 `/usr/sbin/netstat -ibn` 核对 `pdp_ip0` 和 `en0` 字节增量。后台服务不会自动测速。

排查零格时，对照 CommCenter 的 `reg.qmi`、`sig` 和 `reg.mdl`。只有当前卡的 IMS 语音可用且对应制式支持 VoPS，才在交给 CommCenter 的副本中适配语音域。切换制式后从当前 PLMN 重新查询运营商名。主机运行 `python3 -m unittest discover -s scripts -p 'test_marble_nas.py'` 和 `python3 -m unittest discover -s scripts -p 'test_marble_wan.py'` 可验证这些路径。

## 通过局域网连接 SSH

构建时，`inputs/ssh` 下的 `id_ed25519.pub`、`dropbear.tar.bz2` 和 `dash.tar.gz` 用于安装 SSH 服务。未提供公钥时跳过安装。私钥留在主机上。

主机和设备在同一局域网时，在工作区根目录执行以下命令。将 `<设备 IP>` 换成设备当前的 Wi-Fi 地址。首次连接时核对主机密钥。

```sh
ssh -i outputs/UniXNU_marble/inputs/ssh/id_ed25519 -p 2222 root@"<设备 IP>"
```

SSH 直连无需 USB 转发。查看系统日志可用 `./marble debug`。开发工具在请求进入引导加载器前会检查 RootStage2 握手。

## 熄屏传感器与功耗

熄屏后保留接近传感器，停用陀螺仪和环境光。SLPI 接受 `pickup` 订阅后才停用加速度计。若传感器缺失或订阅失败，继续用 250 ms 批量加速度数据判断抬起。亮屏后恢复旋转与光感。构建后可在设备仓运行 `python3 scripts/tests/check_marble_sensors.py`。

用 `ioreg -r -c MarbleBattery -l -w0` 比较同一启动会话的两次快照。下列字段均按小端序读取。

- `MarblePickup` 的 8 个 32 位值依次表示发现、订阅确认、暂停加速度、事件数、抬起数、错误数、状态变更数和亮屏状态。
- `MarbleCpuIdle` 的 34 个 64 位值依次为物理计时器、亮屏状态、8 核累计空闲时间、8 核最近一次忙碌千分比、8 核定时器中断和 8 核核间中断。前两组核心数据按物理编号排列，后两组按逻辑编号排列。空闲时间包含采样时仍在进行的空闲区间。
- 仅在 `MarblePowerValid` 有效时，用 USB 输入功率减去电池净充入功率，估算含转换损耗的整机消耗。记录电量、温度和屏幕状态，避开启动和交互窗口。

## 启动与刷写

> marble 没有 Apple SEP。Data 卷按设计保持未加密，启动镜像通过设备树 `/filesystems/DoNotUseSEP` 让原版 APFS 挂载它；这不提供内容保护或锁屏加密。已有 Data 卷请原样保留，升级或恢复时不要重新分区、重建或覆盖 Data。

每次采集启动日志时，请为本次启动指定全新的输出目录，保留旧目录。只对照同一次启动的内核日志和 panic 记录。

`./marble bootloader` 通过 RootStage2 协议发送 `reboot-bootloader`，识别匹配的引导加载器 Fastboot 后输出序列号。设备处于引导加载器 Fastboot 时可执行 `./marble boot` 临时启动。

八核 Apple USB 模式下，只连接已配对的目标手机，安装 libimobiledevice 后运行 `./marble bootloader --from-apple`。工具核对设备身份与内核会话，发送一次重启请求，在同一 USB 端口等待 RootStage2 返回固件，检查返回计数后再进入引导加载器。运行 `./marble boot --from-apple` 可接着临时启动当前开发版镜像。若系统或配对服务失去响应，这条路径无法触发重启。

持久启动使用 B 槽。以下命令覆盖 `boot_b` 并激活 B 槽，要求设备已安装配套系统卷与 Data 卷。请在工作区根目录执行，使用引导加载器显示的硬件序列号。

```sh
./marble bootloader
serial=$(fastboot devices | awk '$2 == "fastboot" {print $1}')
fastboot -s "$serial" flash boot_b outputs/UniXNU_marble/development/marble.img &&
fastboot -s "$serial" set_active b &&
fastboot -s "$serial" reboot
```

### 首次安装系统卷

以下命令构建并写入单容器双卷 APFS（密封 OS 卷 `role=0x1` 与未加密可写 Data 卷 `role=0x40` 共用 `disk1`）及 2 窗口 `SHNGROOT`（`SystemOS`、`KernelSeed`）。首次安装写入会覆盖整个 `unixnu` 分区；从旧 3 窗口布局迁移时显式传入 `--replace-layout`；中断后可按提示重试写入。

```sh
python3 scripts/make_combined_apfs.py \
  --os-image outputs/UniXNU_marble/inputs/system/ipsw/141-82131-106.sealed.dmg \
  --template-os-image outputs/UniXNU_marble/inputs/system/ipsw/141-82131-106.dmg \
  --gib 73 --uuid 1638291E-1779-42CC-BB9D-6C19D814759A \
  --out combined.img --json combined.json
python3 scripts/install_system.py --serial "$serial" --new-data combined.img combined.json --write
```

### 进入 OrangeFox

在 Android 位于 A 槽、UniXNU 位于 B 槽的双启动配置下，OrangeFox R12.0 的两个 Recovery 镜像都只包含 ramdisk，需要从同槽的 `boot` 读取 Android 内核。保留 `boot_a`，从 A 槽进入 Recovery。Android 下直接执行 `adb reboot recovery`。

在引导加载器 Fastboot 下先执行 `fastboot getvar product` 和 `fastboot getvar current-slot`，确认设备为 marble。若当前为 B 槽且确定需要切回 Android，执行 `fastboot set_active a`。该选择重启后仍然有效。确认当前槽为 A 后执行 `fastboot reboot recovery`。Platform Tools 37.0.1 不接受 `rec` 简写。

退出 OrangeFox 时选择「重启 → 系统」，或在已进入 OrangeFox 的 ADB 环境里执行 `adb shell twrp reboot system`。直接重启到引导加载器可能保留 `misc` 里的 `boot-recovery` 请求，导致下一次普通重启又回到 Recovery。

## 设备配置

[board.toml](board.toml) 定义设备树、启动参数和分区容量。[系统清单](profiles/system.json) 定义运行系统版本及磁盘资源，[内核配置](profiles/os/kernel/profile.toml) 定义内核 ABI、工具链部署目标及预链接输入。[存储配置](profiles/storage.json) 记录已安装 Data 卷的身份与容量。

[构建入口](scripts/build_device.py) 编译板级驱动、音频和基带绑定、IOKit 服务、NativeMetal 及界面库，组装系统服务与壁纸。打包器写入 RootStage、内核、设备树、ADSP、SLPI、运行资源和系统卷映射。内核 SDK 与运行系统分别按各自的配置读取。

| 子系统 | 开发版配置 |
| --- | --- |
| 显示与图形 | 1080 × 2400 面板、120 Hz、DPU、BGRA、UBWC、NativeMetal、系统 AIR 预编译缓存 |
| 音频与触感 | AudioReach、AW88263 扬声器、麦克风、通话链路和触感服务 |
| 网络 | WCN6855 Wi-Fi、认证服务、基带、IPA、蜂窝数据及语音 |
| 传感器与电源 | SLPI、传感器注册表、HID、自动亮度、充电和休眠 |
| 系统界面 | 屏幕几何、灵动岛、横屏合成、壁纸扩展、动态模板与本地化资源 |
| 蓝牙 | 默认 `bluetooth=0`，停用蓝牙服务。`./marble build --bluetooth` 仅为本次构建启用实验性控制器、系统服务和音频插件 |

### 有线充电与电量统计

小米墙充认证默认关闭，仅观察认证状态。在 `board.toml` 加入 `mi-pps=1` 后开启。协议移植自 [fuxi 45cac2ea](https://github.com/UniXNU/UniXNU-fuxi/tree/45cac2ea60b625ccc46ab4f3b1a4caed70987cf6/package)，数据角色切换参考 [QcomDwc3 a24abde6](https://github.com/UniXNU/QcomDwc3/tree/a24abde6436f8b52e749e7f5e376a2aa61b8fa12)。marble 使用本机原厂 `qti_battery_charger_main.ko` 的属性编号。更换 ADSP 固件后应先核对编号。只有确认处于 PD 受电模式、没有电脑数据连接且电池读数有效时才尝试认证。PPS 合约、充电泵、限流及温控由原厂固件管理。

通过 SSH 执行 `/usr/sbin/ioreg -r -c MarbleBattery -l -w0`。查看 `MarbleChargeStatus` 的 `gauge`、`pd_verified`、`fast` 和 `icl_ua`。前三项分别表示电池认证、适配器认证和电量计快充模式，最后一项是输入限流。协议状态不能用来推算实际瓦数。`MarblePowerValid` 为真时，`MarbleUSBInputMilliwatts` 为输入功率，`MarbleBatteryMilliwatts` 为电池净功率，正值表示充入。若 ioreg 将负数显示成无符号数，按 64 位有符号数解读。`CurrentCapacity` 是系统显示电量，`MarbleGaugeRSOC` 是电量计读数，`MaximumCapacityPercent` 使用电量计的健康度。

原厂模块 `qti_battery_charger_main.ko` 的 `notify_blankstate_changed_work` 通过 XM SET 属性 `0x5a` 上报屏幕状态，亮屏为 0，熄屏为 1。`xm_batt_update_work` 通过 XM GET 属性 `0x59` 读取温度。开发版在亮灭屏、通道重连时同步状态，复用现有 15 秒刷新定时器读取温度，保留 PMIC 主动通知。休眠期间定时器可能暂停，亮屏时主动刷新一轮电量并重新计时。面板状态与温度请求共用电池工作队列，失败时不在应答回调内循环重试。主电量采用原厂 `battery_psy_get_prop` 的整数除法。系统电池温度和充电保护继续使用原有接口。CPU、GPU 与性能浮窗共用 `MarbleThermalCentiC`（百分之一摄氏度），取标准温度与最近 30 秒内成功读取的小米温度中较高者。小米读数失效或超时时沿用标准温度。

对比两版时，将同一启动会话的 IORegistry 快照分别保存在本地，在设备仓运行 `python3 scripts/marble_battery_trace.py 路径/快照* > discharge.csv`。工具按启动和更新时间去重。确认 `MarblePanelBlankAck` 随屏幕切换，2 表示尚未确认。`MarbleMonitorUpdates` 统计成功读取次数。检查持续放电时 `MarbleGaugeRemainingUAh`、`MarbleGaugeFullUAh`、`MarbleGaugeRSOC` 和 `MarbleCapacityCentiPct` 的变化，区分电量计缓存、固件显示算法与系统界面延迟。原厂调试日志中的 raw_soc 取自剩余容量和满充容量的比值。marble 的 XM 属性 `0x33` 在电池有电时也会返回零，工具按同轮有效的容量读数计算 `ratio_pct`。读请求成功不能保证底层测量已更新。比较电量时保留满充容量、设计容量与电量计健康度各自的含义。

常驻 USB 内核保留最近 256 次刷新。墙充后接回电脑，在设备仓用构建环境的 Python 执行 `scripts/capture_marble_charge.py --kernel <本次启动的kernel.macho>`，标准输出为 CSV。每次重启会清空记录，拔插瞬间的读数可能跨越两个供电状态。比较持续功率时应选协议和电压稳定后的区间。主机回归测试为 `scripts/check_charging.py`、`scripts/test_apple_usb_cable.py` 和 `scripts/tests/check_marble_charge_source.py`。

### 图形驱动

显示合成采用 [GopFramebuffer 94af491](https://github.com/UniXNU/GopFramebuffer/commit/94af491) 的图层校验与帧同步逻辑。SM7475 使用 VIG0 至 VIG3、LM0、视频模式垂直同步中断和十二个 32 MiB 映射槽。四层合成支持 BGRA、UBWC4 BGRA、l10r 与 RGhA。视频 YUV 转换交给 Metal。

图层提交时复用物理地址，读取压缩布局，检查行跨度和分配长度。画面切换由硬件中断计数和 CTL_FLUSH 确认。NativeMetal 旋转写入时通过 UBW0 清理旧配对，局部绘制继承原画面。着色器编译和渲染管线使用持久缓存。主机预编译器与设备驱动共享 AIR 源码和第 13 版缓存格式，系统着色器包随编译器版本重建。

## 维护

系统升级时替换系统清单、对应磁盘与挂载卷、系统库索引、动态链接缓存数据和运行资源。内核 ABI 变化时同步设备 SDK、预链接符号、补丁与音频绑定。共享源码位于 `shared/source` 与 `shared/sources`。板级适配位于 `package`、`hal`、`dts` 和 `patches`。组件来源见 [source_origins.json](source_origins.json)，蜂窝代码来源见 [UPSTREAM.json](package/xigua/UPSTREAM.json)。

蓝牙开发版需要先运行 `python3 shared/sources/QcaBluetooth/tools/prepare-linux.py` 准备锁定的 btqca 源码。基础 `runtime.gpuaddon` 须含 `bluetooth-lib/QcaBTType0.dylib` 和 `bluetooth-bin/QcaBluetooth.runtime`。按 `firmware/bluetooth/manifest.json` 将固件放入 `inputs/firmware/bluetooth/`，也可使用基础包内的 `firmware/qca/`。缺失或校验失败时构建停止。重新运行 `./marble build` 恢复默认配置。

视频解码固件 `vpu20_4v.mbn` 属本机原厂固件，不入库。按 `firmware/video/manifest.json` 将其放入 `inputs/firmware/video/`，也可使用基础包内的 `firmware/qcom/sm7475/marble/`。缺失或 SHA-256 不符时构建停止。

开发记录采用 Git 主线。本版配套 [NativeMetal 0aaf41e](https://github.com/FoXLinne/NativeMetal/commit/0aaf41e)，镜像中的 `gpu-build.json` 记录驱动版本。

```sh
git -C work/UniXNU-marble log --first-parent --oneline
```

### 相机链路诊断（未启用硬件）

板级路由见 `package/MarbleCameraWiring.h`。使用 LineageOS 的 `android_kernel_xiaomi_sm8450-devicetrees` 提交 `27ed19d911349c27e341de5590cb405d7a1b1697`，运行 `python3 scripts/tests/check_camera_wiring.py <设备树仓库路径>` 核对四组 CCI、CSIPHY、时钟和复位引脚。路由表不包含模组识别、上电时序或校准数据。

使用同级目录的 HackiOS（`af2c28996adea7dabcc63fe323a8170e1e8b9dd3`，许可见其 NOTICE.md）编译单帧诊断工具：

    isp=../hackios/components/camera/src
    clang -std=gnu11 -I"$isp" -Ihal -Ipackage scripts/capture_marble_camera.c "$isp/camera_isp.c" -lm -o /tmp/marble-camera
    /tmp/marble-camera - < frame.rwframe > preview.bgra

输入是一个完整的 RWFRAME1 头和 RAW10 数据，输出是宽高各减半的 BGRA，尺寸写入标准错误。省略 `-` 时读取本机 `/dev/hakios-camera`；Marble 尚无该设备的硬件驱动。主机测试 `python3 scripts/tests/check_camera_capture.py` 使用模拟读操作，不代表实机采集。
