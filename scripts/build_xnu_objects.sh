#!/usr/bin/env bash
# Build standalone board objects, never a replacement for the RELEASE SDK.
set -euo pipefail
board=$(cd "$(dirname "$0")/.." && pwd)
base=$board/../UniXNU
refs=${MARBLE_REFER:-$board/../upstream}
tools=${UNIXNU_TOOLCHAIN:-/opt/unixnu-linux}
jobs=${JOBS:-8}
mkdir "${1:?usage: build_xnu_objects.sh NEW_DIRECTORY}"
cd "$1"
export ROOT=$PWD
mkdir -p .cache/xnu-work refer scripts/linux drivers
extract() {
    mkdir -p "$3"
    git -C "$1" archive "$2" -- "${@:4}" | tar -xf - -C "$3"
}
extract "$base" 58fd80fd6f5561f0a1e7397f4828f250f798989c . scripts/linux scripts/kernel_target.py patches/xnu-12377 feeds.toml
extract "$refs/xnu-12377.121.6" ac9718fb1af618d5ce8678d0dc6e8a58f252216f .cache/xnu-work
extract "$refs/xnu-8796.101.5" aca3beaa3dfbd42498b42c5e5ce20a938e6554e5 .cache/xnu-work EXTERNAL_HEADERS/TrustCache
for name in AvailabilityVersions libplatform libdispatch; do
    rev=$(python3 - "$name" <<'PY'
import sys, tomllib
with open('feeds.toml','rb') as f:
    print(next(s['commit'] for s in tomllib.load(f)['source'] if s['name']==sys.argv[1]))
PY
)
    extract "$refs/$name" "$rev" "refer/$name"
done
for patch in bcm2837-machine-config no-apple-cpu-counters arm64-bcm2837-16k-option; do
    git -C .cache/xnu-work apply "$ROOT/patches/xnu-12377/$patch.patch"
done
python3 scripts/linux/prepare-xnu.py source
export CLT_PREFIX=$tools/CommandLineTools/usr XCTOOLCHAIN_PREFIX=$tools/XcodeDefault.xctoolchain/usr
export PATH=$CLT_PREFIX/bin:$tools/bin:$PATH XNU_TOOLCHAIN_BIN="$CLT_PREFIX/bin $XCTOOLCHAIN_PREFIX/bin"
export UNIXNU_SDKROOT=$ROOT/.cache/fakeroot UNIXNU_SDK_VERSION=27.2 DARWIN_TRIPLE=arm64e-apple-ios27.2
export UNIXNU_XNU_ARCH=arm64e UNIXNU_IOS_VERSION=27.2
export UNIXNU_PLATFORM_PATH=$UNIXNU_SDKROOT/Platforms/iPhoneOS.platform
make -C refer/AvailabilityVersions install -j"$jobs" OBJROOT="$ROOT/build/availability" \
    SYMROOT="$ROOT/build/availability" DSTROOT="$UNIXNU_SDKROOT" CMAKE="$(command -v cmake)" NINJA="$(command -v ninja)"
k=$UNIXNU_SDKROOT/System/Library/Frameworks/Kernel.framework
inc=$UNIXNU_SDKROOT/usr/local/include
mkdir -p "$inc/os" "$inc/kernel" "$k/Versions/A/PrivateHeaders/platform" build/xnu/obj/EXPORT_HDRS/libsa
cp -R refer/libplatform/{include,private}/. "$inc/"
cp -R refer/libplatform/private/platform/. "$k/Versions/A/PrivateHeaders/platform/"
for h in refer/libdispatch/os/*.h; do
    unifdef -DKERNEL=1 -DOS_FIREHOSE_SPI=1 -DOS_VOUCHER_ACTIVITY_SPI_TYPES=1 \
        -UOS_VOUCHER_ACTIVITY_SPI "$h" > "$inc/os/${h##*/}" || test $? = 1
