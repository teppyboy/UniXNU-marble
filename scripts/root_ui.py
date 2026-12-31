#!/usr/bin/env python3
"""Control live iOS input and capture scanout through the resident RootStage service."""
import argparse
import json
import re
from pathlib import Path
import struct
import time
import zlib

from root_control import RootUsb
from capture_resident import RetainedKernel, kernel_symbols, png_chunk


def memory_for(channel, symbols):
    if channel.command('getvar:phase') == 'firmware':
        return RetainedKernel(channel)
    base, size = (int(v, 16) for v in channel.command('getvar:kernel-memory').split(':'))
    memory = object.__new__(RetainedKernel)
    memory.channel, memory.base, memory.size = channel, base, size
    channel.command('oem firmware-log')
    log = channel.read_back().decode('utf-16-le', errors='replace').split('\0')[0]
    matches = re.findall(r'args=0x([0-9A-Fa-f]+)', log)
    if not matches:
        raise RuntimeError('Missing kernel boot arguments')
    virtual, physical = struct.unpack('<QQ', memory.physical(int(matches[-1], 16) + 8, 16))
    address = physical + symbols['_cpu_ttep'] - virtual
    memory.ttbr1 = int.from_bytes(memory.physical(address, 8), 'little')
    memory.bits, memory.tcr, memory.tables = 38, 17 | (26 << 16), {}
    if not memory.ttbr1:
        raise RuntimeError('Live kernel translation root is zero')
    for bits in (39, 36, 38, 40, 42, 47):
        memory.bits = bits
        try:
            if memory.translate(symbols['_cpu_ttep']) == address:
                break
        except ValueError:
            continue
    else:
        raise RuntimeError('Cannot resolve live kernel page table')
    return memory


