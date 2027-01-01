#!/usr/bin/env python3
"""Build a single-container multi-volume APFS image combining sealed OS + writable Data.

Pure user-space, read-only on the OS input image, zero host APFS/mount/disk tools.

Places the existing sealed OS volume (volume 0, e.g. RaveC24C101.D83OS, role=0x1,
incompat=0x28) untouched alongside a new unencrypted writable Data volume (volume 1,
role=0x40, incompat=0x8) inside the SAME NXSB / AppleAPFSContainer, matching real iOS.

Layout strategy (non-destructive to blocks [1, old_block_count)):
  * Block 0: updated NXSB pointing at the relocated checkpoint descriptor ring,
    updated nx_block_count, nx_fs_oid[1] = vol1_oid, nx_omap_oid = new_comap,
    nx_next_oid, nx_next_xid = old_xid + 1, nx_counters[0] += 1.
  * Blocks [1, old_block_count): preserved bit-for-bit untouched (volume 0, its
    snapshot, integrity_meta, fsroot hashed tree, fext tree, and old checkpoint ring).
  * Blocks [old_block_count, used_end):
      - new_xp_desc   (relocated checkpoint descriptor ring: CPM + NXSB copy at idx 0..1)
      - new_xp_data   (relocated checkpoint data ring: reaper, reap_list, other eph objs,
                       updated spaceman, rebuilt FQ[1], reset empty FQ[0])
      - new_comap     (container OMAP + B-tree mapping vol0 -> old_vol0_pa and vol1 -> vol1_sb)
      - vol1          (Data APSB, OMAP, fs_tree, extentref_tree, empty snap_meta_tree)
      - new_ip_bm     (relocated internal pool bitmap ring, 16 * new_ip_bm_size blocks)
      - new_ip        (relocated internal pool: copied/new chunk bitmaps, new CIBs, new CABs)
      - vol1_data     (Data volume file contents and compressed forks)

Critical APFS invariants preserved:
  * Bitmap polarity: 1 = allocated, 0 = free.
  * Every non-zero ci_bitmap_addr lies inside [sm_ip_base, sm_ip_base + sm_ip_block_count).
  * Old internal pool, old ip_bm, old xp_desc, and old xp_data remain marked allocated (1)
    in the copied chunk bitmaps; FQ[0] (IP free queue) is reset to empty so apfs.kext can
    never flush stale old-IP addresses against the relocated sm_ip_base.
  * FQ[1] (main free queue) retains all existing entries (verified allocated & < old_bc)
    and appends the freed old container OMAP blocks.
  * Partial tail chunk (old_chunks - 1) is extended to min(bpc, new_bc - start) with new
    bits explicitly cleared (0 = free).
  * Zero-free chunks keep ci_bitmap_addr = 0 (lazy bitmap allocation on first write).
  * Spaceman sm_struct_size / datazone (0x158..0x9d8 on Apple images) and sm_flags /
    sm_version are preserved verbatim; multi-CIB and multi-CAB layouts are supported.
"""
import argparse
import base64
import concurrent.futures
import json
import mmap
import os
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import nullcontext
from pathlib import Path


def _find_repo_root():
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / 'shared/source/scripts/unixnu/apfs_codec.py').is_file() and (
            parent / 'scripts/mkapfs.py'
        ).is_file():
            return parent
    raise RuntimeError('Cannot locate UniXNU-marble repo root containing scripts/mkapfs.py')


REPO_ROOT = _find_repo_root()
sys.path.insert(0, str(REPO_ROOT / 'scripts'))
sys.path.insert(0, str(REPO_ROOT / 'shared/source/scripts'))

import data_template  # noqa: E402
import make_data_apfs  # noqa: E402
import mkapfs  # noqa: E402
from unixnu import apfs_codec as C  # noqa: E402
from unixnu import apfs_seal as S  # noqa: E402
from unixnu import apfs_verify as V  # noqa: E402

BS = mkapfs.BS
GIB = 1 << 30
MIB = 1 << 20
ROLE_SYSTEM = 0x1
ROLE_DATA = make_data_apfs.ROLE_DATA
APFS_INCOMPAT_CASE_INSENSITIVE = 0x1
APFS_INCOMPAT_NORMALIZATION_INSENSITIVE = 0x8
APFS_INCOMPAT_SEALED_VOLUME = 0x20
APFS_FS_UNENCRYPTED = 0x1
IP_BM_TX_MULTIPLIER = mkapfs.IP_BM_TX_MULTIPLIER
IP_BM_INDEX_INVALID = mkapfs.IP_BM_INDEX_INVALID
FORMATTER_ID = b'make_combined_apfs.py'
T_REAP_LIST = 0x12
OBJ_TYPE_MASK = 0x0000ffff


def seal_obj(buf, oid, xid, otype, subtype=0):
    """Fill APFS obj_phys_t header (oid, xid, type, subtype) and Fletcher-64 checksum."""
    struct.pack_into('<QQII', buf, 8, oid, xid, otype, subtype)
    C.set_cksum(buf)


def bump_xid(raw, xid):
    """Return a copy of an APFS object block with updated o_xid and Fletcher-64 checksum."""
    buf = bytearray(raw)
    struct.pack_into('<Q', buf, 16, xid)
    C.set_cksum(buf)
    return bytes(buf)


def merge_block_ranges(block_numbers):
    """Sorted unique block numbers -> merged [(byte_offset, byte_len)] lists."""
    out = []
    for bno in sorted(set(block_numbers)):
        at = bno * BS
        if out and out[-1][0] + out[-1][1] == at:
            out[-1][1] += BS
        else:
            out.append([at, BS])
    return out


def set_bits_range(bm, lo, hi):
    """Set bits [lo, hi) in little-endian bitmap bytearray; reject double-allocation."""
    if lo < 0 or hi > len(bm) * 8 or lo > hi:
        raise ValueError(f'bitmap bit range [{lo}, {hi}) out of bounds')
    b = lo
    while b < hi and (b & 7):
        mask = 1 << (b & 7)
        if bm[b >> 3] & mask:
            raise ValueError(f'double allocation at chunk-relative block {b}')
        bm[b >> 3] |= mask
        b += 1
    while b + 8 <= hi:
        if bm[b >> 3]:
            for k in range(8):
                if bm[b >> 3] & (1 << k):
                    raise ValueError(f'double allocation at chunk-relative block {b + k}')
        bm[b >> 3] = 0xff
        b += 8
    while b < hi:
        mask = 1 << (b & 7)
        if bm[b >> 3] & mask:
            raise ValueError(f'double allocation at chunk-relative block {b}')
        bm[b >> 3] |= mask
        b += 1


def clear_bits_from(bm, start, total_bits):
    """Clear bits [start, total_bits) in little-endian bitmap bytearray."""
    b = start
    while b < total_bits and (b & 7):
        bm[b >> 3] &= ~(1 << (b & 7))
        b += 1
    while b + 8 <= total_bits:
        bm[b >> 3] = 0
        b += 8
    while b < total_bits:
        bm[b >> 3] &= ~(1 << (b & 7))
        b += 1


class XidTree(mkapfs.Tree):
    """mkapfs.Tree variant that stamps an explicit transaction xid instead of global XID=1."""

    def __init__(self, subtype, storage, xid, fixed=None, tree_flags=0):
        super().__init__(subtype, storage, fixed=fixed, tree_flags=tree_flags)
        self.xid = xid

    def _node(self, recs, level, is_root, oid, longest_k, longest_v):
        block = bytearray(BS)
        fixed = self.fixed is not None
        leaf = level == 0
        flags = (
            (mkapfs.BTNODE_ROOT if is_root else 0)
            | (mkapfs.BTNODE_LEAF if leaf else 0)
            | (mkapfs.BTNODE_FIXED if fixed else 0)
        )
        val_end = BS - (40 if is_root else 0)
        toc_len = self.toc_len(len(recs), leaf)
        key_base = 56 + toc_len
        koff = 0
        voff = 0
        for n, (k, v) in enumerate(recs):
            block[key_base + koff:key_base + koff + len(k)] = k
            voff += len(v)
            block[val_end - voff:val_end - voff + len(v)] = v
            if fixed:
                struct.pack_into('<HH', block, 56 + 4 * n, koff, voff)
            else:
                struct.pack_into('<HHHH', block, 56 + 8 * n, koff, len(k), voff, len(v))
            koff += len(k)
        free = val_end - voff - (key_base + koff)
        if free < 0:
            raise RuntimeError('b-tree node overflow')
        struct.pack_into('<HHI', block, 32, flags, level, len(recs))
        struct.pack_into(
            '<HHHHHHHH', block, 40, 0, toc_len, koff, free,
            mkapfs.BTOFF_INVALID, 0, mkapfs.BTOFF_INVALID, 0,
        )
        if is_root:
            ks, vs = self.fixed or (0, 0)
            lk, lv = (ks, vs) if fixed else (longest_k, longest_v)
            struct.pack_into(
                '<IIIIIIQQ', block, BS - 40, self.tree_flags, BS, ks, vs, lk, lv,
                len(self.records), self.node_count(),
            )
        otype = (mkapfs.T_BTREE if is_root else mkapfs.T_BTNODE) | self.storage
        seal_obj(block, oid, self.xid, otype, self.subtype)
        return bytes(block)


