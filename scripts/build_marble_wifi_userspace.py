#!/usr/bin/env python3
"""Build and sign the Wi-Fi authentication service and launchd cache."""
import argparse
import hashlib
import importlib.util
import json
import plistlib
import re
import subprocess
from pathlib import Path

import marble_wifi_userspace as wifi
from target import PAGE_SIZE, SYSTEM

DEVICE = Path(__file__).resolve().parents[1]
p = argparse.ArgumentParser(description=__doc__)
p.add_argument('--component', required=True, type=Path)
p.add_argument('--os-root', required=True, type=Path)
p.add_argument('--output', required=True, type=Path)
a = p.parse_args()
out = a.output.resolve()
out.mkdir(parents=True, exist_ok=True)
binary = wifi.build(a.component, out)
entitlements = out / 'entitlements.plist'
entitlements.write_bytes(plistlib.dumps({'com.apple.private.security.no-container': True}))
subprocess.run(['codesign', '--force', '--sign', '-', '--pagesize', str(PAGE_SIZE), '--identifier',
                'org.unixnu.wifi.supplicant', '--entitlements', entitlements, binary], check=True)
subprocess.run(['codesign', '--verify', '--strict', binary], check=True)
detail = subprocess.run(['codesign', '--display', '--verbose=4', binary], check=True, capture_output=True, text=True).stderr
cdhash = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.M)
if not cdhash:
    raise SystemExit('no CDHash for ' + str(binary))
(out / 'xpc').mkdir(exist_ok=True)
script = DEVICE / 'shared/source/scripts/build-boot-runtime.py'
spec = importlib.util.spec_from_file_location('wifi_boot_runtime', script)
if spec is None or spec.loader is None:
    raise SystemExit('cannot load ' + str(script))
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)
cache = out / 'xpc/launchd.plist'
report = runtime.merge_launchd_cache(a.os_root / 'System/Library/xpc/launchd.plist', out / 'daemons', cache)
report.update(runtime.sign_launchd_cache(cache))
directories = {name: name for name in ('bin', 'etc/wifi', 'daemons', 'xpc')}
files = {str(path.relative_to(out)): hashlib.sha256(path.read_bytes()).hexdigest()
         for directory in directories.values() for path in sorted((out / directory).rglob('*')) if path.is_file()}
supplicant = a.component / 'out/wpa-ios/report.json'
if not supplicant.is_file():
    raise SystemExit('missing supplicant report: ' + str(supplicant))
try:
    supplicant_report = json.loads(supplicant.read_text())
except ValueError as error:
    raise SystemExit(f'{supplicant}: {error}') from error
(out / 'report.json').write_text(json.dumps({'target': 'marble', 'build': SYSTEM['build'], 'directories': directories,
    'files': files, 'cdhashes': [cdhash[1], report['cdhash']], 'launchd_cache': report,
    'supplicant': supplicant_report}, indent=2) + '\n')
print(out)
