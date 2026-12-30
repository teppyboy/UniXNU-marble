#!/usr/bin/env python3
"""marble 开发版构建与 RootStage 启动工具。"""
import argparse
import fcntl
import plistlib
import subprocess
import tempfile
import time
from pathlib import Path

from target import BUILD, IMAGE, OUTPUT, SYSTEM, WORKSPACE

PACKAGE = BUILD / 'package'
SCRIPTS = Path(__file__).resolve().parent
PYTHON = WORKSPACE / 'tools/marble-build/venv/bin/python'


def status():
    print(f"marble 开发版 · iOS {SYSTEM['version']} · RootStage")
    if (OUTPUT / IMAGE).is_file():
        print('启动镜像', OUTPUT / IMAGE)
        print('内核', OUTPUT / 'kernel.macho')
    else:
        print('构建命令  ./marble build')


def build_tool_errors():
    errors = []
    try:
        sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'],
                                      text=True, stderr=subprocess.DEVNULL).strip()
        if not sdk or not (Path(sdk) / 'System/Library/Frameworks/Foundation.framework/Headers/Foundation.h').is_file():
            errors.append('iphoneos SDK: Foundation.framework')
    except (OSError, subprocess.CalledProcessError):
        errors.append('xcrun --sdk iphoneos')
    # Linux XNU host tools may include a no-op codesign that accepts every file.
    with tempfile.TemporaryDirectory() as tmp:
        probe = Path(tmp) / 'unsigned.txt'
        probe.write_text('unsigned')
        try:
            result = subprocess.run(['codesign', '--verify', '--strict', probe],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            if not result.returncode:
                errors.append('codesign: accepted unsigned input')
        except OSError:
            errors.append('codesign: unavailable')
    return errors


def system_volume_errors(os_volume, cache):
    errors = []
    plist = os_volume / 'System/Library/CoreServices/SystemVersion.plist'
    expected = SYSTEM['version'], SYSTEM['build']
    try:
        info = plistlib.loads(plist.read_bytes())
    except Exception:  # plistlib can also raise XML and binary parser errors.
        info = None
    if not isinstance(info, dict):
        errors.append(f'{plist}: 无法读取系统版本，请检查 OS 卷')
    else:
        actual = info.get('ProductVersion'), info.get('ProductBuildVersion')
        if actual != expected:
            errors.append(f'{plist}: 需要 iOS {expected[0]} ({expected[1]})，实际为 {actual[0]} ({actual[1]})')

    for arch in ('arm64e', 'arm64'):
        path = cache / f'dyld_shared_cache_{arch}'
        try:
            if path.is_file():
                with path.open('rb') as stream:
                    if stream.read(16) == f'dyld_v1{arch:>8}\0'.encode():
                        break
        except OSError:
            continue
    else:
        errors.append(f'{cache}: 未找到有效的 dyld_shared_cache_arm64[e]，请检查 Cryptex 卷')
    return errors


def check_build_inputs():
    from target import DYLD_CACHE, INPUTS, OS_VOLUME, storage
    files = ('sdk/marble-boot/obj/MarbleCpu.command.json', 'sdk/sensor-work/registry/vendor.bin',
             'runtime/runtime.gpuaddon', 'runtime/owner.trustcache', 'runtime/report.json',
             'firmware/adsp2.mbn', 'firmware/slpi2.mbn', 'board.json', 'identity.adt')
    files += ('sdk/kernelcache.decompressed',)
    for image in SYSTEM['images'].values():
        files += ('system/' + image['path'],)
        sealed = image.get('sealed')
        if sealed:
            files += ('system/' + sealed['path'], 'system/' + sealed['metadata'])
    files += tuple('system/ipsw/' + name for name in SYSTEM['sha256'])
    missing = [name for name in files if not (INPUTS / name).is_file()]
    errors = system_volume_errors(OS_VOLUME, DYLD_CACHE) + build_tool_errors()
    if 'board.json' not in missing:
        try:
            storage()
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
            errors.append('board.json: 请检查安装数据与存储配置是否有效且一致')
    if missing:
        errors.insert(0, f'缺少本机构建输入（请参阅 README.md）：{INPUTS}\n  ' + '\n  '.join(missing))
    if errors:
        raise SystemExit('\n'.join(errors))


def fastboot_devices(timeout=8):
    lines = subprocess.check_output(['fastboot', 'devices'], text=True, timeout=timeout).splitlines()
    return [line.split()[0] for line in lines if line.strip()]


def fastboot_var(serial, key, timeout=4):
    info = subprocess.check_output(['fastboot', '-s', serial, 'getvar', key], stderr=subprocess.STDOUT,
                                   text=True, timeout=timeout)
    for line in info.splitlines():
        if line.startswith(key + ':'):
            return line.partition(':')[2].strip()
    raise RuntimeError(f'Fastboot 缺少 {key} 响应')


def bootloader(from_apple=False):
    """Match the installed board. RootUsb checks the RootStage2 protocol."""
    from adt import read_adt
    from target import INPUTS
    tree, _ = read_adt((INPUTS / 'identity.adt').read_bytes())
    chosen = next(n[0] for n in tree[1] if n[0].get('name') == b'chosen\0')
    serial = format(int.from_bytes(chosen['unique-chip-id'], 'little'), 'x')
    if from_apple:
        subprocess.run([PYTHON, SCRIPTS / 'apple_restart.py'], check=True)
    elif serial not in fastboot_devices():
        subprocess.run([PYTHON, SCRIPTS / 'root_control.py', 'reboot-bootloader'], check=True)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if serial in fastboot_devices():
            if fastboot_var(serial, 'product') != 'marble' or fastboot_var(serial, 'is-userspace') != 'no':
                raise SystemExit('请连接 marble 引导加载器 Fastboot')
            return serial
        time.sleep(0.25)
    raise SystemExit('连接 marble Fastboot 超时')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action')
    sub.add_parser('status', help='显示开发版镜像路径')
    build_parser = sub.add_parser('build', help='编译内核、NativeMetal 和系统服务，生成开发版镜像')
    build_parser.add_argument('--bluetooth', action='store_true', help='启用实验性蓝牙开发配置')
    runtime_parser = sub.add_parser('runtime', help='从板级源码生成首套运行资源')
    runtime_parser.add_argument('--bluetooth', action='store_true', help='启用实验性蓝牙开发配置')
    loader = sub.add_parser('bootloader', help='从 RootStage 进入引导加载器 Fastboot')
    boot = sub.add_parser('boot', help='通过 Fastboot 临时启动开发版')
    for command in (loader, boot):
        command.add_argument('--from-apple', action='store_true', help='通过配对的 Apple USB 重启并等待 RootStage 固件返回')
    d = sub.add_parser('debug', help='查看连接、检查进程、接收和归档 Apple 系统日志')
    d.add_argument('task', nargs='?', choices=('status', 'probe', 'follow', 'archive'), default='status')
    d.add_argument('--via', choices=('auto', 'usb', 'wifi'), default='auto')
    d.add_argument('--kernel', action='store_true', help='筛选内核消息')
    d.add_argument('--seconds', type=int, default=0, help='跟踪时长或归档回溯秒数，默认持续跟踪或回溯 120 秒')
    d.add_argument('--output', type=Path, help='接收日志归档的新文件路径')
    args = parser.parse_args()
    if args.action in (None, 'status'):
        return status()
    if args.action == 'debug':
        from marble_debug import debug
        if args.task in ('follow', 'archive'):
            import signal

            # Unwind the capture context even when the terminal closes or
            # a supervisor stops just the parent of idevicesyslog.
            def stop_capture(signum, frame):
                raise SystemExit(128 + signum)

            for signum in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
                signal.signal(signum, stop_capture)
        return debug(args, PACKAGE, fastboot_devices, fastboot_var)
    BUILD.mkdir(parents=True, exist_ok=True)
    with (BUILD / 'marble.lock').open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        if args.action == 'build':
            check_build_inputs()
            from build_device import build
            return build(bluetooth=args.bluetooth)
        if args.action == 'runtime':
            from build_device import build_first_runtime
            return build_first_runtime(bluetooth=args.bluetooth)
        if not (OUTPUT / IMAGE).is_file():
            raise SystemExit('请运行 ./marble build')
        serial = bootloader(args.from_apple)
        if args.action == 'boot':
            subprocess.run(['fastboot', '-s', serial, 'boot', OUTPUT / IMAGE], check=True)
        else:
            print('Fastboot', serial)


if __name__ == '__main__':
    main()
