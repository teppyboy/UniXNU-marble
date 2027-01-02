#!/usr/bin/env python3
"""Read-only SSH health probe for UniXNU-marble AppleAuthStore daemons and pager."""
import argparse
import json
import re
import subprocess
import sys

REDACT_KEYS = re.compile(r'(token|password|secret|cookie|email|apple.?id|key_b64|cred|sinf)', re.I)

REMOTE_SCRIPT = r"""
python3 - <<'PY' 2>/dev/null || /bin/sh -c '
for u in \
  http://127.0.0.1:6969/health \
  http://127.0.0.1:6969/v1/fairplay/enroll_status \
  http://127.0.0.1:6969/v1/fairplay/status \
  http://127.0.0.1:19836/health \
  http://127.0.0.1:19836/v1/apns/status \
  http://127.0.0.1:8099/health; do
  echo "=== $u ==="
  curl -fsS --max-time 3 "$u" 2>&1 || echo "ERR"
  echo
done
echo "=== sysctl ==="
sysctl kern.unixnu_fp_stats 2>&1 || true
echo "=== auth_db ==="
ls -la /private/var/db/unixnu-auth/ 2>&1 || true
'
PY
"""


def redact_value(obj):
    if isinstance(obj, dict):
        return {k: ('<redacted>' if REDACT_KEYS.search(str(k)) else redact_value(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact_value(v) for v in obj]
    if isinstance(obj, str) and '@' in obj and '.' in obj:
        return '<redacted-email>'
    return obj


def parse_sections(text: str) -> dict:
    sections = {}
    current = None
    buf = []
    for line in text.splitlines():
        if line.startswith('=== ') and line.endswith(' ==='):
            if current is not None:
                sections[current] = '\n'.join(buf).strip()
            current = line[4:-4].strip()
            buf = []
        else:
            buf.append(line)
    if current is not None:
        sections[current] = '\n'.join(buf).strip()
    out = {}
    for name, body in sections.items():
        if name.startswith('http://'):
            try:
                out[name] = redact_value(json.loads(body))
            except ValueError:
                out[name] = body[:400]
        elif name == 'auth_db':
            # Keep permissions, owner, size, and filename only; hide secret contents.
            rows = []
            for row in body.splitlines():
                parts = row.split()
                if len(parts) >= 8:
                    rows.append(' '.join([parts[0], parts[2], parts[3], parts[4], parts[-1]]))
            out[name] = rows
        else:
            out[name] = body[:400]
    return out


def run_probe(host: str, port: int, user: str, key: str | None) -> dict:
    cmd = [
        'ssh',
        '-o', 'StrictHostKeyChecking=no',
        '-o', 'UserKnownHostsFile=/dev/null',
        '-o', 'BatchMode=yes',
        '-o', 'ConnectTimeout=6',
        '-p', str(port),
    ]
    if key:
        cmd += ['-i', key]
    cmd += [f'{user}@{host}', REMOTE_SCRIPT]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    return {
        'rc': proc.returncode,
        'sections': parse_sections(proc.stdout),
        'stderr': proc.stderr.strip()[:400],
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--host', default='192.168.1.64')
    ap.add_argument('--port', type=int, default=2222)
    ap.add_argument('--user', default='root')
    ap.add_argument('--key', default=None)
    args = ap.parse_args(argv)
    res = run_probe(args.host, args.port, args.user, args.key)
    print(json.dumps(res, indent=2))
    return 0 if res['rc'] == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
