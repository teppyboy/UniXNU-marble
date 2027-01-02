# marble development guide

The device is the Redmi Note 12 Turbo or POCO F5, platform SM7475, GPU Adreno 725. The device repository and [NativeMetal](https://github.com/FoXLinne/NativeMetal) use the `os27` branch. `board.toml` uses RootStage resident USB by default (`rootstage-runtime-usb=3`, `cpus=7`); firmware occupies affinity `0x100` and XNU uses seven cores. With `rootstage-runtime-usb=1` and `cpus=8`, XNU takes over Apple USB and uses all eight cores.

The device upstream is [UniXNU-fuxi](https://github.com/UniXNU/UniXNU-fuxi). Use `upstream/main` when comparing Xiaomi 13 iOS drivers; the local source is under `work/upstream/UniXNU-fuxi`. Adreno 740 graphics and display implementations serve as references; marble uses SM7475 hardware configuration. See [upstream_revisions.json](upstream_revisions.json) for upstream revisions.

Configure the device repository remote with:

```sh
git remote add upstream https://github.com/UniXNU/UniXNU-fuxi.git
git fetch --no-tags upstream
```

## Build

Run from the workspace root:

```sh
./marble build
./marble
```

| Path | Purpose |
| --- | --- |
| `work/UniXNU-marble` | Device code, board configuration, firmware and patches |
| `work/upstream/NativeMetal` | Metal, AIR, IR3, PM4 and XNU submission code |
| `outputs/UniXNU_marble/inputs` | Local kernel SDK, system volumes, firmware, device identity and runtime resources |
| `outputs/UniXNU_marble/build` | Intermediate files, shader caches and packaging directory |
| `outputs/UniXNU_marble/development/marble.img` | Fastboot boot and flash image |
| `outputs/UniXNU_marble/development/kernel.macho` | Matching kernel for symbolication and debugging |
| `outputs/UniXNU_marble/development/image.json` | Image, boot arguments, system volumes and hardware metadata |

### Linux standalone build check

In the device repository run `bash scripts/build_xnu_objects.sh /tmp/marble-objects`; the output directory must not already exist. It needs the UniXNU Linux toolchain (default `/opt/unixnu-linux`), the sibling `UniXNU` source repository and the Apple open-source Git repositories under `../upstream` (override with the absolute `MARBLE_REFER` path).

The repository names are `xnu-12377.121.6`, `xnu-8796.101.5`, `AvailabilityVersions`, `libdispatch` and `libplatform`. The first two must contain the commits pinned in the script; matching tags are not required. The last three use the corresponding commits pinned in UniXNU `feeds.toml`. Missing Bluetooth or video dependencies are downloaded and verified from locked Linux sources.

The command installs XNU headers from source, checks the 16 KiB page configuration, and compiles and checks 23 standalone arm64e objects. It does not produce kernel archives, runtime resources or a bootable image, and does not populate the production SDK.

### Apple reference files

Run `python3 scripts/prepare_apple_inputs.py` to download and verify the 24B119 kernel reference set and 24C101 device tree and static trust cache from Apple. It does not download system volumes or create device identity. Existing inputs must match the SHA-256 values in the configuration.

### Local inputs

The normal build also checks QcomIris Linux dependencies while preparing board sources. Missing or mismatched cache entries are downloaded from the network and verified against `shared/sources/QcomIris/tools/source-lock.json`.

The build host uses macOS, Xcode and the iPhoneOS SDK, Python 3.11 or newer, Homebrew LLVM, LLD, dtc, mtools, Rust 1.98.0 and rust-src. USB tooling uses the workspace `tools/marble-build/venv`, libusb and Android Platform Tools. Firmware builds link `clang`, `lld-link`, `llvm-lib`, `llvm-objcopy` and `llvm-rc` into `tools/marble-build/bin` through `scripts/prepare_firmware.py`, and build Mu_Basecore BaseTools with `make`. `scripts/build_firmware.py` builds the `MarblePkg/MarbleBoot.dsc` bootloader and `marblePkg/marble.dsc` `SILICIUM_UEFI.fd` with the same toolchain; packaging uses those outputs directly. Builds depend on device-specific inputs; after cloning both repositories configure the local resources below.

| Path under `inputs/` | Content |
| --- | --- |
| `sdk/` | XNU source and release build tree, exports, kernel collection, board compile records, sensor registry |
| `kernel/` | XNU `core.a` and optional board initial static libraries (`libMarbleBoot.a` is generated from compile records when absent) |
| `system/ipsw/` | System disk, device tree and system trust cache |
| `system/os`, `system/cryptex` | Links to mounted volume roots |
| `system/libraries.json`, `system/dyld-pins.json` | System Metal library index and dyld cache data |
| `runtime/` | Matching `runtime.gpuaddon`, `owner.trustcache` and `report.json` |
| `mesa-source`, `mesa-build`, `mesa-host` | Mesa source, device build libraries and host build libraries |
| `firmware/` | `adsp2.mbn` and `slpi2.mbn` |
| `board.json`, `identity.adt` | Install data and local identity |

The system manifest `OS.sealed` records the locally sealed OS volume, metadata, root hash, snapshot name and measured zero extents. The packer first verifies the unsealed Apple inputs, then binds the sealed image and metadata by hash, checks the root hash, and writes the root hash and snapshot name into the device-tree `/chosen` properties.

The CommCenter bridge, QRTR flow control and transmit queues use the fuxi integration branch of [QcomSdx70Baseband](https://github.com/UniXNU/QcomSdx70Baseband/tree/e177c44b1c79b9c2d82dd8776ed8acca91cc8973). The build exports a fixed commit from `work/upstream/QcomSdx70Baseband` (or `MARBLE_SDX70`); switching branches is not required. For first-time setup run from the workspace root:

```sh
git clone https://github.com/UniXNU/QcomSdx70Baseband.git work/upstream/QcomSdx70Baseband
git -C work/upstream/QcomSdx70Baseband fetch origin e177c44b1c79b9c2d82dd8776ed8acca91cc8973
```

marble uses Mav23 firmware and SM7475 WAN pipe 23. Board IPA, audio and IMS still use `work/upstream/QcomBaseband-marble` and `work/upstream/unixnu-xigua`; override with `MARBLE_QCOM_BASEBAND` and `MARBLE_XIGUA`. Voice calibration comes from `cache/marble-voice-local/packs` (override with `MARBLE_VOICE_DIR`; the sibling `vendor_acdb/` holds `Forte_acdb_cal.acdb`). The UI device tree comes from `cache/device-identity/d37`. Device-specific inputs, signing material and debug logs stay local.

## Cellular data and signal diagnostics

[IPA, data aggregation, bandwidth votes and queue comparison](docs/ipa-wan.md) lists differences between the vendor device tree, Android reference drivers and fuxi.

SM7475 uses IPA 5.1. The vendor device tree assigns GSI interrupt SPI 432, GIC ID 464. RX/TX event rings 2 and 3 share that interrupt. Early-boot `MarbleWAN` kernel logs report interrupt, empty interrupt, RX/TX completion, invalid frame and error counts. When interrupt attachment fails or fires empty repeatedly, the driver falls back to polling.

Run `/usr/libexec/marble-cellular --radio` on the device to inspect the current CoreTelephony radio access technology. With Wi-Fi off, run the same program's `--download-test-cn` or `--download-test` to request a 6 MB range from an Alibaba Cloud Ubuntu mirror or 6 MB from Cloudflare. The test uses cellular data and its duration includes connection setup. Check `pdp_ip0` and `en0` byte counters with `/usr/sbin/netstat -ibn`. Background services do not run speed tests automatically.

When troubleshooting zero bars, compare CommCenter `reg.qmi`, `sig` and `reg.mdl`. Only adapt the voice domain in the copy passed to CommCenter when the current SIM has IMS voice available and the current RAT supports VoPS. After switching RAT, re-query the carrier name from the current PLMN. Host tests `python3 -m unittest discover -s scripts -p 'test_marble_nas.py'` and `python3 -m unittest discover -s scripts -p 'test_marble_wan.py'` verify these paths.

## SSH over the local network

During the build, `inputs/ssh/id_ed25519.pub`, `dropbear.tar.bz2` and `dash.tar.gz` are used to install SSH. SSH installation is skipped when no public key is provided. The private key stays on the host.

With the host and device on the same LAN, run from the workspace root. Replace `<device IP>` with the device's current Wi-Fi address and verify the host key on first connection.

```sh
ssh -i outputs/UniXNU_marble/inputs/ssh/id_ed25519 -p 2222 root@"<device IP>"
```

Direct SSH needs no USB forwarding. Use `./marble debug` to view system logs. Development tools check the RootStage2 handshake before requesting the bootloader.

## Display-off sensors and power

With the display off, proximity stays enabled while gyro and ambient light are disabled. The accelerometer is disabled only after SLPI accepts the `pickup` subscription. If a sensor is missing or subscription fails, continue using 250 ms batched accelerometer data for raise detection. Rotation and ambient light return when the display turns on. After building, run `python3 scripts/tests/check_marble_sensors.py` in the device repository.

Use `ioreg -r -c MarbleBattery -l -w0` to compare two snapshots from the same boot session. Read these fields as little-endian:

- `MarblePickup` holds eight 32-bit values: discovery, subscription acknowledgement, accelerometer pause, event count, pickup count, error count, state change count and display-on state.
- `MarbleCpuIdle` holds 34 64-bit values: physical timer, display-on state, accumulated idle time for eight cores, most recent busy per-mille for eight cores, timer interrupts for eight cores and IPIs for eight cores. The first two core groups use physical numbering; the latter two use logical numbering. Idle time includes the idle interval still in progress at sampling.
- Only when `MarblePowerValid` is true, estimate whole-device power including conversion losses by subtracting net battery charge power from USB input power. Record battery level, temperature and display state, avoiding boot and interaction windows.

## Boot and flash

marble has no Apple SEP. The Data volume is unencrypted by design; the boot image mounts it through the device-tree `/filesystems/DoNotUseSEP` property accepted by stock APFS. This does not provide content protection or passcode encryption.

Use a fresh output directory for every boot log capture and keep older directories. Compare only the kernel log and panic record from the same boot.

`./marble bootloader` sends `reboot-bootloader` over RootStage2, recognizes the matching Fastboot bootloader and prints its serial. With the device in bootloader Fastboot, `./marble boot` performs a temporary boot.

In eight-core Apple USB mode, connect only the paired target phone, install libimobiledevice and run `./marble bootloader --from-apple`. The tool verifies device identity and the kernel session, sends one reboot request, waits for RootStage2 firmware on the same USB port, checks the returned count and then enters the bootloader. Run `./marble boot --from-apple` to temporarily boot the current development image. This path cannot trigger a reboot if the system or pairing service stops responding.

Persistent boot uses slot B. The following commands overwrite `boot_b` and activate slot B; the device must have matching system and Data volumes installed. Run from the workspace root with the hardware serial printed by the bootloader.

```sh
./marble bootloader
serial=$(fastboot devices | awk '$2 == "fastboot" {print $1}')
fastboot -s "$serial" flash boot_b outputs/UniXNU_marble/development/marble.img &&
fastboot -s "$serial" set_active b &&
fastboot -s "$serial" reboot
```

### First system volume install

The commands below build and write a single-container dual-volume APFS (sealed OS volume `role=0x1` and unencrypted writable Data volume `role=0x40` sharing `disk1`) plus a two-window `SHNGROOT` (`SystemOS`, `KernelSeed`). First installation overwrites the entire `unixnu` partition; migrating from the old three-window layout requires `--replace-layout`; interrupted writes can be retried as prompted.

```sh
python3 scripts/make_combined_apfs.py \
  --os-image outputs/UniXNU_marble/inputs/system/ipsw/141-82131-106.sealed.dmg \
  --template-os-image outputs/UniXNU_marble/inputs/system/ipsw/141-82131-106.dmg \
  --gib 73 --uuid 1638291E-1779-42CC-BB9D-6C19D814759A \
  --out combined.img --json combined.json
python3 scripts/install_system.py --serial "$serial" --new-data combined.img combined.json --write
```

### Entering OrangeFox

In the dual-boot layout with Android on slot A and UniXNU on slot B, both OrangeFox R12.0 recovery images contain only a ramdisk and read the Android kernel from the same slot's `boot`. Keep `boot_a` and enter recovery from slot A. From Android run `adb reboot recovery`.

In bootloader Fastboot first run `fastboot getvar product` and `fastboot getvar current-slot` to confirm the device is marble. If it is on slot B and you need to return to Android, run `fastboot set_active a`. The selection persists across reboot. After confirming slot A run `fastboot reboot recovery`. Platform Tools 37.0.1 does not accept the `rec` abbreviation.

To leave OrangeFox select "Reboot → System", or from OrangeFox ADB run `adb shell twrp reboot system`. Rebooting directly to the bootloader can keep the `boot-recovery` request in `misc`, causing the next normal reboot to return to Recovery.

## Device configuration

[board.toml](board.toml) defines the device tree, boot arguments and partition sizes. [System manifest](profiles/system.json) defines the runtime OS version and disk resources; [kernel profile](profiles/os/kernel/profile.toml) defines kernel ABI, toolchain deployment target and prelink inputs. [Storage profile](profiles/storage.json) records the installed Data volume identity and size.

[Build entry](scripts/build_device.py) compiles board drivers, audio and baseband bindings, IOKit services, NativeMetal and UI libraries, and assembles system services and wallpapers. The packer writes RootStage, kernel, device tree, ADSP, SLPI, runtime resources and system volume mappings. Kernel SDK and runtime OS are read from separate configurations.

| Subsystem | Development configuration |
| --- | --- |
| Display and graphics | 1080 × 2400 panel, 120 Hz, DPU, BGRA, UBWC4 (`marble-dpu-ubwc=2`), WB_2/CWB_0 linear readback snapshots, NativeMetal, system AIR precompile cache |
| Audio and haptics | AudioReach, AW88263 speaker, microphone, call path and haptics service |
| Networking | WCN6855 Wi-Fi, authentication service, baseband/IPA 5.1/QRTR/RMTFS/TFTP (`OS3.0.4.0.VMRMIXM`); live cellular registration/data/voice/SMS requires a physical SIM (`BLOCKED_ON_USER_INPUT`) |
| Sensors and power | SLPI, sensor registry, HID, auto-brightness, topology-derived EPSS masks, thermal governor (`86.0°C` peak / `48.3°C` idle on `ios-29`), charging and sleep |
| System UI | Display geometry, Dynamic Island, landscape compositing, wallpaper extension, 31 system poster providers, `com.apple.email.maild` policy, `servicesintelligenced` debug stdio redirected to `/dev/null` |
| Bluetooth | Default `bluetooth=0` (stock `BlueTool` job dropped). `./marble build --bluetooth` enables WCN6855 Bluetooth (`3 Mbps` UART, `state=2`, `error=0`, `0` DMA/timeout errors verified live on `ios-31-bt`; `bluetoothd` exited `code=100` 4 times on initial Broadcom scan start before staying up on attempt 5) |
| 8-core & Apple USB | Default `cpus=7`, `rootstage-runtime-usb=3`. Live `cpus=8` boot verified (`8/8` `ArmCpu` active, `338` processes, LAN SSH up). `MarbleUsb` SMMU deferred-clear conflict scan fix is built in `dev-8core` and pending fastboot re-test |
| AppSync & RootHide | `profiles/runtime/appsync-24c101.json` builds 16 KiB `arm64e` `UniXNUAppSync.dylib`, `libunixnu-ldid.dylib`, `unixnu-appinst`, and patched `installd`/helper/`SpringBoard` (`115.53 MiB` addon). Randomized `.jbroot-*` RootHide (`marble-roothide=1`) hides paths, `readdir`, `proc_pidpath`, and `kern.bootargs` policy tokens (`16/17` unprivileged probe PASS; `libroothide.dylib` and `libellekit.dylib` `dlopen` verified live; `csops.self` reflects platform bit on trust-cached probe binary). No Liter8 SSH/sshrd scripts are used |

### Wired charging and battery statistics

Xiaomi wall-charger authentication is off by default and only reports status. Add `mi-pps=1` to `board.toml` to enable it. The protocol is ported from [fuxi 45cac2ea](https://github.com/UniXNU/UniXNU-fuxi/tree/45cac2ea60b625ccc46ab4f3b1a4caed70987cf6/package); data role switching references [QcomDwc3 a24abde6](https://github.com/UniXNU/QcomDwc3/tree/a24abde6436f8b52e749e7f5e376a2aa61b8fa12). marble uses property IDs from the local vendor `qti_battery_charger_main.ko`. Recheck the IDs after changing ADSP firmware. Attempt authentication only when PD sink mode is confirmed, no computer data connection is present and battery readings are valid. PPS contracts, charge pumps, current limits and thermal control are managed by vendor firmware.

Run `/usr/sbin/ioreg -r -c MarbleBattery -l -w0` over SSH. Check `MarbleChargeStatus` fields `gauge`, `pd_verified`, `fast` and `icl_ua`: battery authentication, adapter authentication, gauge fast-charge mode and input current limit. Protocol state cannot be used to calculate actual watts. When `MarblePowerValid` is true, `MarbleUSBInputMilliwatts` is input power and `MarbleBatteryMilliwatts` is net battery power; positive means charging. If ioreg prints negative values as unsigned, read them as signed 64-bit. `CurrentCapacity` is the system displayed charge, `MarbleGaugeRSOC` is the gauge reading, and `MaximumCapacityPercent` uses gauge health.

The vendor module `qti_battery_charger_main.ko` reports display state through XM SET property `0x5a` in `notify_blankstate_changed_work` (0 on, 1 off). `xm_batt_update_work` reads temperature through XM GET property `0x59`. The development build synchronizes state on display transitions and channel reconnects, reuses the existing 15-second refresh timer for temperature, and keeps PMIC notifications. The timer may pause during sleep; on display-on a battery refresh runs and restarts the timer. Display state and temperature requests share the battery work queue and do not retry in a loop inside the reply callback on failure. Main capacity uses vendor `battery_psy_get_prop` integer division. System battery temperature and charge protection continue using the original interface. CPU, GPU and performance HUD share `MarbleThermalCentiC` (hundredths of a degree Celsius), taking the higher of standard temperature and a successful Xiaomi temperature reading from the last 30 seconds. When the Xiaomi reading is invalid or times out, standard temperature is used.

To compare two builds, save IORegistry snapshots from the same boot session locally and run `python3 scripts/marble_battery_trace.py path/snapshot* > discharge.csv` in the device repository. The tool deduplicates by boot and update time. Confirm `MarblePanelBlankAck` follows display transitions; 2 means not yet acknowledged. `MarbleMonitorUpdates` counts successful reads. Check changes in `MarbleGaugeRemainingUAh`, `MarbleGaugeFullUAh`, `MarbleGaugeRSOC` and `MarbleCapacityCentiPct` during continuous discharge to distinguish gauge cache, firmware display algorithm and system UI delay. The `raw_soc` field in vendor debug logs is the ratio of remaining to full capacity. marble XM property `0x33` returns zero even with charge; the tool computes `ratio_pct` from the valid capacity reading in the same sample. A successful read does not guarantee the underlying measurement updated. Keep full-charge capacity, design capacity and gauge health distinct when comparing charge levels.

The resident USB kernel keeps the last 256 refreshes. After wall charging, reconnect to the computer and run `scripts/capture_marble_charge.py --kernel <kernel.macho for this boot>` in the device repository with the build environment Python; stdout is CSV. Each reboot clears the records, and readings at plug/unplug may span two supply states. Compare sustained power only after protocol and voltage stabilize. Host regression tests are `scripts/check_charging.py`, `scripts/test_apple_usb_cable.py` and `scripts/tests/check_marble_charge_source.py`.

### Graphics driver

Display composition uses the layer validation and frame synchronization logic from [GopFramebuffer 94af491](https://github.com/UniXNU/GopFramebuffer/commit/94af491). SM7475 uses VIG0 through VIG3, LM0, video-mode vertical sync interrupts and twelve 32 MiB mapping slots. Four-layer composition supports BGRA, UBWC4 BGRA, l10r and RGhA. Video YUV conversion is handled by Metal.

Layer submission reuses physical addresses, reads compressed layouts and checks stride and allocation length. Frame switching is confirmed by hardware interrupt counters and CTL_FLUSH. With `marble-dpu-ubwc=2`, `NativeLegacyDisplay::snapshot()` uses DPU `WB_2`/`CWB_0` linear readback (`CTL_FLUSH_MASK_CTL`) to capture native `1080 × 2400` screenshots directly from the live compositor output. NativeMetal rotation clears old pairs through UBW0; partial draws inherit the previous frame. Shader compilation and render pipelines use a persistent cache. The host precompiler and device driver share AIR source and cache format version 13; system shader packages are rebuilt with the compiler version.

### AppleAuthStore authentication compatibility

This build integrates [UniXNU/AppleAuthStore](https://github.com/UniXNU/AppleAuthStore) at pinned commit `5dcd67fc9cec7cc8d71fd520f40c898de4a4c53d`, as explicitly authorized by the operator, including its kernel inject patch and ad-hoc signing (`codesign --sign -`) of this project's new components. It adds:

- the compatibility dylib `/usr/lib/libunixnu_apple_auth_store.dylib`, loaded into allowlisted Apple platform binaries through `patches/xnu-12377/apple-auth-store-inject.patch`;
- the in-process ad-hoc signer `/usr/lib/libunixnu-ldid.dylib` (`org.unixnu.ldid`, 16 KiB page size) in `appleauth-lib/`;
- three loopback helper daemons `/usr/libexec/unixnu-anisetted`, `unixnu-nacd` and `unixnu-sapd` with their launchd jobs (with per-boot `0600` token enforcement on privileged endpoints and `16970` debug listener disabled);
- an opt-in in-kernel FairPlay pager (`patches/xnu-12377/fairplay-pager.patch`, enabled by `unixnu-fp-pager=1`, off by default in the kernel);
- boot arguments `ios-auth-compat=1` and `ios-store-compat=1`, with `com.apple.fairplayd.H2` disabled in `board.toml` (no Apple SEP or FairPlayIOKit on SM7475).

Build scripts are `scripts/apple_auth_store.py` (compat dylib and `unixnu-anisetted`) and `scripts/apple_auth_daemons.py` (`unixnu-nacd` and `unixnu-sapd`); host checks are in `scripts/tests/test_appleauth.py`.

Apple files are never re-signed. Licenses: compat dylib MIT; `unixnu-anisetted` MIT plus GPL-3.0-or-later (`redwood_fp_enroll`); `unixnu-nacd` GPL-3.0-or-later plus GPL-2.0 Unicorn; `unixnu-sapd` MPL-2.0 headers plus GPL-2.0 Unicorn; FairPlay pager MIT. Built binaries stay local.

marble has no Apple SEP, so there is no hardware keybag, passcode, APFS content protection, SIK attestation, Anisette BAA, hardware-backed Octagon or Apple Pay. Live on-device verification confirmed `unixnu-anisetted` (`127.0.0.1:6969/health` `200 OK`, `provisioned:true`, `store_provisioned:true`, `kbsync:true`, `login_code:true`; `/v1/fairplay/import` `403 root_token_required`), `unixnu-nacd` (`127.0.0.1:19836/health` `200 OK`, `apns_ready:true`, `apns_days_remaining:364`, APNs `5223` connected), `unixnu-sapd` (`127.0.0.1:8099/health` `200 OK`, `stub:true`), and port `16970` refused (`errno=61`). Interactive Apple ID sign-in / 2FA remains `BLOCKED_ON_USER_INPUT`.

## Maintenance

For a system update replace the system manifest, matching disks and volumes, system library index, dyld cache data and runtime resources. When kernel ABI changes, update the device SDK, prelink symbols, patches and audio bindings together. Shared source lives in `shared/source` and `shared/sources`. Board adaptation lives in `package`, `hal`, `dts` and `patches`. Component origins are in [source_origins.json](source_origins.json); cellular origins are in [UPSTREAM.json](package/xigua/UPSTREAM.json).

The Bluetooth development build first runs `python3 shared/sources/QcaBluetooth/tools/prepare-linux.py` to prepare locked btqca source. The base `runtime.gpuaddon` must contain `bluetooth-lib/QcaBTType0.dylib` and `bluetooth-bin/QcaBluetooth.runtime`. Place firmware into `inputs/firmware/bluetooth/` according to `firmware/bluetooth/manifest.json`, or use `firmware/qca/` from the base package. The build stops when files are missing or fail verification. Re-run `./marble build` to restore the default configuration.

The video decode firmware `vpu20_4v.mbn` is local vendor firmware and is not committed. Place it in `inputs/firmware/video/` according to `firmware/video/manifest.json`, or use `firmware/qcom/sm7475/marble/` from the base package. The build stops when it is missing or fails SHA-256 verification.

Development history follows the Git mainline. This build uses [NativeMetal 0aaf41e](https://github.com/FoXLinne/NativeMetal/commit/0aaf41e); `gpu-build.json` in the image records the driver version.

```sh
git -C work/UniXNU-marble log --first-parent --oneline
```

### Camera path diagnostics (hardware not enabled)

Board routing is in `package/MarbleCameraWiring.h`. It uses LineageOS `android_kernel_xiaomi_sm8450-devicetrees` commit `27ed19d911349c27e341de5590cb405d7a1b1697`; run `python3 scripts/tests/check_camera_wiring.py <device-tree repo path>` to verify four CCI, CSIPHY, clock and reset groups. The routing table does not include module identification, power sequencing or calibration data.

Build the single-frame diagnostic tool with the sibling HackiOS checkout (`af2c28996adea7dabcc63fe323a8170e1e8b9dd3`, license in its NOTICE.md):

    isp=../hackios/components/camera/src
    clang -std=gnu11 -I"$isp" -Ihal -Ipackage scripts/capture_marble_camera.c "$isp/camera_isp.c" -lm -o /tmp/marble-camera
    /tmp/marble-camera - < frame.rwframe > preview.bgra

Input is a complete RWFRAME1 header plus RAW10 data; output is BGRA at half width and height, with dimensions written to stderr. Without `-` it reads local `/dev/hakios-camera`; marble does not yet have a hardware driver for that device. Host test `python3 scripts/tests/check_camera_capture.py` uses mock reads and does not represent hardware capture.
