#!/usr/bin/env python3
"""Check the board watchdog job list against the shipped launchd cache."""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_device as build

repo = Path(__file__).resolve().parents[2]
source = (repo / 'package/RootWatchdogPolicy.c').read_text()
block = re.search(r'static const char board_bg_jobs\[\] =\n(.*?);\n', source, re.S)
assert block, 'board_bg_jobs missing'
labels = re.findall(r'"([^"]+)"', block.group(1))
labels = [label for entry in labels for label in entry.split(',') if label]
assert len(labels) == len(set(labels)), 'duplicate board background job'

# fskitd exits 1 every 10 s on marble because the kernel has no FSKit personality.
assert 'com.apple.filesystems.fskitd' in labels, 'fskitd must stay disabled on marble'

stock = build.stock_launchd()['LaunchDaemons']
known = {job.get('Label') for job in stock.values()}
missing = [label for label in labels
           if label not in known and not label.startswith(build.BOARD_JOB_PREFIX)]
assert not missing, f'board_bg_jobs labels not in the launchd cache: {missing}'
print(f'PASS: {len(labels)} board background jobs resolve in the launchd cache')
