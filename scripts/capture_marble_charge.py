"""Read this boot's last 256 battery refreshes after reconnecting resident USB."""
import argparse
import csv
import struct
import sys
from pathlib import Path

from capture_resident import kernel_symbols
from root_control import RootUsb
from root_ui import memory_for
from target import OUTPUT


def history(memory, symbols):
    seq = symbols['_marble_charge_sequence']
    base = symbols['_marble_charge_history']
    for _ in range(3):
        end, = struct.unpack('<I', memory.read(seq, 4))
        data = memory.read(base, min(end, 256) * 64) if end else b''
        if memory.read(seq, 4) == struct.pack('<I', end):
            return [struct.unpack_from('<I13i2I', data, i % 256 * 64)
                    for i in range(max(0, end - 256), end)]
    raise RuntimeError('Battery history changed during capture')


def export(rows, stream):
    out = csv.writer(stream)
    out.writerow('uptime_ms soc temp_c battery_mv battery_ma usb_mv usb_ma icl_ua real_type '
                 'authentic pd_verified fg_fast auth_state result ucsi valid usb_w battery_w'.split())
    for row in rows:
        ms, soc, temp, mv, ma, usb_mv, usb_ma, *rest = row
        mask = row[-1]
        def has(*bits):
            return all(mask & (1 << bit) for bit in bits)
        usb = round(usb_mv * usb_ma / 1e6, 4) if has(7, 9, 10) else ''
        battery = round(mv * ma / 1e6, 4) if has(3, 4) else ''
        out.writerow([ms, soc if has(2) else '', temp / 100 if has(5) else '',
                      mv if has(3) else '', ma if has(4) else '', usb_mv if has(7, 9) else '',
                      usb_ma if has(7, 10) else '',
                      *[value if has(bit) else '' for value, bit in zip(rest, (17, 23, 24, 25, 30))],
                      *rest[5:], usb, battery])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kernel', type=Path, default=OUTPUT / 'kernel.macho',
                        help='symbols for the currently running resident image')
    args = parser.parse_args()
    symbols = kernel_symbols(args.kernel)
    channel = RootUsb()
    try:
        if channel.command("getvar:kernel-ready") != "ready":
            raise RuntimeError("Resident kernel is not ready")
        export(history(memory_for(channel, symbols), symbols), sys.stdout)
    finally:
        channel.close()
