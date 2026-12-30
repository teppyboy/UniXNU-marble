"""Return from paired Apple USB to the marble bootloader."""
import subprocess
import sys
import time
from target import BUILD


def restart_apple():
    """Return an identified, paired USB device to its own firmware exactly once."""
    from uuid import UUID
    import usb.backend.libusb1
    import usb.core
    from marble_debug import board_udid, usb_properties
    from root_control import RootUsb

    udid = board_udid(BUILD / 'package')
    if subprocess.check_output(['idevice_id', '-l'], text=True, timeout=4).splitlines() != [udid]:
        raise SystemExit('请只连接与本机开发版匹配的 Apple USB 设备')
    props = usb_properties(udid, 'usb')
    for key in ('NativeKernelUUID', 'NativeBootSessionUUID'):
        try:
            if not UUID(str(props.get(key))).int:
                raise ValueError
        except ValueError:
            raise SystemExit('无法确认 UniXNU 内核和启动会话') from None

    backend = usb.backend.libusb1.get_backend(find_library=lambda _: '/opt/homebrew/lib/libusb-1.0.dylib')
    ports = [(dev.bus, dev.port_numbers) for dev in usb.core.find(
        find_all=True, idVendor=0x05ac, backend=backend) if dev.product == 'iPhone']
    if len(ports) != 1 or not ports[0][1]:
        raise SystemExit('无法唯一确定 marble 的 USB 端口')
    try:
        subprocess.run(['idevicediagnostics', '-u', udid, 'restart'], check=True, timeout=10)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError):
        print('重启应答中断，等待同一端口返回，不重发命令', file=sys.stderr)

    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        time.sleep(0.5)
        dev = usb.core.find(idVendor=0x18d1, idProduct=0xd00d, backend=backend,
                            custom_match=lambda d: (d.bus, d.port_numbers) == ports[0])
        if dev is None:
            continue
        try:
            if dev.serial_number != 'marble':
                continue
            channel = RootUsb(device=dev, timeout_ms=2000)
        except (usb.core.USBError, RuntimeError, ValueError):
            continue
        try:
            if (channel.command('getvar:phase') != 'firmware' or
                    int(channel.command('getvar:returns'), 16) < 1):
                continue
            channel.command('reboot-bootloader')
            return
        finally:
            channel.close()
    raise SystemExit('等待 marble 返回 RootStage 固件超时')


if __name__ == '__main__':
    restart_apple()
