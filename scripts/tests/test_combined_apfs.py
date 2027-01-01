#!/usr/bin/env python3
"""Comprehensive unit and integration tests for make_combined_apfs.py.

Pure user-space tests only (zero USB, fastboot, ADB, sudo, or host APFS mount tools).
Reuses scripts/tests/test_apfs_seal.py to synthesize a real sealed OS APFS container
with integrity_meta, hashed fsroot tree, fext tree, snapshot, reaper/reap_list, and
free queue, then exercises single-CIB, multi-CIB (>126 chunks, real 32+ GiB sparse),
partial-tail extension, FQ[0] relocation, multi-CAB, overlay reconstruction,
compression, refusal guards, verifier negative checks, and real 141-82131-106.sealed.dmg
read-only dry-run geometry checks.
"""
import base64
import hashlib
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
if (HERE / 'make_combined_apfs.py').is_file():
    sys.path.insert(0, str(HERE))
else:
    sys.path.insert(0, str(HERE.parent))
import make_combined_apfs as MCA  # noqa: E402
MCA_SCRIPT = Path(MCA.__file__).resolve()

REPO_ROOT = MCA.REPO_ROOT
sys.path.insert(0, str(REPO_ROOT / 'scripts'))
sys.path.insert(0, str(REPO_ROOT / 'scripts/tests'))
sys.path.insert(0, str(REPO_ROOT / 'shared/source/scripts'))

import make_data_apfs  # noqa: E402
import mkapfs  # noqa: E402
import test_apfs_seal  # noqa: E402
from unixnu import apfs_codec as C  # noqa: E402
from unixnu import apfs_verify as V  # noqa: E402

SEALER = str(REPO_ROOT / 'shared/source/scripts/unixnu/apfs_seal.py')
REAL_SEALED_OS = REPO_ROOT / 'outputs/UniXNU_marble/inputs/system/ipsw/141-82131-106.sealed.dmg'
REAL_SEALED_META = REPO_ROOT / 'outputs/UniXNU_marble/inputs/system/ipsw/141-82131-106.sealed.json'
REAL_STORAGE_PLAN = REPO_ROOT / 'outputs/UniXNU_marble/backup/plan-dual/storage_plan.json'
REAL_DATA_UUID = uuid.UUID('1638291E-1779-42CC-BB9D-6C19D814759A')
FIXED_TIME = 1767225600
BS = MCA.BS


