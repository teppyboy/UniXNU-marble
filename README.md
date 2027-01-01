# marble 开发指南

设备为 Redmi Note 12 Turbo 或 POCO F5，平台 SM7475，GPU Adreno 725。设备仓与 [NativeMetal](https://github.com/FoXLinne/NativeMetal) 使用 `os27` 分支。开发版采用 RootStage 常驻 USB，固件占用亲和编号 `0x100` 的核心，XNU 使用七核。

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

蜂窝组件使用 `work/upstream/QcomBaseband-marble` 与 `work/upstream/unixnu-xigua`，可用 `MARBLE_QCOM_BASEBAND` 与 `MARBLE_XIGUA` 指向其他路径。语音校准来自 `cache/marble-voice-local/packs`（可用 `MARBLE_VOICE_DIR` 指定，同级 `vendor_acdb/` 存放 `Forte_acdb_cal.acdb`），界面设备树来自 `cache/device-identity/d37`。设备专属输入、签名材料与调试日志存放在本机。

## 启动与刷写

`./marble bootloader` 通过 RootStage2 协议发送 `reboot-bootloader`，识别匹配的引导加载器 Fastboot 后输出序列号。设备处于引导加载器 Fastboot 时可执行 `./marble boot` 临时启动。

持久启动使用 B 槽。以下命令覆盖 `boot_b` 并激活 B 槽，要求设备已安装配套系统卷与 Data 卷。请在工作区根目录执行，使用引导加载器显示的硬件序列号。

```sh
./marble bootloader
serial=$(fastboot devices | awk '$2 == "fastboot" {print $1}')
fastboot -s "$serial" flash boot_b outputs/UniXNU_marble/development/marble.img &&
fastboot -s "$serial" set_active b &&
fastboot -s "$serial" reboot
```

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

### 图形驱动

显示合成采用 [GopFramebuffer 94af491](https://github.com/UniXNU/GopFramebuffer/commit/94af491) 的图层校验与帧同步逻辑。SM7475 使用 VIG0 至 VIG3、LM0、视频模式垂直同步中断和十二个 32 MiB 映射槽。四层合成支持 BGRA、UBWC4 BGRA、l10r 与 RGhA。视频 YUV 转换交给 Metal。

图层提交时复用物理地址，读取压缩布局，检查行跨度和分配长度。画面切换由硬件中断计数和 CTL_FLUSH 确认。NativeMetal 旋转写入时通过 UBW0 清理旧配对，局部绘制继承原画面。着色器编译和渲染管线使用持久缓存。主机预编译器与设备驱动共享 AIR 源码和第 13 版缓存格式，系统着色器包随编译器版本重建。

## 维护

系统升级时替换系统清单、对应磁盘与挂载卷、系统库索引、动态链接缓存数据和运行资源。内核 ABI 变化时同步设备 SDK、预链接符号、补丁与音频绑定。共享源码位于 `shared/source` 与 `shared/sources`。板级适配位于 `package`、`hal`、`dts` 和 `patches`。组件来源见 [source_origins.json](source_origins.json)，蜂窝代码来源见 [UPSTREAM.json](package/xigua/UPSTREAM.json)。

蓝牙开发版需要先运行 `python3 shared/sources/QcaBluetooth/tools/prepare-linux.py` 准备锁定的 btqca 源码。基础 `runtime.gpuaddon` 须含 `bluetooth-lib/QcaBTType0.dylib` 和 `bluetooth-bin/QcaBluetooth.runtime`。按 `firmware/bluetooth/manifest.json` 将固件放入 `inputs/firmware/bluetooth/`，也可使用基础包内的 `firmware/qca/`。缺失或校验失败时构建停止。重新运行 `./marble build` 恢复默认配置。

开发记录采用 Git 主线。本版配套 [NativeMetal fdc726f](https://github.com/FoXLinne/NativeMetal/commit/fdc726f)，镜像中的 `gpu-build.json` 记录驱动版本。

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
