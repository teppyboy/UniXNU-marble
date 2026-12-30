#!/usr/bin/env python3
"""Extract a time series from saved ioreg -r -c MarbleBattery -l -w0 snapshots."""
import argparse
import csv
import re
import sys
from pathlib import Path


def read_sample(path):
    text = path.read_text()
    values = dict(re.findall(r'^\s*"([A-Za-z0-9]+)" = (Yes|No|-?\d+)$', text, re.M))

    def number(key):
        if key not in values:
            return None
        n = int(values[key])
        return n - (1 << 64) if n >= 1 << 63 else n

    boot, updated = number('BootPathUpdated'), number('UpdateTime')
    if boot is None or updated is None:
        raise ValueError(f'{path} lacks battery timestamps')
    # The power and battery fields refer to the last completed refresh.
    # Panel/CPU properties are live reads and can differ at an edge.
    pickup = re.search(r'"MarblePickup" = <([0-9a-fA-F]{64})>', text)
    screen = int.from_bytes(bytes.fromhex(pickup[1])[-4:], 'little') if pickup else None
    charge = number('MarbleBatteryMilliwatts')
    usb = number('MarbleUSBInputMilliwatts')
    valid = values.get('MarblePowerValid') == 'Yes' and None not in (charge, usb)
    remaining = number('MarbleGaugeRemainingUAh')
    full = number('MarbleGaugeFullUAh')
    # The vendor debug worker uses FG1 RM/FCC. On marble XM 0x33
    # returns zero even on a charged cell. Ignore values retained after
    # a failed read: bits 26/27 identify this cycle's RM and FCC.
    status = re.search(r'"MarbleChargeStatus" = "[^"]*\bvalid=0x([0-9a-fA-F]+)', text)
    mask = int(status[1], 16) if status else None
    if mask is not None:
        if not mask & (1 << 26):
            remaining = None
        if not mask & (1 << 27):
            full = None
    ratio = None
    if full and full > 0 and remaining is not None and 0 <= remaining <= full:
        ratio = (remaining * 10000 // full) / 100
    return dict(boot_epoch=boot, update_epoch=updated, screen_at_read=screen,
                external=values.get('ExternalConnected'), system_pct=number('CurrentCapacity'),
                firmware_centi_pct=number('MarbleCapacityCentiPct'), rsoc_pct=number('MarbleGaugeRSOC'),
                remaining_uah=remaining, full_uah=full, monitor_deci_c=number('MarbleMonitorDeciC'),
                thermal_centi_c=number('MarbleThermalCentiC'),
                ratio_pct=ratio, counter_mah=number('MarbleChargeCounterMAh'),
                temp_centi_c=number('Temperature'), voltage_mv=number('Voltage'),
                current_ma=number('InstantAmperage'), net_battery_mw=charge if valid else None,
                usb_mw=usb if valid else None, estimated_load_mw=usb-charge if valid else None,
                blank_ack=number('MarblePanelBlankAck'), blank_updates=number('MarblePanelUpdates'),
                monitor_updates=number('MarbleMonitorUpdates'), monitor_errors=number('MarbleMonitorErrors'),
                notifications=number('MarbleBatteryNotifications'))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('files', nargs='+', type=Path)
    args = parser.parse_args()
    rows = {}
    for path in args.files:
        row = read_sample(path)
        rows.setdefault((row['boot_epoch'], row['update_epoch']), row)
    writer = csv.DictWriter(sys.stdout, fieldnames=next(iter(rows.values())).keys())
    writer.writeheader()
    for key in sorted(rows):
        writer.writerow(rows[key])


if __name__ == '__main__':
    main()