def make_sealed_os_fixture(work_dir):
    """Build and seal a 32 MiB synthetic OS container (role=0x1).

    Populates sm_dev[0].sm_addr_offset -> CIB_PA in the synthetic fixture before
    sealing so the spaceman matches real Apple APFS images (test_apfs_seal omits
    that pointer and relies on apfs_seal.locate_cib's fallback scan).
    """
    unsealed = Path(work_dir) / 'os_unsealed.img'
    sealed = Path(work_dir) / 'os_sealed.img'
    meta = Path(work_dir) / 'os_sealed.json'
    test_apfs_seal.build_image(str(unsealed))
    with open(unsealed, 'r+b') as fh:
        raw = bytearray(fh.read())
        sp_pa = test_apfs_seal.SPACEMAN_PA
        sp = bytearray(raw[sp_pa * BS:(sp_pa + 1) * BS])
        struct.pack_into('<Q', sp, 0xa08, test_apfs_seal.CIB_PA)
        C.set_cksum(sp)
        raw[sp_pa * BS:(sp_pa + 1) * BS] = sp
        fh.seek(0)
        fh.write(raw)
    res = subprocess.run(
        [sys.executable, SEALER, '--in', str(unsealed), '--out', str(sealed), '--json', str(meta)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f'apfs_seal failed: {res.stderr}')
    summary = json.loads(meta.read_text(encoding='utf-8'))
    return sealed, unsealed, summary


def populate_data_dir(base_dir):
    """Create a realistic Data tree (nested dirs, files, empty file, symlink, manifest, xattrs)."""
    root = Path(base_dir)
    root.mkdir(parents=True, exist_ok=True)
    (root / 'mobile/Library/Preferences').mkdir(parents=True)
    (root / 'root/Library/Preferences').mkdir(parents=True)
    (root / 'containers/Data/Application/TESTAPP').mkdir(parents=True)
    (root / 'keybags').mkdir(parents=True)
    (root / 'tmp').mkdir(parents=True)

    payload_small = b'hello-ios27-combined-apfs\n'
    payload_multi = bytes((i * 37 + 11) & 0xff for i in range(4096 * 3 + 123))
    (root / 'mobile/Library/Preferences/test.plist').write_bytes(payload_small)
    (root / 'containers/Data/Application/TESTAPP/blob.bin').write_bytes(payload_multi)
    (root / 'mobile/empty.txt').write_bytes(b'')
    os.symlink('/private/var/mobile/Library/Preferences/test.plist', root / 'mobile/pref_link')
    os.symlink('TESTAPP/blob.bin', root / 'containers/Data/Application/latest_blob')

    manifest = root.parent / 'data.manifest'
    rows = [
        f'{stat.S_IFDIR | 0o755:o}\t501\t501\tmobile',
        f'{stat.S_IFDIR | 0o700:o}\t501\t501\tmobile/Library',
        f'{stat.S_IFDIR | 0o700:o}\t501\t501\tmobile/Library/Preferences',
        f'{stat.S_IFREG | 0o600:o}\t501\t501\tmobile/Library/Preferences/test.plist',
        f'{stat.S_IFREG | 0o644:o}\t501\t501\tmobile/empty.txt',
        f'{stat.S_IFLNK | 0o755:o}\t501\t501\tmobile/pref_link',
        f'{stat.S_IFDIR | 0o1777:o}\t0\t0\ttmp',
        f'{stat.S_IFDIR | 0o755:o}\t0\t0\tkeybags',
        f'{stat.S_IFREG | 0o640:o}\t501\t501\tcontainers/Data/Application/TESTAPP/blob.bin',
    ]
    manifest.write_text('\n'.join(rows) + '\n', encoding='utf-8')

    xattrs = {
        'mobile/Library/Preferences/test.plist': {
            'com.apple.TextEncoding': b'utf-8;134217984',
            'user.marble.tag': b'combined-apfs-v1',
        },
        'containers/Data/Application/TESTAPP': {
            'com.apple.metadata:test': b'\x01\x02\x03\x04',
        },
    }
    expected_tree = {
        'mobile': {'mode': stat.S_IFDIR | 0o755, 'uid': 501, 'gid': 501},
        'mobile/Library/Preferences': {'mode': stat.S_IFDIR | 0o700, 'uid': 501, 'gid': 501},
        'mobile/Library/Preferences/test.plist': {
            'mode': stat.S_IFREG | 0o600, 'uid': 501, 'gid': 501, 'content': payload_small,
        },
        'mobile/empty.txt': {
            'mode': stat.S_IFREG | 0o644, 'uid': 501, 'gid': 501, 'content': b'',
        },
        'mobile/pref_link': {
            'mode': stat.S_IFLNK | 0o755, 'uid': 501, 'gid': 501,
            'symlink': b'/private/var/mobile/Library/Preferences/test.plist',
        },
        'containers/Data/Application/TESTAPP/blob.bin': {
            'mode': stat.S_IFREG | 0o640, 'uid': 501, 'gid': 501, 'content': payload_multi,
        },
        'containers/Data/Application/latest_blob': {
            'symlink': b'TESTAPP/blob.bin',
        },
        'tmp': {'mode': stat.S_IFDIR | 0o1777, 'uid': 0, 'gid': 0},
        'keybags': {'mode': stat.S_IFDIR | 0o755, 'uid': 0, 'gid': 0},
        'containers/Bundle': {'mode': stat.S_IFDIR | 0o755},
        'containers/Data/System': {'mode': stat.S_IFDIR | 0o755},
        'containers/Shared/SystemGroup': {'mode': stat.S_IFDIR | 0o755},
        'containers/Temp': {'mode': stat.S_IFDIR | 0o755},
    }
    return root, manifest, xattrs, expected_tree


def verify_prefix_untouched(os_path, combined_path, old_blocks):
    """Ensure blocks [1, old_blocks) match the sealed OS input byte-for-byte."""
    h_os = hashlib.sha256()
    h_cb = hashlib.sha256()
    total = (old_blocks - 1) * BS
    with open(os_path, 'rb') as f_os, open(combined_path, 'rb') as f_cb:
        f_os.seek(BS)
        f_cb.seek(BS)
        left = total
        while left > 0:
            n = min(1 << 20, left)
            c1 = f_os.read(n)
            c2 = f_cb.read(n)
            if c1 != c2:
                return False
            h_os.update(c1)
            h_cb.update(c2)
            left -= n
    return h_os.hexdigest() == h_cb.hexdigest()


class CombinedApfsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix='marble-combined-test-')
        cls.work = Path(cls._tmp.name)
        cls.sealed_os, cls.unsealed_os, cls.os_meta = make_sealed_os_fixture(cls.work)
        cls.data_dir, cls.data_manifest, cls.xattrs, cls.expected_tree = populate_data_dir(
            cls.work / 'data_root'
        )

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_single_cib_sealed_plus_data_and_overlay(self):
        out = self.work / 'single_cib.img'
        overlay = self.work / 'single_cib.overlay'
        rec_path = self.work / 'single_cib.json'
        target_blocks = 16384  # 64 MiB (1 chunk, extends partial 8192-block tail)
        rec = MCA.build_combined(
            self.sealed_os,
            target_blocks=target_blocks,
            data_uuid=REAL_DATA_UUID,
            out_path=out,
            overlay_out=overlay,
            data_dir=self.data_dir,
            data_manifest=self.data_manifest,
            xattrs_by_path=self.xattrs,
            when=FIXED_TIME,
            record_path=rec_path,
        )
        self.assertEqual(rec['block_count'], target_blocks)
        self.assertEqual(rec['volume0']['root_hash'], self.os_meta['root_hash'])
        self.assertEqual(rec['volume0']['role'], 0x1)
        self.assertEqual(rec['volume1']['role'], 0x40)
        self.assertEqual(rec['volume1']['uuid'], str(REAL_DATA_UUID).upper())
        self.assertEqual(rec['spaceman']['cib_count'], 1)
        self.assertEqual(rec['spaceman']['cab_count'], 0)
        self.assertEqual(rec['volume1']['xattr_count'], 3)
        self.assertTrue(verify_prefix_untouched(self.sealed_os, out, rec['old_block_count']))

        # Check overlay reconstructs combined image bit-for-bit across written regions.
        with open(overlay, 'rb') as ov, open(out, 'rb') as full:
            for seg in rec['overlay_segments']:
                ov.seek(seg['overlay_offset'])
                full.seek(seg['target_offset'])
                self.assertEqual(ov.read(seg['length']), full.read(seg['length']))

        vres = MCA.verify_combined_container(
            out,
            expected_vol0_root_hash=self.os_meta['root_hash'],
            expected_data_uuid=REAL_DATA_UUID,
            expected_data_tree=self.expected_tree,
            expected_xattrs=self.xattrs,
        )
        self.assertTrue(vres['ok'], vres['errors'])
        self.assertEqual(vres['free_blocks'], rec['free_blocks'])
        # Cross-check apfs_verify verified ALL vol0 records cleanly.
        v0 = next(v for v in vres['apfs_verify']['volumes'] if v['role'] == 0x1)
        self.assertEqual(v0['fsroot_tree']['hashes_bad'], 0)
        self.assertEqual(v0['file_info']['mismatched'], 0)
        self.assertGreater(v0['file_info']['verified'], 0)
        # Check deterministic reproducibility (rebuilding produces identical block 0 and vol1 metadata).
        out2 = self.work / 'single_cib_dup.img'
        rec2 = MCA.build_combined(
            self.sealed_os,
            target_blocks=target_blocks,
            data_uuid=REAL_DATA_UUID,
            out_path=out2,
            data_dir=self.data_dir,
            data_manifest=self.data_manifest,
            xattrs_by_path=self.xattrs,
            when=FIXED_TIME,
        )
        self.assertEqual(rec2['extents'], rec['extents'])
        with open(out, 'rb') as f1, open(out2, 'rb') as f2:
            self.assertEqual(f1.read(BS), f2.read(BS))
            self.assertEqual(rec['layout'], rec2['layout'])
        out2.unlink()

    def test_multi_cib_real_boundary_258_chunks_sparse(self):
        # 258 chunks with chunks_per_cib=126 -> 3 CIBs (126 + 126 + 6), 0 CABs!
        # Minus 1000 blocks exercises a partial final chunk (31768 blocks) too.
        target_blocks = 258 * 32768 - 1000  # 8,453,144 blocks (~32.25 GiB sparse)
        out = self.work / 'multi_cib_258.img'
        try:
            rec = MCA.build_combined(
                self.sealed_os,
                target_blocks=target_blocks,
                data_uuid=REAL_DATA_UUID,
                out_path=out,
                data_dir=self.data_dir,
                data_manifest=self.data_manifest,
                xattrs_by_path=self.xattrs,
                when=FIXED_TIME,
            )
            self.assertEqual(rec['spaceman']['chunk_count'], 258)
            self.assertEqual(rec['spaceman']['cib_count'], 3)
            self.assertEqual(rec['spaceman']['cab_count'], 0)
            self.assertEqual(rec['spaceman']['chunks_per_cib'], 126)
            self.assertGreater(rec['spaceman']['ip_block_count'], (258 + 3) * 3 - 1)
            self.assertTrue(verify_prefix_untouched(self.sealed_os, out, rec['old_block_count']))

            vres = MCA.verify_combined_container(
                out,
                expected_vol0_root_hash=self.os_meta['root_hash'],
                expected_data_uuid=REAL_DATA_UUID,
                expected_data_tree=self.expected_tree,
                expected_xattrs=self.xattrs,
            )
            self.assertTrue(vres['ok'], vres['errors'])
            self.assertEqual(vres['chunk_count'], 258)
            self.assertEqual(vres['cib_count'], 3)
            self.assertEqual(vres['cab_count'], 0)
        finally:
            if out.exists():
                out.unlink()

    def test_multi_cab_and_partial_tail_with_fq0_reset(self):
        # Clone sealed fixture and inject a stale FQ[0] entry referencing the old IP
        # so we prove FQ[0] is cleanly reset to empty upon IP relocation.
        mod_os = self.work / 'os_with_fq0.img'
        mod_os.write_bytes(self.sealed_os.read_bytes())
        with open(mod_os, 'r+b') as fh:
            raw = bytearray(fh.read())
            nx = C.parse_nx(bytes(raw[0:BS]))
            cpm, _maps, eph, _copy = MCA.read_active_cpm(memoryview(raw), nx)
            sp_pa = eph[nx['nx_spaceman_oid']]['cpm_paddr']
            sp_raw = bytes(raw[sp_pa * BS:(sp_pa + 1) * BS])
            sm_h, sm_devs, sm_fqs = MCA.parse_spaceman_raw(sp_raw)
            old_ip_base = sm_h['sm_ip_base']
            fq0_oid = sm_fqs[0]['sfq_tree_oid']
            fq0_pa = eph[fq0_oid]['cpm_paddr']
            # Write 1 ghost record (old_xid, old_ip_base) into FQ[0] and bump sfq_count=1.
            fq0_blk = test_apfs_seal.build_node(
                [(struct.pack('<QQ', nx['xid'], old_ip_base), b'')],
                0, True, fixed=(16, 8),
                obj=(fq0_oid, nx['xid'], mkapfs.EPHEMERAL | mkapfs.T_BTREE, mkapfs.T_FREE_QUEUE),
                footer=(14, BS, 16, 8, 16, 8, 1, 1),
            )
            # Mark ghost voff=0xffff explicitly.
            fq0_mut = bytearray(fq0_blk)
            struct.pack_into('<H', fq0_mut, 0x38 + 2, 0xffff)
            C.set_cksum(fq0_mut)
            raw[fq0_pa * BS:(fq0_pa + 1) * BS] = fq0_mut
            sm_fqs[0]['sfq_count'] = 1
            sm_fqs[0]['sfq_oldest_xid'] = nx['xid']
            xid_off = sm_h['sm_ip_bm_xid_offset']
            bm_off = sm_h['sm_ip_bitmap_offset']
            fn_off = sm_h['sm_ip_bm_free_next_offset']
            ao = sm_devs[0]['sm_addr_offset']
            new_sm = MCA.build_spaceman_raw(
                BS, sm_h, sm_devs, sm_fqs,
                ip_bm_xids=list(struct.unpack_from(f'<{sm_h["sm_ip_bm_size_in_blocks"]}Q', sp_raw, xid_off)),
                ip_bitmap_offs=list(struct.unpack_from(f'<{sm_h["sm_ip_bm_size_in_blocks"]}H', sp_raw, bm_off)),
                ip_bm_free_next=list(struct.unpack_from(f'<{sm_h["sm_ip_bm_block_count"]}H', sp_raw, fn_off)),
                main_addrs=list(struct.unpack_from(f'<{sm_devs[0]["sm_cib_count"]}Q', sp_raw, ao)),
                xid=nx['xid'], oid=nx['nx_spaceman_oid'],
            )
            raw[sp_pa * BS:(sp_pa + 1) * BS] = new_sm
            fh.seek(0)
            fh.write(raw)

        # 10 chunks with chunks_per_cib=2, cibs_per_cab=2 -> 5 CIBs -> 3 CABs!
        target_blocks = 10 * 32768 - 500
        out = self.work / 'multi_cab.img'
        try:
            rec = MCA.build_combined(
                mod_os,
                target_blocks=target_blocks,
                data_uuid=REAL_DATA_UUID,
                out_path=out,
                data_dir=self.data_dir,
                data_manifest=self.data_manifest,
                when=FIXED_TIME,
                chunks_per_cib_override=2,
                cibs_per_cab_override=2,
            )
            self.assertEqual(rec['spaceman']['fq0_cleared_entries'], 1)
            self.assertEqual(rec['spaceman']['chunk_count'], 10)
            self.assertEqual(rec['spaceman']['cib_count'], 5)
            self.assertEqual(rec['spaceman']['cab_count'], 3)
            vres = MCA.verify_combined_container(
                out,
                expected_vol0_root_hash=self.os_meta['root_hash'],
                expected_data_uuid=REAL_DATA_UUID,
                expected_data_tree={k: v for k, v in self.expected_tree.items()},
            )
            self.assertTrue(vres['ok'], vres['errors'])
            self.assertEqual(vres['cib_count'], 5)
            self.assertEqual(vres['cab_count'], 3)
        finally:
            if out.exists():
                out.unlink()

    def test_compressed_data_volume_and_cli(self):
        comp_dir = self.work / 'comp_data'
        comp_dir.mkdir()
        (comp_dir / 'big.txt').write_bytes(b'A' * 100000)
        (comp_dir / 'small.txt').write_bytes(b'B' * 500)
        xattrs_json = self.work / 'xattrs.json'
        xattrs_json.write_text(json.dumps({
            'small.txt': {'user.note': base64.b64encode(b'compressed-test').decode()}
        }), encoding='utf-8')
        out = self.work / 'comp_combined.img'
        rec_path = self.work / 'comp_combined.json'
        res = subprocess.run(
            [
                sys.executable, str(MCA_SCRIPT),
                '--os-image', str(self.sealed_os),
                '--out', str(out),
                '--blocks', '16384',
                '--uuid', str(REAL_DATA_UUID),
                '--data-dir', str(comp_dir),
                '--xattrs-json', str(xattrs_json),
                '--compress-data',
                '--time', str(FIXED_TIME),
                '--json', str(rec_path),
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        vres = MCA.verify_combined_container(
            out,
            expected_vol0_root_hash=self.os_meta['root_hash'],
            expected_data_uuid=REAL_DATA_UUID,
            expected_xattrs={'small.txt': {'user.note': b'compressed-test'}},
        )
        self.assertTrue(vres['ok'], vres['errors'])
        rec = json.loads(rec_path.read_text(encoding='utf-8'))
        # 100 KiB of 'A' compresses far below 25 blocks.
        self.assertLess(rec['volume1']['data_blocks'], 10)
        out.unlink()

    def test_verifier_catches_tampering(self):
        out = self.work / 'tamper.img'
        MCA.build_combined(
            self.sealed_os,
            target_blocks=16384,
            data_uuid=REAL_DATA_UUID,
            out_path=out,
            data_dir=self.data_dir,
            when=FIXED_TIME,
        )
        # 1. Tamper vol1 fs_alloc_count -> must fail.
        t1 = self.work / 'tamper_alloc.img'
        t1.write_bytes(out.read_bytes())
        with open(t1, 'r+b') as fh:
            raw = bytearray(fh.read())
            nx = C.parse_nx(bytes(raw[0:BS]))
            _om, ents, _nodes = MCA.read_omap_mv(memoryview(raw), nx['nx_omap_oid'])
            v1_pa = [e[4] for e in ents if e[0] == nx['fs_oids'][1]][0]
            sb = bytearray(raw[v1_pa * BS:(v1_pa + 1) * BS])
            struct.pack_into('<Q', sb, 0x58, struct.unpack_from('<Q', sb, 0x58)[0] + 1)
            C.set_cksum(sb)
            raw[v1_pa * BS:(v1_pa + 1) * BS] = sb
            fh.seek(0)
            fh.write(raw)
        vres = MCA.verify_combined_container(t1, expected_vol0_root_hash=self.os_meta['root_hash'])
        self.assertFalse(vres['ok'])
        self.assertTrue(any('fs_alloc_count' in e for e in vres['errors']), vres['errors'])
        t1.unlink()

        # 2. Tamper one byte in vol0 integrity_meta root hash -> apfs_verify must fail.
        t2 = self.work / 'tamper_vol0.img'
        t2.write_bytes(out.read_bytes())
        with open(t2, 'r+b') as fh:
            raw = bytearray(fh.read())
            nx = C.parse_nx(bytes(raw[0:BS]))
            _om, ents, _nodes = MCA.read_omap_mv(memoryview(raw), nx['nx_omap_oid'])
            v0_pa = [e[4] for e in ents if e[0] == nx['fs_oids'][0]][0]
            v0 = C.parse_volsb(bytes(raw[v0_pa * BS:(v0_pa + 1) * BS]))
            _vom, vents, _vn = MCA.read_omap_mv(memoryview(raw), v0['apfs_omap_oid'])
            im_pa = [e[4] for e in vents if e[0] == v0['apfs_integrity_meta_oid']][0]
            im_blk = bytearray(raw[im_pa * BS:(im_pa + 1) * BS])
            im_blk[0x80] ^= 0xff
            C.set_cksum(im_blk)
            raw[im_pa * BS:(im_pa + 1) * BS] = im_blk
            fh.seek(0)
            fh.write(raw)
        vres2 = MCA.verify_combined_container(t2, expected_vol0_root_hash=self.os_meta['root_hash'])
        self.assertFalse(vres2['ok'])
        t2.unlink()
        out.unlink()

    def test_refusal_guards(self):
        # target_blocks <= old_bc
        with self.assertRaises(ValueError):
            MCA.build_combined(self.sealed_os, target_blocks=8192, data_uuid=REAL_DATA_UUID, dry_run=True)
        # unsealed input refused by default
        with self.assertRaises(ValueError):
            MCA.build_combined(self.unsealed_os, target_blocks=16384, data_uuid=REAL_DATA_UUID, dry_run=True)
        # collision with vol0 name/uuid/role
        with self.assertRaises(ValueError):
            MCA.build_combined(self.sealed_os, target_blocks=16384, data_uuid=REAL_DATA_UUID,
                               data_name='TestSeal', dry_run=True)
        with self.assertRaises(ValueError):
            MCA.build_combined(self.sealed_os, target_blocks=16384,
                               data_uuid=uuid.UUID(bytes=bytes(range(16, 32))), dry_run=True)
        with self.assertRaises(ValueError):
            MCA.build_combined(self.sealed_os, target_blocks=16384, data_uuid=REAL_DATA_UUID,
                               data_role=0x1, dry_run=True)
        # CLI refuses overwrite and --out == --os-image
        existing = self.work / 'exists.img'
        existing.write_bytes(b'x')
        res = subprocess.run(
            [sys.executable, str(MCA_SCRIPT),
             '--os-image', str(self.sealed_os), '--out', str(existing),
             '--blocks', '16384', '--uuid', str(REAL_DATA_UUID)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        # Corrupted NXSB checksum rejected.
        bad = self.work / 'bad_nx.img'
        data = bytearray(self.sealed_os.read_bytes())
        data[0] ^= 0xff
        bad.write_bytes(data)
        with self.assertRaises(ValueError):
            MCA.build_combined(bad, target_blocks=16384, data_uuid=REAL_DATA_UUID, dry_run=True)
        bad.unlink()
        existing.unlink()

    def test_real_sealed_os_dry_run_and_unixnu_fit(self):
        if not REAL_SEALED_OS.is_file():
            self.skipTest('real sealed OS image absent')
        meta = json.loads(REAL_SEALED_META.read_text(encoding='utf-8'))
        # 1. Exact clean 73 GiB fit inside real unixnu (leaving ~985 MiB KernelSeed headroom)
        rec_73 = MCA.build_combined(
            REAL_SEALED_OS, target_gib=73, data_uuid=REAL_DATA_UUID,
            when=FIXED_TIME, dry_run=True,
        )
        self.assertEqual(rec_73['old_block_count'], 2628096)
        self.assertEqual(rec_73['block_count'], 73 * (1 << 30) // BS)
        self.assertEqual(rec_73['volume0']['name'], 'RaveC24C101.D83OS')
        self.assertEqual(rec_73['volume0']['role'], 0x1)
        self.assertEqual(rec_73['volume0']['root_hash'], meta['root_hash'])
        self.assertEqual(rec_73['spaceman']['chunk_count'], 584)
        self.assertEqual(rec_73['spaceman']['cib_count'], 5)
        self.assertEqual(rec_73['spaceman']['cab_count'], 0)
        self.assertEqual(rec_73['spaceman']['fq0_cleared_entries'], 2)
        self.assertEqual(rec_73['os_zero_extent'], {'offset': 134217728, 'length': 134217728})
        self.assertEqual(rec_73['spaceman']['sm_struct_size'], 0x9d8)
        self.assertEqual(rec_73['spaceman']['sm_addr_offset'], 0xa08)

        # 2. 19,405,312 blocks (~74.025 GiB) geometry dry-run
        rec_74 = MCA.build_combined(
            REAL_SEALED_OS, target_blocks=19405312, data_uuid=REAL_DATA_UUID,
            when=FIXED_TIME, dry_run=True,
        )
        self.assertEqual(rec_74['spaceman']['chunk_count'], 593)
        self.assertEqual(rec_74['spaceman']['cib_count'], 5)
        self.assertEqual(rec_74['spaceman']['cab_count'], 0)

        # 3. 80 GiB (640 chunks) geometry dry-run
        rec_80 = MCA.build_combined(
            REAL_SEALED_OS, target_gib=80, data_uuid=REAL_DATA_UUID,
            when=FIXED_TIME, dry_run=True,
        )
        self.assertEqual(rec_80['spaceman']['chunk_count'], 640)
        self.assertEqual(rec_80['spaceman']['cib_count'], 6)
        self.assertEqual(rec_80['spaceman']['cab_count'], 0)
        self.assertEqual(rec_80['spaceman']['ip_block_count'], (640 + 6) * 3)

        # Check unixnu fit against storage_plan.json if available.
        if REAL_STORAGE_PLAN.is_file():
            plan = json.loads(REAL_STORAGE_PLAN.read_text(encoding='utf-8'))
            usable = plan['unixnu_bytes'] - (1 << 20)  # 1 MiB tail reserve
            self.assertEqual(usable, 85900374016)
            # SystemOS packed + 1 MiB manifest + KernelSeed + 4 MiB guard clearance
            sysos_end = (1 << 20) + ((6385549312 + (1 << 20) - 1) & -(1 << 20))
            ks_end = sysos_end + ((93265920 + (1 << 20) - 1) & -(1 << 20))
            self.assertLessEqual(ks_end + 4 * (1 << 20) + rec_73['logical_bytes'], usable)


if __name__ == '__main__':
    unittest.main(verbosity=2)