class RootUI:
    def __init__(self, channel):
        self.channel = channel
        if channel.command('getvar:phase') != 'kernel':
            raise RuntimeError('Input requires the running kernel')
        if 'input-control' not in channel.command('getvar:features').split(','):
            raise RuntimeError('Firmware input-control capability is absent')

    def wait_idle(self, seconds=3):
        deadline = time.monotonic() + seconds
        while int(self.channel.command('getvar:control'), 16):
            if time.monotonic() >= deadline:
                raise TimeoutError('Kernel input acknowledgement timed out')
            time.sleep(0.001)

    def input(self, operation, x=0, y=0):
        if not 0 <= x < 1080 or not 0 <= y < 2400:
            raise ValueError('Input coordinate outside 1080x2400')
        self.wait_idle()
        self._send_input(operation, x, y)

    def _send_input(self, operation, x, y):
        self.channel.command(f'oem input:{operation:02x}:{x:04x}:{y:04x}')

    def contact(self, x, y, active):
        self.input(2 if active else 3, x, y)

    def tap(self, x, y):
        self.input(1, x, y)
        self.wait_idle()

    def swipe(self, x, y, to_x, to_y, duration_ms, hold_ms=0):
        if not 0 <= to_x < 1080 or not 0 <= to_y < 2400 or not 0 <= x < 1080 or not 0 <= y < 2400:
            raise ValueError('Input coordinate outside 1080x2400')
        if duration_ms <= 0 or hold_ms < 0:
            raise ValueError('Invalid swipe duration or hold')
        # The resident USB mailbox accepts one report at a time. Schedule
        # positions from elapsed time, never replay stale points after an ACK.
        period = 1 / 120
        duration = duration_ms / 1000
        sent = []
        self.wait_idle()
        try:
            began = time.monotonic()
            self._send_input(2, x, y)
            sent.append(began)
            while True:
                due = min(began + duration, sent[-1] + period)
                self.wait_idle()
                delay = due - time.monotonic()
                if delay > 0:
                    time.sleep(delay)
                now = time.monotonic()
                progress = 1.0 if now >= began + duration else (now - began) / duration
                px = round(x + (to_x - x) * progress)
                py = round(y + (to_y - y) * progress)
                self._send_input(2, px, py)
                sent.append(now)
                if progress >= 1.0:
                    break
            if hold_ms:
                # Stationary contact reports let gesture velocity decay while
                # the finger rests, as in the touch controller's frame stream.
                deadline = time.monotonic() + hold_ms/1000
                while time.monotonic() < deadline:
                    self.contact(to_x, to_y, True)
                    time.sleep(max(0, min(.016, deadline - time.monotonic())))
        finally:
            self.contact(to_x, to_y, False)
            self.wait_idle()

        gaps = [(b - a) * 1000 for a, b in zip(sent, sent[1:])]
        return dict(requested_ms=duration_ms, motion_ms=round((sent[-1] - began) * 1000, 2),
                    reports=len(sent), max_send_gap_ms=round(max(gaps), 2),
                    gaps_over_two_frames=sum(gap > 2000 / 120 for gap in gaps))

    def screenshot(self, kernel, output, prelink_tools=None):
        self.input(4)
        self.wait_idle()
        symbols = kernel_symbols(kernel, prelink_tools)
        memory = memory_for(self.channel, symbols)
        width, height, stride = struct.unpack('<3I', memory.read(symbols['_marble_display_geometry'], 12))
        pixels = int.from_bytes(memory.read(symbols['_marble_display_pixels'], 8), 'little')
        if not pixels or not 0 < width <= 1080 or not 0 < height <= 2400 or stride < width*4:
            raise RuntimeError('Live display geometry is unavailable')
        raw = memory.read(pixels, stride*height)
        rows = bytearray()
        for y in range(height):
            source = raw[y*stride:y*stride+width*4]
            row = bytearray(width*3)
            row[0::3], row[1::3], row[2::3] = source[2::4], source[1::4], source[0::4]
            rows.extend(b'\0' + row)
        png = b'\x89PNG\r\n\x1a\n' + png_chunk(b'IHDR', struct.pack('>2I5B', width, height, 8, 2, 0, 0, 0))
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(png + png_chunk(b'IDAT', zlib.compress(rows)) + png_chunk(b'IEND', b''))
        return dict(output=str(output), width=width, height=height)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['tap', 'swipe', 'longpress', 'home', 'switcher', 'screen', 'manual-lock', 'side-button'])
    parser.add_argument('--x', type=int)
    parser.add_argument('--y', type=int)
    parser.add_argument('--to-x', type=int)
    parser.add_argument('--to-y', type=int)
    parser.add_argument('--duration-ms', type=int, default=400)
    parser.add_argument('--hold-ms', type=int, default=800)
    parser.add_argument('--kernel', type=Path)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--prelink-tools', type=Path)
    args = parser.parse_args()
    c = RootUsb(timeout_ms=5000)
    try:
        ui = RootUI(c)
        if args.command == 'screen':
            if args.kernel is None or args.output is None:
                parser.error('screen requires --kernel and --output')
            prelink_tools = args.prelink_tools
            if prelink_tools is None:
                bundled = Path(__file__).resolve().parents[1] / 'shared/sources/XnuPrelink'
                if bundled.is_dir():
                    prelink_tools = bundled
            print(json.dumps(ui.screenshot(args.kernel.resolve(), args.output.resolve(), prelink_tools)))
        elif args.command in ('manual-lock', 'side-button'):
            # A SpringBoard lock simulation does not promote a retained
            # background wake. Only the HID side key is a user wake source.
            ui.input(5, 2 if args.command == 'side-button' else 1, 1)
            ui.wait_idle()
        elif args.command in ('home', 'switcher'):
            ui.swipe(540, 2385, 540, 1400, 400, args.hold_ms if args.command == 'switcher' else 0)
        elif args.command == 'swipe':
            if None in (args.x, args.y, args.to_x, args.to_y):
                parser.error('swipe requires start and end coordinates')
            print(json.dumps(ui.swipe(args.x, args.y, args.to_x, args.to_y, args.duration_ms)))
        elif args.command == 'longpress':
            if None in (args.x, args.y):
                parser.error('longpress requires --x and --y')
            ui.contact(args.x, args.y, True)
            time.sleep(args.hold_ms/1000)
            ui.contact(args.x, args.y, False)
            ui.wait_idle()
        else:
            if None in (args.x, args.y):
                parser.error('tap requires --x and --y')
            ui.tap(args.x, args.y)
    finally:
        c.close()


if __name__ == '__main__':
    main()
