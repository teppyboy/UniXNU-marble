#!/usr/bin/env python3
"""Host checks for the RootHide/appsync/Keychain fixture builders.

Covers:
  * package/tools/marble_probe_app/ + scripts/build_roothide_test_fixtures.py
  * package/tools/marble_probe_tweak/ + scripts/build_roothide_tweak_fixture.py
  * package/tools/marble_keychain_probe.m + scripts/build_roothide_keychain_probe.py
  * host ASan/UBSan simulation of the probe app and host dylib injection of
    the tweak fixture (when the host compiler is available)
  * signed artifact validation (arm64e, 16 KiB pages, ad-hoc, non-platform,
    no /var/jb rpaths, no Sileo, no Liter8 SSH scripts)

Build-dependent checks are skipped with a clear SKIP line when the iPhoneOS
SDK/codesign toolchain is not reachable; source/host checks always run.
"""
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
APP_DIR = REPO / 'package/tools/marble_probe_app'
APP_SRC = APP_DIR / 'main.c'
APP_PLIST = APP_DIR / 'Info.plist'
TWEAK_DIR = REPO / 'package/tools/marble_probe_tweak'
TWEAK_SRC = TWEAK_DIR / 'marble_roothide_probe_tweak.c'
TWEAK_PLIST = TWEAK_DIR / 'MarbleRootHideProbe.plist'
KEYCHAIN_SRC = REPO / 'package/tools/marble_keychain_probe.m'
IPA_BUILDER = REPO / 'scripts/build_roothide_test_fixtures.py'
TWEAK_BUILDER = REPO / 'scripts/build_roothide_tweak_fixture.py'
KEYCHAIN_BUILDER = REPO / 'scripts/build_roothide_keychain_probe.py'

BUNDLE_ID = 'org.unixnu.marble.roothideprobe'
JBROOT = '.jbroot-E8E445A591C0D16C'

failures = []
skips = []


def check(condition, what, detail=''):
    if condition:
        print(f'PASS {what}')
    else:
        print(f'FAIL {what}' + (f': {detail}' if detail else ''))
        failures.append(what + (f': {detail}' if detail else ''))


def skip(what, why):
    print(f'SKIP {what}: {why}')
    skips.append(what)


def run(cmd, **kwargs):
    return subprocess.run([str(c) for c in cmd], capture_output=True, text=True, **kwargs)


def toolchain_ready():
    try:
        sdk = run(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'])
        if sdk.returncode != 0 or not sdk.stdout.strip():
            return None, 'xcrun iphoneos SDK unavailable: ' + (sdk.stderr or '').strip()
        if not (Path(sdk.stdout.strip()) / 'System/Library/Frameworks/Foundation.framework/Headers/Foundation.h').is_file():
            return None, 'iphoneos SDK missing Foundation headers'
        for tool in ('clang', 'codesign', 'otool', 'lipo', 'ar'):
            if shutil.which(tool) is None:
                return None, f'{tool} not on PATH'
        return sdk.stdout.strip(), ''
    except OSError as error:
        return None, str(error)


def clean_env(extra=None):
    env = dict(os.environ)
    for key in ('DYLD_INSERT_LIBRARIES', '__MARBLE_JBROOT', 'MARBLE_PROBE_LOG',
                'MARBLE_PROBE_MARKER', 'MARBLE_PROBE_DISABLED', 'MARBLE_PROBE_JBROOT_NAME',
                'MARBLE_PROBE_OUT', 'MARBLE_TWEAK_LOG', 'TMPDIR'):
        env.pop(key, None)
    if extra:
        env.update(extra)
    return env


def codesign_detail(path):
    r = run(['codesign', '-d', '--verbose=4', path])
    return r.stderr + r.stdout


def entitlements(path):
    r = run(['codesign', '-d', '--entitlements', ':-', path])
    data = (r.stdout or '').strip()
    if not data:
        return {}
    if not data.startswith('<?xml') and '<plist' not in data:
        return {}
    return plistlib.loads(data.encode())


def macho_arches(path):
    r = run(['lipo', '-archs', path])
    return r.stdout.split() if r.returncode == 0 else []


def check_signed_common(label, path, identifier, arches=('arm64e',)):
    r = run(['codesign', '--verify', '--strict', path])
    check(r.returncode == 0, f'{label} codesign verify', r.stderr.strip())
    detail = codesign_detail(path)
    check('Page size=16384' in detail, f'{label} page size 16384', detail[:400])
    check('Signature=adhoc' in detail, f'{label} ad-hoc signature', detail[:400])
    check(f'Identifier={identifier}' in detail, f'{label} identifier {identifier}', detail[:400])
    found = macho_arches(path)
    for arch in arches:
        check(arch in found, f'{label} has {arch} slice', ' '.join(found))
    ent = entitlements(path)
    check('platform-application' not in ent, f'{label} non-platform (no platform-application)', str(ent))
    m = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.MULTILINE)
    return m.group(1) if m else None, detail


