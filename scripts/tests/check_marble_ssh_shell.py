#!/usr/bin/env python3
"""Host tests for the SSH shell launcher and the minimal SFTP v3 server."""
import os
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SSH_SRC = ROOT / 'package/ssh'

# SFTP constants
FXP_INIT = 1
FXP_VERSION = 2
FXP_OPEN = 3
FXP_CLOSE = 4
FXP_READ = 5
FXP_WRITE = 6
FXP_LSTAT = 7
FXP_FSTAT = 8
FXP_SETSTAT = 9
FXP_FSETSTAT = 10
FXP_OPENDIR = 11
FXP_READDIR = 12
FXP_REMOVE = 13
FXP_MKDIR = 14
FXP_RMDIR = 15
FXP_REALPATH = 16
FXP_STAT = 17
FXP_RENAME = 18
FXP_READLINK = 19
FXP_EXTENDED = 200
FXP_STATUS = 101
FXP_HANDLE = 102
FXP_DATA = 103
FXP_NAME = 104
FXP_ATTRS = 105

FX_OK = 0
FX_EOF = 1
FX_NO_SUCH_FILE = 2
FX_PERMISSION_DENIED = 3
FX_FAILURE = 4
FX_BAD_MESSAGE = 5
FX_OP_UNSUPPORTED = 8

ATTR_SIZE = 0x1
ATTR_UIDGID = 0x2
ATTR_PERMISSIONS = 0x4
ATTR_ACMODTIME = 0x8

PFLAG_READ = 0x1
PFLAG_WRITE = 0x2
PFLAG_APPEND = 0x4
PFLAG_CREAT = 0x8
PFLAG_TRUNC = 0x10
PFLAG_EXCL = 0x20


def s(value):
    if isinstance(value, str):
        value = value.encode()
    return struct.pack('>I', len(value)) + value


def attrs(flags=0, size=None, uidgid=None, permissions=None, times=None):
    out = struct.pack('>I', flags)
    if flags & ATTR_SIZE:
        out += struct.pack('>Q', size)
    if flags & ATTR_UIDGID:
        out += struct.pack('>II', *uidgid)
    if flags & ATTR_PERMISSIONS:
        out += struct.pack('>I', permissions)
    if flags & ATTR_ACMODTIME:
        out += struct.pack('>II', *times)
    return out


class PacketReader:
    def __init__(self, stream):
        self.stream = stream

    def _read(self, n):
        data = b''
        while len(data) < n:
            chunk = self.stream.read(n - len(data))
            if not chunk:
                raise EOFError('sftp server closed')
            data += chunk
        return data

    def packet(self):
        (length,) = struct.unpack('>I', self._read(4))
        body = self._read(length)
        return body[0], body[1:]


def parse_status(payload):
    (req_id, code) = struct.unpack('>II', payload[:8])
    return req_id, code


def parse_attrs(payload, offset=0):
    (flags,) = struct.unpack_from('>I', payload, offset)
    offset += 4
    result = {'flags': flags}
    if flags & ATTR_SIZE:
        (result['size'],) = struct.unpack_from('>Q', payload, offset)
        offset += 8
    if flags & ATTR_UIDGID:
        result['uid'], result['gid'] = struct.unpack_from('>II', payload, offset)
        offset += 8
    if flags & ATTR_PERMISSIONS:
        (result['perm'],) = struct.unpack_from('>I', payload, offset)
        offset += 4
    if flags & ATTR_ACMODTIME:
        result['atime'], result['mtime'] = struct.unpack_from('>II', payload, offset)
        offset += 8
    return result, offset


def parse_name(payload):
    (req_id, count) = struct.unpack('>II', payload[:8])
    offset = 8
    entries = []
    for _ in range(count):
        (name_len,) = struct.unpack_from('>I', payload, offset)
        offset += 4
        name = payload[offset:offset + name_len].decode()
        offset += name_len
        (long_len,) = struct.unpack_from('>I', payload, offset)
        offset += 4 + long_len
        attrs_data, offset = parse_attrs(payload, offset)
        entries.append((name, attrs_data))
    return req_id, entries


def make_valid_name(seed=0x123456789ABCDE):
    value = seed & 0xFFFFFFFFFFFFFF
    raw = value.to_bytes(7, 'big')
    low = 0
    for byte in raw:
        low ^= byte
    full = raw + bytes([low])
    return '.jbroot-' + full.hex().upper()


class TestMarbleSftpServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.binary = Path(cls.tmp.name) / 'sftp-server'
        subprocess.run([
            'clang', '-O2', '-Wall', '-Wextra', '-Werror',
            '-o', str(cls.binary), str(SSH_SRC / 'MarbleSftpServer.c'),
        ], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.proc = subprocess.Popen(
            [str(self.binary)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            cwd=self.work.name)
        self.reader = PacketReader(self.proc.stdout)
        self.next_id = 1
        self.init()

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(timeout=5)
        for stream in (self.proc.stdin, self.proc.stdout):
            if stream:
                stream.close()
        self.work.cleanup()

    def send(self, packet_type, payload=b''):
        body = bytes([packet_type]) + payload
        self.proc.stdin.write(struct.pack('>I', len(body)) + body)
        self.proc.stdin.flush()

    def init(self):
        self.send(FXP_INIT, struct.pack('>I', 3))
        packet_type, payload = self.reader.packet()
        self.assertEqual(packet_type, FXP_VERSION)
        (version,) = struct.unpack('>I', payload[:4])
        self.assertEqual(version, 3)

    def request(self, packet_type, payload):
        req_id = self.next_id
        self.next_id += 1
        self.send(packet_type, struct.pack('>I', req_id) + payload)
        response_type, response = self.reader.packet()
        if response_type != FXP_STATUS:
            self.assertEqual(struct.unpack('>I', response[:4])[0], req_id)
        return response_type, response

    def status(self, packet_type, payload, expected=FX_OK):
        response_type, response = self.request(packet_type, payload)
        self.assertEqual(response_type, FXP_STATUS)
        req_id, code = parse_status(response)
        self.assertEqual(code, expected)
        return req_id

    def handle(self, packet_type, payload):
        response_type, response = self.request(packet_type, payload)
        self.assertEqual(response_type, FXP_HANDLE)
        (req_id, handle_len) = struct.unpack('>II', response[:8])
        self.assertEqual(handle_len, 4)
        return response[4:12]  # length-prefixed SFTP handle string

    def test_roundtrip(self):
        root = os.path.realpath(self.work.name)
        response_type, response = self.request(FXP_REALPATH, s('.'))
        self.assertEqual(response_type, FXP_NAME)
        _, entries = parse_name(response)
        self.assertEqual(entries[0][0], root)

        self.status(FXP_MKDIR, s('sub') + attrs())
        response_type, response = self.request(FXP_STAT, s('sub'))
        self.assertEqual(response_type, FXP_ATTRS)
        parsed, _ = parse_attrs(response, 4)
        self.assertTrue(parsed['perm'] & 0o040000)  # S_IFDIR

        handle = self.handle(
            FXP_OPEN,
            s('sub/file.txt') + struct.pack('>I', PFLAG_WRITE | PFLAG_CREAT | PFLAG_TRUNC) +
            attrs(ATTR_PERMISSIONS, permissions=0o644))
        self.status(FXP_WRITE, handle + struct.pack('>Q', 0) + s(b'hello world'))
        self.status(FXP_CLOSE, handle)
        response_type, response = self.request(FXP_STAT, s('sub/file.txt'))
        self.assertEqual(response_type, FXP_ATTRS)
        parsed, _ = parse_attrs(response, 4)
        self.assertEqual(parsed['size'], 11)
        self.assertEqual(parsed['perm'] & 0o777, 0o644)

        handle = self.handle(
            FXP_OPEN, s('sub/file.txt') + struct.pack('>I', PFLAG_READ) + attrs())
        response_type, response = self.request(
            FXP_READ, handle + struct.pack('>QI', 0, 5))
        self.assertEqual(response_type, FXP_DATA)
        (data_len,) = struct.unpack('>I', response[4:8])
        self.assertEqual(response[8:8 + data_len], b'hello')
        response_type, response = self.request(
            FXP_READ, handle + struct.pack('>QI', 5, 100))
        self.assertEqual(response_type, FXP_DATA)
        (data_len,) = struct.unpack('>I', response[4:8])
        self.assertEqual(response[8:8 + data_len], b' world')
        self.status(FXP_READ, handle + struct.pack('>QI', 11, 1), FX_EOF)
        self.status(FXP_CLOSE, handle)

        self.status(FXP_RENAME, s('sub/file.txt') + s('sub/renamed.txt'))
        self.status(FXP_STAT, s('sub/file.txt'), FX_NO_SUCH_FILE)
        self.status(FXP_EXTENDED,
                    s('posix-rename@openssh.com') + s('sub/renamed.txt') + s('sub/file2.txt'))
        self.status(FXP_SETSTAT,
                    s('sub/file2.txt') + attrs(ATTR_PERMISSIONS, permissions=0o600))
        response_type, response = self.request(FXP_STAT, s('sub/file2.txt'))
        parsed, _ = parse_attrs(response, 4)
        self.assertEqual(parsed['perm'] & 0o777, 0o600)

        handle = self.handle(FXP_OPENDIR, s('sub'))
        names = []
        while True:
            response_type, response = self.request(FXP_READDIR, handle)
            if response_type == FXP_STATUS:
                _, code = parse_status(response)
                self.assertEqual(code, FX_EOF)
                break
            self.assertEqual(response_type, FXP_NAME)
            _, entries = parse_name(response)
            names.extend(name for name, _ in entries)
        self.assertEqual(names, ['file2.txt'])
        self.status(FXP_CLOSE, handle)

        self.status(FXP_REMOVE, s('sub/file2.txt'))
        self.status(FXP_RMDIR, s('sub'))
        self.status(FXP_RMDIR, s('sub'), FX_NO_SUCH_FILE)
        self.status(FXP_CLOSE, s(b'\0\0\0\x7f'), FX_FAILURE)


class TestMarbleSshShell(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.source = Path(cls.tmp.name) / 'test_shell.c'
        cls.binary = Path(cls.tmp.name) / 'test_shell'
        cls.source.write_text(r'''
#define MARBLE_SSH_SHELL_HOST_TEST
#include "MarbleSshShell.c"
#include <assert.h>
int main(int argc, char **argv) {
    assert(marble_ssh_valid_jbroot_name(".jbroot-2B41EA74649BD4DF"));
    assert(!marble_ssh_valid_jbroot_name(".jbroot-2B41EA74649BD4DE"));
    assert(!marble_ssh_valid_jbroot_name(".jbroot-0000000000000000"));
    assert(!marble_ssh_valid_jbroot_name(".jbroot-2b41ea74649bd4df"));
    assert(!marble_ssh_valid_jbroot_name(".jbroot-2B41EA74649BD4D"));
    assert(strcmp(MARBLE_APPS_TRUST, "/usr/lib/UniXNUAppSync.dylib") == 0);
    assert(strcmp(MARBLE_FALLBACK_SHELL, "/usr/libexec/marble-ssh-dash") == 0);
    char path[2048];
    marble_ssh_build_path("/x/.jbroot-2B41EA74649BD4DF", path, sizeof(path));
    assert(strcmp(path, "/x/.jbroot-2B41EA74649BD4DF/usr/bin:"
        "/x/.jbroot-2B41EA74649BD4DF/usr/sbin:"
        "/x/.jbroot-2B41EA74649BD4DF/bin:"
        "/x/.jbroot-2B41EA74649BD4DF/sbin:/usr/bin:/bin:/usr/sbin:/sbin") == 0);
    marble_ssh_build_path(NULL, path, sizeof(path));
    assert(strcmp(path, "/usr/bin:/bin:/usr/sbin:/sbin") == 0);
    if (argc == 3) {
        int rc = marble_ssh_find_jbroot(argv[1], path, sizeof(path));
        if (rc == 0) {
            printf("%s\n", path);
            return 0;
        }
        return rc == -1 ? 10 : 11;
    }
    return 0;
}
''')
        subprocess.run([
            'clang', '-O2', '-Wall', '-Wextra', '-Werror',
            '-I', str(SSH_SRC), str(cls.source), '-o', str(cls.binary),
        ], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_find(self, apps):
        return subprocess.run([str(self.binary), str(apps), 'x'],
                              capture_output=True, text=True)

    def test_no_jbroot(self):
        with tempfile.TemporaryDirectory() as td:
            result = self.run_find(td)
            self.assertEqual(result.returncode, 10)

    def test_single_valid_jbroot(self):
        with tempfile.TemporaryDirectory() as td:
            name = make_valid_name()
            (Path(td) / name).mkdir()
            result = self.run_find(td)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), f'{td}/{name}')

    def test_invalid_checksum_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            bad = make_valid_name()
            bad = bad[:-1] + ('0' if bad[-1] != '0' else '1')
            (Path(td) / bad).mkdir()
            result = self.run_find(td)
            self.assertEqual(result.returncode, 10)

    def test_ambiguous_jbroot_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / make_valid_name(0x123456789ABCDE)).mkdir()
            (Path(td) / make_valid_name(0x11111111111111)).mkdir()
            result = self.run_find(td)
            self.assertEqual(result.returncode, 11)


if __name__ == '__main__':
    unittest.main(verbosity=2)
