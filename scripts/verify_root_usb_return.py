#!/usr/bin/env python3
"""Find marble's resident return and verify USB across an idle interval."""
import argparse
import json
from pathlib import Path
import time

import usb.backend.libusb1
import usb.core
import usb.util

from root_control import RootUsb
from capture_resident import capture


def verify(kernel, output, timeout=180, hold=90, settle=45):
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        raise FileExistsError(f'Use an empty verification directory: {output}')
    report_path = output / 'usb-verification.json'
    report_path.touch(exist_ok=False)
    began = time.monotonic()
    report: dict = {'completed': False, 'observations': [], 'communication': []}
    channel = None

    def save():
        report_path.write_text(json.dumps(report, indent=2) + '\n')

    backend = usb.backend.libusb1.get_backend(
        find_library=lambda _: '/opt/homebrew/lib/libusb-1.0.dylib')
    try:
        previous = None
        while time.monotonic() - began < timeout:
            state = []
            matches = []
            unresolved = False
            try:
                devices = list(usb.core.find(find_all=True, idVendor=0x18d1, backend=backend))
            except usb.core.USBError as error:
                state.append({'enumerating': str(error)})
                devices = []
            for device in devices:
                try:
                    serial = device.serial_number
                except (ValueError, usb.core.USBError) as error:
                    unresolved |= device.idProduct == 0xd00d
                    state.append(dict(pid=f'{device.idProduct:04x}', enumerating=str(error)))
                    usb.util.dispose_resources(device)
                    continue
                state.append(dict(pid=f'{device.idProduct:04x}', serial=serial))
                if device.idProduct == 0xd00d and serial == 'marble':
                    matches.append(device)
                else:
                    usb.util.dispose_resources(device)
            if len(matches) > 1 or unresolved:
                for device in matches:
                    usb.util.dispose_resources(device)
                if len(matches) > 1:
                    raise RuntimeError('Multiple matching RootStage devices')
                matches.clear()
            if state != previous:
                report['observations'].append(dict(seconds=time.monotonic()-began, devices=state))
                print(json.dumps(report['observations'][-1]), flush=True)
                previous = state
                save()
            # The loader exposes the same descriptors before entering XNU.
            # Give the UFS boot its handoff interval before issuing commands.
            elapsed = time.monotonic() - began
            if matches and settle <= elapsed < timeout:
                # Retry only the read-only handshake; capture may already have sent OEM commands.
                try:
                    remaining_ms = max(1, int((timeout - elapsed) * 1000))
                    channel = RootUsb(device=matches[0], timeout_ms=min(5000, remaining_ms))
                    returns = int(channel.command('getvar:returns'), 16)
                except (RuntimeError, ValueError, usb.core.USBError) as error:
                    report['observations'].append({'seconds': elapsed, 'probe_error': str(error)})
                    save()
                else:
                    if returns and time.monotonic() - began < timeout:
                        matches[0].default_timeout = 5000
                        break
                if channel is not None:
                    channel.close()
                    channel = None
            elif matches:
                usb.util.dispose_resources(matches[0])
            time.sleep(max(0, min(5, timeout - (time.monotonic() - began))))
        else:
            raise TimeoutError('RootStage resident return deadline expired')

        capture_output = output / 'capture'
        capture_output.mkdir()
        report['capture'] = capture(channel, kernel, capture_output)
        held = time.monotonic()
        for at in (0, 15, 45, hold):
            delay = held + at - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            sample: dict = {'seconds': time.monotonic()-held}
            for key in ('version', 'returns', 'watchdog', 'kernel-memory'):
                sample[key] = channel.command('getvar:' + key)
            if sample['version'] != 'RootStage2' or int(sample['returns'], 16) != returns:
                raise RuntimeError('Resident session changed during the USB hold')
            report['communication'].append(sample)
            print(json.dumps(sample), flush=True)
            save()
        report['completed'] = report['capture']['completed']
        save()
        return report
    except Exception as error:
        report['error'] = f'{type(error).__name__}: {error}'
        save()
        raise
    finally:
        if channel is not None:
            channel.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--kernel', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--settle-seconds', type=int, default=45)
    args = parser.parse_args()
    verify(args.kernel.resolve(), args.output.resolve(), settle=args.settle_seconds)