# --------------------------------------------------------------------------
# Source-level checks
# --------------------------------------------------------------------------
def check_sources():
    for path in (APP_SRC, APP_PLIST, TWEAK_SRC, TWEAK_PLIST, KEYCHAIN_SRC,
                 IPA_BUILDER, TWEAK_BUILDER, KEYCHAIN_BUILDER):
        check(path.is_file(), f'source exists: {path.relative_to(REPO)}')

    if APP_PLIST.is_file():
        plist = plistlib.loads(APP_PLIST.read_bytes())
        check(plist.get('CFBundleIdentifier') == BUNDLE_ID, 'probe app Info.plist bundle id', str(plist.get('CFBundleIdentifier')))
        exe = plist.get('CFBundleExecutable')
        check(isinstance(exe, str) and exe, 'probe app Info.plist CFBundleExecutable', str(exe))
        check(plist.get('CFBundlePackageType') == 'APPL', 'probe app Info.plist package type')
        check('platform-application' not in json.dumps(plist), 'probe app Info.plist has no platform entitlement key')

    if APP_SRC.is_file():
        src = APP_SRC.read_text()
        for needle in ('CS_OPS_STATUS', 'CS_PLATFORM_BINARY', 'csops(', 'waitpid(',
                       'fork(', 'DYLD_INSERT_LIBRARIES', 'sysctlbyname', 'getfsstat',
                       'PROBE_SUMMARY', 'tweak'):
            check(needle in src, f'probe app source contains {needle}')
        check('setuid' not in src and 'platform-application' not in src,
              'probe app does not drop privileges or request platform entitlement')

    if TWEAK_PLIST.is_file():
        plist = plistlib.loads(TWEAK_PLIST.read_bytes())
        bundles = plist.get('Filter', {}).get('Bundles', [])
        check(BUNDLE_ID in bundles, 'tweak Filter plist targets probe bundle id', str(bundles))
        check('Sileo' not in json.dumps(plist), 'tweak Filter plist has no Sileo reference')

    if TWEAK_SRC.is_file():
        src = TWEAK_SRC.read_text()
        for needle in ('__attribute__((constructor))', 'TWEAK', 'marker=1', '_dyld_image_count', 'MARBLE_TWEAK_LOG'):
            check(needle in src, f'tweak source contains {needle}')
        check('sshrd' not in src.lower() and 'dropbear' not in src.lower(),
              'tweak source has no Liter8 SSH tooling')

    if KEYCHAIN_SRC.is_file():
        src = KEYCHAIN_SRC.read_text()
        for needle in ('SecItemAdd', 'SecItemCopyMatching', 'SecItemDelete',
                       'kSecAttrAccessibleAfterFirstUnlock', 'kSecClassGenericPassword',
                       'KEYCHAIN_SUMMARY', 'SecCopyErrorMessageString'):
            check(needle in src, f'keychain probe source contains {needle}')
        check('kSecUseSystemKeychain' not in src, 'keychain probe uses public API only')

    for builder in (IPA_BUILDER, TWEAK_BUILDER, KEYCHAIN_BUILDER):
        if builder.is_file():
            text = builder.read_text()
            check('16384' in text, f'{builder.name} requests 16 KiB pages')
            check('arm64e-apple-ios27.2' in text, f'{builder.name} targets arm64e-apple-ios27.2')
            check('platform-application' not in text.replace('non-platform', ''),
                  f'{builder.name} does not add platform-application entitlement')


