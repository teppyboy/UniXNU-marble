"""Host regression: MarbleHID personality claims its interfaces without deferring to the dext.

Checks the XML personality in package/MarbleHid18.cpp keeps the OS usage pairs
(keyboard 1/6, consumer 12/1, digitizer 13/4, sensors) and sets a positive
IOProbeScore below the fast-path/topology personalities, with no IOMatchDefer.
"""

import plistlib
import re
from pathlib import Path

root = Path(__file__).parents[2]
source = (root / 'package' / 'MarbleHid18.cpp').read_text()
start = source.index('const char personality[] =')
end = source.index('OSArray *drivers', start)
body = source[start:end]
# Drop preprocessor lines and comments, then concatenate the C string literals.
lines = [line for line in body.splitlines() if not line.strip().startswith(('#', '//'))]
body = '\n'.join(lines)
body = re.sub(r'//[^\n]*', '', body)
literals = re.findall(r'"((?:[^"\\]|\\.)*)"', body)
xml = ''.join(bytes(s, 'utf-8').decode('unicode_escape') for s in literals)
plist = '<?xml version="1.0" encoding="UTF-8"?><plist version="1.0">' + xml + '</plist>'
personality = plistlib.loads(plist.encode())[0]
pairs = {(p['DeviceUsagePage'], p['DeviceUsage']) for p in personality['DeviceUsagePairs']}

failures = []
def check(cond, msg):
    if not cond:
        failures.append(msg)

check(personality.get('IOClass') == 'IOHIDEventDriver', 'IOClass must be IOHIDEventDriver')
check(personality.get('IOProviderClass') == 'IOHIDInterface', 'provider must be IOHIDInterface')
check('IOMatchDefer' not in personality, 'must not defer matching to the userspace dext')
score = personality.get('IOProbeScore', 0)
check(isinstance(score, int) and 0 < score < 2000, 'IOProbeScore must beat stock 0 and stay below fast-path 2000')
for pair in [(13, 4), (1, 6), (12, 1), (0xff00, 3), (0xff00, 8), (0xff00, 9), (32, 65), (32, 18)]:
    check(pair in pairs, f'missing usage pair {pair}')
check(personality.get('HIDDefaultBehavior') == '', 'HIDDefaultBehavior must stay empty string')

if failures:
    raise SystemExit('\n'.join(failures))
print('ok')
