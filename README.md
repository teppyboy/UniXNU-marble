# UniXNU marble

Part of [UniXNU](https://github.com/UniXNU/UniXNU). Redmi Note 12 Turbo / POCO F5 (`marble`, SM7475, Adreno 725).

Target: **iOS 27.3.1 (`24C101`)** userspace on **`24B119` XNU `12377.121.6`** (`os27` branch, `NativeMetal`).
Reference upstream: [UniXNU-fuxi](https://github.com/UniXNU/UniXNU-fuxi) (Xiaomi 13 `upstream/main`; Adreno 740 graphics and display serve as references, with SM7475 configuration on `marble`).

## Status (iOS 27.3.1)

| Feature | Status | Details |
| --- | --- | --- |
| CPU | ✅ Working | SM7475 7-core default (`cpus=7`, firmware owns `0x100`) or 8-core (`cpus=8`); topology-derived EPSS masks, DVFS, DDR BCM, thermal governor |
| GPU | ✅ Working | Adreno 725 (`NativeMetal` `0aaf41e`), DCVS, persistent AIR cache v13, `0` refusals on live UI boots |
| Internal Display | ✅ Working | 1080 × 2400, 120 Hz, DPU VIG0–VIG3 + LM0, BGRA, UBWC4 (`marble-dpu-ubwc=2`), HW VSync, WB_2/CWB_0 linear readback snapshots, Dynamic Island, symmetric `47 / 47 px` status bar spacing |
| Video Decode | ✅ Working | `QcomIris` (`vpu20_4v.mbn`) + VideoToolbox HW H.264 decode verified live (`vt_hw` `pass=8 fail=0`, IOSurface `4/4`) |
| Storage | ✅ Working | Native UFS, single-container dual-volume APFS (`disk1s1` sealed OS, `disk1s2` unencrypted Data), staged system apps (`52` apps, Safari/Settings/App Store verified live) |
| Touch & Buttons | ✅ Working | Touch, wake recovery, power/volume keys |
| USB | ✅ Working | RootStage resident USB default (`rootstage-runtime-usb=3`, `cpus=7`); 8-core Apple USB (`rootstage-runtime-usb=1`, `cpus=8`) boots `8/8` `ArmCpu`, SMMU conflict fix in re-test |
| Wi-Fi & Net | ✅ Working | WCN6855 Wi-Fi (`en0` live traffic, IPv4/IPv6, `kCardCaps req_len=23 sae=1`, 5 GHz 80 MHz HE), AWDL/mDNS, LAN SSH (`dropbear` on port `2222`); cfg80211 `regulatory.db` not yet staged |
| Bluetooth | ✅ Working | Unified image (`bluetooth=1`): WCN6855 HCI (`3 Mbps` UART, `power=1 result=0`, `bt_qca_misses=0` via kernel `wcn*` alias, `bt_code100=0`) |
| Audio & Mic | ✅ Working | AudioReach TDM, dual AW88263 speakers, `HPMic` (`48 kHz`, `5` mic buffers / `24,000` samples), Forte ACDB, Hi-Res ALAC `44.1/16`, `48/24`, `96/24`, `192/24` verified via `AVAudioPlayer` (`zerofill_delta=0`, `write_status=0`, `latency_clamps=0`) |
| Haptics | ✅ Working | SPMI actuator ready, `supportsHaptics=YES`, `MarbleHaptics.driver` verified live (`CoreHaptics` `pass=5 fail=0`) |
| Battery & Charge | ✅ Working | Gauge telemetry, PD/MiPPS (`mi-pps=1` opt-in), thermal sharing (`MarbleThermalCentiC`), display-blank sync |
| Sleep & Wake | 🟡 Partial | Display standby, retained sleep & PSCI wait (`ArmCpu::quiesceCPU` preserves `cntv_ctl_el0` ENABLE across `ml_arm_sleep()`); full live suspend/resume cycle verification pending |
| Sensors & ALS | ✅ Working | SLPI sensor registry, HID, raise detection (`pickup`), display-off gating, auto-brightness |
| Cellular / Baseband | 🟡 Partial | Mav23 / `OS3.0.4.0.VMRMIXM`, IPA 5.1, QRTR, RMTFS, TFTP, `pdp_ip0..3` attached; live registration/data/voice/SMS requires a physical SIM (`BLOCKED_ON_SIM_CARD`) |
| GNSS / GPS | ⏳ Pending | `com.apple.gpsd` disabled (stock binary expects Apple CoreGPS HAL); modem exposes QMI LOC (`0x10`), bridge not yet implemented |
| Camera | 🟡 Partial | `marble-camera=1`: `IMX355` (`0x1a`) & `GC02M1` (`0x37`) ACK live; slots `0` (`OV64B40`) & `1` (`S5K3P9SP04`) still NACK all scan addresses; `Camera.app` registered in LaunchServices (`DesiredIconState=True`) but hidden in `IconState` until a capture node/bridge is wired |
| Apple Services | 🟡 Partial | `AppleAuthStore` (`5dcd67fc`): `unixnu-anisetted` (`:6969`, `/mescal-sign` `200` SAP-200), `unixnu-nacd` (`:19836`, APNs `364` d), `unixnu-sapd` (`:8099` stub), `:16970` closed, FairPlay pager opt-in; App Store loads live Vietnam storefront over HTTP/2 (`appstore_udp443=0`), Music `Library` works while `Radio`/`Search` still show `Cannot Connect` (`music_udp443=0`, `itunesstored` `eligibility.plist` denial observed); Apple ID / 2FA is `BLOCKED_ON_USER_INPUT` |
| AppSync & RootHide | 🟡 Partial | `24C101` 16 KiB `UniXNUAppSync.dylib` + `libunixnu-ldid.dylib`, `unixnu-appinst` installs user IPAs via `IXAppInstallCoordinator`, path/`readdir`/`kern.bootargs` hiding (`16/17` unprivileged detect probe; `csops.self` expected on `/usr/libexec/` binary); `RootHide.app`/`irisin.app` `uicache -p` (`ApplicationType=System`) rejected by `lsd`, `sudo` hits `jbroot.c:49`, `MarbleProbeApp` hits container `process-fork` denial |
| Apple SEP | ❌ Absent | No SEP hardware on SM7475: no passcode/APFS content protection, SIK attestation, Anisette BAA, hardware-backed Octagon, or Apple Pay |

### Diagnostics and checks

#### Display and graphics

`marble` uses `GopFramebuffer` `94af491` with VIG0–VIG3, LM0, video-mode VSync interrupts, and twelve 32 MiB mapping slots (BGRA, UBWC4 BGRA, `l10r`, `RGhA`; Metal handles YUV conversion). With `marble-dpu-ubwc=2`, `NativeLegacyDisplay::snapshot()` uses DPU `WB_2`/`CWB_0` linear readback (`CTL_FLUSH_MASK_CTL`) to capture native `1080 × 2400` screenshots directly from live compositor output. NativeMetal rotation clears old pairs through UBW0; partial draws inherit the previous frame.

#### Cellular data and signal diagnostics

See [docs/ipa-wan.md](docs/ipa-wan.md) for IPA 5.1, aggregation, bandwidth votes, and queue differences between the vendor DT, Android reference drivers, and `fuxi`. SM7475 assigns GSI interrupt SPI 432 (GIC ID 464), shared by RX/TX event rings 2 and 3; `MarbleWAN` falls back to polling if attachment fails or fires empty repeatedly.

- Inspect RAT: `/usr/libexec/marble-cellular --radio`
- Data test (Wi-Fi off, uses cellular data): `/usr/libexec/marble-cellular --download-test` (Cloudflare 6 MB) or `--download-test-cn` (Alibaba Cloud Ubuntu mirror 6 MB)
- Counters: `/usr/sbin/netstat -ibn` (`pdp_ip0`, `en0`)
- Zero-bar triage: compare CommCenter `reg.qmi`, `sig`, and `reg.mdl`; adapt voice domain only when IMS voice and VoPS are available, and re-query carrier name on RAT changes.

#### Display-off sensors, power, and charging

With the display off, proximity stays on while gyro and ambient light pause; the accelerometer pauses only after SLPI accepts the `pickup` subscription (otherwise 250 ms batched accelerometer raise detection stays active).

Inspect snapshots with `/usr/sbin/ioreg -r -c MarbleBattery -l -w0` (little-endian fields; read negative values printed unsigned as signed 64-bit):

- `MarblePickup` (8 × `u32`): discovery, subscription ack, accelerometer pause, event count, pickup count, error count, state change count, display-on state.
- `MarbleCpuIdle` (34 × `u64`): physical timer, display-on state, accumulated idle time (8 cores, physical), busy per-mille (8 cores, physical), timer IRQs (8 cores, logical), IPIs (8 cores, logical).
- `MarbleChargeStatus`: `gauge`, `pd_verified`, `fast`, `icl_ua` (protocol status only, not watts).
- Whole-device power (only when `MarblePowerValid` is true): `MarbleUSBInputMilliwatts - MarbleBatteryMilliwatts` (positive battery = charging).
- `MarbleThermalCentiC` shares the higher of standard temperature and a valid Xiaomi reading (XM GET `0x59`, refreshed every 15 s, display blank synced via XM SET `0x5a`) across CPU, GPU, and HUD.

Add `mi-pps=1` to `board.toml` to enable Xiaomi wall-charger authentication (off by default, status reporting only; vendor firmware still owns PPS contracts, charge pumps, limits, and thermals). Compare saved IORegistry snapshots with `python3 scripts/marble_battery_trace.py path/snapshot* > discharge.csv`, or capture the last 256 wall-charging refreshes over resident USB with `scripts/capture_marble_charge.py --kernel <kernel.macho>`.

#### LAN SSH

When `outputs/UniXNU_marble/inputs/ssh/` contains `id_ed25519.pub`, `dropbear.tar.bz2`, and `dash.tar.gz`, the build installs key-only LAN SSH (`dropbear` on port `2222`; private keys stay on the host). No Liter8 SSH/sshrd scripts are used.

`/usr/libexec/marble-ssh-shell` resolves the active rootless `/var/jb` or unique RootHide `.jbroot-*` at runtime, puts the jbroot tools on `PATH`, and starts jbroot `zsh` (then `bash`, then the bundled dash fallback) with a root profile. A minimal in-tree `sftp-server` is installed at `/usr/libexec/sftp-server`, so `sftp` and modern `scp` (SFTP mode) work alongside `ssh host <cmd>`.

```sh
ssh -i outputs/UniXNU_marble/inputs/ssh/id_ed25519 -p 2222 root@"<device IP>"
scp -i outputs/UniXNU_marble/inputs/ssh/id_ed25519 -P 2222 local.txt root@"<device IP>":/var/root/
```

Use `./marble debug` to inspect live logs.

#### AppleAuthStore, AppSync, and RootHide

- `UniXNU/AppleAuthStore` is pinned at `5dcd67fc9cec7cc8d71fd520f40c898de4a4c53d`: installs `/usr/lib/libunixnu_apple_auth_store.dylib` (`patches/xnu-12377/apple-auth-store-inject.patch`), `/usr/lib/libunixnu-ldid.dylib` (`org.unixnu.ldid`, 16 KiB pages), loopback helpers `unixnu-anisetted` (`:6969`), `unixnu-nacd` (`:19836`), and `unixnu-sapd` (`:8099`, stub without optional engines), with per-boot `0600` token enforcement on privileged endpoints and `:16970` disabled. Opt-in FairPlay pager: `patches/xnu-12377/fairplay-pager.patch` (`unixnu-fp-pager=1`, off by default). Apple files are never re-signed.
- Licenses: compat dylib MIT; `unixnu-anisetted` MIT + GPL-3.0-or-later (`redwood_fp_enroll`); `unixnu-nacd` GPL-3.0-or-later + GPL-2.0 Unicorn; `unixnu-sapd` MPL-2.0 headers + GPL-2.0 Unicorn; FairPlay pager MIT.
- RootHide uses randomized `.jbroot-*` dual containers on `disk1s2` Data (`marble-roothide=1`, `appsync=1`) with Irisin and ElleKit (`scripts/build_roothide_bundle.py`).
- `com.apple.fairplayd.H2` is disabled in `board.toml` (no Apple SEP or `FairPlayIOKit` on SM7475).

#### Camera path diagnostics

`package/MarbleCameraWiring.h` maps four CCI/CSIPHY/clock/reset slots from LineageOS `android_kernel_xiaomi_sm8450-devicetrees` (`27ed19d911349c27e341de5590cb405d7a1b1697`), excluding module identification, power sequencing, and calibration. Build the single-frame `RWFRAME1` → half-size BGRA tool with HackiOS (`af2c28996adea7dabcc63fe323a8170e1e8b9dd3`):

```sh
isp=../hackios/components/camera/src
clang -std=gnu11 -I"$isp" -Ihal -Ipackage scripts/capture_marble_camera.c "$isp/camera_isp.c" -lm -o /tmp/marble-camera
/tmp/marble-camera - < frame.rwframe > preview.bgra
```

Without `-`, it reads `/dev/hakios-camera`, which has no hardware driver yet.

#### Host checks

```sh
PYTHONPATH=scripts tools/marble-build/venv/bin/python -m unittest \
  scripts/test_marble_sources.py \
  scripts/tests/test_appleauth.py \
  scripts/test_fairplay_pager.py \
  scripts/test_boot_bindfs_mounts.py \
  scripts/test_marble_wan.py \
  scripts/test_marble_nas.py \
  scripts/tests/test_apfs_seal.py
tools/marble-build/venv/bin/python scripts/tests/check_marble_sensors.py
tools/marble-build/venv/bin/python scripts/tests/check_marble_cpu_dvfs_policy.py
tools/marble-build/venv/bin/python scripts/tests/check_marble_display_features.py
tools/marble-build/venv/bin/python scripts/tests/check_media_gnss_probes.py
tools/marble-build/venv/bin/python scripts/tests/check_roothide_policy.py
tools/marble-build/venv/bin/python scripts/check_charging.py
tools/marble-build/venv/bin/python scripts/test_apple_usb_cable.py
tools/marble-build/venv/bin/python scripts/tests/check_marble_charge_source.py
tools/marble-build/venv/bin/python scripts/tests/check_camera_capture.py
```

Verify camera wiring against the pinned vendor DT repo with `python3 scripts/tests/check_camera_wiring.py <device-tree repo path>`.

## Setup, Build, and Flashing

### 1. Remotes and Companion Sources

Configure the `UniXNU-fuxi` reference remote and pinned `QcomSdx70Baseband` commit:

```sh
git remote add upstream https://github.com/UniXNU/UniXNU-fuxi.git
git fetch --no-tags upstream
git clone https://github.com/UniXNU/QcomSdx70Baseband.git work/upstream/QcomSdx70Baseband
git -C work/upstream/QcomSdx70Baseband fetch origin e177c44b1c79b9c2d82dd8776ed8acca91cc8973
```

Board IPA, audio, and IMS also use `work/upstream/QcomBaseband-marble` and `work/upstream/unixnu-xigua` (override with `MARBLE_QCOM_BASEBAND`, `MARBLE_XIGUA`, `MARBLE_SDX70`). Voice calibration lives under `cache/marble-voice-local/packs` (`MARBLE_VOICE_DIR`; sibling `vendor_acdb/` holds `Forte_acdb_cal.acdb`). UI DT lives under `cache/device-identity/d37`.

### 2. Host Prerequisites and Reference Inputs

- macOS with Xcode and iPhoneOS SDK, Python 3.11+, Homebrew LLVM, LLD, `dtc`, `mtools`, Rust `1.98.0` + `rust-src`, `libusb`, Android Platform Tools, and workspace `tools/marble-build/venv`.
- Download and verify the `24B119` kernel reference set plus `24C101` DT and static trust cache:

```sh
python3 scripts/prepare_apple_inputs.py
```

- Firmware builds run `scripts/prepare_firmware.py` (links LLVM tools into `tools/marble-build/bin` and builds Mu_Basecore BaseTools) and `scripts/build_firmware.py` (`MarblePkg/MarbleBoot.dsc` and `marblePkg/marble.dsc` `SILICIUM_UEFI.fd`).
- QcomIris Linux dependencies are checked and verified against `shared/sources/QcomIris/tools/source-lock.json` during the build.
- Standalone Linux XNU check (does not produce a bootable image or SDK): `bash scripts/build_xnu_objects.sh /tmp/marble-objects` (needs `/opt/unixnu-linux`, sibling `UniXNU`, and Apple repos under `../upstream` or `MARBLE_REFER`: `xnu-12377.121.6`, `xnu-8796.101.5`, `AvailabilityVersions`, `libdispatch`, `libplatform`).

### 3. Local Inputs (`outputs/UniXNU_marble/inputs/`)

| Path under `inputs/` | Content |
| --- | --- |
| `sdk/` | XNU source and release build tree, exports, kernel collection, board compile records, sensor registry |
| `kernel/` | XNU `core.a` and optional board static libraries (`libMarbleBoot.a` generated when absent) |
| `system/ipsw/` | System disk, device tree, and system trust cache (`OS.sealed` records the sealed OS volume, root hash, snapshot, and zero extents) |
| `system/os`, `system/cryptex` | Links to mounted volume roots |
| `system/libraries.json`, `system/dyld-pins.json` | System Metal library index and dyld cache data |
| `runtime/` | Matching `runtime.gpuaddon`, `owner.trustcache`, and `report.json` |
| `mesa-source`, `mesa-build`, `mesa-host` | Mesa source, device libraries, and host libraries |
| `firmware/` | `adsp2.mbn`, `slpi2.mbn`, `video/vpu20_4v.mbn` (`firmware/video/manifest.json`), `bluetooth/` (`firmware/bluetooth/manifest.json`) |
| `ssh/` | Optional `id_ed25519.pub`, `dropbear.tar.bz2`, `dash.tar.gz` |
| `board.json`, `identity.adt` | Install data and local identity (stay local) |

### 4. Build

Run from the workspace root (`./marble build --bluetooth` first runs `python3 shared/sources/QcaBluetooth/tools/prepare-linux.py`; re-run `./marble build` to restore default `bluetooth=0`):

```sh
./marble build
./marble build --bluetooth
./marble
```

| Path | Purpose |
| --- | --- |
| `work/UniXNU-marble` | Device code, board configuration, firmware, and patches |
| `work/upstream/NativeMetal` | Metal, AIR, IR3, PM4, and XNU submission code |
| `outputs/UniXNU_marble/inputs` | Local SDK, system volumes, firmware, identity, and runtime resources |
| `outputs/UniXNU_marble/build` | Intermediate files, shader caches, and packaging directory |
| `outputs/UniXNU_marble/development/marble.img` | Fastboot boot and flash image |
| `outputs/UniXNU_marble/development/kernel.macho` | Matching kernel for symbolication and debugging |
| `outputs/UniXNU_marble/development/image.json` | Image, boot arguments, system volumes, and hardware metadata |

### 5. First System Volume Install

Build and write the single-container dual-volume APFS (`disk1s1` sealed OS `role=0x1`, `disk1s2` unencrypted Data `role=0x40` via `/filesystems/DoNotUseSEP`) plus two-window `SHNGROOT` (`SystemOS`, `KernelSeed`). This overwrites `unixnu` (pass `--replace-layout` when migrating from the old three-window layout):

```sh
python3 scripts/make_combined_apfs.py \
  --os-image outputs/UniXNU_marble/inputs/system/ipsw/141-82131-106.sealed.dmg \
  --template-os-image outputs/UniXNU_marble/inputs/system/ipsw/141-82131-106.dmg \
  --gib 73 --uuid 1638291E-1779-42CC-BB9D-6C19D814759A \
  --out combined.img --json combined.json
python3 scripts/install_system.py --serial "$serial" --new-data combined.img combined.json --write
```

### 6. Boot, Flash, and Recovery

Keep a fresh output directory for every boot log capture and compare logs only from the same boot.

```sh
# Enter bootloader over RootStage2 and temporarily boot
./marble bootloader
./marble boot

# Persistent slot-B flash (overwrites boot_b; requires matching OS/Data volumes)
serial=$(fastboot devices | awk '$2 == "fastboot" {print $1}')
fastboot -s "$serial" flash boot_b outputs/UniXNU_marble/development/marble.img &&
fastboot -s "$serial" set_active b &&
fastboot -s "$serial" reboot
```

In 8-core Apple USB mode (`rootstage-runtime-usb=1`, `cpus=8`), install `libimobiledevice` and use `./marble bootloader --from-apple` or `./marble boot --from-apple` (requires a responsive pairing service).

For OrangeFox R12.0 (dual-boot with Android on slot A, UniXNU on slot B), keep `boot_a`: run `adb reboot recovery` from Android, or from Fastboot verify `fastboot getvar product` and `fastboot getvar current-slot`, run `fastboot set_active a`, then `fastboot reboot recovery`. Exit via "Reboot → System" or `adb shell twrp reboot system` so `misc` clears `boot-recovery`.

## Record and License

Subsystem configuration lives in [board.toml](board.toml), [profiles/system.json](profiles/system.json), [profiles/os/kernel/profile.toml](profiles/os/kernel/profile.toml), and [profiles/storage.json](profiles/storage.json). Origins and revisions are tracked in [source_origins.json](source_origins.json), [upstream_revisions.json](upstream_revisions.json), and [package/xigua/UPSTREAM.json](package/xigua/UPSTREAM.json). Build entry point: [scripts/build_device.py](scripts/build_device.py). Licensed under [BSD-2-Clause-Patent](LICENSE).