# --------------------------------------------------------------------------
# Host probe app / tweak simulation
# --------------------------------------------------------------------------
def check_host_probe_app(tmp: Path):
    if not APP_SRC.is_file():
        return
    if shutil.which('clang') is None:
        skip('host probe app simulation', 'clang not on PATH')
        return
    binary = tmp / 'marble-probe-app-host'
    r = run(['clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
             '-fsanitize=address,undefined', str(APP_SRC), '-o', str(binary)])
    check(r.returncode == 0, 'probe app compiles on host with ASan/UBSan', r.stderr.strip())
    if r.returncode != 0:
        return

    def fixture(root: Path, visible: bool):
        if visible:
            paths = [
                f'private/var/containers/Bundle/Application/{JBROOT}',
                f'private/var/mobile/Containers/Shared/AppGroup/{JBROOT}',
                'private/var/db/marble', 'private/var/ngpu/jbroot',
                'var/jb', 'private/var/jb', 'tmp/bin', 'tmp/usr/bin',
            ]
            for rel in paths:
                (root / rel).mkdir(parents=True, exist_ok=True)
        else:
            (root / 'private/var/containers/Bundle/Application').mkdir(parents=True, exist_ok=True)
            (root / 'private/var/mobile/Containers/Shared/AppGroup').mkdir(parents=True, exist_ok=True)

    visible = tmp / 'app-visible'
    hidden = tmp / 'app-hidden'
    fixture(visible, True)
    fixture(hidden, False)

    env = clean_env({'MARBLE_PROBE_OUT': str(tmp / 'probe-host.log')})
    r = run([binary, '--expect', 'visible', '--root', visible, '--jbroot-name', JBROOT], env=env)
    check(r.returncode == 0 and 'PROBE_SUMMARY' in r.stdout and 'fail=0' in r.stdout,
          'probe app visible fixture passes', (r.stdout + r.stderr)[-600:])
    check('PROBE fork.waitpid PASS' in r.stdout, 'probe app fork/waitpid passes (visible)')
    check('PROBE csops.self PASS' in r.stdout, 'probe app csops informational on host')
    check('PROBE tweak.marker SKIP' in r.stdout, 'probe app tweak marker skipped by default')

    r = run([binary, '--expect', 'hidden', '--root', hidden, '--jbroot-name', JBROOT], env=env)
    check(r.returncode == 0 and 'PROBE_SUMMARY' in r.stdout and 'fail=0' in r.stdout,
          'probe app hidden fixture passes', (r.stdout + r.stderr)[-600:])
    check((tmp / 'probe-host.log').is_file() and 'PROBE_SUMMARY' in (tmp / 'probe-host.log').read_text(),
          'probe app writes log file')

    r = run([binary, '--expect', 'hidden', '--root', visible, '--jbroot-name', JBROOT], env=env)
    check(r.returncode != 0 and 'FAIL' in r.stdout, 'probe app mismatched hidden expectation fails')
    r = run([binary, '--expect', 'visible', '--root', hidden, '--jbroot-name', JBROOT], env=env)
    check(r.returncode != 0, 'probe app mismatched visible expectation fails')

    tweak_log = tmp / 'tweak-host.log'
    tweak_log.write_text('TWEAK pid=123 prog=MarbleProbeApp images=1 marker=1\n')
    r = run([binary, '--expect', 'hidden', '--root', hidden, '--jbroot-name', JBROOT,
             '--expect-tweak'], env=clean_env({'MARBLE_PROBE_OUT': str(tmp / 'probe-tweak.log'),
                                               'MARBLE_TWEAK_LOG': str(tweak_log)}))
    check(r.returncode == 0 and 'PROBE tweak.marker PASS' in r.stdout,
          'probe app detects injected tweak marker', r.stdout[-500:])
    r = run([binary, '--expect', 'hidden', '--root', hidden, '--jbroot-name', JBROOT,
             '--expect-tweak'], env=clean_env({'MARBLE_PROBE_OUT': str(tmp / 'probe-tweak2.log'),
                                               'MARBLE_TWEAK_LOG': str(tmp / 'missing-tweak.log')}))
    check(r.returncode != 0 and 'PROBE tweak.marker FAIL' in r.stdout,
          'probe app fails --expect-tweak without marker')


def check_host_tweak_injection(tmp: Path):
    if not TWEAK_SRC.is_file() or shutil.which('clang') is None:
        skip('host tweak dylib injection', 'source or clang unavailable')
        return
    dylib = tmp / 'libMarbleTweakHost.dylib'
    r = run(['clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
             '-dynamiclib', '-fPIC', str(TWEAK_SRC), '-o', str(dylib)])
    check(r.returncode == 0, 'tweak source compiles as host dylib', r.stderr.strip())
    if r.returncode != 0:
        return
    child_src = tmp / 'tweak-child.c'
    child_src.write_text('#include <stdio.h>\nint main(void){puts("child-ok");return 0;}\n')
    child = tmp / 'tweak-child'
    r = run(['clang', '-std=c11', '-O1', str(child_src), '-o', str(child)])
    check(r.returncode == 0, 'tweak child compiles', r.stderr.strip())
    log = tmp / 'tweak-inject.log'
    r = run([child], env=clean_env({'DYLD_INSERT_LIBRARIES': str(dylib), 'MARBLE_TWEAK_LOG': str(log)}))
    check(r.returncode == 0 and 'child-ok' in r.stdout, 'tweak child runs with injected dylib', r.stdout + r.stderr)
    data = log.read_text() if log.is_file() else ''
    check('TWEAK pid=' in data and 'marker=1' in data, 'tweak dylib logs pid/marker', data[:400])
    check('TWEAK image[' in data, 'tweak dylib logs dyld images', data[:400])