done
export XNU_AVAILABILITY_PL=$UNIXNU_SDKROOT/usr/local/libexec/availability.pl PLATFORM=iPhoneOS
export HOST_CC=$CLT_PREFIX/bin/xnu-host-cc MIGCOM=$CLT_PREFIX/libexec/migcom KERNEL_SDKROOT=$UNIXNU_SDKROOT
x=$ROOT/.cache/xnu-work
make -C "$x" installhdrs SDKROOT=macosx ARCH_CONFIGS=ARM64 MACHINE_CONFIGS=BCM2837 \
    KERNEL_CONFIGS=RELEASE RC_DARWIN_KERNEL_VERSION=25.5.0 RC_ProjectSourceVersion=12377.121.6 \
    ARCH_STRING_FOR_CURRENT_MACHINE_CONFIG=arm64e CFLAGS_EXTRA=-DXNU_ARM64_16K_PAGES=1 \
    MAKEJOBS=-j"$jobs" OBJROOT="$ROOT/build/xnu/obj" SYMROOT="$ROOT/build/xnu/sym" DSTROOT="$KERNEL_SDKROOT" \
    TIGHTBEAMC=tightbeamc-not-supported BUILD_DSYM=0 MEMORY_SIZE="$(( $(getconf _PHYS_PAGES) * $(getconf PAGE_SIZE) ))" \
    SYSCTL_HW_PHYSICALCPU="$jobs" SYSCTL_HW_LOGICALCPU="$jobs"
src=$board/shared/sources
python3 "$src/QcaBluetooth/tools/prepare-linux.py"
python3 "$src/QcomIris/tools/fetch-sources.py"
PYTHONPATH="$board/scripts" python3 -c 'from marble_panel_commands import Path,generate; generate(Path("drivers"))'
cxx=$tools/llvm/bin/clang++
flags=(-target "$DARWIN_TRIPLE" -mkernel -ffreestanding -fno-exceptions -fno-rtti -nostdinc -std=gnu++17
    -DKERNEL -DKERNEL_PRIVATE -DAPPLE -DXNU_KERNEL_PRIVATE -DPRIVATE -D__ARM64_ARCH_8__
    -DARM64_BOARD_CONFIG_BCM2837 -DXNU_ARM64_16K_PAGES=1 -DMARBLE_BLUETOOTH=1 -O2
    -I"$x/osfmk" -I"$k/PrivateHeaders" -I"$k/Headers" -I"$inc" -I"$UNIXNU_SDKROOT/usr/include"
    -I"$x"/{bsd,pexpert,EXTERNAL_HEADERS,iokit,libkern} -isystem "$("$cxx" -print-resource-dir)/include"
    -include pexpert/arm64/board_config.h -I"$board/package/MarblePkg/Include" -I"$board/package" -Idrivers
    -I"$src"/{GopFramebuffer,ArmSmmu4K,Ath12kWifi/include,Adreno740,AdrenoFirmware,AdrenoPM4,QcomGeniSpi}
    -I"$src/QcaBluetooth"/{include,src,shim,out/linux} -I"$src/QcomIris"/{include,shim,kernel,deps/linux/drivers/media/platform/qcom/iris})
"$cxx" "${flags[@]}" -x c++ -fsyntax-only - <<'CPP'
#include <arm64/proc_reg.h>
static_assert(ARM_PGSHIFT == 14 && MAX_CPUS == 8);
CPP
units=(Adreno Adsp BatteryProbe Bluetooth BootWatchdog Buttons Charging Cpu Gmu Gpu Haptics HapticsRuntime
       Hid18 NativePanel Panel PerfHud Pmgr Scanout Touch Video VideoToolbox Wifi WifiRuntime)
for unit in "${units[@]}"; do
    name=Marble$unit
    "$cxx" "${flags[@]}" -c "$board/package/$name.cpp" -o "drivers/$name.o" 2>"drivers/$name.log" || {
        tail -60 "drivers/$name.log" >&2; exit 1;
    }
done
PYTHONPATH=scripts python3 - "${units[@]}" <<'PY'
from pathlib import Path
import sys
from kernel_target import check_object
for unit in sys.argv[1:]:
    path = Path('drivers') / f'Marble{unit}.o'
    check_object(path.read_bytes(), str(path))
print(f'Checked {len(sys.argv)-1} standalone arm64e objects; no kernel link performed')
PY