class DataVolume(mkapfs.Volume):
    """Unencrypted writable Data volume supporting custom xattrs and explicit transaction xid."""

    def __init__(self, index, name, root, xid, when, *, role=ROLE_DATA, volume_uuid=None,
                 compress=False, spool=None, plain=(), xattrs_by_path=None):
        super().__init__(index, name, root, compress, when, spool=spool, plain=plain,
                         role=role, volume_uuid=volume_uuid)
        self.xid = xid
        self.xattrs_by_path = dict(xattrs_by_path or {})
        self.xattr_count = 0

    def collect(self):
        self.items = []
        self.root.oid = mkapfs.ROOT_DIR_INO

        def walk(node, parent, path):
            for entry_name in sorted(node.children):
                child = node.children[entry_name]
                child.oid = self.new_oid()
                child.path = path + entry_name
                self.items.append((child, node.oid))
                if stat.S_ISDIR(child.mode):
                    walk(child, child.oid, child.path + '/')

        walk(self.root, mkapfs.ROOT_DIR_INO, '')
        self.data = {}
        self.decmpfs = {}
        self.inline = {}
        files = [node for node, _ in self.items if stat.S_ISREG(node.mode)]
        for node in files:
            node.size = os.path.getsize(node.source)
        forks, pool, spool = iter(()), None, self.spool
        if self.compress:
            if spool is None:
                raise ValueError('a compressed volume needs a spool file')
            pool = concurrent.futures.ProcessPoolExecutor()
            forks = pool.map(
                mkapfs.compressed_fork,
                [n.source for n in files if n.size > 0 and not self.is_plain(n)],
                chunksize=16,
            )
        for node in files:
            if node.size == 0:
                continue
            if self.compress and not self.is_plain(node):
                kind, rsrc = next(forks)
                if rsrc is not None and kind == 'inline':
                    self.inline[node.oid] = struct.pack(
                        '<IIQ', mkapfs.DECMPFS_MAGIC, mkapfs.DECMPFS_ZLIB_ATTR, node.size
                    ) + rsrc
                    continue
                if rsrc is not None and spool is not None and kind == 'rsrc':
                    sid = self.new_oid()
                    spool.seek(0, 2)
                    self.data[sid] = ('spool', spool.tell(), len(rsrc))
                    spool.write(rsrc)
                    self.decmpfs[node.oid] = (
                        struct.pack('<IIQ', mkapfs.DECMPFS_MAGIC, mkapfs.DECMPFS_ZLIB_RSRC, node.size),
                        sid,
                    )
                    continue
            self.data[node.oid] = ('file', node.source, node.size)
        if pool is not None:
            pool.shutdown()

    def _custom_xattrs(self, node, rel_path):
        merged = {}
        node_xattrs = getattr(node, 'xattrs', None)
        if node_xattrs:
            for k, v in node_xattrs.items():
                merged[k] = v
        if rel_path in self.xattrs_by_path:
            for k, v in self.xattrs_by_path[rel_path].items():
                merged[k] = v
        out = []
        for k in sorted(merged):
            v = merged[k]
            if isinstance(v, tuple):
                flags, data = v
            else:
                flags, data = mkapfs.XATTR_DATA_EMBEDDED, v
            if not isinstance(data, (bytes, bytearray)):
                raise TypeError(f'xattr {k!r} on {rel_path!r}: expected bytes')
            if len(data) > mkapfs.XATTR_MAX_EMBEDDED:
                raise ValueError(f'xattr {k!r} on {rel_path!r}: {len(data)} > {mkapfs.XATTR_MAX_EMBEDDED}')
            if k in ('com.apple.fs.symlink', 'com.apple.decmpfs', 'com.apple.ResourceFork'):
                raise ValueError(f'reserved xattr {k!r} cannot be overridden on {rel_path!r}')
            out.append((k, flags, bytes(data)))
        return out

    def fs_records(self):
        recs = []
        self.counts = {'files': 0, 'dirs': 0, 'symlinks': 0}
        self.xattr_count = 0
        t = self.when
        children = {mkapfs.ROOT_DIR_INO: 0}
        for _, parent in self.items:
            children[parent] = children.get(parent, 0) + 1

        def inode(oid, parent, node_mode, uid, gid, name, nchild_or_link, internal,
                  bsd_flags=0, dstream=None, uncompressed=0):
            fields = [(mkapfs.INO_EXT_TYPE_NAME, mkapfs.XF_DO_NOT_COPY,
                       name.encode('utf-8', 'surrogateescape') + b'\0')]
            if dstream is not None:
                fields.append((mkapfs.INO_EXT_TYPE_DSTREAM, mkapfs.XF_SYSTEM_FIELD, dstream))
            val = struct.pack(
                '<QQQQQQQiIIIIIHHQ',
                parent, oid, t, t, t, t, internal, nchild_or_link, 0, 0,
                bsd_flags, uid, gid, node_mode, 0, uncompressed,
            ) + mkapfs.xfields(fields)
            return (mkapfs.jkey(oid, mkapfs.J_INODE), val)

        def dstream(size, blocks):
            return struct.pack('<QQQQQ', size, blocks * BS, 0, 0, 0)

        def drec(parent, name, oid, dtype):
            enc = name.encode('utf-8', 'surrogateescape') + b'\0'
            key = mkapfs.jkey(parent, mkapfs.J_DIR_REC) + struct.pack(
                '<I', (mkapfs.name_hash(name) << 10) | len(enc)
            ) + enc
            return (key, struct.pack('<QQH', oid, t, dtype))

        def xattr(oid, name, flags, data):
            enc = name.encode('utf-8') + b'\0'
            return (
                mkapfs.jkey(oid, mkapfs.J_XATTR) + struct.pack('<H', len(enc)) + enc,
                struct.pack('<HH', flags, len(data)) + data,
            )

        def extents(sid, own_stream=True):
            start, n = self.extents[sid]
            out = [(mkapfs.jkey(sid, mkapfs.J_FILE_EXTENT) + struct.pack('<Q', 0),
                    struct.pack('<QQQ', n * BS, start, 0))]
            if own_stream:
                out.insert(0, (mkapfs.jkey(sid, mkapfs.J_DSTREAM_ID), struct.pack('<I', 1)))
            return out

        by_oid = {}
        by_oid.setdefault(mkapfs.ROOT_DIR_PARENT, []).extend([
            drec(mkapfs.ROOT_DIR_PARENT, 'private-dir', mkapfs.PRIV_DIR_INO, mkapfs.DT_DIR),
            drec(mkapfs.ROOT_DIR_PARENT, 'root', mkapfs.ROOT_DIR_INO, mkapfs.DT_DIR),
        ])
        r = self.root
        root_mine = by_oid.setdefault(mkapfs.ROOT_DIR_INO, [])
        root_mine.append(inode(
            mkapfs.ROOT_DIR_INO, mkapfs.ROOT_DIR_PARENT, r.mode, r.uid, r.gid, 'root',
            children.get(mkapfs.ROOT_DIR_INO, 0), mkapfs.INODE_NO_RSRC_FORK,
        ))
        for k, flags, data in self._custom_xattrs(r, ''):
            root_mine.append(xattr(mkapfs.ROOT_DIR_INO, k, flags, data))
            self.xattr_count += 1
        by_oid.setdefault(mkapfs.PRIV_DIR_INO, []).append(inode(
            mkapfs.PRIV_DIR_INO, mkapfs.ROOT_DIR_PARENT, stat.S_IFDIR | 0o755, 0, 0,
            'private-dir', 0, mkapfs.INODE_NO_RSRC_FORK,
        ))

        for node, parent in self.items:
            oid = node.oid
            mine = by_oid.setdefault(oid, [])
            if stat.S_ISDIR(node.mode):
                self.counts['dirs'] += 1
                mine.append(inode(oid, parent, node.mode, node.uid, node.gid, node.name,
                                  children.get(oid, 0), mkapfs.INODE_NO_RSRC_FORK))
                dtype = mkapfs.DT_DIR
            elif stat.S_ISLNK(node.mode):
                self.counts['symlinks'] += 1
                mine.append(inode(oid, parent, node.mode, node.uid, node.gid, node.name,
                                  1, mkapfs.INODE_NO_RSRC_FORK))
                mine.append(xattr(oid, 'com.apple.fs.symlink',
                                  mkapfs.XATTR_DATA_EMBEDDED | mkapfs.XATTR_FS_OWNED,
                                  node.target + b'\0'))
                dtype = mkapfs.DT_LNK
            else:
                self.counts['files'] += 1
                if oid in self.inline:
                    mine.append(inode(
                        oid, parent, node.mode, node.uid, node.gid, node.name, 1,
                        mkapfs.INODE_NO_RSRC_FORK | mkapfs.INODE_HAS_UNCOMPRESSED_SIZE,
                        mkapfs.UF_COMPRESSED, uncompressed=node.size,
                    ))
                    mine.append(xattr(oid, 'com.apple.decmpfs',
                                      mkapfs.XATTR_DATA_EMBEDDED, self.inline[oid]))
                elif oid in self.decmpfs:
                    header, sid = self.decmpfs[oid]
                    rsrc_len = self.data[sid][2]
                    mine.append(inode(
                        oid, parent, node.mode, node.uid, node.gid, node.name, 1,
                        mkapfs.INODE_HAS_RSRC_FORK | mkapfs.INODE_HAS_UNCOMPRESSED_SIZE,
                        mkapfs.UF_COMPRESSED, uncompressed=node.size,
                    ))
                    xd = struct.pack('<Q', sid) + dstream(rsrc_len, self.extents[sid][1])
                    mine.append(xattr(oid, 'com.apple.ResourceFork', mkapfs.XATTR_DATA_STREAM, xd))
                    mine.append(xattr(oid, 'com.apple.decmpfs', mkapfs.XATTR_DATA_EMBEDDED, header))
                    by_oid.setdefault(sid, []).extend(extents(sid, own_stream=False))
                elif oid in self.data:
                    mine.append(inode(oid, parent, node.mode, node.uid, node.gid, node.name,
                                      1, mkapfs.INODE_NO_RSRC_FORK,
                                      dstream=dstream(node.size, self.extents[oid][1])))
                    mine.extend(extents(oid))
                else:
                    mine.append(inode(oid, parent, node.mode, node.uid, node.gid, node.name,
                                      1, mkapfs.INODE_NO_RSRC_FORK))
                dtype = mkapfs.DT_REG
            for k, flags, data in self._custom_xattrs(node, node.path):
                mine.append(xattr(oid, k, flags, data))
                self.xattr_count += 1
            by_oid.setdefault(parent, []).append(drec(parent, node.name, oid, dtype))

        for oid in sorted(by_oid):
            recs.extend(sorted(by_oid[oid], key=self.sort_key))
        return recs


def read_active_cpm(mv, nx):
    """Read the active checkpoint map (supporting multi-block CPMs)."""
    desc_base = nx['nx_xp_desc_base']
    desc_blocks = nx['nx_xp_desc_blocks']
    idx = nx['nx_xp_desc_index']
    desc_len = nx['nx_xp_desc_len']
    if desc_len < 2 or desc_blocks < 2:
        raise ValueError(f'invalid checkpoint desc ring len={desc_len} blocks={desc_blocks}')
    maps = []
    cpm_first = None
    for step in range(desc_len - 1):
        pa = desc_base + ((idx + step) % desc_blocks)
        raw = bytes(mv[pa * BS:(pa + 1) * BS])
        if not C.cksum_ok(raw):
            raise ValueError(f'checkpoint map block {pa:#x} checksum mismatch')
        cpm = C.parse_cpm(raw)
        if cpm['xid'] != nx['xid']:
            raise ValueError(f'checkpoint map xid {cpm["xid"]:#x} != nx xid {nx["xid"]:#x}')
        if cpm_first is None:
            cpm_first = cpm
        maps.extend(cpm['cpm_map'])
        if cpm['cpm_flags'] & 1:
            break
    else:
        raise ValueError('active checkpoint map never set APFS_CHECKPOINT_MAP_LAST')
    nxsb_pa = desc_base + ((idx + desc_len - 1) % desc_blocks)
    nxsb_raw = bytes(mv[nxsb_pa * BS:(nxsb_pa + 1) * BS])
    if not C.cksum_ok(nxsb_raw):
        raise ValueError(f'checkpoint NXSB copy {nxsb_pa:#x} checksum mismatch')
    nxsb_copy = C.parse_nx(nxsb_raw)
    if nxsb_copy['xid'] != nx['xid']:
        raise ValueError(f'checkpoint NXSB copy xid {nxsb_copy["xid"]:#x} != block 0 xid {nx["xid"]:#x}')
    eph = {m['cpm_oid']: m for m in maps}
    return cpm_first, maps, eph, nxsb_copy


def parse_spaceman_raw(buf):
    """Parse spaceman_phys_t of arbitrary multiple-of-BS length."""
    if len(buf) < BS or len(buf) % BS != 0:
        raise ValueError(f'invalid spaceman size {len(buf)}')
    if not C.cksum_ok(buf):
        raise ValueError('spaceman Fletcher-64 checksum mismatch')
    h = C.SPACEMAN_HEAD.parse(buf)
    devs = []
    for i in range(2):
        bc, cc, cibc, cabc, fc, ao, r1, r2 = struct.unpack_from(C.SPACEMAN_DEV_FMT, buf, 0x30 + i * 48)
        devs.append({
            'sm_block_count': bc, 'sm_chunk_count': cc, 'sm_cib_count': cibc,
            'sm_cab_count': cabc, 'sm_free_count': fc, 'sm_addr_offset': ao,
            'sm_reserved': r1, 'sm_reserved2': r2,
        })
    fqs = []
    for i in range(3):
        cnt, tree, oldest, lim, p16, p32, res = struct.unpack_from(C.SPACEMAN_FQ_FMT, buf, 0xc8 + i * 40)
        fqs.append({
            'sfq_count': cnt, 'sfq_tree_oid': tree, 'sfq_oldest_xid': oldest,
            'sfq_tree_node_limit': lim, 'sfq_pad16': p16, 'sfq_pad32': p32,
            'sfq_reserved': res,
        })
    return h, devs, fqs


def build_spaceman_raw(size, h, devs, fqs, *, ip_bm_xids, ip_bitmap_offs, ip_bm_free_next,
                       main_addrs, xid, oid):
    """Serialize a spaceman_phys_t (1 or more 4 KiB blocks) with Fletcher-64 checksum."""
    out = bytearray(size)
    head = dict(h)
    head['oid'] = oid
    head['xid'] = xid
    head['o_type'] = mkapfs.EPHEMERAL | mkapfs.T_SPACEMAN
    head['o_subtype'] = 0
    out[0:0x158] = C.SPACEMAN_HEAD.build(head)
    for i, d in enumerate(devs):
        struct.pack_into(
            C.SPACEMAN_DEV_FMT, out, 0x30 + i * 48,
            d['sm_block_count'], d['sm_chunk_count'], d['sm_cib_count'],
            d['sm_cab_count'], d['sm_free_count'], d['sm_addr_offset'],
            d['sm_reserved'], d['sm_reserved2'],
        )
    for i, fq in enumerate(fqs):
        struct.pack_into(
            C.SPACEMAN_FQ_FMT, out, 0xc8 + i * 40,
            fq['sfq_count'], fq['sfq_tree_oid'], fq['sfq_oldest_xid'],
            fq['sfq_tree_node_limit'], fq['sfq_pad16'], fq['sfq_pad32'],
            fq['sfq_reserved'],
        )
    xid_off = head['sm_ip_bm_xid_offset']
    bm_off = head['sm_ip_bitmap_offset']
    fn_off = head['sm_ip_bm_free_next_offset']
    for i, val in enumerate(ip_bm_xids):
        struct.pack_into('<Q', out, xid_off + 8 * i, val)
    for i, val in enumerate(ip_bitmap_offs):
        struct.pack_into('<H', out, bm_off + 2 * i, val)
    for i, val in enumerate(ip_bm_free_next):
        struct.pack_into('<H', out, fn_off + 2 * i, val)
    ao = devs[0]['sm_addr_offset']
    for i, pa in enumerate(main_addrs):
        struct.pack_into('<Q', out, ao + 8 * i, pa)
    if ao + 8 * len(main_addrs) != devs[1]['sm_addr_offset']:
        raise ValueError('tier-2 addr offset mismatch')
    C.set_cksum(out)
    return bytes(out)


def read_all_chunk_infos(mv, sp_raw, sm_dev0, block_count):
    """Read and validate all chunk_info_t records across all CIBs (and CABs if present)."""
    ao = sm_dev0['sm_addr_offset']
    n_cib = sm_dev0['sm_cib_count']
    n_cab = sm_dev0['sm_cab_count']
    cib_addrs = []
    if n_cab:
        for i in range(n_cab):
            cab_pa = struct.unpack_from('<Q', sp_raw, ao + 8 * i)[0]
            if not (0 < cab_pa < block_count):
                raise ValueError(f'CAB[{i}] paddr {cab_pa:#x} out of bounds')
            cab_raw = bytes(mv[cab_pa * BS:(cab_pa + 1) * BS])
            if not C.cksum_ok(cab_raw):
                raise ValueError(f'CAB[{i}] @ {cab_pa:#x} checksum mismatch')
            cab_oid, _cab_xid, cab_type, _cab_sub = struct.unpack_from('<QQII', cab_raw, 8)
            if cab_oid != cab_pa or cab_type != (mkapfs.PHYSICAL | mkapfs.T_CAB):
                raise ValueError(f'CAB[{i}] @ {cab_pa:#x} bad header oid={cab_oid:#x} type={cab_type:#x}')
            cab_idx, cab_cnt = struct.unpack_from('<II', cab_raw, 32)
            if cab_idx != i:
                raise ValueError(f'CAB[{i}] @ {cab_pa:#x} bad index {cab_idx}')
            for j in range(cab_cnt):
                cib_addrs.append(struct.unpack_from('<Q', cab_raw, 40 + 8 * j)[0])
        if len(cib_addrs) != n_cib:
            raise ValueError(f'CABs yielded {len(cib_addrs)} CIBs, expected {n_cib}')
    else:
        for i in range(n_cib):
            cib_addrs.append(struct.unpack_from('<Q', sp_raw, ao + 8 * i)[0])

    cis = []
    for i, cib_pa in enumerate(cib_addrs):
        if not (0 < cib_pa < block_count):
            raise ValueError(f'CIB[{i}] paddr {cib_pa:#x} out of bounds')
        cib_raw = bytes(mv[cib_pa * BS:(cib_pa + 1) * BS])
        if not C.cksum_ok(cib_raw):
            raise ValueError(f'CIB[{i}] @ {cib_pa:#x} checksum mismatch')
        cib = C.CIB(cib_raw)
        if cib.h['oid'] != cib_pa or cib.h['o_type'] != (mkapfs.PHYSICAL | mkapfs.T_CIB):
            raise ValueError(f'CIB[{i}] @ {cib_pa:#x} bad header')
        if cib.h['cib_index'] != i:
            raise ValueError(f'CIB[{i}] @ {cib_pa:#x} bad index {cib.h["cib_index"]}')
        cis.extend(cib.ci)
    if len(cis) != sm_dev0['sm_chunk_count']:
        raise ValueError(f'CIBs yielded {len(cis)} chunks, expected {sm_dev0["sm_chunk_count"]}')
    total_blocks = sum(c['ci_block_count'] for c in cis)
    total_free = sum(c['ci_free_count'] for c in cis)
    if total_blocks != block_count:
        raise ValueError(f'chunk block sum {total_blocks} != block_count {block_count}')
    if total_free != sm_dev0['sm_free_count']:
        raise ValueError(f'chunk free sum {total_free} != sm_free_count {sm_dev0["sm_free_count"]}')
    return cis