# --------------------------------------------------------------------------
# Build fixture artifacts
# --------------------------------------------------------------------------
def build_fixtures(tmp: Path, sdk: str):
    out = tmp / 'fixtures'
    out.mkdir()
    for label, script in (('ipa', IPA_BUILDER), ('tweak', TWEAK_BUILDER), ('keychain', KEYCHAIN_BUILDER)):
        r = run([sys.executable, str(script), '--out', str(out), '--sdk', sdk])
        check(r.returncode == 0, f'{label} fixture builder succeeds', (r.stdout + r.stderr)[-800:])
        if r.returncode != 0:
            return None
    return out


def check_ipa(out: Path, tmp: Path):
    report_path = out / 'ipa-report.json'
    check(report_path.is_file(), 'ipa-report.json written')
    if not report_path.is_file():
        return
    report = json.loads(report_path.read_text())
    ipa = Path(report['ipa'])
    check(ipa.is_file(), 'ipa file exists', str(ipa))
    import hashlib
    digest = hashlib.sha256(ipa.read_bytes()).hexdigest()
    check(digest == report['ipa_sha256'], 'ipa sha256 matches report')
    check(report['bundle_id'] == BUNDLE_ID, 'ipa report bundle id')
    check(report['page_size'] == 16384, 'ipa report page size 16384')
    check('arm64e' in report['arch'], 'ipa report arch arm64e', str(report['arch']))

    extract = tmp / 'ipa-extract'
    with zipfile.ZipFile(ipa) as zf:
        names = zf.namelist()
        app_dirs = sorted({n.split('/')[1] for n in names if n.startswith('Payload/') and len(n.split('/')) > 2})
        check(len(app_dirs) == 1 and app_dirs[0].endswith('.app'),
              'ipa has exactly one Payload/*.app bundle', str(app_dirs))
        if len(app_dirs) != 1:
            return
        app_rel = f'Payload/{app_dirs[0]}'
        check(f'{app_rel}/MarbleProbeApp' in names, 'ipa contains probe executable', str(names[:10]))
        check(f'{app_rel}/Info.plist' in names, 'ipa contains Info.plist')
        check(f'{app_rel}/_CodeSignature/CodeResources' in names,
              'ipa contains bundle seal _CodeSignature/CodeResources')
        zf.extractall(extract)
    app = extract / app_rel
    exe = app / 'MarbleProbeApp'
    check(exe.is_file(), 'extracted probe executable exists')
    if exe.is_file():
        exe.chmod(0o755)
    info = plistlib.loads((app / 'Info.plist').read_bytes())
    check(info.get('CFBundleIdentifier') == BUNDLE_ID, 'ipa Info.plist bundle id')
    check(info.get('CFBundleExecutable') == 'MarbleProbeApp', 'ipa Info.plist executable name')
    r = run(['codesign', '--verify', '--strict', '--deep', app])
    check(r.returncode == 0, 'ipa bundle codesign verify --deep', r.stderr.strip())
    cdhash, detail = check_signed_common('ipa executable', exe, BUNDLE_ID)
    check(cdhash == report['executable_cdhash'], 'ipa report cdhash matches', f'{cdhash} != {report.get("executable_cdhash")}')
    want_ent = {'application-identifier': BUNDLE_ID}
    check(report.get('entitlements') == want_ent, 'ipa report lists only application-identifier', str(report.get('entitlements')))


