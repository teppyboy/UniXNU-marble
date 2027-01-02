#!/usr/bin/env python3
"""Validate the pinned Bluetooth firmware set, kernel hash table, and TLV parser."""
import hashlib
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
DEVICE = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
import marble_bluetooth as bt
import target


def check_manifest():
    manifest = bt._metadata(DEVICE / 'firmware/bluetooth/manifest.json')
    files = manifest['files']
    if len(files) != 112:
        raise SystemExit(f'Expected 112 Bluetooth firmware files, found {len(files)}')
    inc = DEVICE / 'package/MarbleBluetoothFirmwareManifest.inc'
    if inc.read_text() != bt.firmware_manifest_inc(manifest):
        raise SystemExit('MarbleBluetoothFirmwareManifest.inc differs from firmware/bluetooth/manifest.json')
    root = target.INPUTS / 'firmware/bluetooth'
    for name, spec in sorted(files.items()):
        data = (root / name).read_bytes()
        if len(data) != spec['bytes']:
            raise SystemExit(f'Firmware size mismatch: {name}')
        if hashlib.sha256(data).hexdigest() != spec['sha256']:
            raise SystemExit(f'Firmware hash mismatch: {name}')
        bt.validate_firmware(name, data)
    return manifest, root


def check_rejections(root):
    patch = (root / 'hpbtfw20.tlv').read_bytes()
    nvm = (root / 'hpnv20.bin').read_bytes()
    tag_overflow = bytearray(nvm)
    tag_overflow[6:8] = (0xffff).to_bytes(2, 'little')
    bad = {
        'empty': b'',
        'short': b'\x01\x00\x00\x00',
        'bad type': b'\x05\x00\x00\x00' + bytes(32),
        'patch length': bytes([patch[0], patch[1], patch[2], patch[3] + 1]) + patch[4:],
        'patch truncated': patch[:-1],
        'patch mode': patch[:14] + bytes([4]) + patch[15:],
        'nvm truncated': nvm[:-1],
        'nvm tag overflow': bytes(tag_overflow),
        'nvm trailing': nvm + b'\x00',
    }
    for label, data in bad.items():
        try:
            bt.validate_firmware(label, data)
        except ValueError:
            continue
        raise SystemExit(f'Validator accepted malformed firmware: {label}')


def check_kernel_validator(root):
    patch = root / 'hpbtfw20.tlv'
    nvm = root / 'hpnv20.bin'
    source = r'''
#include <assert.h>
#include <stdio.h>
#include <string.h>
#include <stdlib.h>
#include "MarbleBluetoothFirmware.h"
static unsigned char *read_file(const char *path, size_t *size) {
    FILE *f = fopen(path, "rb");
    assert(f);
    fseek(f, 0, SEEK_END);
    long n = ftell(f);
    fseek(f, 0, SEEK_SET);
    unsigned char *p = malloc((size_t)n);
    assert(p && fread(p, 1, (size_t)n, f) == (size_t)n);
    fclose(f);
    *size = (size_t)n;
    return p;
}
int main(int argc, char **argv) {
    assert(argc == 3);
    size_t patch_size = 0, nvm_size = 0;
    unsigned char *patch = read_file(argv[1], &patch_size);
    unsigned char *nvm = read_file(argv[2], &nvm_size);
    assert(marble_bt_tlv_valid(patch, patch_size));
    assert(marble_bt_tlv_valid(nvm, nvm_size));
    assert(!marble_bt_tlv_valid(patch, patch_size - 1));
    assert(!marble_bt_tlv_valid(nvm, nvm_size - 1));
    assert(!marble_bt_tlv_valid(patch, 0));
    unsigned char *copy = malloc(patch_size);
    memcpy(copy, patch, patch_size);
    copy[14] = 4;
    assert(!marble_bt_tlv_valid(copy, patch_size));
    memcpy(copy, nvm, nvm_size);
    copy[4 + 2] = 0xff;
    copy[4 + 3] = 0xff;
    assert(!marble_bt_tlv_valid(copy, nvm_size));
    free(copy); free(patch); free(nvm);
    puts("Bluetooth TLV validator: patch and NVM accepted, malformed variants rejected");
    return 0;
}
'''
    with tempfile.TemporaryDirectory(prefix='bt-tlv-') as tmp:
        c = Path(tmp) / 'check.c'
        exe = Path(tmp) / 'check'
        c.write_text(source)
        subprocess.run(['cc', '-std=c11', '-O1', '-Wall', '-Wextra', '-Werror',
                        '-I' + str(DEVICE / 'package'), str(c), '-o', str(exe)], check=True)
        subprocess.run([str(exe), str(patch), str(nvm)], check=True)


def check_wcn_alias():
    src_text = (DEVICE / 'package/MarbleBluetoothFirmware.c').read_text()
    start = src_text.index('struct marble_bt_firmware_manifest_entry {')
    end = src_text.index('int marble_bt_firmware_read(')
    snippet = src_text[start:end]
    harness = f'''
#include <assert.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
{snippet}
int main(void) {{
    const char *disk = NULL;
    assert(firmware_name("qca/wcnhpbtfw21.tlv"));
    assert(firmware_manifest_resolve("wcnhpbtfw21.tlv", &disk) != NULL);
    assert(strcmp(disk, "hpbtfw21.tlv") == 0);
    assert(firmware_name("qca/wcnhpnv21g.bin"));
    assert(firmware_manifest_resolve("wcnhpnv21g.bin", &disk) != NULL);
    assert(strcmp(disk, "hpnv21g.bin") == 0);
    assert(firmware_manifest_resolve("hpbtfw21.tlv", &disk) != NULL);
    assert(strcmp(disk, "hpbtfw21.tlv") == 0);
    assert(firmware_manifest_resolve("hpnv21g.bin", &disk) != NULL);
    assert(strcmp(disk, "hpnv21g.bin") == 0);
    assert(firmware_manifest_resolve("wcnhpbtfw99.tlv", &disk) == NULL);
    assert(!firmware_name("other/hpbtfw21.tlv"));
    puts("Bluetooth wcn* alias resolution: OK");
    return 0;
}}
'''
    with tempfile.TemporaryDirectory(prefix='bt-alias-') as tmp:
        c = Path(tmp) / 'alias.c'
        exe = Path(tmp) / 'alias'
        c.write_text(harness)
        subprocess.run(['cc', '-std=c11', '-O1', '-Wall', '-Wextra', '-Werror',
                        '-I' + str(DEVICE / 'package'), str(c), '-o', str(exe)], check=True)
        subprocess.run([str(exe)], check=True)


def main():
    manifest, root = check_manifest()
    check_rejections(root)
    check_kernel_validator(root)
    check_wcn_alias()
    print(f'PASS: {len(manifest["files"])} Bluetooth firmware files match manifest, kernel table, hashes, and TLV parser')


if __name__ == '__main__':
    main()