def walk_ephemeral_fq(mv, eph, root_oid, old_bc):
    """Walk an ephemeral free-queue B-tree; return (records, node_oids, bt_flags)."""
    recs = []
    node_oids = []
    root_bt_flags = None

    def rec(oid, expect_root):
        if oid not in eph:
            raise ValueError(f'free queue node oid {oid:#x} missing from checkpoint map')
        pa = eph[oid]['cpm_paddr']
        if not (0 < pa < old_bc):
            raise ValueError(f'free queue node paddr {pa:#x} out of range')
        raw = bytes(mv[pa * BS:(pa + 1) * BS])
        if not C.cksum_ok(raw):
            raise ValueError(f'free queue node oid {oid:#x} @ {pa:#x} checksum mismatch')
        h_oid, _h_xid, h_type, h_sub = struct.unpack_from('<QQII', raw, 8)
        want_type = mkapfs.EPHEMERAL | (mkapfs.T_BTREE if expect_root else mkapfs.T_BTNODE)
        if h_oid != oid or h_type != want_type or h_sub != mkapfs.T_FREE_QUEUE:
            raise ValueError(f'free queue node oid {oid:#x} bad header type={h_type:#x} sub={h_sub:#x}')
        nonlocal root_bt_flags
        if expect_root:
            root_bt_flags = struct.unpack_from('<I', raw, BS - 40)[0]
        node_oids.append(oid)
        _fl, lvl, _nk, ents = S.parse_node(raw, 0, 16, 8)
        if lvl == 0:
            recs.extend(ents)
        else:
            for _k, v in ents:
                rec(struct.unpack_from('<Q', v, 0)[0], False)

    rec(root_oid, True)
    return recs, node_oids, root_bt_flags


def build_ephemeral_fq_general(records, *, root_oid, root_paddr, available_oids,
                               next_oid, extra_paddrs, xid, bt_flags):
    """Build an ephemeral fixed-KV (16, 8) free-queue B-tree of arbitrary height.

    Reuses OIDs from available_oids before allocating from next_oid.
    Returns (blocks_dict, node_oid_paddr_list, new_next_oid, leftover_paddrs).
    """
    cap_fn = S.fixed_caps(16, 8)
    leaves = S.pack_fixed(records, 16, 8) if records else [[]]
    blocks = {}
    oid_pool = list(available_oids)
    paddr_pool = list(extra_paddrs)
    created = []  # (oid, paddr, is_root)

    def take_oid():
        nonlocal next_oid
        if oid_pool:
            return oid_pool.pop(0)
        o = next_oid
        next_oid += 1
        return o

    def take_paddr():
        if not paddr_pool:
            raise ValueError('checkpoint data ring exhausted building free queue')
        return paddr_pool.pop(0)

    total_recs = len(records)
    if len(leaves) == 1:
        blocks[root_paddr] = S.build_node(
            leaves[0], level=0, is_root=True, fixed=True, key_size=16, leaf_val_size=8,
            footer=dict(
                bt_flags=bt_flags, bt_node_size=BS, bt_key_size=16, bt_val_size=8,
                bt_longest_key=16, bt_longest_val=8, bt_key_count=total_recs, bt_node_count=1,
            ),
            oid=root_oid, xid=xid, o_type=mkapfs.EPHEMERAL | mkapfs.T_BTREE,
            o_subtype=mkapfs.T_FREE_QUEUE,
        )
        created.append((root_oid, root_paddr, True))
        return blocks, created, next_oid, paddr_pool

    entries = []
    for chunk in leaves:
        o = take_oid()
        p = take_paddr()
        blocks[p] = S.build_node(
            chunk, level=0, is_root=False, fixed=True, key_size=16, leaf_val_size=8,
            oid=o, xid=xid, o_type=mkapfs.EPHEMERAL | mkapfs.T_BTNODE,
            o_subtype=mkapfs.T_FREE_QUEUE,
        )
        created.append((o, p, False))
        entries.append((chunk[0][0], struct.pack('<Q', o)))

    lvl = 1
    while len(entries) > cap_fn(True, False):
        ncap = cap_fn(False, False)
        nxt = []
        for i in range(0, len(entries), ncap):
            chunk = entries[i:i + ncap]
            o = take_oid()
            p = take_paddr()
            blocks[p] = S.build_node(
                chunk, level=lvl, is_root=False, fixed=True, key_size=16, leaf_val_size=8,
                oid=o, xid=xid, o_type=mkapfs.EPHEMERAL | mkapfs.T_BTNODE,
                o_subtype=mkapfs.T_FREE_QUEUE,
            )
            created.append((o, p, False))
            nxt.append((chunk[0][0], struct.pack('<Q', o)))
        entries = nxt
        lvl += 1

    blocks[root_paddr] = S.build_node(
        entries, level=lvl, is_root=True, fixed=True, key_size=16, leaf_val_size=8,
        footer=dict(
            bt_flags=bt_flags, bt_node_size=BS, bt_key_size=16, bt_val_size=8,
            bt_longest_key=16, bt_longest_val=8, bt_key_count=total_recs,
            bt_node_count=len(created) + 1,
        ),
        oid=root_oid, xid=xid, o_type=mkapfs.EPHEMERAL | mkapfs.T_BTREE,
        o_subtype=mkapfs.T_FREE_QUEUE,
    )
    created.insert(0, (root_oid, root_paddr, True))
    return blocks, created, next_oid, paddr_pool


def build_phys_omap_tree(records, *, xid, start_addr):
    """Build a physical fixed-KV (16, 16) OMAP B-tree laid out contiguously from start_addr."""
    tree = XidTree(mkapfs.T_OMAP, mkapfs.PHYSICAL, xid, fixed=(16, 16),
                   tree_flags=mkapfs.BTREE_PHYSICAL)
    n_nodes = tree.plan(records)
    addrs = list(range(start_addr, start_addr + n_nodes))
    blocks = tree.build(addrs, addrs)
    return addrs[0], n_nodes, blocks


def read_omap_mv(mv, omap_pa):
    """Read an omap object and all entries from an mmap view."""
    om_raw = bytes(mv[omap_pa * BS:(omap_pa + 1) * BS])
    if not C.cksum_ok(om_raw):
        raise ValueError(f'OMAP @ {omap_pa:#x} checksum mismatch')
    om = C.parse_omap(om_raw)
    if om['oid'] != omap_pa or om['o_type'] != (mkapfs.PHYSICAL | mkapfs.T_OMAP):
        raise ValueError(f'OMAP @ {omap_pa:#x} invalid header')
    all_nodes = S.walk_tree_phys_nodes(mv, om['om_tree_oid'], 16, 16)
    for pa in all_nodes:
        if not C.cksum_ok(bytes(mv[pa * BS:(pa + 1) * BS])):
            raise ValueError(f'OMAP tree node @ {pa:#x} checksum mismatch')
    entries = []
    for pa in S.walk_tree_phys(mv, om['om_tree_oid'], 16, 16):
        _f, _l, _n, ents = S.parse_node(mv, pa, 16, 16)
        for k, v in ents:
            oid, xid = struct.unpack_from('<QQ', k, 0)
            flags, size, target = struct.unpack_from('<IIQ', v, 0)
            entries.append((oid, xid, flags, size, target))
    entries.sort(key=lambda e: (e[0], e[1]))
    return om, entries, all_nodes


def detect_os_zero_extent(old_cis, bpc, old_bc):
    """Return the largest completely unallocated chunk run inside [0, old_bc), if any."""
    best = None
    cur_start = None
    cur_len = 0
    for ci in old_cis:
        if ci['ci_bitmap_addr'] == 0 and ci['ci_free_count'] == ci['ci_block_count']:
            if cur_start is None:
                cur_start = ci['ci_addr']
                cur_len = ci['ci_block_count']
            else:
                cur_len += ci['ci_block_count']
        else:
            if cur_start is not None and (best is None or cur_len > best[1]):
                best = (cur_start, cur_len)
            cur_start = None
            cur_len = 0
    if cur_start is not None and (best is None or cur_len > best[1]):
        best = (cur_start, cur_len)
    if best is None:
        return None
    return {'offset': best[0] * BS, 'length': best[1] * BS}