def check_tweak(out: Path):
    report_path = out / 'tweak-report.json'
    check(report_path.is_file(), 'tweak-report.json written')
    if not report_path.is_file():
        return
    report = json.loads(report_path.read_text())
    deb = Path(report['deb'])
    check(deb.is_file(), 'tweak deb exists', str(deb))
    import hashlib
    check(hashlib.sha256(deb.read_bytes()).hexdigest() == report['deb_sha256'], 'tweak deb sha256 matches report')
    r = run(['ar', '-t', deb])
    members = r.stdout.split()
    check(any(m.startswith('debian-binary') for m in members), 'deb has debian-binary', str(members))
    check(any(m.startswith('control.tar') for m in members), 'deb has control.tar', str(members))
    check(any(m.startswith('data.tar') for m in members), 'deb has data.tar', str(members))
    with tempfile.TemporaryDirectory(prefix='tweak-deb-') as td:
        td = Path(td)
        r = run(['ar', '-x', deb], cwd=td)
        check(r.returncode == 0, 'deb extracts with ar', r.stderr.strip())
        ctrl_tar = next(td.glob('control.tar*'))
        data_tar = next(td.glob('data.tar*'))
        ctrl = run(['tar', '-xOf', ctrl_tar, './control'])
        if ctrl.returncode != 0:
            ctrl = run(['tar', '-xOf', ctrl_tar, 'control'])
        fields = dict(line.split(': ', 1) for line in ctrl.stdout.splitlines() if ': ' in line)
        check(fields.get('Package') == report['package'], 'deb control Package', str(fields))
        check(fields.get('Architecture') == 'iphoneos-arm64e', 'deb control Architecture', str(fields))
        check(fields.get('Version') == report['version'], 'deb control Version', str(fields))
        listing = run(['tar', '-tf', data_tar]).stdout.splitlines()
        dylib_name = 'usr/lib/TweakInject/marble_roothide_probe_tweak.dylib'
        plist_name = 'usr/lib/TweakInject/marble_roothide_probe_tweak.plist'
        norm = [l.lstrip('./') for l in listing]
        check(dylib_name in norm, 'deb contains tweak dylib', str(norm[:20]))
        check(plist_name in norm, 'deb contains tweak filter plist', str(norm[:20]))
        check(not any('Sileo' in l or 'sshrd' in l or 'ssh' in l.lower() for l in listing),
              'deb has no Sileo/SSH payload')
        check(not any('var/jb' in l for l in listing), 'deb has no rootless var/jb path')
        data_dir = td / 'data'
        data_dir.mkdir()
        run(['tar', '-xf', data_tar, '-C', data_dir])
        dylib = data_dir / dylib_name
        plist = data_dir / plist_name
        check(dylib.is_file(), 'extracted dylib exists')
        check(plist.is_file(), 'extracted plist exists')
        if dylib.is_file():
            check(hashlib.sha256(dylib.read_bytes()).hexdigest() == report['dylib_sha256'],
                  'extracted dylib sha256 matches report')
            cdhash, detail = check_signed_common('tweak dylib', dylib, 'org.unixnu.marble.roothideprobe.tweak')
            check(cdhash == report['dylib_cdhash'], 'tweak report cdhash matches', f'{cdhash} != {report.get("dylib_cdhash")}')
            otool = run(['otool', '-l', dylib]).stdout
            check('/var/jb' not in otool, 'tweak dylib has no /var/jb load commands')
        if plist.is_file():
            p = plistlib.loads(plist.read_bytes())
            check(BUNDLE_ID in p.get('Filter', {}).get('Bundles', []), 'deb filter plist targets bundle id')


def check_keychain(out: Path):
    report_path = out / 'keychain-probe-report.json'
    check(report_path.is_file(), 'keychain-probe-report.json written')
    if not report_path.is_file():
        return
    report = json.loads(report_path.read_text())
    binary = Path(report['binary'])
    check(binary.is_file(), 'keychain probe binary exists', str(binary))
    import hashlib
    check(hashlib.sha256(binary.read_bytes()).hexdigest() == report['sha256'], 'keychain probe sha256 matches report')
    check(report['page_size'] == 16384, 'keychain report page size 16384')
    cdhash, detail = check_signed_common('keychain probe', binary, 'org.unixnu.marble.keychainprobe')
    check(cdhash == report['cdhash'], 'keychain report cdhash matches', f'{cdhash} != {report.get("cdhash")}')
    libs = run(['otool', '-L', binary]).stdout
    check('Security.framework' in libs, 'keychain probe links Security.framework', libs[:400])
    check('Foundation.framework' in libs, 'keychain probe links Foundation.framework', libs[:400])


def main():
    check_sources()
    with tempfile.TemporaryDirectory(prefix='roothide-fixtures-test-') as td:
        tmp = Path(td)
        check_host_probe_app(tmp)
        check_host_tweak_injection(tmp)
        sdk, why = toolchain_ready()
        if sdk is None:
            skip('signed fixture builds', why)
        else:
            out = build_fixtures(tmp, sdk)
            if out is not None:
                check_ipa(out, tmp)
                check_tweak(out)
                check_keychain(out)
    print(f'SUMMARY failures={len(failures)} skips={len(skips)}')
    if failures:
        for item in failures:
            print('FAILED:', item)
        return 1
    print('PASS: RootHide/AppSync/Keychain fixtures verified')
    return 0


if __name__ == '__main__':
    sys.exit(main())
