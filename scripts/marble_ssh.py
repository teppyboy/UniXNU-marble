"""Install the board's public-key-only development shell when provisioned locally."""
import hashlib
import plistlib
import shutil
import subprocess
from target import BUILD, DEVICE, INPUTS, IOS_TARGET, PAGE_SIZE, digest


def _sign_runtime_binary(path, identifier):
    """Sign a root launchd runtime binary with no-container access.

    Both dropbear and the root shell it execs live in /usr/libexec and are
    started outside any app container; the same entitlement is used by the
    Wi-Fi supplicant (scripts/marble_wifi_userspace.py).
    """
    from marble_native_metal import sign_binary
    entitlements = path.with_name(path.name + '.entitlements')
    entitlements.write_bytes(plistlib.dumps(
        {'com.apple.private.security.no-container': True}))
    try:
        return sign_binary(path, identifier, pagesize=PAGE_SIZE,
                           entitlements=entitlements)
    finally:
        entitlements.unlink(missing_ok=True)


def install_ssh(files, cache, hashes):
    source = INPUTS / 'ssh'
    public = source / 'id_ed25519.pub'
    if not public.is_file():
        return
    key = public.read_text().strip()
    if '\n' in key or not key.startswith('ssh-ed25519 '):
        raise ValueError('Expected one Ed25519 development key')
    subprocess.run(['ssh-keygen', '-lf', public], check=True, stdout=subprocess.DEVNULL)
    builder = DEVICE / 'scripts/build_marble_ssh.sh'
    patch = DEVICE / 'patches/dropbear-2025.89-marble.patch'
    archives = [source / 'dropbear.tar.bz2', source / 'dash.tar.gz']
    ssh_sources = [DEVICE / 'package/ssh' / name for name in
                   ('MarbleSshShell.c', 'MarbleSftpServer.c',
                    'zshrc', 'zprofile', 'profile', 'bashrc')]
    version = hashlib.sha256((IOS_TARGET + ''.join(map(
        digest, [builder, patch, *archives, *ssh_sources]))).encode()).hexdigest()
    build = BUILD / 'ssh' / version
    programs = {'marble-dropbear': build / 'dropbear-2025.89/dropbear',
                'marble-ssh-shell': build / 'ssh-shell/marble-ssh-shell',
                'marble-ssh-dash': build / 'dash-0.5.12/src/dash',
                'sftp-server': build / 'sftp-server/sftp-server'}
    if not all(p.is_file() for p in programs.values()):
        if build.exists():
            shutil.rmtree(build)
        build.parent.mkdir(exist_ok=True)
        subprocess.run(['bash', builder, build, *archives], check=True)
    for name, path in programs.items():
        hashes.add(bytes.fromhex(
            _sign_runtime_binary(path, 'org.unixnu.' + name)))
        files['bin/' + name] = (0o755, path.read_bytes())
    files['bin/marble-ssh-keys/authorized_keys'] = (0o600, (key + '\n').encode())
    for source_name, staged_name in (('zshrc', '.zshrc'), ('zprofile', '.zprofile'),
                                     ('profile', 'profile'), ('bashrc', 'bashrc')):
        files['bin/marble-ssh/' + staged_name] = (
            0o644, (DEVICE / 'package/ssh' / source_name).read_bytes())
    label = 'org.unixnu.marble.ssh'
    job = dict(Label=label, UserName='root', GroupName='wheel', RunAtLoad=True,
               KeepAlive=True, ThrottleInterval=10, ProcessType='Interactive',
               ProgramArguments=['/usr/libexec/marble-dropbear', '-F', '-R', '-s',
                                 '-p', '0.0.0.0:2222', '-D', '/usr/libexec/marble-ssh-keys',
                                 '-P', '/private/var/run/marble-dropbear.pid'])
    files['daemons/' + label + '.plist'] = (0o644, plistlib.dumps(job))
    cache['LaunchDaemons']['/System/Library/LaunchDaemons/' + label + '.plist'] = job
