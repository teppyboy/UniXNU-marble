#!/usr/bin/env python3
"""Host checks for RootHide bundle builder, jbrand parsing and probe app harness."""
import importlib.util
import json
import os
import plistlib
import subprocess
import tarfile
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
BUNDLE_SCRIPT = REPO / 'scripts/build_roothide_bundle.py'
PROBE_SCRIPT = REPO / 'scripts/build_roothide_probe_app.py'
JBROOT = '.jbroot-2B41EA74649BD4DF'


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_pure_helpers(bundle):
    assert bundle.ROOTHIDE_MARKER == '.marble-roothide'
    assert bundle.ROOTHIDE_MARKER_MODE == 0o600
    assert bundle.STABLE_IRISIND == '/private/var/db/marble/jbroot/usr/libexec/irisind'
    assert bundle.STABLE_JBROOT == '/private/var/db/marble/jbroot'
    for _ in range(64):
        name = bundle.generate_jbroot_name()
        assert len(name) == 24 and name.startswith('.jbroot-')
        val = int(name[8:], 16)
        assert val != 0 and (val & 0xFF) == bundle.jbrand_checksum(val)
        assert bundle.jbroot_name_for_jbrand(val) == name
        assert bundle.parse_jbrand(bundle.format_jbrand(val)) == val
    assert bundle.parse_jbrand('1122334455667700\n') == 0x1122334455667700
    assert bundle.parse_jbrand('1122334455667701') is None
    assert bundle.parse_jbrand('0000000000000000') is None
    assert bundle.parse_jbrand('112233445566770a') is None
    assert bundle.parse_jbrand('112233445566770') is None
    src = BUNDLE_SCRIPT.read_text()
    assert 'verify_no_rootless_install_names' in src
    assert 'ROOTLESS_LIB_PREFIX' in src
    assert 'Leftover rootless Mach-O install names' in src
    assert 'Leftover /var/jb LC_RPATH' in src
    assert 'irisind_plist_staging' in src
    assert 'cdhashes_by_arch' in src
    assert "STABLE_IRISIND = STABLE_JBROOT + '/usr/libexec/irisind'" in src
    assert 'ROOTHIDE_BOOTSTRAP_SHA256' in src
    assert 'bootstrap_roothide_1900.tar.zst' in src
    assert 'libvrootapi.dylib' in src
    assert 'normalize_passwd_files' in src
    assert 'generate_passwd_dbs' in src
    assert 'rewrite_irisin_app_jbroot_refs' in src
    assert 'sign_bundle_16k' in src
    assert 'pwd.db' in src and 'spwd.db' in src
    # Plist rewrite keeps root/DISABLE_TWEAKS and maps to stable path.
    plist = {
        'Label': 'wiki.qaq.irisind',
        'ProgramArguments': [f'/private/var/containers/Bundle/Application/{JBROOT}/usr/libexec/irisind'],
        'UserName': 'root',
        'EnvironmentVariables': {'DISABLE_TWEAKS': '1'},
    }
    out = bundle.rewrite_irisind_plist(plist, JBROOT)
    assert out['ProgramArguments'] == [bundle.STABLE_IRISIND], out
    assert out['UserName'] == 'root'
    assert out['EnvironmentVariables']['DISABLE_TWEAKS'] == '1'
    print('PASS: bundle helper/marker/plist/cdhash-structure source checks')


def test_probe_app():
    with tempfile.TemporaryDirectory(prefix='probe-app-test-') as td:
        tmp = Path(td)
        out = tmp / 'probe.tar'
        subprocess.run([
            'python3', str(PROBE_SCRIPT), '--output', str(out),
            '--tweak-probe', '--verify',
        ], check=True)
        with tarfile.open(out, 'r') as tf:
            names = tf.getnames()
            assert 'MarbleProbe.app/Info.plist' in names, names
            assert 'MarbleProbe.app/MarbleProbe' in names, names
            assert 'TweakInject/libMarbleProbeTweak.dylib' in names, names
            assert 'TweakInject/libMarbleProbeTweak.plist' in names, names
            info_member = tf.getmember('MarbleProbe.app/Info.plist')
            assert info_member.uid == 0 and info_member.gid == 0 and info_member.mtime == 0
            info = plistlib.loads(tf.extractfile(info_member).read())
            assert info['CFBundleIdentifier'] == 'org.unixnu.marble.roothideprobe'
            assert info['CFBundleExecutable'] == 'MarbleProbe'
            assert info['CFBundlePackageType'] == 'APPL'
            assert info['MinimumOSVersion'] == '27.0'
            filt = plistlib.loads(tf.extractfile('TweakInject/libMarbleProbeTweak.plist').read())
            assert 'MarbleProbe' in filt['Filter']['Executables']
            assert 'org.unixnu.marble.roothideprobe' in filt['Filter']['Bundles']
            assert filt['MarbleRequiredFile'] == '<jbroot>/.marble-roothide'
        # Deterministic rebuild produces identical bytes.
        out2 = tmp / 'probe2.tar'
        subprocess.run([
            'python3', str(PROBE_SCRIPT), '--output', str(out2), '--tweak-probe',
        ], check=True)
        assert out.read_bytes() == out2.read_bytes(), 'probe tar build is not deterministic'
    print('PASS: probe app tar layout/Info.plist/tweak filter/verify/determinism')