def _copy_os_prefix(os_path, out_path):
    """Clone os_path -> out_path with CoW (cp -c) when supported, else sparse-safe copy."""
    if sys.platform == 'darwin':
        res = subprocess.run(['cp', '-c', str(os_path), str(out_path)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if res.returncode == 0:
            return 'clonefile'
    # Streaming sparse fallback: skip runs of all-zero 1 MiB chunks.
    zero_chunk = bytes(MIB)
    with open(os_path, 'rb') as src, open(out_path, 'wb') as dst:
        total = os.fstat(src.fileno()).st_size
        dst.truncate(total)
        pos = 0
        while pos < total:
            chunk = src.read(min(MIB, total - pos))
            if not chunk:
                break
            if chunk != (zero_chunk if len(chunk) == MIB else bytes(len(chunk))):
                dst.seek(pos)
                dst.write(chunk)
            pos += len(chunk)
    return 'sparse-copy'


def _count_fq_nodes_needed(num_records):
    cap_fn = S.fixed_caps(16, 8)
    leaves = max(1, mkapfs.div_up(num_records, cap_fn(False, True)))
    if leaves == 1:
        return 1, 0
    extra = leaves
    lvl_entries = leaves
    while lvl_entries > cap_fn(True, False):
        lvl_entries = mkapfs.div_up(lvl_entries, cap_fn(False, False))
        extra += lvl_entries
    return 1 + extra, extra


def _plan_and_build(os_image_path, target_blocks, data_uuid, data_root, *,
                    data_name='Data', data_role=ROLE_DATA, when=None,
                    xattrs_by_path=None, slack=256, require_sealed=True,
                    compress_data=False, spool=None,
                    chunks_per_cib_override=None, cibs_per_cab_override=None,
                    out_path=None, overlay_out=None, dry_run=False):
    """Core single-container multi-volume builder.

    Returns a detailed record dict covering every block range, spaceman count,
    volume metadata, and sparse extent map.
    """
    t0 = time.time()
    when_s = int(time.time()) if when is None else int(when)
    when_ns = when_s * 1_000_000_000

    with open(os_image_path, 'rb') as in_f:
        st = os.fstat(in_f.fileno())
        if st.st_size < BS * 4 or st.st_size % BS != 0:
            raise ValueError(f'OS image size {st.st_size} is not a valid 4 KiB-multiple APFS image')
        mv = mmap.mmap(in_f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            # --- 1. Parse and validate existing container superblock
            b0_old = bytes(mv[0:BS])
            if not C.cksum_ok(b0_old):
                raise ValueError('input block 0 NXSB Fletcher-64 checksum mismatch')
            nx_old = C.parse_nx(b0_old)
            if nx_old['nx_block_size'] != BS:
                raise ValueError(f'unsupported block size {nx_old["nx_block_size"]} != {BS}')
            old_bc = nx_old['nx_block_count']
            if old_bc * BS != st.st_size:
                raise ValueError(f'input size {st.st_size} != nx_block_count ({old_bc}) * {BS}')
            if target_blocks <= old_bc:
                raise ValueError(f'target_blocks ({target_blocks}) must exceed OS block count ({old_bc})')
            old_xid = nx_old['xid']
            new_xid = nx_old['nx_next_xid']
            if new_xid != old_xid + 1 or new_xid < 2:
                raise ValueError(f'inconsistent NX xids: xid={old_xid:#x} nx_next_xid={new_xid:#x}')
            if nx_old['fs_oids'][0] == 0:
                raise ValueError('input container has no volume 0')
            if nx_old['fs_oids'][1] != 0:
                raise ValueError(f'container slot 1 already occupied by oid {nx_old["fs_oids"][1]:#x}')

            # --- 2. Read active checkpoint map and spaceman
            cpm_old, old_cpm_maps, old_eph, nxsb_copy_old = read_active_cpm(mv, nx_old)
            sp_map = old_eph.get(nx_old['nx_spaceman_oid'])
            if sp_map is None:
                raise ValueError(f'spaceman oid {nx_old["nx_spaceman_oid"]:#x} missing from checkpoint map')
            sp_pa = sp_map['cpm_paddr']
            sp_size = sp_map['cpm_size']
            sp_raw_old = bytes(mv[sp_pa * BS:sp_pa * BS + sp_size])
            sm_h_old, sm_devs_old, sm_fqs_old = parse_spaceman_raw(sp_raw_old)
            if sm_h_old['sm_block_size'] != BS:
                raise ValueError(f'unsupported spaceman block size {sm_h_old["sm_block_size"]}')
            bpc = sm_h_old['sm_blocks_per_chunk']
            if bpc != BS * 8:
                raise ValueError(f'unsupported blocks_per_chunk {bpc}')
            chunks_per_cib = (
                chunks_per_cib_override if chunks_per_cib_override is not None
                else sm_h_old['sm_chunks_per_cib']
            )
            cibs_per_cab = (
                cibs_per_cab_override if cibs_per_cab_override is not None
                else sm_h_old['sm_cibs_per_cab']
            )
            if chunks_per_cib <= 0 or cibs_per_cab <= 0:
                raise ValueError('chunks_per_cib and cibs_per_cab must be positive')
            old_cis = read_all_chunk_infos(mv, sp_raw_old, sm_devs_old[0], old_bc)
            # Verify existing chunk bitmap invariants strictly (1=allocated, 0=free).
            old_bm_cache = {}
            for idx, ci in enumerate(old_cis):
                bm_pa = ci['ci_bitmap_addr']
                if bm_pa == 0:
                    if ci['ci_free_count'] != ci['ci_block_count']:
                        raise ValueError(f'old chunk {idx} has no bitmap but free != count')
                    continue
                if not (0 < bm_pa < old_bc):
                    raise ValueError(f'old chunk {idx} bitmap {bm_pa:#x} out of bounds')
                bm = bytes(mv[bm_pa * BS:(bm_pa + 1) * BS])
                full = int.from_bytes(bm, 'little')
                mask = (1 << ci['ci_block_count']) - 1
                if full & ~mask:
                    raise ValueError(f'old chunk {idx} bitmap has bits set past ci_block_count')
                in_use = (full & mask).bit_count()
                if ci['ci_block_count'] - in_use != ci['ci_free_count']:
                    raise ValueError(f'old chunk {idx} bitmap disagrees with ci_free_count')
                old_bm_cache[idx] = bm

            # --- 3. Read container OMAP and volume 0 (sealed OS)
            com_old, com_entries_old, com_nodes_old = read_omap_mv(mv, nx_old['nx_omap_oid'])
            vol0_oid = nx_old['fs_oids'][0]
            vol0_candidates = [e for e in com_entries_old if e[0] == vol0_oid and e[1] <= old_xid]
            if not vol0_candidates:
                raise ValueError(f'volume 0 oid {vol0_oid:#x} not found in container OMAP')
            vol0_entry = vol0_candidates[-1]
            vol0_pa = vol0_entry[4]
            vol0_raw = bytes(mv[vol0_pa * BS:(vol0_pa + 1) * BS])
            if not C.cksum_ok(vol0_raw) or vol0_raw[0x20:0x24] != b'APSB':
                raise ValueError(f'volume 0 APSB @ {vol0_pa:#x} invalid')
            vol0_sb = C.parse_volsb(vol0_raw)
            vol0_name = vol0_sb['apfs_volname'].split(b'\0')[0].decode('utf-8', 'replace')
            vol0_uuid = str(uuid.UUID(bytes=vol0_sb['apfs_vol_uuid'])).upper()
            vol0_sealed = bool(vol0_sb['apfs_incompatible_features'] & APFS_INCOMPAT_SEALED_VOLUME)
            if require_sealed and not vol0_sealed:
                raise ValueError(
                    f'volume 0 {vol0_name!r} is not sealed '
                    f'(incompat={vol0_sb["apfs_incompatible_features"]:#x})'
                )
            if vol0_name == data_name:
                raise ValueError(f'Data volume name {data_name!r} collides with volume 0')
            if vol0_uuid == str(data_uuid).upper():
                raise ValueError(f'Data volume UUID {data_uuid} collides with volume 0')
            if vol0_sb['apfs_role'] == data_role:
                raise ValueError(f'Data volume role {data_role:#x} collides with volume 0')

            vol0_root_hash = None
            if vol0_sealed:
                _vom, vom_entries, _vom_nodes = read_omap_mv(mv, vol0_sb['apfs_omap_oid'])
                im_cands = [e for e in vom_entries if e[0] == vol0_sb['apfs_integrity_meta_oid'] and e[1] <= old_xid]
                if not im_cands:
                    raise ValueError('volume 0 integrity_meta missing from volume OMAP')
                im_pa = im_cands[-1][4]
                im_raw = bytes(mv[im_pa * BS:(im_pa + 1) * BS])
                if not C.cksum_ok(im_raw):
                    raise ValueError('volume 0 integrity_meta checksum mismatch')
                im = C.parse_im(im_raw)
                vol0_root_hash = im_raw[im['im_root_hash_offset']:im['im_root_hash_offset'] + 32].hex()

            # --- 4. Read existing free queues
            fq0_oid = sm_fqs_old[0]['sfq_tree_oid']
            fq1_oid = sm_fqs_old[1]['sfq_tree_oid']
            fq0_old_recs, fq0_old_oids, fq0_bt_flags = walk_ephemeral_fq(mv, old_eph, fq0_oid, old_bc)
            fq1_old_recs, fq1_old_oids, fq1_bt_flags = walk_ephemeral_fq(mv, old_eph, fq1_oid, old_bc)
            fq1_old_blocks = sum(1 if v is None else struct.unpack_from('<Q', v, 0)[0]
                                 for _k, v in fq1_old_recs)
            if fq1_old_blocks != sm_fqs_old[1]['sfq_count']:
                raise ValueError(
                    f'FQ[1] record block total {fq1_old_blocks} != sfq_count {sm_fqs_old[1]["sfq_count"]}'
                )
            for k, v in fq1_old_recs:
                fxid, fpa = struct.unpack_from('<QQ', k, 0)
                fcnt = 1 if v is None else struct.unpack_from('<Q', v, 0)[0]
                if fxid >= new_xid:
                    raise ValueError(f'FQ[1] has xid {fxid:#x} >= new_xid {new_xid:#x}')
                if fpa + fcnt > old_bc:
                    raise ValueError(f'FQ[1] run [{fpa:#x}, + {fcnt}) exceeds old_bc {old_bc:#x}')

            # Old container OMAP blocks are safely freed into FQ[1] (never referenced by vol0).
            old_comap_blocks = sorted({nx_old['nx_omap_oid']} | set(com_nodes_old))
            old_comap_set = set(old_comap_blocks)
            for k, v in fq1_old_recs:
                _fxid, fpa = struct.unpack_from('<QQ', k, 0)
                fcnt = 1 if v is None else struct.unpack_from('<Q', v, 0)[0]
                for p in range(fpa, fpa + fcnt):
                    if p in old_comap_set:
                        raise ValueError(f'old container OMAP block {p:#x} already in FQ[1]')
            freed_comap_runs = S.ranges(old_comap_blocks)
            fq1_new_recs = list(fq1_old_recs) + [
                (struct.pack('<QQ', new_xid, p), None if n == 1 else struct.pack('<Q', n))
                for p, n in freed_comap_runs
            ]
            # Verify strict ascending key order.
            for i in range(1, len(fq1_new_recs)):
                if struct.unpack_from('<QQ', fq1_new_recs[i][0], 0) <= struct.unpack_from('<QQ', fq1_new_recs[i - 1][0], 0):
                    raise ValueError('FQ[1] combined records are not strictly sorted')

            # --- 5. Plan volume 1 (Data) and expanded container geometry
            next_oid = nx_old['nx_next_oid']
            vol1_oid = next_oid
            next_oid += 1

            vol1 = DataVolume(
                1, data_name, data_root, new_xid, when_ns,
                role=data_role, volume_uuid=data_uuid.bytes,
                compress=compress_data, spool=spool, xattrs_by_path=xattrs_by_path,
            )
            vol1.collect()

            new_chunks = mkapfs.div_up(target_blocks, bpc)
            new_cibs = mkapfs.div_up(new_chunks, chunks_per_cib)
            cabs_needed = mkapfs.div_up(new_cibs, cibs_per_cab)
            new_cabs = 0 if cabs_needed == 1 else cabs_needed
            new_ip_blocks = (new_chunks + new_cibs + new_cabs) * 3
            new_ip_bm_size = mkapfs.div_up(new_ip_blocks, bpc)
            ip_bm_tx_mult = sm_h_old['sm_ip_bm_tx_multiplier'] or IP_BM_TX_MULTIPLIER
            new_ip_bmap_blocks = ip_bm_tx_mult * new_ip_bm_size

            # Preserve Apple's 0x9d8 spaceman_datazone_info_phys_t when present.
            sm_struct_size = sm_h_old['sm_struct_size']
            bm_xid_off = max(0x150, sm_struct_size)
            bm_addr_off = bm_xid_off + 8 * new_ip_bm_size
            bm_free_next_off = bm_addr_off + mkapfs.div_up(2 * new_ip_bm_size, 8) * 8
            cib_addr_off = bm_free_next_off + 2 * new_ip_bmap_blocks
            sm_entries = new_cabs if new_cabs else new_cibs
            tier2_addr_off = cib_addr_off + 8 * sm_entries
            sm_size = mkapfs.div_up(tier2_addr_off, BS) * BS
            sm_blocks = sm_size // BS

            new_desc_blocks = max(nx_old['nx_xp_desc_blocks'], mkapfs.cpoint_desc_blocks(target_blocks))
            new_data_blocks = max(nx_old['nx_xp_data_blocks'], mkapfs.cpoint_data_blocks(target_blocks))

            # Assign region addresses starting cleanly at old_bc (zero edits to [1, old_bc)).
            at = old_bc
            new_desc_base = at
            at += new_desc_blocks
            new_data_base = at
            at += new_data_blocks

            # Container OMAP (maps vol0 + vol1).
            com_records_new = sorted(
                [
                    (struct.pack('<QQ', o, x), struct.pack('<IIQ', fl, sz, pa))
                    for o, x, fl, sz, pa in com_entries_old
                ]
                + [(struct.pack('<QQ', vol1_oid, new_xid), struct.pack('<IIQ', 0, BS, 0))],
                key=lambda kv: struct.unpack_from('<QQ', kv[0], 0),
            )
            com_omap_pa = at
            com_root_start = at + 1
            tmp_com_tree = XidTree(mkapfs.T_OMAP, mkapfs.PHYSICAL, new_xid, fixed=(16, 16),
                                   tree_flags=mkapfs.BTREE_PHYSICAL)
            n_com_nodes = tmp_com_tree.plan(com_records_new)
            com_addrs = list(range(com_root_start, com_root_start + n_com_nodes))
            at = com_root_start + n_com_nodes

            # Volume 1 metadata (exact tree shapes independent of final extent addresses).
            vol1.oid = vol1_oid
            vol1.sb_bno = at
            vol1.omap_bno = at + 1
            at += 2
            vol1.place(0)
            vol1.fs_tree = XidTree(mkapfs.T_FSTREE, mkapfs.VIRTUAL, new_xid,
                                   tree_flags=mkapfs.BTREE_KV_NONALIGNED)
            n_fs = vol1.fs_tree.plan(vol1.fs_records())
            vol1.fs_oids = list(range(next_oid, next_oid + n_fs))
            next_oid += n_fs
            vol1.omap_tree = XidTree(mkapfs.T_OMAP, mkapfs.PHYSICAL, new_xid, fixed=(16, 16),
                                     tree_flags=mkapfs.BTREE_PHYSICAL)
            n_om = vol1.omap_tree.plan(
                [(struct.pack('<QQ', o, new_xid), b'\0' * 16) for o in vol1.fs_oids]
            )
            vol1.omap_addrs = list(range(at, at + n_om))
            at += n_om
            vol1.fs_addrs = list(range(at, at + n_fs))
            at += n_fs
            vol1.er_tree = XidTree(mkapfs.T_BLOCKREF, mkapfs.PHYSICAL, new_xid,
                                   tree_flags=mkapfs.BTREE_PHYSICAL | mkapfs.BTREE_KV_NONALIGNED)
            n_er = vol1.er_tree.plan(vol1.extentref_records())
            vol1.er_addrs = list(range(at, at + n_er))
            at += n_er
            vol1.snap_bno = at
            at += 1

            # Relocated internal pool bitmap ring and internal pool.
            new_ip_bm_base = at
            at += new_ip_bmap_blocks
            new_ip_base = at
            at += new_ip_blocks

            # Volume 1 file data extents.
            vol1_data_start = at
            at = vol1.place(at)
            # Re-plan fs_tree and er_tree with final extent block addresses (identical sizes).
            vol1.fs_tree.plan(vol1.fs_records())
            vol1.er_tree.plan(vol1.extentref_records())
            used_end = at

            if used_end + slack > target_blocks:
                raise ValueError(
                    f'target_blocks={target_blocks} cannot hold used_end={used_end} + slack={slack}'
                )

            # --- 6. Build checkpoint data ring contents (ephemeral objects)
            fq_drop_oids = set(fq0_old_oids) | set(fq1_old_oids)
            preserved_eph = []
            for m in old_cpm_maps:
                if m['cpm_oid'] == nx_old['nx_spaceman_oid']:
                    continue
                if m['cpm_oid'] in fq_drop_oids:
                    continue
                preserved_eph.append(m)

            fq1_total_nodes, fq1_extra_nodes = _count_fq_nodes_needed(len(fq1_new_recs))
            n_eph_blocks = (
                sum(mkapfs.div_up(m['cpm_size'], BS) for m in preserved_eph)
                + sm_blocks
                + 1  # fq0 empty root
                + fq1_total_nodes
            )
            if n_eph_blocks > new_data_blocks:
                raise ValueError(
                    f'checkpoint data area ({new_data_blocks}) too small for {n_eph_blocks} ephemeral blocks'
                )

            eph_blocks = {}
            new_cpm_maps = []
            data_cursor = new_data_base

            for m in preserved_eph:
                nblk = mkapfs.div_up(m['cpm_size'], BS)
                if nblk != 1:
                    raise ValueError(f'unsupported multi-block preserved ephemeral object {m["cpm_oid"]:#x}')
                src_raw = bytes(mv[m['cpm_paddr'] * BS:(m['cpm_paddr'] + 1) * BS])
                if not C.cksum_ok(src_raw):
                    raise ValueError(f'ephemeral object {m["cpm_oid"]:#x} checksum mismatch')
                pa = data_cursor
                data_cursor += 1
                eph_blocks[pa] = bump_xid(src_raw, new_xid)
                nm = dict(m)
                nm['cpm_paddr'] = pa
                new_cpm_maps.append(nm)

            new_sm_pa = data_cursor
            data_cursor += sm_blocks
            new_cpm_maps.append({
                'cpm_type': mkapfs.EPHEMERAL | mkapfs.T_SPACEMAN,
                'cpm_subtype': 0,
                'cpm_size': sm_size,
                'cpm_pad': 0,
                'cpm_fs_oid': 0,
                'cpm_oid': nx_old['nx_spaceman_oid'],
                'cpm_paddr': new_sm_pa,
            })

            new_fq1_root_pa = data_cursor
            data_cursor += 1
            new_fq0_root_pa = data_cursor
            data_cursor += 1
            fq1_extra_paddrs = list(range(data_cursor, data_cursor + fq1_extra_nodes))
            data_cursor += fq1_extra_nodes
            assert data_cursor - new_data_base == n_eph_blocks

            fq0_bt_flags = fq0_bt_flags if fq0_bt_flags is not None else 0x0e
            fq1_bt_flags = fq1_bt_flags if fq1_bt_flags is not None else 0x0e
            fq0_tree_blocks, _fq0_nodes, next_oid, _ = build_ephemeral_fq_general(
                [], root_oid=fq0_oid, root_paddr=new_fq0_root_pa,
                available_oids=[], next_oid=next_oid, extra_paddrs=[],
                xid=new_xid, bt_flags=fq0_bt_flags,
            )
            fq1_tree_blocks, fq1_nodes, next_oid, _ = build_ephemeral_fq_general(
                fq1_new_recs, root_oid=fq1_oid, root_paddr=new_fq1_root_pa,
                available_oids=fq1_old_oids[1:], next_oid=next_oid,
                extra_paddrs=fq1_extra_paddrs, xid=new_xid, bt_flags=fq1_bt_flags,
            )
            eph_blocks.update(fq0_tree_blocks)
            eph_blocks.update(fq1_tree_blocks)

            fq1_root_map = old_eph[fq1_oid]
            fq0_root_map = old_eph[fq0_oid]
            for oid, pa, is_root in fq1_nodes:
                new_cpm_maps.append({
                    'cpm_type': mkapfs.EPHEMERAL | (mkapfs.T_BTREE if is_root else mkapfs.T_BTNODE),
                    'cpm_subtype': mkapfs.T_FREE_QUEUE,
                    'cpm_size': BS,
                    'cpm_pad': 0,
                    'cpm_fs_oid': 0,
                    'cpm_oid': oid,
                    'cpm_paddr': pa,
                })
            new_cpm_maps.append({
                'cpm_type': fq0_root_map['cpm_type'],
                'cpm_subtype': fq0_root_map['cpm_subtype'],
                'cpm_size': BS,
                'cpm_pad': 0,
                'cpm_fs_oid': 0,
                'cpm_oid': fq0_oid,
                'cpm_paddr': new_fq0_root_pa,
            })
            # apfs.kext nx_checkpoint_load_data() walks checkpoint map entries in strict ascending paddr order.
            new_cpm_maps.sort(key=lambda m: m['cpm_paddr'])
            # Check single-block checkpoint map capacity (up to 101 entries).
            if len(new_cpm_maps) > (BS - 0x28) // C.CPM_MAP_SIZE:
                raise ValueError(
                    f'checkpoint map has {len(new_cpm_maps)} entries (> {(BS - 0x28) // C.CPM_MAP_SIZE} per block)'
                )

            # --- 7. Update MAIN chunk bitmaps and build relocated IP/CIB/CAB/spaceman
            # Lazy per-chunk bitmap dict: chunk_idx -> bytearray(BS) (absent means all-zero / free).
            bitmaps = {}
            for idx, bm in old_bm_cache.items():
                bitmaps[idx] = bytearray(bm)
            old_chunks_cnt = len(old_cis)
            if old_chunks_cnt > 0:
                last_old_idx = old_chunks_cnt - 1
                last_old_ci = old_cis[last_old_idx]
                new_last_old_count = min(bpc, target_blocks - last_old_idx * bpc)
                if new_last_old_count > last_old_ci['ci_block_count'] and last_old_idx in bitmaps:
                    clear_bits_from(bitmaps[last_old_idx], last_old_ci['ci_block_count'], new_last_old_count)

            def mark_main(start, count=1):
                cur = start
                end = start + count
                while cur < end:
                    cidx = cur // bpc
                    cstart = cidx * bpc
                    c_end = min(end, cstart + bpc)
                    bm = bitmaps.get(cidx)
                    if bm is None:
                        bm = bytearray(BS)
                        bitmaps[cidx] = bm
                    set_bits_range(bm, cur - cstart, c_end - cstart)
                    cur = c_end

            # Mark every newly allocated region [old_bc, used_end) in MAIN bitmaps.
            mark_main(new_desc_base, new_desc_blocks)
            mark_main(new_data_base, new_data_blocks)
            mark_main(com_omap_pa, 1 + n_com_nodes)
            mark_main(vol1.sb_bno, 2 + len(vol1.omap_addrs) + len(vol1.fs_addrs) + len(vol1.er_addrs) + 1)
            mark_main(new_ip_bm_base, new_ip_bmap_blocks)
            mark_main(new_ip_base, new_ip_blocks)
            if vol1.data_blocks:
                mark_main(vol1_data_start, vol1.data_blocks)

            # Allocate chunk bitmap blocks, CIBs, and CABs sequentially inside new_ip.
            new_blocks = {}
            ip_cursor = new_ip_base
            ip_bm = bytearray(new_ip_bm_size * BS)

            def alloc_ip():
                nonlocal ip_cursor
                if ip_cursor >= new_ip_base + new_ip_blocks:
                    raise ValueError('internal pool exhausted while writing chunk bitmaps/CIBs/CABs')
                pa = ip_cursor
                ip_cursor += 1
                rel = pa - new_ip_base
                ip_bm[rel >> 3] |= 1 << (rel & 7)
                return pa

            all_new_cis = []
            free_total = 0
            for cidx in range(new_chunks):
                cstart = cidx * bpc
                ccount = min(bpc, target_blocks - cstart)
                bm = bitmaps.get(cidx)
                if bm is not None:
                    in_use = int.from_bytes(bm, 'little').bit_count()
                    bm_pa = alloc_ip()
                    new_blocks[bm_pa] = bytes(bm)
                    c_free = ccount - in_use
                    c_xid = new_xid
                else:
                    bm_pa = 0
                    c_free = ccount
                    c_xid = old_cis[cidx]['ci_xid'] if cidx < old_chunks_cnt else new_xid
                all_new_cis.append({
                    'ci_xid': c_xid,
                    'ci_addr': cstart,
                    'ci_block_count': ccount,
                    'ci_free_count': c_free,
                    'ci_bitmap_addr': bm_pa,
                })
                free_total += c_free

            cib_addrs = []
            for c in range(new_cibs):
                cib_pa = alloc_ip()
                cib_addrs.append(cib_pa)
                slice_cis = all_new_cis[c * chunks_per_cib:(c + 1) * chunks_per_cib]
                cib = C.CIB(bytes(BS))
                cib.h.update(
                    oid=cib_pa, xid=new_xid, o_type=mkapfs.PHYSICAL | mkapfs.T_CIB,
                    o_subtype=0, cib_index=c, cib_chunk_info_count=len(slice_cis),
                )
                cib.ci = slice_cis
                new_blocks[cib_pa] = cib.build()

            cab_addrs = []
            for c in range(new_cabs):
                cab_pa = alloc_ip()
                cab_addrs.append(cab_pa)
                slice_cibs = cib_addrs[c * cibs_per_cab:(c + 1) * cibs_per_cab]
                cab = bytearray(BS)
                struct.pack_into('<II', cab, 32, c, len(slice_cibs))
                for i, addr in enumerate(slice_cibs):
                    struct.pack_into('<Q', cab, 40 + 8 * i, addr)
                seal_obj(cab, cab_pa, new_xid, mkapfs.PHYSICAL | mkapfs.T_CAB, 0)
                new_blocks[cab_pa] = bytes(cab)

            ip_used_blocks = ip_cursor - new_ip_base
            for i in range(new_ip_bm_size):
                new_blocks[new_ip_bm_base + i] = bytes(ip_bm[i * BS:(i + 1) * BS])

            # Build relocated spaceman.
            sm_h_new = dict(sm_h_old)
            sm_h_new.update(
                sm_block_size=BS,
                sm_blocks_per_chunk=bpc,
                sm_chunks_per_cib=chunks_per_cib,
                sm_cibs_per_cab=cibs_per_cab,
                sm_ip_bm_tx_multiplier=ip_bm_tx_mult,
                sm_ip_block_count=new_ip_blocks,
                sm_ip_bm_size_in_blocks=new_ip_bm_size,
                sm_ip_bm_block_count=new_ip_bmap_blocks,
                sm_ip_bm_base=new_ip_bm_base,
                sm_ip_base=new_ip_base,
                sm_ip_bm_free_head=new_ip_bm_size,
                sm_ip_bm_free_tail=new_ip_bmap_blocks - 1,
                sm_ip_bm_xid_offset=bm_xid_off,
                sm_ip_bitmap_offset=bm_addr_off,
                sm_ip_bm_free_next_offset=bm_free_next_off,
                sm_struct_size=sm_struct_size,
            )
            sm_devs_new = [dict(sm_devs_old[0]), dict(sm_devs_old[1])]
            sm_devs_new[0].update(
                sm_block_count=target_blocks,
                sm_chunk_count=new_chunks,
                sm_cib_count=new_cibs,
                sm_cab_count=new_cabs,
                sm_free_count=free_total,
                sm_addr_offset=cib_addr_off,
            )
            sm_devs_new[1]['sm_addr_offset'] = tier2_addr_off
            sm_fqs_new = [dict(sm_fqs_old[0]), dict(sm_fqs_old[1]), dict(sm_fqs_old[2])]
            sm_fqs_new[0].update(
                sfq_count=0,
                sfq_oldest_xid=0,
                sfq_tree_node_limit=max(sm_fqs_old[0]['sfq_tree_node_limit'], mkapfs.ip_fq_node_limit(new_chunks)),
            )
            sm_fqs_new[1].update(
                sfq_count=sm_fqs_old[1]['sfq_count'] + len(old_comap_blocks),
                sfq_oldest_xid=sm_fqs_old[1]['sfq_oldest_xid'] or (new_xid if fq1_new_recs else 0),
                sfq_tree_node_limit=max(sm_fqs_old[1]['sfq_tree_node_limit'], mkapfs.main_fq_node_limit(target_blocks)),
            )
            ip_bm_xids = [new_xid] * new_ip_bm_size
            ip_bitmap_offs = list(range(new_ip_bm_size))
            ip_bm_free_next = [
                IP_BM_INDEX_INVALID if (i < new_ip_bm_size or i == new_ip_bmap_blocks - 1) else i + 1
                for i in range(new_ip_bmap_blocks)
            ]
            main_addrs = cab_addrs if new_cabs else cib_addrs
            new_sm_raw = build_spaceman_raw(
                sm_size, sm_h_new, sm_devs_new, sm_fqs_new,
                ip_bm_xids=ip_bm_xids, ip_bitmap_offs=ip_bitmap_offs,
                ip_bm_free_next=ip_bm_free_next, main_addrs=main_addrs,
                xid=new_xid, oid=nx_old['nx_spaceman_oid'],
            )
            for i in range(sm_blocks):
                eph_blocks[new_sm_pa + i] = new_sm_raw[i * BS:(i + 1) * BS]
            new_blocks.update(eph_blocks)

            # --- 8. Build volume 1 (Data) trees, OMAP, and APSB
            fs_blocks = vol1.fs_tree.build(vol1.fs_addrs, vol1.fs_oids)
            new_blocks.update(fs_blocks)
            vol1_omap_recs = [
                (struct.pack('<QQ', o, new_xid), struct.pack('<IIQ', 0, BS, a))
                for o, a in zip(vol1.fs_oids, vol1.fs_addrs, strict=True)
            ]
            vol1.omap_tree.plan(vol1_omap_recs)
            new_blocks.update(vol1.omap_tree.build(vol1.omap_addrs, vol1.omap_addrs))
            vol1_omap = bytearray(BS)
            struct.pack_into(
                '<IIIIQ', vol1_omap, 32, 0, 0,
                mkapfs.PHYSICAL | mkapfs.T_BTREE, mkapfs.PHYSICAL | mkapfs.T_BTREE,
                vol1.omap_addrs[0],
            )
            seal_obj(vol1_omap, vol1.omap_bno, new_xid, mkapfs.PHYSICAL | mkapfs.T_OMAP)
            new_blocks[vol1.omap_bno] = bytes(vol1_omap)
            new_blocks.update(vol1.er_tree.build(vol1.er_addrs, vol1.er_addrs))
            snap_tree = XidTree(
                mkapfs.T_SNAPMETA, mkapfs.PHYSICAL, new_xid,
                tree_flags=mkapfs.BTREE_PHYSICAL | mkapfs.BTREE_KV_NONALIGNED,
            )
            snap_tree.plan([])
            new_blocks.update(snap_tree.build([vol1.snap_bno], [vol1.snap_bno]))

            # Charge standalone vol1_omap + all tree nodes + data blocks (not APSB itself).
            vol1_alloc = (
                1 + len(vol1.omap_addrs) + len(vol1.fs_addrs) + len(vol1.er_addrs) + 1 + vol1.data_blocks
            )
            mod_entry = FORMATTER_ID.ljust(32, b'\0') + struct.pack('<QQ', when_ns, new_xid)
            vol1_sb = C.build_volsb({
                'oid': vol1_oid,
                'xid': new_xid,
                'o_type': mkapfs.VIRTUAL | mkapfs.T_FS,
                'o_subtype': 0,
                'apfs_magic': b'APSB',
                'apfs_fs_index': 1,
                'apfs_features': 0x2,
                'apfs_readonly_compatible_features': 0x0,
                'apfs_incompatible_features': APFS_INCOMPAT_NORMALIZATION_INSENSITIVE,
                'apfs_fs_alloc_count': vol1_alloc,
                'apfs_meta_crypto': struct.pack('<HHIIIHH', 5, 0, 0, 6, 0, 1, 0),
                'apfs_root_tree_type': mkapfs.VIRTUAL | mkapfs.T_BTREE,
                'apfs_extentref_tree_type': mkapfs.PHYSICAL | mkapfs.T_BTREE,
                'apfs_snap_meta_tree_type': mkapfs.PHYSICAL | mkapfs.T_BTREE,
                'apfs_omap_oid': vol1.omap_bno,
                'apfs_root_tree_oid': vol1.fs_oids[0],
                'apfs_extentref_tree_oid': vol1.er_addrs[0],
                'apfs_snap_meta_tree_oid': vol1.snap_bno,
                'apfs_next_obj_id': vol1.next_oid,
                'apfs_num_files': vol1.counts['files'],
                'apfs_num_directories': vol1.counts['dirs'],
                'apfs_num_symlinks': vol1.counts['symlinks'],
                'apfs_num_other_fsobjects': 0,
                'apfs_num_snapshots': 0,
                'apfs_total_blocks_alloced': vol1.data_blocks,
                'apfs_total_blocks_freed': 0,
                'apfs_vol_uuid': data_uuid.bytes,
                'apfs_last_mod_time': when_ns,
                'apfs_fs_flags': APFS_FS_UNENCRYPTED,
                'apfs_formatted_by': mod_entry,
                'apfs_modified_by': mod_entry + bytes(7 * 48),
                'apfs_volname': data_name.encode('utf-8')[:255] + b'\0',
                'apfs_next_doc_id': 3,
                'apfs_role': data_role,
            })
            new_blocks[vol1.sb_bno] = vol1_sb

            # --- 9. Build new container OMAP (mapping vol0 + vol1)
            com_records_final = sorted(
                [
                    (struct.pack('<QQ', o, x), struct.pack('<IIQ', fl, sz, pa))
                    for o, x, fl, sz, pa in com_entries_old
                ]
                + [(struct.pack('<QQ', vol1_oid, new_xid), struct.pack('<IIQ', 0, BS, vol1.sb_bno))],
                key=lambda kv: struct.unpack_from('<QQ', kv[0], 0),
            )
            com_root_pa, com_node_count, com_tree_blocks = build_phys_omap_tree(
                com_records_final, xid=new_xid, start_addr=com_root_start,
            )
            assert com_node_count == n_com_nodes
            new_blocks.update(com_tree_blocks)
            com_obj = C.build_omap({
                'oid': com_omap_pa,
                'xid': new_xid,
                'o_type': mkapfs.PHYSICAL | mkapfs.T_OMAP,
                'o_subtype': 0,
                'om_flags': com_old['om_flags'],
                'om_snap_count': 0,
                'om_tree_type': mkapfs.PHYSICAL | mkapfs.T_BTREE,
                'om_snapshot_tree_type': mkapfs.PHYSICAL | mkapfs.T_BTREE,
                'om_tree_oid': com_root_pa,
                'om_snapshot_tree_oid': 0,
            })
            new_blocks[com_omap_pa] = com_obj

            # --- 10. Build new checkpoint map and NXSB (block 0 + checkpoint copy)
            cpm_pa = new_desc_base
            nxsb_copy_pa = new_desc_base + 1
            new_cpm_raw = C.build_cpm({
                'oid': cpm_pa,
                'xid': new_xid,
                'o_type': mkapfs.PHYSICAL | mkapfs.T_CPMAP,
                'o_subtype': 0,
                'cpm_flags': 1,
                'cpm_count': len(new_cpm_maps),
                'cpm_map': new_cpm_maps,
            })
            new_blocks[cpm_pa] = new_cpm_raw

            def counters_inc(raw):
                buf = bytearray(raw)
                struct.pack_into('<Q', buf, 0, struct.unpack_from('<Q', buf, 0)[0] + 1)
                return bytes(buf)

            new_fs_oids = list(nx_old['fs_oids'])
            new_fs_oids[1] = vol1_oid
            new_max_fs = max(
                nx_old['nx_max_file_systems'], 2,
                min(100, mkapfs.div_up(target_blocks * BS, 512 * MIB)),
            )
            nx_common = dict(nx_old)
            nx_common.update(
                oid=mkapfs.OID_NX,
                xid=new_xid,
                o_type=mkapfs.EPHEMERAL | mkapfs.T_NX,
                o_subtype=0,
                nx_block_size=BS,
                nx_block_count=target_blocks,
                nx_next_oid=next_oid,
                nx_next_xid=new_xid + 1,
                nx_xp_desc_blocks=new_desc_blocks,
                nx_xp_data_blocks=new_data_blocks,
                nx_xp_desc_base=new_desc_base,
                nx_xp_data_base=new_data_base,
                nx_xp_desc_next=2,
                nx_xp_data_next=n_eph_blocks,
                nx_xp_desc_index=0,
                nx_xp_desc_len=2,
                nx_xp_data_index=0,
                nx_xp_data_len=n_eph_blocks,
                nx_omap_oid=com_omap_pa,
                nx_max_file_systems=new_max_fs,
                fs_oids=new_fs_oids,
            )
            nxsb_copy_dict = dict(nx_common)
            nxsb_copy_dict['nx_counters'] = counters_inc(nxsb_copy_old['nx_counters'])
            nxsb_copy_raw = C.build_nx(nxsb_copy_dict)
            new_blocks[nxsb_copy_pa] = nxsb_copy_raw

            b0_dict = dict(nx_common)
            b0_dict['nx_counters'] = counters_inc(nx_old['nx_counters'])
            b0_new_raw = C.build_nx(b0_dict)

            # Build exact extent maps.
            os_zero_extent = detect_os_zero_extent(old_cis, bpc, old_bc)
            # Overlay extents: block 0 + populated blocks in [old_bc, used_end), plus zeroed desc/ip_bm tails.
            written_block_nums = [0] + sorted(new_blocks)
            for sid, (start, n) in vol1.extents.items():
                written_block_nums.extend(range(start, start + n))
            sparse_extents = merge_block_ranges(written_block_nums)
            # Safe flash extents: block 0 + non-zero OS body (skipping os_zero_extent) + full new region [old_bc, used_end).
            flash_extents = [[0, BS]]
            if os_zero_extent:
                z_off, z_len = os_zero_extent['offset'], os_zero_extent['length']
                if z_off > BS:
                    flash_extents.append([BS, z_off - BS])
                after = z_off + z_len
                if after < old_bc * BS:
                    flash_extents.append([after, old_bc * BS - after])
            else:
                flash_extents.append([BS, (old_bc - 1) * BS])
            flash_extents.append([old_bc * BS, (used_end - old_bc) * BS])

            copy_mode = None
            if not dry_run:
                if out_path is not None:
                    copy_mode = _copy_os_prefix(os_image_path, out_path)
                    with open(out_path, 'r+b') as out_f:
                        out_f.truncate(target_blocks * BS)
                        out_f.seek(0)
                        out_f.write(b0_new_raw)
                        for bno in sorted(new_blocks):
                            out_f.seek(bno * BS)
                            out_f.write(new_blocks[bno])
                        for sid, (start, _n) in sorted(vol1.extents.items(), key=lambda e: e[1][0]):
                            kind, where, size = vol1.data[sid]
                            out_f.seek(start * BS)
                            if kind == 'file':
                                with open(where, 'rb') as src:
                                    left = size
                                    while left > 0:
                                        chunk = src.read(min(left, 4 * MIB))
                                        if not chunk:
                                            raise RuntimeError(f'{where} truncated while copying')
                                        out_f.write(chunk)
                                        left -= len(chunk)
                            else:
                                vol1.spool.seek(where)
                                out_f.write(vol1.spool.read(size))
                        out_f.flush()
                        os.fsync(out_f.fileno())
                if overlay_out is not None:
                    # Compact overlay: block 0 (at offset 0), followed by [old_bc, used_end) densely packed.
                    # Accompanied by overlay_segments in the JSON record.
                    with open(overlay_out, 'xb') as ov_f:
                        ov_f.write(b0_new_raw)
                        ov_base = ov_f.tell()
                        ov_f.truncate(ov_base + (used_end - old_bc) * BS)
                        for bno in sorted(new_blocks):
                            ov_f.seek(ov_base + (bno - old_bc) * BS)
                            ov_f.write(new_blocks[bno])
                        for sid, (start, _n) in sorted(vol1.extents.items(), key=lambda e: e[1][0]):
                            kind, where, size = vol1.data[sid]
                            ov_f.seek(ov_base + (start - old_bc) * BS)
                            if kind == 'file':
                                with open(where, 'rb') as src:
                                    left = size
                                    while left > 0:
                                        chunk = src.read(min(left, 4 * MIB))
                                        if not chunk:
                                            raise RuntimeError(f'{where} truncated while copying')
                                        ov_f.write(chunk)
                                        left -= len(chunk)
                            else:
                                vol1.spool.seek(where)
                                ov_f.write(vol1.spool.read(size))
                        ov_f.flush()
                        os.fsync(ov_f.fileno())

            record = {
                'os_image': str(os_image_path),
                'output': str(out_path) if out_path else None,
                'overlay_output': str(overlay_out) if overlay_out else None,
                'copy_mode': copy_mode,
                'dry_run': dry_run,
                'block_size': BS,
                'old_block_count': old_bc,
                'block_count': target_blocks,
                'logical_bytes': target_blocks * BS,
                'old_xid': old_xid,
                'xid': new_xid,
                'next_xid': new_xid + 1,
                'next_oid': next_oid,
                'free_blocks': free_total,
                'used_end_block': used_end,
                'overhead_blocks': used_end - old_bc,
                'layout': {
                    'xp_desc': [new_desc_base, new_desc_blocks],
                    'xp_data': [new_data_base, new_data_blocks],
                    'xp_data_used': n_eph_blocks,
                    'container_omap': [com_omap_pa, 1 + n_com_nodes],
                    'vol1_sb': vol1.sb_bno,
                    'vol1_omap': [vol1.omap_bno, 1 + len(vol1.omap_addrs)],
                    'vol1_fs_tree_nodes': len(vol1.fs_addrs),
                    'vol1_er_tree_nodes': len(vol1.er_addrs),
                    'vol1_snap_bno': vol1.snap_bno,
                    'ip_bm': [new_ip_bm_base, new_ip_bmap_blocks],
                    'ip': [new_ip_base, new_ip_blocks],
                    'ip_used': ip_used_blocks,
                    'vol1_data': [vol1_data_start, vol1.data_blocks],
                },
                'spaceman': {
                    'blocks_per_chunk': bpc,
                    'chunks_per_cib': chunks_per_cib,
                    'cibs_per_cab': cibs_per_cab,
                    'chunk_count': new_chunks,
                    'cib_count': new_cibs,
                    'cab_count': new_cabs,
                    'ip_bm_size_in_blocks': new_ip_bm_size,
                    'ip_bm_block_count': new_ip_bmap_blocks,
                    'ip_block_count': new_ip_blocks,
                    'sm_struct_size': sm_struct_size,
                    'sm_size_bytes': sm_size,
                    'sm_addr_offset': cib_addr_off,
                    'fq0_cleared_entries': len(fq0_old_recs),
                    'fq1_old_blocks': fq1_old_blocks,
                    'fq1_new_blocks': sm_fqs_new[1]['sfq_count'],
                    'fq1_nodes': fq1_total_nodes,
                    'cpm_count': len(new_cpm_maps),
                },
                'volume0': {
                    'oid': vol0_oid,
                    'name': vol0_name,
                    'uuid': vol0_uuid,
                    'role': vol0_sb['apfs_role'],
                    'sealed': vol0_sealed,
                    'paddr': vol0_pa,
                    'root_hash': vol0_root_hash,
                },
                'volume1': {
                    'oid': vol1_oid,
                    'name': data_name,
                    'uuid': str(data_uuid).upper(),
                    'role': data_role,
                    'paddr': vol1.sb_bno,
                    'fs_alloc_count': vol1_alloc,
                    'data_blocks': vol1.data_blocks,
                    'counts': vol1.counts,
                    'xattr_count': vol1.xattr_count,
                },
                'os_zero_extent': os_zero_extent,
                'extents': sparse_extents,
                'flash_extents': flash_extents,
                'overlay_segments': [
                    {'overlay_offset': 0, 'target_offset': 0, 'length': BS},
                    {'overlay_offset': BS, 'target_offset': old_bc * BS,
                     'length': (used_end - old_bc) * BS},
                ],
                'elapsed_s': round(time.time() - t0, 3),
            }
            return record
        finally:
            mv.close()


def _load_xattrs_json(path):
    raw = json.loads(Path(path).read_text(encoding='utf-8'))
    out = {}
    for rel, mapping in raw.items():
        out[rel] = {name: base64.b64decode(val) for name, val in mapping.items()}
    return out


def build_combined(os_image, *, target_blocks=None, target_gib=None, target_bytes=None,
                   data_uuid, out_path=None, overlay_out=None, data_dir=None,
                   data_manifest=None, template_os_image=None, data_name='Data',
                   data_role=ROLE_DATA, when=None, xattrs_by_path=None,
                   ensure_required_dirs=True, slack=256, require_sealed=True,
                   compress_data=False, dry_run=False,
                   chunks_per_cib_override=None, cibs_per_cab_override=None,
                   record_path=None):
    """High-level entry point matching make_data_apfs.py ergonomics."""
    sizes = [x is not None for x in (target_blocks, target_gib, target_bytes)]
    if sum(sizes) != 1:
        raise ValueError('specify exactly one of target_blocks, target_gib, or target_bytes')
    if target_gib is not None:
        target_blocks = (target_gib * GIB) // BS
    elif target_bytes is not None:
        if target_bytes <= 0 or target_bytes % BS != 0:
            raise ValueError('target_bytes must be a positive multiple of 4096')
        target_blocks = target_bytes // BS
    if isinstance(data_uuid, str):
        data_uuid = uuid.UUID(data_uuid)
    if data_dir is not None and template_os_image is not None:
        raise ValueError('specify at most one of data_dir or template_os_image')

    with tempfile.TemporaryDirectory(prefix='marble-combined-') as work:
        spool_cm = open(Path(work) / 'spool', 'w+b') if compress_data else nullcontext()
        with spool_cm as spool:
            if template_os_image is not None:
                root_dir = Path(work) / 'var'
                manifest = Path(work) / 'manifest'
                root_dir.mkdir()
                data_template.extract(template_os_image, root_dir, manifest)
                root = mkapfs.read_tree(str(root_dir))
                if root is None:
                    raise ValueError('extracted template root is not a directory')
                root.mode = stat.S_IFDIR | 0o755
                mkapfs.apply_manifest(root, str(manifest))
            elif data_dir is not None:
                root = mkapfs.read_tree(str(data_dir))
                if root is None:
                    raise ValueError(f'{data_dir}: not a directory')
                root.mode = stat.S_IFDIR | 0o755
                if data_manifest is not None:
                    mkapfs.apply_manifest(root, str(data_manifest))
            else:
                root = mkapfs.Node('', stat.S_IFDIR | 0o755)

            if ensure_required_dirs:
                make_data_apfs.ensure_dirs(root)

            record = _plan_and_build(
                Path(os_image), target_blocks, data_uuid, root,
                data_name=data_name, data_role=data_role, when=when,
                xattrs_by_path=xattrs_by_path, slack=slack,
                require_sealed=require_sealed, compress_data=compress_data,
                spool=spool, chunks_per_cib_override=chunks_per_cib_override,
                cibs_per_cab_override=cibs_per_cab_override,
                out_path=Path(out_path) if out_path else None,
                overlay_out=Path(overlay_out) if overlay_out else None,
                dry_run=dry_run,
            )
    if record_path is not None:
        with open(record_path, 'x', encoding='utf-8') as rf:
            rf.write(json.dumps(record, indent=2) + '\n')
    return record


def verify_combined_container(image_path, *, expected_vol0_root_hash=None,
                              expected_data_uuid=None, expected_data_name='Data',
                              expected_data_role=ROLE_DATA, expected_data_tree=None,
                              expected_xattrs=None, require_sealed_vol0=True):
    """Independent container-wide verifier for combined OS + Data APFS images.

    Checks NXSB, checkpoint ring, spaceman, CIB/CAB, chunk bitmaps (1=alloc, 0=free),
    internal pool + ip_bm, FQ[0], FQ[1], container OMAP, volume 0 sealed root hash
    (via unixnu.apfs_verify), volume 1 fs_alloc_count/extents/dirs/files/symlinks/xattrs,
    and strict block disjointness across all regions.
    """
    errors = []
    with open(image_path, 'rb') as fh:
        st = os.fstat(fh.fileno())
        mv = mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            b0 = bytes(mv[0:BS])
            if b0[0x20:0x24] != b'NXSB' or not C.cksum_ok(b0):
                return {'ok': False, 'errors': ['block 0: invalid NXSB or checksum']}
            nx = C.parse_nx(b0)
            bc = nx['nx_block_count']
            if bc * BS != st.st_size:
                errors.append(f'image size {st.st_size} != nx_block_count*BS {bc * BS}')
            cpm, cpm_maps, eph, nxsb_copy = read_active_cpm(mv, nx)
            cpm_paddrs = [m['cpm_paddr'] for m in cpm_maps]
            if any(b <= a for a, b in zip(cpm_paddrs, cpm_paddrs[1:])):
                errors.append('checkpoint map entries are not in strictly ascending paddr order')
            if nxsb_copy['nx_block_count'] != bc or nxsb_copy['nx_omap_oid'] != nx['nx_omap_oid']:
                errors.append('block 0 NXSB disagrees with checkpoint NXSB copy')
            if nxsb_copy['fs_oids'][:2] != nx['fs_oids'][:2]:
                errors.append('block 0 fs_oids disagree with checkpoint NXSB copy')

            sp_map = eph[nx['nx_spaceman_oid']]
            sp_raw = bytes(mv[sp_map['cpm_paddr'] * BS:sp_map['cpm_paddr'] * BS + sp_map['cpm_size']])
            sm_h, sm_devs, sm_fqs = parse_spaceman_raw(sp_raw)
            bpc = sm_h['sm_blocks_per_chunk']
            cis = read_all_chunk_infos(mv, sp_raw, sm_devs[0], bc)

            # Verify every chunk bitmap and IP membership.
            ip_lo = sm_h['sm_ip_base']
            ip_hi = ip_lo + sm_h['sm_ip_block_count']
            ip_bm_base = sm_h['sm_ip_bm_base']
            ip_bm_sz = sm_h['sm_ip_bm_size_in_blocks']
            ip_bm_bytes = bytearray()
            for i in range(ip_bm_sz):
                slot = struct.unpack_from('<H', sp_raw, sm_h['sm_ip_bitmap_offset'] + 2 * i)[0]
                pa = ip_bm_base + slot
                ip_bm_bytes += mv[pa * BS:(pa + 1) * BS]

            def is_ip_alloc(pa):
                if not (ip_lo <= pa < ip_hi):
                    return False
                rel = pa - ip_lo
                return bool((ip_bm_bytes[rel >> 3] >> (rel & 7)) & 1)

            def is_main_alloc(pa):
                cidx = pa // bpc
                ci = cis[cidx]
                if ci['ci_bitmap_addr'] == 0:
                    return False
                bm = mv[ci['ci_bitmap_addr'] * BS:(ci['ci_bitmap_addr'] + 1) * BS]
                off = pa - ci['ci_addr']
                return bool((bm[off >> 3] >> (off & 7)) & 1)

            total_zero_bits = 0
            ip_meta_blocks = set()
            for idx, ci in enumerate(cis):
                if ci['ci_bitmap_addr'] == 0:
                    if ci['ci_free_count'] != ci['ci_block_count']:
                        errors.append(f'chunk {idx}: no bitmap but free_count != block_count')
                    total_zero_bits += ci['ci_block_count']
                    continue
                bm_pa = ci['ci_bitmap_addr']
                if not is_ip_alloc(bm_pa):
                    errors.append(f'chunk {idx}: bitmap_addr {bm_pa:#x} not allocated in IP')
                if bm_pa in ip_meta_blocks:
                    errors.append(f'chunk {idx}: duplicate bitmap_addr {bm_pa:#x}')
                ip_meta_blocks.add(bm_pa)
                bm = bytes(mv[bm_pa * BS:(bm_pa + 1) * BS])
                full = int.from_bytes(bm, 'little')
                mask = (1 << ci['ci_block_count']) - 1
                if full & ~mask:
                    errors.append(f'chunk {idx}: stray bits set past ci_block_count')
                zeros = ci['ci_block_count'] - (full & mask).bit_count()
                if zeros != ci['ci_free_count']:
                    errors.append(f'chunk {idx}: zero bits {zeros} != ci_free_count {ci["ci_free_count"]}')
                total_zero_bits += zeros

            if total_zero_bits != sm_devs[0]['sm_free_count']:
                errors.append(f'bitmap zero bits {total_zero_bits} != sm_free_count {sm_devs[0]["sm_free_count"]}')

            # Verify CIB/CAB addresses inside IP.
            ao = sm_devs[0]['sm_addr_offset']
            n_cib = sm_devs[0]['sm_cib_count']
            n_cab = sm_devs[0]['sm_cab_count']
            cib_addrs = []
            if n_cab:
                for i in range(n_cab):
                    cab_pa = struct.unpack_from('<Q', sp_raw, ao + 8 * i)[0]
                    if not is_ip_alloc(cab_pa) or cab_pa in ip_meta_blocks:
                        errors.append(f'CAB[{i}] {cab_pa:#x} not uniquely allocated in IP')
                    ip_meta_blocks.add(cab_pa)
                    cab_raw = bytes(mv[cab_pa * BS:(cab_pa + 1) * BS])
                    _, cab_cnt = struct.unpack_from('<II', cab_raw, 32)
                    for j in range(cab_cnt):
                        cib_addrs.append(struct.unpack_from('<Q', cab_raw, 40 + 8 * j)[0])
            else:
                for i in range(n_cib):
                    cib_addrs.append(struct.unpack_from('<Q', sp_raw, ao + 8 * i)[0])
            for i, cib_pa in enumerate(cib_addrs):
                if not is_ip_alloc(cib_pa) or cib_pa in ip_meta_blocks:
                    errors.append(f'CIB[{i}] {cib_pa:#x} not uniquely allocated in IP')
                ip_meta_blocks.add(cib_pa)

            ip_bits_total = int.from_bytes(ip_bm_bytes, 'little').bit_count()
            if ip_bits_total != len(ip_meta_blocks):
                errors.append(f'IP bitmap set bits {ip_bits_total} != active IP blocks {len(ip_meta_blocks)}')

            # Verify FQ[0] empty and FQ[1] consistent.
            fq0_recs, _fq0_oids, _ = walk_ephemeral_fq(mv, eph, sm_fqs[0]['sfq_tree_oid'], bc)
            if fq0_recs or sm_fqs[0]['sfq_count'] != 0:
                errors.append(f'FQ[0] not empty: {len(fq0_recs)} recs, sfq_count={sm_fqs[0]["sfq_count"]}')
            fq1_recs, _fq1_oids, _ = walk_ephemeral_fq(mv, eph, sm_fqs[1]['sfq_tree_oid'], bc)
            fq1_cnt = sum(1 if v is None else struct.unpack_from('<Q', v, 0)[0] for _k, v in fq1_recs)
            if fq1_cnt != sm_fqs[1]['sfq_count']:
                errors.append(f'FQ[1] count {fq1_cnt} != sfq_count {sm_fqs[1]["sfq_count"]}')

            # Verify container OMAP and both volumes.
            com, com_entries, com_nodes = read_omap_mv(mv, nx['nx_omap_oid'])
            com_map = {}
            for oid, xid, _fl, _sz, pa in com_entries:
                if oid not in com_map or xid > com_map[oid][0]:
                    com_map[oid] = (xid, pa)
            vol0_oid, vol1_oid = nx['fs_oids'][0], nx['fs_oids'][1]
            if vol0_oid == 0 or vol1_oid == 0:
                errors.append(f'expected two volumes in fs_oids, got {vol0_oid:#x}, {vol1_oid:#x}')
                return {'ok': False, 'errors': errors}
            vol0_pa = com_map[vol0_oid][1]
            vol1_pa = com_map[vol1_oid][1]
            vol0_sb = C.parse_volsb(bytes(mv[vol0_pa * BS:(vol0_pa + 1) * BS]))
            vol1_sb = C.parse_volsb(bytes(mv[vol1_pa * BS:(vol1_pa + 1) * BS]))
            if not C.cksum_ok(bytes(mv[vol0_pa * BS:(vol0_pa + 1) * BS])):
                errors.append('volume 0 APSB checksum mismatch')
            if not C.cksum_ok(bytes(mv[vol1_pa * BS:(vol1_pa + 1) * BS])):
                errors.append('volume 1 APSB checksum mismatch')
            v1_name = vol1_sb['apfs_volname'].split(b'\0')[0].decode('utf-8', 'replace')
            v1_uuid = str(uuid.UUID(bytes=vol1_sb['apfs_vol_uuid'])).upper()
            if vol1_sb['apfs_fs_index'] != 1:
                errors.append(f'vol1 apfs_fs_index={vol1_sb["apfs_fs_index"]} != 1')
            if vol1_sb['apfs_role'] != expected_data_role:
                errors.append(f'vol1 role={vol1_sb["apfs_role"]:#x} != {expected_data_role:#x}')
            if v1_name != expected_data_name:
                errors.append(f'vol1 name={v1_name!r} != {expected_data_name!r}')
            if expected_data_uuid and v1_uuid != str(expected_data_uuid).upper():
                errors.append(f'vol1 uuid={v1_uuid} != {expected_data_uuid}')
            if not (vol1_sb['apfs_fs_flags'] & APFS_FS_UNENCRYPTED):
                errors.append('vol1 is missing APFS_FS_UNENCRYPTED flag')
            if vol1_sb['apfs_incompatible_features'] != APFS_INCOMPAT_NORMALIZATION_INSENSITIVE:
                errors.append(f'vol1 incompat={vol1_sb["apfs_incompatible_features"]:#x} != 0x8')

            # Collect exact block sets to verify disjointness and vol1 fs_alloc_count.
            v1_omap_obj_pa = vol1_sb['apfs_omap_oid']
            _v1_om, v1_om_entries, v1_om_nodes = read_omap_mv(mv, v1_omap_obj_pa)
            v1_om_map = {oid: pa for oid, _xid, _fl, _sz, pa in v1_om_entries}
            v1_fs_nodes = set()
            v1_inodes = {}
            v1_drefs = {}
            v1_xattrs = {}
            v1_extents = {}

            def walk_v1_fs(oid):
                pa = v1_om_map[oid]
                if pa in v1_fs_nodes:
                    errors.append(f'vol1 fs tree cycle at {pa:#x}')
                    return
                raw = bytes(mv[pa * BS:(pa + 1) * BS])
                if not C.cksum_ok(raw):
                    errors.append(f'vol1 fs node oid {oid:#x} @ {pa:#x} checksum mismatch')
                v1_fs_nodes.add(pa)
                _fl, lvl, _nk, ents = S.parse_node(raw, 0, 0, 0)
                if lvl > 0:
                    for _k, v in ents:
                        walk_v1_fs(struct.unpack_from('<Q', v, 0)[0])
                    return
                for k, v in ents:
                    ot = struct.unpack_from('<Q', k, 0)[0]
                    jt = ot >> 60
                    joid = ot & S.MAX_KEY
                    if jt == mkapfs.J_INODE:
                        v1_inodes[joid] = v
                    elif jt == mkapfs.J_DIR_REC:
                        nm = k[12:].split(b'\0')[0].decode('utf-8', 'surrogateescape')
                        v1_drefs.setdefault(joid, {})[nm] = struct.unpack_from('<QQH', v, 0)
                    elif jt == mkapfs.J_XATTR:
                        nl = struct.unpack_from('<H', k, 8)[0]
                        nm = k[10:10 + nl].split(b'\0')[0].decode('utf-8')
                        xf, xl = struct.unpack_from('<HH', v, 0)
                        v1_xattrs.setdefault(joid, {})[nm] = (xf, v[4:4 + xl])
                    elif jt == mkapfs.J_FILE_EXTENT:
                        la = struct.unpack_from('<Q', k, 8)[0]
                        ln, pbn, _cid = struct.unpack_from('<QQQ', v, 0)
                        v1_extents.setdefault(joid, []).append((la, ln, pbn))

            walk_v1_fs(vol1_sb['apfs_root_tree_oid'])
            v1_er_nodes = set(S.walk_tree_phys_nodes(mv, vol1_sb['apfs_extentref_tree_oid']))
            for pa in v1_er_nodes:
                if not C.cksum_ok(bytes(mv[pa * BS:(pa + 1) * BS])):
                    errors.append(f'vol1 er node {pa:#x} checksum mismatch')
            v1_snap_nodes = set(S.walk_tree_phys_nodes(mv, vol1_sb['apfs_snap_meta_tree_oid']))
            for pa in v1_snap_nodes:
                if not C.cksum_ok(bytes(mv[pa * BS:(pa + 1) * BS])):
                    errors.append(f'vol1 snap_meta node {pa:#x} checksum mismatch')

            v1_data_blocks = set()
            for _dsid, exts in v1_extents.items():
                for _la, ln, pbn in exts:
                    for b in range(pbn, pbn + ln // BS):
                        if b in v1_data_blocks:
                            errors.append(f'vol1 data block {b:#x} double-referenced')
                        v1_data_blocks.add(b)

            v1_meta_no_sb = {v1_omap_obj_pa} | set(v1_om_nodes) | v1_fs_nodes | v1_er_nodes | v1_snap_nodes
            v1_counted = v1_meta_no_sb | v1_data_blocks
            if vol1_sb['apfs_fs_alloc_count'] != len(v1_counted):
                errors.append(
                    f'vol1 fs_alloc_count {vol1_sb["apfs_fs_alloc_count"]} != {len(v1_counted)}'
                )
            if vol1_sb['apfs_total_blocks_alloced'] != len(v1_data_blocks):
                errors.append(
                    f'vol1 total_blocks_alloced {vol1_sb["apfs_total_blocks_alloced"]} != {len(v1_data_blocks)}'
                )

            # Check vol0 block set (when sealed) and strict disjointness between regions.
            v0_blocks = {vol0_pa, vol0_sb['apfs_omap_oid'], vol0_sb['apfs_extentref_tree_oid'],
                         vol0_sb['apfs_snap_meta_tree_oid']}
            if vol0_sb['apfs_fext_tree_oid']:
                v0_blocks.update(S.walk_tree_phys_nodes(mv, vol0_sb['apfs_fext_tree_oid'], 16, 16))
            _v0m, v0_om_e, v0_om_n = read_omap_mv(mv, vol0_sb['apfs_omap_oid'])
            v0_blocks.update(v0_om_n)
            for _oid, _x, _fl, _sz, pa in v0_om_e:
                v0_blocks.add(pa)
            if vol0_sb['apfs_fext_tree_oid']:
                for pa in S.walk_tree_phys(mv, vol0_sb['apfs_fext_tree_oid'], 16, 16):
                    _f, _l, _n, ents = S.parse_node(mv, pa, 16, 16)
                    for _k, v in ents:
                        ln, pbn = struct.unpack_from('<QQ', v, 0)
                        v0_blocks.update(range(pbn, pbn + (ln + BS - 1) // BS))

            desc_set = set(range(nx['nx_xp_desc_base'], nx['nx_xp_desc_base'] + nx['nx_xp_desc_blocks']))
            data_set = set(range(nx['nx_xp_data_base'], nx['nx_xp_data_base'] + nx['nx_xp_data_blocks']))
            ipbm_set = set(range(ip_bm_base, ip_bm_base + sm_h['sm_ip_bm_block_count']))
            ip_set = set(range(ip_lo, ip_hi))
            comap_set = {nx['nx_omap_oid']} | set(com_nodes)
            v1_all = v1_counted | {vol1_pa}

            named_sets = [
                ('xp_desc', desc_set),
                ('xp_data', data_set),
                ('container_omap', comap_set),
                ('vol0', v0_blocks),
                ('vol1', v1_all),
                ('ip_bm', ipbm_set),
                ('ip', ip_set),
            ]
            for i in range(len(named_sets)):
                for j in range(i + 1, len(named_sets)):
                    n1, s1 = named_sets[i]
                    n2, s2 = named_sets[j]
                    ov = s1 & s2
                    if ov:
                        errors.append(f'overlap between {n1} and {n2}: {len(ov)} blocks (first {min(ov):#x})')

            # Confirm all allocated region blocks are marked 1 in MAIN bitmaps.
            for label, s in [('xp_desc', desc_set), ('xp_data', data_set), ('container_omap', comap_set),
                             ('vol1', v1_all), ('ip_bm', ipbm_set), ('ip', ip_set)]:
                unmarked = [p for p in s if not is_main_alloc(p)]
                if unmarked:
                    errors.append(f'{label}: {len(unmarked)} blocks not marked allocated in MAIN bitmap (first {unmarked[0]:#x})')

            # Optional expected vol1 content assertions (files, symlinks, dirs, xattrs).
            if expected_data_tree or expected_xattrs:
                def resolve_v1(rel_path):
                    oid = mkapfs.ROOT_DIR_INO
                    if not rel_path:
                        return oid
                    for part in rel_path.split('/'):
                        oid = v1_drefs[oid][part][0]
                    return oid

                for rel_path, spec in (expected_data_tree or {}).items():
                    try:
                        ino = resolve_v1(rel_path)
                    except KeyError:
                        errors.append(f'vol1 missing path {rel_path!r}')
                        continue
                    uid, gid, mode = struct.unpack_from('<IIH', v1_inodes[ino], 72)
                    if 'mode' in spec and mode != spec['mode']:
                        errors.append(f'vol1 {rel_path!r} mode {mode:o} != {spec["mode"]:o}')
                    if 'uid' in spec and uid != spec['uid']:
                        errors.append(f'vol1 {rel_path!r} uid {uid} != {spec["uid"]}')
                    if 'gid' in spec and gid != spec['gid']:
                        errors.append(f'vol1 {rel_path!r} gid {gid} != {spec["gid"]}')
                    if 'symlink' in spec:
                        xf, xd = v1_xattrs[ino]['com.apple.fs.symlink']
                        if not (xf & mkapfs.XATTR_DATA_EMBEDDED) or xd.rstrip(b'\0') != spec['symlink']:
                            errors.append(f'vol1 {rel_path!r} symlink mismatch')
                    if 'content' in spec:
                        want = spec['content']
                        xf = S.parse_xfields(v1_inodes[ino], 0x5c)
                        sz = struct.unpack_from('<Q', xf[8], 0)[0] if 8 in xf else 0
                        if sz != len(want):
                            errors.append(f'vol1 {rel_path!r} size {sz} != {len(want)}')
                        else:
                            got = bytearray(sz)
                            for la, ln, pbn in v1_extents.get(ino, []):
                                take = min(ln, sz - la)
                                if take > 0:
                                    got[la:la + take] = mv[pbn * BS:pbn * BS + take]
                            if bytes(got) != want:
                                errors.append(f'vol1 {rel_path!r} content mismatch')

                for rel_path, xmap in (expected_xattrs or {}).items():
                    try:
                        ino = resolve_v1(rel_path)
                    except KeyError:
                        errors.append(f'vol1 missing xattr path {rel_path!r}')
                        continue
                    for xname, xval in xmap.items():
                        got_pair = v1_xattrs.get(ino, {}).get(xname)
                        if got_pair is None or got_pair[1] != xval:
                            errors.append(f'vol1 {rel_path!r} xattr {xname!r} mismatch')
        finally:
            mv.close()

    # Cross-check sealed volume 0 using unixnu/apfs_verify.py.
    v_res = V.verify_image(str(image_path), use_lzbitmap=True)
    if require_sealed_vol0:
        expected_v_err = [f'volume oid {vol1_oid:#x} is not sealed (no APFS_INCOMPAT_SEALED_VOLUME)']
        if v_res['errors'] != expected_v_err:
            errors.append(f'apfs_verify unexpected errors: {v_res["errors"]}')
        if expected_vol0_root_hash and v_res['root_hash'] != expected_vol0_root_hash:
            errors.append(
                f'apfs_verify root_hash {v_res["root_hash"]} != expected {expected_vol0_root_hash}'
            )
    return {
        'ok': not errors,
        'errors': errors,
        'apfs_verify': v_res,
        'free_blocks': total_zero_bits,
        'vol1_fs_alloc_count': vol1_sb['apfs_fs_alloc_count'],
        'chunk_count': len(cis),
        'cib_count': n_cib,
        'cab_count': n_cab,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    ap.add_argument('--os-image', type=Path, required=True, help='sealed OS APFS input image (read-only)')
    ap.add_argument('--out', type=Path, help='output combined sparse APFS image')
    ap.add_argument('--overlay-out', type=Path, help='output compact overlay (block 0 + new region)')
    size_grp = ap.add_mutually_exclusive_group(required=True)
    size_grp.add_argument('--blocks', type=int, help='target container size in 4096-byte blocks')
    size_grp.add_argument('--gib', type=int, help='target container size in GiB')
    size_grp.add_argument('--bytes', type=int, dest='target_bytes', help='target container size in bytes')
    ap.add_argument('--uuid', required=True, help='Data volume UUID (canonical uppercase recommended)')
    ap.add_argument('--data-name', default='Data', help='Data volume name (default: Data)')
    ap.add_argument('--data-role', type=lambda s: int(s, 0), default=ROLE_DATA,
                    help='Data volume apfs_role (default: 0x40)')
    data_grp = ap.add_mutually_exclusive_group()
    data_grp.add_argument('--data-dir', type=Path, help='directory populating Data volume')
    data_grp.add_argument('--template-os-image', type=Path,
                          help='unsealed OS restore image supplying /private/var via data_template.py')
    ap.add_argument('--data-manifest', type=Path, help='optional mode/uid/gid manifest for --data-dir')
    ap.add_argument('--xattrs-json', type=Path, help='optional JSON {rel_path: {name: base64_val}}')
    ap.add_argument('--no-required-dirs', action='store_true', help='do not add make_data_apfs REQUIRED_DIRS')
    ap.add_argument('--compress-data', action='store_true', help='zlib-compress regular files in Data volume')
    ap.add_argument('--time', type=int, help='fixed timestamp in seconds (default: now)')
    ap.add_argument('--slack', type=int, default=256, help='minimum free blocks required')
    ap.add_argument('--allow-unsealed', action='store_true', help='allow unsealed volume 0 (tests only)')
    ap.add_argument('--dry-run', action='store_true', help='compute layout and JSON summary without writing images')
    ap.add_argument('--json', type=Path, help='write structured JSON record and extent map')
    args = ap.parse_args(argv)

    if not args.os_image.is_file():
        ap.error(f'OS image not found: {args.os_image}')
    if not args.dry_run and args.out is None and args.overlay_out is None:
        ap.error('specify --out, --overlay-out, or --dry-run')
    if args.dry_run and (args.out is not None or args.overlay_out is not None):
        ap.error('--dry-run cannot be combined with --out or --overlay-out')
    if args.data_manifest and not args.data_dir:
        ap.error('--data-manifest requires --data-dir')
    for p in (args.out, args.overlay_out, args.json):
        if p is not None and os.path.lexists(p):
            ap.error(f'refusing to overwrite existing path: {p}')
        if p is not None and os.path.realpath(p) == os.path.realpath(args.os_image):
            ap.error(f'output resolves to input OS image: {p}')

    try:
        data_uuid = uuid.UUID(args.uuid)
    except ValueError as exc:
        ap.error(f'invalid --uuid: {exc}')

    xattrs = _load_xattrs_json(args.xattrs_json) if args.xattrs_json else None
    record = build_combined(
        args.os_image,
        target_blocks=args.blocks,
        target_gib=args.gib,
        target_bytes=args.target_bytes,
        data_uuid=data_uuid,
        out_path=args.out,
        overlay_out=args.overlay_out,
        data_dir=args.data_dir,
        data_manifest=args.data_manifest,
        template_os_image=args.template_os_image,
        data_name=args.data_name,
        data_role=args.data_role,
        when=args.time,
        xattrs_by_path=xattrs,
        ensure_required_dirs=not args.no_required_dirs,
        slack=args.slack,
        require_sealed=not args.allow_unsealed,
        compress_data=args.compress_data,
        dry_run=args.dry_run,
        record_path=args.json,
    )
    print(
        f"make_combined_apfs.py: {'dry-run ' if args.dry_run else ''}"
        f"{record['block_count']} blocks ({record['logical_bytes']} B), "
        f"{record['free_blocks']} free, "
        f"chunks={record['spaceman']['chunk_count']} "
        f"cibs={record['spaceman']['cib_count']} "
        f"cabs={record['spaceman']['cab_count']} "
        f"ip={record['spaceman']['ip_used'] if 'ip_used' in record['spaceman'] else record['layout']['ip_used']}/{record['spaceman']['ip_block_count']} "
        f"vol0={record['volume0']['name']}(role={record['volume0']['role']:#x},sealed={record['volume0']['sealed']}) "
        f"vol1={record['volume1']['name']}(role={record['volume1']['role']:#x},uuid={record['volume1']['uuid']})"
    )
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
