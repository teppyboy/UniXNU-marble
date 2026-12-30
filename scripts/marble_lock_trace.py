#!/usr/bin/env python3
"""Summarize 24B119 SpringBoard wake events from an extracted .logarchive.

Only event timings leave the parser. Updates are not proof of visible pixels.
A missing event may also mean the unified log dropped or redacted a record.
"""
import argparse
import csv
from datetime import datetime
import re
import subprocess
import sys

WAKE = 'Animating backlight from off to state active on'
SLEEP = 'to state inactive animated:'
EVENTS = {
    'clock_ms': 'CSProminentDisplayView updating effective display date',
    'poster_ms': '[lock] Poster last extant update changed',
    'idle_rearmed_ms': 'Reenabling idle timer as last reason removed: SBDashBoardScreenOff',
    'active_ms': 'Backlight did transition to state: active on',
}
HEADER = re.compile(r'^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+) +\w+ +SpringBoard\[(\d+):')


def summarize(lines):
    start = None
    rearmed = None
    for line in lines:
        match = HEADER.match(line)
        if not match:
            continue
        stamp, pid = match.groups()
        now = datetime.fromisoformat(stamp)
        if start is not None and (WAKE in line or SLEEP in line or pid != owner):
            yield row
            start = None
        # Timer rearming can precede the animation log by a few milliseconds.
        # Keep the signed delta, never across a sleep or process restart.
        if SLEEP in line or (rearmed and rearmed[1] != pid):
            rearmed = None
        if EVENTS['idle_rearmed_ms'] in line:
            rearmed = (now, pid)
        if WAKE in line:
            start, owner = now, pid
            row = {'wake': stamp, 'programmatic': int('(programmatic ' in line)}
            if rearmed:
                delta = round((rearmed[0] - start).total_seconds() * 1000)
                if -100 <= delta <= 0:
                    row['idle_rearmed_ms'] = delta
                rearmed = None
        elif start is not None:
            elapsed = round((now - start).total_seconds() * 1000)
            if 0 <= elapsed <= 2000:
                for key, pattern in EVENTS.items():
                    if pattern in line:
                        row.setdefault(key, elapsed)
    if start is not None:
        yield row


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('archive')
    args = parser.parse_args()
    matches = ' OR '.join(f'eventMessage CONTAINS "{p}"' for p in (WAKE, SLEEP, *EVENTS.values()))
    result = subprocess.run(['/usr/bin/log', 'show', '--archive', args.archive, '--style', 'compact',
                             '--info', '--predicate', f'process == "SpringBoard" AND ({matches})'],
                            stdout=subprocess.PIPE, text=True, check=True)
    writer = csv.DictWriter(sys.stdout, fieldnames=['wake', 'programmatic', *EVENTS])
    writer.writeheader()
    writer.writerows(summarize(result.stdout.splitlines()))