def test_per_arch_cdhashes(bundle):
    sdk = subprocess.check_output(
        ['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
    with tempfile.TemporaryDirectory(prefix='cdhash-test-') as td:
        tmp = Path(td)
        src = tmp / 'probe.c'
        src.write_text('int marble_cdhash_probe(void) { return 0; }\n')
        out = tmp / 'libprobe.dylib'
        bundle.build_universal(
            sdk, [src], out, [], install_name='@loader_path/libprobe.dylib', is_dylib=True)
        cdh = bundle.sign_16k(out, 'org.unixnu.cdhashprobe')
        assert len(cdh) == 40
        per_arch = bundle.slice_cdhashes(out)
        assert set(per_arch) == {'arm64', 'arm64e'}, per_arch
        for arch, value in per_arch.items():
            assert len(value) == 40 and all(c in '0123456789abcdef' for c in value), (arch, value)
        assert per_arch['arm64'] != per_arch['arm64e']
    print('PASS: per-arch CDHash map for synthetic universal Mach-O')


def find_existing(*paths):
    for p in paths:
        if Path(p).exists():
            return Path(p)
    return None


def test_full_build(bundle):
    liter8 = find_existing(
        os.environ.get('MARBLE_LITER8', '/nonexistent'),
        '/Users/tretrauit/Documents/code/Liter8',
    )
    relaxinud = find_existing(
        os.environ.get('MARBLE_RELAXINUD', '/nonexistent'),
        '/Users/tretrauit/Documents/code/RelaxinUD',
        '/Users/tretrauit/Documents/code/UniXNU-marble/outputs/UniXNU_marble/build/first-boot/'
        'goal-research-tracks45/repos/RelaxinUD',
    )
    inputs = find_existing(
        os.environ.get('MARBLE_ROOTHIDE_INPUTS', '/nonexistent'),
        '/Users/tretrauit/Documents/code/UniXNU-marble/outputs/UniXNU_marble/inputs/roothide',
        REPO / 'outputs/UniXNU_marble/inputs/roothide',
    )
    missing = []
    if not liter8 or not (liter8 / 'device/bootstrap_1900.tar.zst').is_file():
        missing.append('Liter8 checkout/bootstrap_1900.tar.zst')
    if not relaxinud:
        missing.append('RelaxinUD checkout')
    if not inputs or not (inputs / 'ellekit_1.2-3_iphoneos-arm64e.deb').is_file():
        missing.append('roothide deb inputs')
    if missing:
        print('SKIP: full bundle build inputs missing: ' + ', '.join(missing))
        return
    with tempfile.TemporaryDirectory(prefix='roothide-bundle-test-') as td:
        tmp = Path(td)
        out = tmp / 'out'
        r = subprocess.run([
            'python3', str(BUNDLE_SCRIPT),
            '--liter8', str(liter8), '--relaxinud', str(relaxinud),
            '--inputs', str(inputs), '--out', str(out),
            '--jbroot-name', JBROOT,
        ], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError(f'bundle build failed:\n{r.stdout[-2000:]}\n{r.stderr[-4000:]}')
        manifest = json.loads((out / 'manifest.json').read_text())
        assert manifest['jbroot_name'] == JBROOT
        assert manifest['marker'] == {
            'path': '.marble-roothide', 'mode': '0600', 'uid': 0, 'gid': 0}
        assert manifest['stable_irisind'] == bundle.STABLE_IRISIND
        assert Path(manifest['irisind_plist_staging']).is_file()
        assert manifest['cdhashes_by_arch']['usr/lib/libellekit.dylib'].keys() >= {'arm64', 'arm64e'}
        assert manifest['cdhashes_by_arch']['usr/lib/ellekit/libinjector.dylib'].keys() >= {'arm64', 'arm64e'}
        staging = plistlib.loads(Path(manifest['irisind_plist_staging']).read_bytes())
        assert staging['ProgramArguments'] == [bundle.STABLE_IRISIND]
        assert staging['UserName'] == 'root'
        assert staging['EnvironmentVariables']['DISABLE_TWEAKS'] == '1'
        for rel in ('usr/bin/sudo', 'usr/lib/libiosexec.1.dylib', 'usr/lib/libvrootapi.dylib',
                    'Applications/irisin.app', 'Applications/irisin.app/irisin'):
            assert rel in manifest['cdhashes'], rel
        assert manifest['cdhashes']['Applications/irisin.app'] == manifest['cdhashes']['Applications/irisin.app/irisin']
        prim_tar = out / 'jbroot-primary.tar'
        with tarfile.open(prim_tar, 'r') as tf:
            names = set(tf.getnames())
            marker = tf.getmember(f'{JBROOT}/.marble-roothide')
            assert marker.isfile() and marker.mode == 0o600
            assert marker.uid == 0 and marker.gid == 0
            plist_name = f'{JBROOT}/Library/LaunchDaemons/wiki.qaq.irisind.plist'
            assert plist_name in names
            plist = plistlib.loads(tf.extractfile(plist_name).read())
            assert plist['ProgramArguments'] == [bundle.STABLE_IRISIND]
            assert plist['UserName'] == 'root'
            assert plist['EnvironmentVariables']['DISABLE_TWEAKS'] == '1'
            # No absolute randomized container path in the staged plist.
            assert JBROOT not in plistlib.dumps(plist).decode()
            extracted = tmp / 'extracted'
            tf.extractall(extracted, filter='fully_trusted')
        prim = extracted / JBROOT
        assert (prim / 'usr/lib/libsafemode-ui.dylib').is_symlink()
        bundle.verify_no_rootless_install_names(prim)
        # Confirm libellekit/libinjector IDs are rewritten to @loader_path.
        for rel in ('usr/lib/libellekit.dylib', 'usr/lib/ellekit/libinjector.dylib',
                    'usr/lib/ellekit/MobileSafety.dylib'):
            cmds = bundle.macho_load_command_paths(prim / rel)
            ids = [p for k, p in cmds if k == 'id']
            assert ids and ids[0].startswith('@loader_path/.jbroot/usr/lib/'), (rel, ids)
        # RootHide bootstrap + generated passwd DBs.
        for rel in ('etc/pwd.db', 'etc/spwd.db', 'usr/lib/libvrootapi.dylib',
                    'usr/lib/libvroot.dylib', 'usr/lib/roothideinit.dylib',
                    'usr/lib/libxo.0.dylib', 'usr/sbin/pwd_mkdb'):
            assert (prim / rel).is_file(), rel
        assert (prim / 'etc/pwd.db').stat().st_size > 0
        assert (prim / 'etc/spwd.db').stat().st_size > 0
        assert '4294967294' not in (prim / 'etc/passwd').read_text()
        assert '4294967295' not in (prim / 'etc/master.passwd').read_text()
        assert '4294967295' not in (prim / 'etc/group').read_text()
        sudo_cmds = bundle.macho_load_command_paths(prim / 'usr/bin/sudo')
        assert any(p == '@loader_path/.jbroot/usr/lib/libvrootapi.dylib' for k, p in sudo_cmds), sudo_cmds
        assert not any('/var/jb' in p for k, p in sudo_cmds), sudo_cmds
        libiosexec = bundle.macho_load_command_paths(prim / 'usr/lib/libiosexec.1.dylib')
        assert any(p == '@loader_path/.jbroot/usr/lib/libvrootapi.dylib' for k, p in libiosexec)
        assert not any('/var/jb' in p for k, p in libiosexec)
        roothide = bundle.macho_load_command_paths(prim / 'usr/lib/libroothide.dylib')
        assert any(p == '@loader_path/.jbroot/usr/lib/roothideinit.dylib' for k, p in roothide), roothide
        # Irisin.app must not carry .jbroot links and must verify as a sealed bundle.
        app = prim / 'Applications/irisin.app'
        assert not any(p.name == '.jbroot' for p in app.rglob('*'))
        verify = subprocess.run(['codesign', '--verify', '--strict', '--deep', str(app)],
                                capture_output=True, text=True)
        assert verify.returncode == 0, verify.stderr
        iris_cmds = bundle.macho_load_command_paths(app / 'irisin')
        assert any(k == 'rpath' and p == '@loader_path/../../usr/lib' for k, p in iris_cmds), iris_cmds
        # atrun uses the active container path; libxo is present for w.
        atrun = plistlib.loads((prim / 'Library/LaunchDaemons/com.apple.atrun.plist').read_bytes())
        assert atrun['ProgramArguments'] == [f'/private/var/containers/Bundle/Application/{JBROOT}/usr/libexec/atrun']
        assert not any('shshd' in name for name in os.listdir(prim / 'Library/LaunchDaemons'))
        w_cmds = bundle.macho_load_command_paths(prim / 'usr/bin/w')
        assert any(p == '@rpath/libxo.0.dylib' for k, p in w_cmds)
    print('PASS: full bundle build (marker/plist/install names/per-arch CDHashes)')


def main():
    bundle = load_module('build_roothide_bundle', BUNDLE_SCRIPT)
    test_pure_helpers(bundle)
    test_probe_app()
    test_per_arch_cdhashes(bundle)
    test_full_build(bundle)


if __name__ == '__main__':
    main()
