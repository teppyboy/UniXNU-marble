#!/usr/bin/env python3
"""Seal the unsealed OS APFS root volume (pure user-space, stdlib only).

    apfs_seal.py --in INPUT.dmg --out OUTPUT.dmg [--dry-run] [--json PATH]

One APFS transaction (xid = nx_next_xid: the transaction xid on the OS image) that turns the
unsealed volume into a sealed one:

  * fs tree: drop all APFS_TYPE_FILE_EXTENT records, add APFS_TYPE_FILE_INFO
    records (SHA-256 per 16 KiB logical chunk) for every dstream that has
    extents; rebuild the tree as a hashed (BTNODE_HASHED|BTNODE_NOHEADER) tree.
  * fext tree: physical fixed-KV tree holding every FILE_EXTENT record.
  * new volume omap (fs tree nodes + integrity meta + snap_meta_ext), new
    integrity meta (v2), new snap_meta tree (root snapshot SNAP_METADATA and
    SNAP_NAME records), snapshot superblock, new live volume superblock, new
    container omap, new checkpoint, spaceman/CIB/bitmap updates, freed blocks
    pushed to the spaceman free queue.

UNPROVEN choices (spec-derived, not observable in either reference image) are
listed in UNPROVEN and printed by --dry-run.
"""

import argparse
import hashlib
import json
import mmap
import os
import random
import struct
import sys
import time
import uuid
import zlib
from typing import Any, NoReturn

if __package__:
    from .apfs_codec import (
        BS,
        BTREE_INFO,
        CIB,
        Spaceman,
        build_cpm,
        build_im,
        build_nx,
        build_omap,
        build_snap_meta,
        build_snap_name,
        build_volsb,
        cksum_ok,
        parse_cpm,
        parse_im,
        parse_nx,
        parse_omap,
        parse_snap_meta,
        parse_snap_name,
        parse_volsb,
        set_cksum,
    )
else:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from apfs_codec import (
        BS,
        BTREE_INFO,
        CIB,
        Spaceman,
        build_cpm,
        build_im,
        build_nx,
        build_omap,
        build_snap_meta,
        build_snap_name,
        build_volsb,
        cksum_ok,
        parse_cpm,
        parse_im,
        parse_nx,
        parse_omap,
        parse_snap_meta,
        parse_snap_name,
        parse_volsb,
        set_cksum,
    )

# ---------------------------------------------------------------- constants

OBJ_PHYS = 0x40000000
OBJ_EPH = 0x80000000
T_BTREE = 2
T_BTREE_NODE = 3
T_OMAP = 0xb
T_IM = 0x1e
T_SME = 0x1d

SUB_FEXT = 0x1f
SUB_OMAP = 0x0b
SUB_OMAP_SNAP = 0x13
SUB_SNAP_META = 0x10
SUB_FQ = 0x09

BTN_ROOT, BTN_LEAF, BTN_FIXED, BTN_HASHED, BTN_NOHEADER = 1, 2, 4, 8, 16
BT_EPHEMERAL, BT_ALLOW_GHOSTS, BT_PHYSICAL = 0x8, 0x4, 0x10
BT_SEQ_INSERT = 0x2

JT_INODE, JT_XATTR, JT_FILE_EXTENT, JT_SNAP_NAME, JT_FILE_INFO = 3, 4, 8, 11, 13

CHUNK = 16384
MAX_KEY = 0x0fffffffffffffff

UNPROVEN = [
    "decmpfs type 9 stored in a decmpfs xattr dstream: the FILE_INFO record is "
    "keyed by the xattr stream object id and hashes stream[17:17+usz]; the kext "
    "never validates these (decmpfs xattr must be embedded, apfs_vnop_verify "
    "returns EINVAL 22 at 0xa6d7d44), so the key choice has no kernel evidence. "
    "Same shape as the cryptex's type-14 xattr dstreams (keyed by stream objid).",
    "decmpfs type 4: chunk table entry offsets are relative to 0x104 and a "
    "slot whose first byte is 0xff is stored uncompressed (container format only; "
    "the hashed bytes are the decompressed content, confirmed in the kext).",
    "snapshot timestamps (create/change time = the source volume's last modification) and the "
    "apfs_modified_by ring contents (shifted with a new entry "
    "{id 'apfs', timestamp, last_xid = the transaction xid}).",
    "reaper / reap_list / IP free-queue tree blocks copied with o_xid = the "
    "transaction xid.",
    "nx_counters[0]: incremented by 1 in both the new nx superblock copy and "
    "block 0 (semantics unmeasured).",
    "undocumented superblock fields +0x420..+0x460: undoc_420_xid and "
    "undoc_460_xid = the transaction xid, undoc_428_u32 = 0, undoc_42c_u32 = 2, "
    "undoc_450_u32 = 2 kept unchanged.",
    "spaceman IP pool / IP bitmap / free-next arrays left untouched (no block "
    "is allocated from the IP).",
]

# ---------------------------------------------------------------- io helpers


def blk(mv, paddr):
    return mv[paddr * BS:(paddr + 1) * BS]


def parse_node(mv, paddr, key_size=0, leaf_val_size=0):
    """Parse one btree node into (flags, level, nkeys, entries).

    entries: list of (key bytes, value bytes or None for a ghost)."""
    b = blk(mv, paddr)
    flags, level, nkeys = struct.unpack_from('<HHI', b, 0x20)
    ts_off, ts_len = struct.unpack_from('<HH', b, 0x28)
    toc = 0x38 + ts_off
    ka = toc + ts_len
    valend = BS - (40 if flags & 1 else 0)
    out = []
    if flags & BTN_FIXED:
        vs = leaf_val_size if level == 0 else 8
        for i in range(nkeys):
            koff, voff = struct.unpack_from('<HH', b, toc + i * 4)
            k = bytes(b[ka + koff:ka + koff + key_size])
            v = None if voff == 0xffff else bytes(b[valend - voff:valend - voff + vs])
            out.append((k, v))
    else:
        for i in range(nkeys):
            koff, klen, voff, vlen = struct.unpack_from('<HHHH', b, toc + i * 8)
            k = bytes(b[ka + koff:ka + koff + klen])
            v = None if voff == 0xffff else bytes(b[valend - voff:valend - voff + vlen])
            out.append((k, v))
    return flags, level, nkeys, out


def walk_tree_phys(mv, root_paddr, key_size=0, leaf_val_size=0):
    """In-order leaf list of a physical fixed-KV tree: list of paddrs."""
    leaves = []

    def rec(p):
        flags, level, nkeys, ents = parse_node(mv, p, key_size, leaf_val_size)
        if level == 0:
            leaves.append(p)
        else:
            for _, v in ents:
                rec(struct.unpack_from('<Q', v, 0)[0])

    rec(root_paddr)
    return leaves


def walk_tree_phys_nodes(mv, root_paddr, key_size=0, leaf_val_size=0):
    """All node paddrs (leaves + internal) of a physical fixed-KV tree."""
    out = []

    def rec(p):
        out.append(p)
        flags, level, nkeys, ents = parse_node(mv, p, key_size, leaf_val_size)
        if level:
            for _, v in ents:
                rec(struct.unpack_from('<Q', v, 0)[0])

    rec(root_paddr)
    return out


# ---------------------------------------------------------------- node builder


def build_node(entries, *, level, is_root, fixed, key_size, leaf_val_size,
               hashed=False, noheader=False, footer=None, oid=0, xid=0,
               o_type=0, o_subtype=0):
    """Build one 4096-byte btree node. entries: list of (key, value|None)."""
    flags = (BTN_ROOT if is_root else 0) | (BTN_LEAF if level == 0 else 0) \
        | (BTN_FIXED if fixed else 0) | (BTN_HASHED if hashed else 0) \
        | (BTN_NOHEADER if noheader else 0)
    n = len(entries)
    out = bytearray(BS)
    if fixed:
        maxe = (BS - 64) // (4 + key_size + (leaf_val_size if level == 0 else (40 if hashed else 8)))
        ts_len = maxe * 4
    else:
        ts_len = max(64, ((n + 7) // 8) * 64)
    toc = 0x38
    ka = toc + ts_len
    valend = BS - (40 if is_root else 0)
    koff = 0
    voff = 0
    for i, (k, v) in enumerate(entries):
        if v is None:                      # ghost
            tvoff = 0xffff
        else:
            voff += len(v)
            tvoff = voff
            out[valend - voff:valend - voff + len(v)] = v
        if fixed:
            struct.pack_into('<HH', out, toc + i * 4, koff, tvoff)
        else:
            struct.pack_into('<HHHH', out, toc + i * 8, koff, len(k), tvoff,
                             0 if v is None else len(v))
        out[ka + koff:ka + koff + len(k)] = k
        koff += len(k)
    used_end = ka + koff
    data_start = valend - voff       # lowest value address; btn_free_space ends here
    struct.pack_into('<HHI', out, 0x20, flags, level, n)
    struct.pack_into('<HH', out, 0x28, 0, ts_len)
    struct.pack_into('<HH', out, 0x2c, used_end - ka, data_start - used_end)
    struct.pack_into('<HH', out, 0x30, 0xffff, 0)
    struct.pack_into('<HH', out, 0x34, 0xffff, 0)
    if is_root:
        out[valend:BS] = BTREE_INFO.build(footer)
    if not noheader:
        struct.pack_into('<QQII', out, 8, oid, xid, o_type, o_subtype)
        set_cksum(out)
    return bytes(out)


def fixed_caps(key_size, leaf_val_size):
    def cap(is_root, is_leaf):
        limit = BS - (40 if is_root else 0)
        vs = leaf_val_size if is_leaf else 8
        maxe = (BS - 64) // (4 + key_size + vs)
        return (limit - 0x38 - maxe * 4) // (key_size + vs)
    return cap


def pack_fixed(records, key_size, leaf_val_size):
    """Greedy split of fixed-KV records into leaf chunks."""
    cap = fixed_caps(key_size, leaf_val_size)(False, True)
    chunks, cur = [], []
    for r in records:
        if len(cur) >= cap:
            chunks.append(cur)
            cur = []
        cur.append(r)
    if cur:
        chunks.append(cur)
    return chunks


def build_phys_fixed_tree(records, *, key_size, leaf_val_size, subtype, xid,
                          alloc, write, bt_flags=BT_PHYSICAL | BT_SEQ_INSERT):
    """Physical fixed-KV tree. records sorted by key. Returns (root_paddr, nodes)."""
    cap = fixed_caps(key_size, leaf_val_size)
    leaves = pack_fixed(records, key_size, leaf_val_size)
    total = len(records)
    nodes = 0
    if len(leaves) == 1:
        p = alloc()
        blk_bytes = build_node(leaves[0], level=0, is_root=True, fixed=True,
                               key_size=key_size, leaf_val_size=leaf_val_size,
                               footer=dict(bt_flags=bt_flags, bt_node_size=BS,
                                           bt_key_size=key_size,
                                           bt_val_size=leaf_val_size,
                                           bt_longest_key=key_size,
                                           bt_longest_val=leaf_val_size,
                                           bt_key_count=total, bt_node_count=1),
                               oid=p, xid=xid, o_type=OBJ_PHYS | T_BTREE,
                               o_subtype=subtype)
        write(p, blk_bytes)
        return p, 1
    level_entries = []
    for chunk in leaves:
        p = alloc()
        blk_bytes = build_node(chunk, level=0, is_root=False, fixed=True,
                               key_size=key_size, leaf_val_size=leaf_val_size,
                               oid=p, xid=xid, o_type=OBJ_PHYS | T_BTREE_NODE,
                               o_subtype=subtype)
        write(p, blk_bytes)
        nodes += 1
        level_entries.append((chunk[0][0], struct.pack('<Q', p)))
    lvl = 1
    while True:
        if len(level_entries) <= cap(True, False):
            p = alloc()
            blk_bytes = build_node(level_entries, level=lvl, is_root=True,
                                   fixed=True, key_size=key_size,
                                   leaf_val_size=leaf_val_size,
                                   footer=dict(bt_flags=bt_flags, bt_node_size=BS,
                                               bt_key_size=key_size,
                                               bt_val_size=leaf_val_size,
                                               bt_longest_key=key_size,
                                               bt_longest_val=leaf_val_size,
                                               bt_key_count=total,
                                               bt_node_count=nodes + 1),
                                   oid=p, xid=xid, o_type=OBJ_PHYS | T_BTREE,
                                   o_subtype=subtype)
            write(p, blk_bytes)
            nodes += 1
            return p, nodes
        ncap = cap(False, False)
        chunks, cur = [], []
        for e in level_entries:
            if len(cur) >= ncap:
                chunks.append(cur)
                cur = []
            cur.append(e)
        if cur:
            chunks.append(cur)
        nxt = []
        for chunk in chunks:
            p = alloc()
            blk_bytes = build_node(chunk, level=lvl, is_root=False, fixed=True,
                                   key_size=key_size, leaf_val_size=leaf_val_size,
                                   oid=p, xid=xid, o_type=OBJ_PHYS | T_BTREE_NODE,
                                   o_subtype=subtype)
            write(p, blk_bytes)
            nodes += 1
            nxt.append((chunk[0][0], struct.pack('<Q', p)))
        level_entries = nxt
        lvl += 1


def build_ephemeral_fixed_tree(records, *, key_size, leaf_val_size, subtype, xid,
                               root_oid, root_paddr, oids, leaf_paddrs, write,
                               bt_flags=BT_EPHEMERAL | BT_ALLOW_GHOSTS | BT_SEQ_INSERT):
    """Ephemeral fixed-KV tree (spaceman free queue). Leaves take oids from
    `oids` / paddrs from `leaf_paddrs` (consumed in order). Returns (root_oid,
    nodes, leftover oids, leftover paddrs)."""
    cap = fixed_caps(key_size, leaf_val_size)
    leaves = pack_fixed(records, key_size, leaf_val_size)
    total = len(records)
    oids = list(oids)
    paddrs = list(leaf_paddrs)
    nodes = 0
    if len(leaves) == 1:
        blk_bytes = build_node(leaves[0], level=0, is_root=True, fixed=True,
                               key_size=key_size, leaf_val_size=leaf_val_size,
                               footer=dict(bt_flags=bt_flags, bt_node_size=BS,
                                           bt_key_size=key_size,
                                           bt_val_size=leaf_val_size,
                                           bt_longest_key=key_size,
                                           bt_longest_val=leaf_val_size,
                                           bt_key_count=total, bt_node_count=1),
                               oid=root_oid, xid=xid, o_type=OBJ_EPH | T_BTREE,
                               o_subtype=subtype)
        write(root_paddr, blk_bytes)
        return root_oid, 1, [], paddrs
    entries = []
    for chunk in leaves:
        p = paddrs.pop(0)
        o = oids.pop(0)
        blk_bytes = build_node(chunk, level=0, is_root=False, fixed=True,
                               key_size=key_size, leaf_val_size=leaf_val_size,
                               oid=o, xid=xid, o_type=OBJ_EPH | T_BTREE_NODE,
                               o_subtype=subtype)
        write(p, blk_bytes)
        nodes += 1
        entries.append((chunk[0][0], struct.pack('<Q', o)))
    assert len(entries) <= cap(True, False), 'free queue tree needs >1 internal level'
    blk_bytes = build_node(entries, level=1, is_root=True, fixed=True,
                           key_size=key_size, leaf_val_size=leaf_val_size,
                           footer=dict(bt_flags=bt_flags, bt_node_size=BS,
                                       bt_key_size=key_size,
                                       bt_val_size=leaf_val_size,
                                       bt_longest_key=key_size,
                                       bt_longest_val=leaf_val_size,
                                       bt_key_count=total, bt_node_count=nodes + 1),
                           oid=root_oid, xid=xid, o_type=OBJ_EPH | T_BTREE,
                           o_subtype=subtype)
    write(root_paddr, blk_bytes)
    nodes += 1
    return root_oid, nodes, oids, paddrs


# ---------------------------------------------------------------- allocator


class Allocator:
    """Deterministic lowest-free-block allocator over the spaceman bitmaps."""

    def __init__(self, mv, cib):
        self.mv = mv
        self.cib = cib
        self.bitmaps = {}
        self.per_chunk = {}
        self.count = 0
        self._gen = self._blocks()

    def _blocks(self):
        for i, ci in enumerate(self.cib.ci):
            if not ci['ci_bitmap_addr']:
                continue
            bm = self.mv[ci['ci_bitmap_addr'] * BS:(ci['ci_bitmap_addr'] + 1) * BS]
            n = ci['ci_block_count']
            for bi in range((n + 7) // 8):
                byte = bm[bi]
                if byte == 0xff:
                    continue
                for bit in range(8):
                    idx = bi * 8 + bit
                    if idx >= n:
                        break
                    if not (byte >> bit) & 1:
                        yield i, ci, idx, bi, bit

    def alloc(self):
        i, ci, idx, bi, bit = next(self._gen)
        bm = self.bitmaps.get(i)
        if bm is None:
            a = ci['ci_bitmap_addr'] * BS
            bm = bytearray(self.mv[a:a + BS])
            self.bitmaps[i] = bm
        bm[bi] |= 1 << bit
        self.per_chunk[i] = self.per_chunk.get(i, 0) + 1
        self.count += 1
        return ci['ci_addr'] + idx


# ---------------------------------------------------------------- content hashing


def read_logical(mv, extents, pos, n):
    """Read n bytes at logical offset pos from extents [(la, pbn, len)].
    Holes and reads past the last extent read as zeros."""
    out = bytearray(n)
    end = pos + n
    for la, pbn, ln in extents:
        if la >= end:
            break
        if la + ln <= pos:
            continue
        s = max(la, pos)
        e = min(la + ln, end)
        off = pbn * BS + (s - la)
        out[s - pos:e - pos] = mv[off:off + (e - s)]
    return bytes(out)


class ChunkHasher:
    """Feeds a logical stream into 16 KiB chunks and emits FILE_INFO records."""

    def __init__(self, emit, objid, total):
        self.emit = emit
        self.objid = objid
        self.total = total
        self.buf = bytearray()
        self.lba = 0
        self.fed = 0

    def feed(self, data):
        room = self.total - self.fed
        if room <= 0:
            return
        if len(data) > room:
            data = data[:room]
        self.fed += len(data)
        self.buf += data
        while len(self.buf) >= CHUNK:
            h = hashlib.sha256(self.buf[:CHUNK]).digest()
            self.emit(self.objid, self.lba, 4, h)
            del self.buf[:CHUNK]
            self.lba += CHUNK

    def finish(self):
        rem = self.total - self.lba
        if rem > 0:
            hlen = (rem + BS - 1) // BS
            keep = min(len(self.buf), rem)
            chunk = bytes(self.buf[:keep]) + b'\0' * (hlen * BS - keep)
            self.emit(self.objid, self.lba, hlen, hashlib.sha256(chunk).digest())


class FIBuffer:
    """Flat key/value arrays for the FILE_INFO records (sorted by dsid, lba)."""

    def __init__(self):
        self.k = bytearray()
        self.v = bytearray()
        self.n = 0

    def emit(self, objid, lba, hlen, digest):
        self.k += struct.pack('<QQ', (JT_FILE_INFO << 60) | objid, (1 << 56) | lba)
        self.v += struct.pack('<HB', hlen, 32) + digest
        self.n += 1


def t4_chunks(blob):
    """Yield decompressed chunks of a decmpfs type-4 ResourceFork blob."""
    cnt = struct.unpack_from('<I', blob, 0x104)[0]
    for i in range(cnt):
        off, sz = struct.unpack_from('<II', blob, 0x108 + i * 8)
        slot = blob[0x104 + off:0x104 + off + sz]
        if slot[:1] == b'\xff':
            yield slot[1:]
        else:
            yield zlib.decompress(slot)


def hash_dstream(mv, extents, kind, size, blob_size, emit, objid):
    """Emit FILE_INFO records for one dstream.

    Kernel rule (APFS kext 24B119): apfs_verify_uncompressed_data 0xa6d8000 and
    apfs_validate_file_data 0xa6d7054 hash decompressed content at logical byte
    offsets, chunk = hashed_len * block_size (4 blocks = 16 KiB), final chunk
    rounded up to a block and zero padded; the FILE_INFO key is
    (13<<60)|dstream_objid, (1<<56)|byte_offset. A missing record or a mismatch
    fails the read (returns 94 / 0x5e).
    """
    ch = ChunkHasher(emit, objid, size)
    if kind == 'plain':
        pos = 0
        while pos < size:
            n = min(CHUNK, size - pos)
            ch.feed(read_logical(mv, extents, pos, n))
            pos += n
    elif kind == 't9s':
        pos = 0
        while pos < size:
            n = min(CHUNK, size - pos)
            ch.feed(read_logical(mv, extents, 17 + pos, n))
            pos += n
    elif kind == 't4':
        blob = read_logical(mv, extents, 0, blob_size)
        for piece in t4_chunks(blob):
            ch.feed(piece)
    else:
        raise AssertionError(kind)
    ch.finish()


# ---------------------------------------------------------------- analysis


def parse_xfields(v, off):
    """j_inode_val_t xfields at `off`: dict type -> bytes."""
    if off + 4 > len(v):
        return {}
    num, _used = struct.unpack_from('<HH', v, off)
    pos = off + 4
    hdrs = []
    for _ in range(num):
        t, _fl, sz = struct.unpack_from('<BBH', v, pos)
        pos += 4
        hdrs.append((t, sz))
    out = {}
    for t, sz in hdrs:
        out[t] = bytes(v[pos:pos + sz])
        pos += (sz + 7) & ~7
    return out


def analyse(mv, leaf_paddrs):
    """Pass 1 over the input fs tree: extents, dstreams, decmpfs classes."""
    extents = {}
    inode_dsize = {}
    dstream_ids = set()
    rf = {}
    dec9 = {}
    counts = {}
    cur_usz = 0
    for p in leaf_paddrs:
        _flags, _level, _nk, ents = parse_node(mv, p)
        for k, v in ents:
            ot = struct.unpack_from('<Q', k, 0)[0]
            typ = ot >> 60
            oid = ot & MAX_KEY
            counts[typ] = counts.get(typ, 0) + 1
            if typ == JT_FILE_EXTENT:
                la = struct.unpack_from('<Q', k, 8)[0]
                lf, pbn, _cid = struct.unpack_from('<QQQ', v, 0)
                extents.setdefault(oid, []).append((la, pbn, lf & 0xffffffffffff))
            elif typ == JT_INODE:
                cur_usz = struct.unpack_from('<Q', v, 0x54)[0]
                xf = parse_xfields(v, 0x5c)
                if 8 in xf:
                    inode_dsize[oid] = struct.unpack_from('<Q', xf[8], 0)[0]
            elif typ == JT_XATTR:
                nl = struct.unpack_from('<H', k, 8)[0]
                name = bytes(k[10:10 + nl]).rstrip(b'\0')
                xflags, xlen = struct.unpack_from('<HH', v, 0)
                xd = v[4:4 + xlen]
                if name == b'com.apple.ResourceFork' and (xflags & 1):
                    rf[struct.unpack_from('<Q', xd, 0)[0]] = (
                        struct.unpack_from('<Q', xd, 8)[0], cur_usz)
                elif name == b'com.apple.decmpfs' and (xflags & 1) and not (xflags & 2):
                    dec9[struct.unpack_from('<Q', xd, 0)[0]] = struct.unpack_from('<Q', xd, 8)[0]
            elif typ == 6:
                # j_dstream_id_val_t: the key's objid is the dstream id, the value
                # is a refcount.  Inode dstreams share the inode's object id.
                dstream_ids.add(oid)
    plain = dict(inode_dsize)
    if dstream_ids != set(plain):
        fail('DSTREAM_ID records (%d) != inodes with a dstream xfield (%d)'
             % (len(dstream_ids), len(plain)))
    t9s = {}
    for dsid in dec9:
        hdr = read_logical(mv, extents[dsid], 0, 17)
        assert hdr[:4] == b'fpmc', ('bad decmpfs magic', hex(dsid), hdr[:4])
        t9s[dsid] = struct.unpack_from('<Q', hdr, 8)[0]
    t4 = {dsid: usz for dsid, (_blob, usz) in rf.items()}
    blob = {dsid: b for dsid, (b, _usz) in rf.items()}
    for dsid in extents:
        extents[dsid].sort()
    found: dict[str, Any] = dict(extents=extents, plain=plain, t9s=t9s, t4=t4, blob=blob,
                                 counts=counts, records=sum(counts.values()))
    return found


def iter_kept_records(mv, leaf_paddrs):
    for p in leaf_paddrs:
        _flags, _level, _nk, ents = parse_node(mv, p)
        for k, v in ents:
            if (struct.unpack_from('<Q', k, 0)[0] >> 60) != JT_FILE_EXTENT:
                yield k, v


def iter_fi_records(fibuf):
    km = memoryview(fibuf.k)
    vm_ = memoryview(fibuf.v)
    for i in range(fibuf.n):
        yield bytes(km[i * 16:i * 16 + 16]), bytes(vm_[i * 35:i * 35 + 35])


def merged(a, b):
    def sk(k):
        q = struct.unpack_from('<Q', k, 0)[0]
        return (q & MAX_KEY, q >> 60)
    a = iter(a)
    b = iter(b)
    ka = next(a, None)
    kb = next(b, None)
    while ka is not None or kb is not None:
        if kb is None or (ka is not None and sk(ka[0]) <= sk(kb[0])):
            yield ka
            ka = next(a, None)
        else:
            yield kb
            kb = next(b, None)


# ---------------------------------------------------------------- hashed fs tree


def build_fs_tree(records, root_oid, alloc, write, xid):
    """Build the hashed fs tree. Returns (stats, nodes[(oid, paddr)], next_oid)."""
    st: dict[str, Any] = dict(leaves=0, internal=0, records=0, longest_key=0, longest_val=0,
              nodes=[], root_hash=None, root_paddr=None)
    next_oid = root_oid + 1
    level_entries = []
    cur = []
    cur_bytes = 0
    first = True

    def emit_leaf():
        nonlocal cur, cur_bytes, first, next_oid
        oid = next_oid
        next_oid += 1
        p = alloc()
        block = build_node(cur, level=0, is_root=False, fixed=False, key_size=0,
                           leaf_val_size=0, hashed=True, noheader=True)
        write(p, block)
        st['leaves'] += 1
        st['nodes'].append((oid, p))
        level_entries.append((cur[0][0], oid, hashlib.sha256(block).digest(), p))
        cur = []
        cur_bytes = 0
        first = False

    for k, v in records:
        n = len(cur) + 1
        ts = ((n + 7) // 8) * 64
        used = 0x38 + ts + cur_bytes + len(k) + len(v)
        cap = 4056 if first else BS
        if cur and used > cap:
            emit_leaf()
            used = 0x38 + 64 + len(k) + len(v)
        cur.append((k, v))
        cur_bytes += len(k) + len(v)
        st['records'] += 1
        if len(k) > st['longest_key']:
            st['longest_key'] = len(k)
        if len(v) > st['longest_val']:
            st['longest_val'] = len(v)
    if cur:
        emit_leaf()

    lvl = 1
    while True:
        n = len(level_entries)
        used = 0x38 + ((n + 7) // 8) * 64 + sum(len(e[0]) + 40 for e in level_entries)
        if used <= 4056:
            p = alloc()
            ents = [(e[0], struct.pack('<Q', e[1] - root_oid) + e[2]) for e in level_entries]
            block = build_node(ents, level=lvl, is_root=True, fixed=False, key_size=0,
                               leaf_val_size=0, hashed=True, noheader=True,
                               footer=dict(bt_flags=450, bt_node_size=BS, bt_key_size=0,
                                           bt_val_size=0, bt_longest_key=st['longest_key'],
                                           bt_longest_val=st['longest_val'],
                                           bt_key_count=st['records'],
                                           bt_node_count=st['leaves'] + st['internal'] + 1))
            write(p, block)
            st['internal'] += 1
            st['nodes'].append((root_oid, p))
            st['root_hash'] = hashlib.sha256(block).digest()
            st['root_paddr'] = p
            st['levels'] = lvl
            return st, next_oid
        chunks = []
        cur = []
        cur_bytes = 0
        for e in level_entries:
            n = len(cur) + 1
            ts = ((n + 7) // 8) * 64
            used = 0x38 + ts + cur_bytes + len(e[0]) + 40
            if cur and used > 3984:
                chunks.append(cur)
                cur = []
                cur_bytes = 0
                used = 0x38 + 64 + len(e[0]) + 40
            cur.append(e)
            cur_bytes += len(e[0]) + 40
        if cur:
            chunks.append(cur)
        nxt = []
        for chunk in chunks:
            oid = next_oid
            next_oid += 1
            p = alloc()
            ents = [(e[0], struct.pack('<Q', e[1] - root_oid) + e[2]) for e in chunk]
            block = build_node(ents, level=lvl, is_root=False, fixed=False, key_size=0,
                               leaf_val_size=0, hashed=True, noheader=True)
            write(p, block)
            st['internal'] += 1
            st['nodes'].append((oid, p))
            nxt.append((chunk[0][0], oid, hashlib.sha256(block).digest(), p))
        level_entries = nxt
        lvl += 1


# ---------------------------------------------------------------- omap / tree readers


def read_omap(mv, omap_oid):
    """Read an omap object + its physical fixed-KV tree.
    Returns (omap dict, {oid: [(xid, flags, size, paddr), ...]})."""
    om = parse_omap(blk(mv, omap_oid))
    entries = {}
    for p in walk_tree_phys(mv, om['om_tree_oid'], key_size=16, leaf_val_size=16):
        _f, _l, _n, ents = parse_node(mv, p, key_size=16, leaf_val_size=16)
        for k, v in ents:
            oid, xid = struct.unpack_from('<QQ', k, 0)
            flags, size, pa = struct.unpack_from('<IIQ', v, 0)
            entries.setdefault(oid, []).append((xid, flags, size, pa))
    for lst in entries.values():
        lst.sort()
    return om, entries


def pick(entries, oid, xid):
    """Latest omap entry for oid with entry xid <= xid."""
    best = None
    for e in entries.get(oid, ()):
        if e[0] <= xid:
            best = e
    if best is None:
        raise KeyError('omap has no entry for oid %#x <= xid %#x' % (oid, xid))
    return best


def walk_fs_leaves(mv, root_pa, ventries, xid):
    """In-order leaf and all-node (oid, paddr) lists of a virtual-KV btree."""
    leaves, all_nodes = [], []

    def rec(oid, pa):
        all_nodes.append((oid, pa))
        b = blk(mv, pa)
        flags, level, nkeys = struct.unpack_from('<HHI', b, 0x20)
        if level == 0:
            leaves.append((oid, pa))
            return
        ts_off, ts_len = struct.unpack_from('<HH', b, 0x28)
        toc = 0x38 + ts_off
        valend = BS - (40 if flags & 1 else 0)
        for i in range(nkeys):
            _koff, _klen, voff, vlen = struct.unpack_from('<HHHH', b, toc + i * 8)
            v = b[valend - voff:valend - voff + vlen]
            child = struct.unpack_from('<Q', v, 0)[0]
            rec(child, pick(ventries, child, xid)[3])

    rec(0, root_pa)
    return leaves, all_nodes


def read_cpm(mv, nx):
    pa = nx['nx_xp_desc_base'] + nx['nx_xp_desc_index']
    cpm = parse_cpm(blk(mv, pa))
    return cpm, {m['cpm_oid']: m['cpm_paddr'] for m in cpm['cpm_map']}


def ranges(blocks):
    """Sorted block list -> list of (start, length) contiguous runs."""
    out = []
    for b in sorted(blocks):
        if out and out[-1][0] + out[-1][1] == b:
            out[-1][1] += 1
        else:
            out.append([b, 1])
    return [(a, n) for a, n in out]


def locate_cib(mv, sp, block_count):
    """CIB paddr: sm_dev[0].sm_addr_offset points at the chunk-info address in
    real images; fall back to a scan for the spaceman CIB object if it is zero."""
    off = sp.dev[0]['sm_addr_offset']
    if 0 < off <= BS - 8:
        pa = struct.unpack_from('<Q', sp.raw, off)[0]
        if 0 < pa < block_count and \
                struct.unpack_from('<I', mv, pa * BS + 24)[0] == (OBJ_PHYS | 7):
            b = blk(mv, pa)
            if cksum_ok(b):
                return pa
    for pa in range(1, block_count):
        if struct.unpack_from('<I', mv, pa * BS + 24)[0] == (OBJ_PHYS | 7) and \
                cksum_ok(blk(mv, pa)):
            return pa
    fail('cannot locate the spaceman chunk-info block')


class Writer:
    def __init__(self, fh):
        self.fh = fh
        self.n = 0

    def __call__(self, paddr, data):
        self.fh.seek(paddr * BS)
        self.fh.write(data)
        self.n += 1


def fail(msg) -> NoReturn:
    print('apfs_seal: ' + msg, file=sys.stderr)
    sys.exit(1)


def open_image(path):
    try:
        return open(path, 'rb')
    except OSError as exc:
        fail('cannot open image: %s' % exc)


def seal(args):
    t0 = time.time()
    out_f = None
    out_created = False
    ok = False
    in_f = open_image(args.input)
    try:
        st = os.fstat(in_f.fileno())
        mv = mmap.mmap(in_f.fileno(), 0, access=mmap.ACCESS_READ)
        nx = parse_nx(blk(mv, 0))
        if nx['nx_block_size'] != BS:
            fail('unsupported block size %d' % nx['nx_block_size'])
        if nx['nx_block_count'] * BS != st.st_size:
            fail('image size %d != nx_block_count (%d) * 4096'
                 % (st.st_size, nx['nx_block_count']))
        XID = nx['nx_next_xid']
        if nx['xid'] != XID - 1 or XID < 2:
            fail('inconsistent superblock xids: nx_xid %#x nx_next_xid %#x'
                 % (nx['xid'], XID))
        com_omap, com_entries = read_omap(mv, nx['nx_omap_oid'])
        vol_oid = nx['fs_oids'][0]
        vol_pa = pick(com_entries, vol_oid, XID - 1)[3]
        vsb = parse_volsb(blk(mv, vol_pa))
        if vsb['apfs_incompatible_features'] != 0x8:
            fail('volume incompat %#x: expected 0x8 (unsealed, case-insensitive)'
                 % vsb['apfs_incompatible_features'])
        if vsb['apfs_integrity_meta_oid'] or vsb['apfs_fext_tree_oid']:
            fail('volume is already sealed (integrity_meta_oid %#x fext_tree_oid %#x)'
                 % (vsb['apfs_integrity_meta_oid'], vsb['apfs_fext_tree_oid']))
        if vsb['apfs_num_snapshots'] or vsb['apfs_root_to_xid']:
            fail('volume already has snapshots')

        vomap, ventries = read_omap(mv, vsb['apfs_omap_oid'])
        fs_root_pa = pick(ventries, vsb['apfs_root_tree_oid'], XID - 1)[3]
        fs_leaves, fs_all_nodes = walk_fs_leaves(mv, fs_root_pa, ventries, XID - 1)
        leaf_paddrs = [pa for _, pa in fs_leaves]

        cpm, eph = read_cpm(mv, nx)
        if cpm['xid'] != nx['xid']:
            fail('checkpoint map xid %#x != nx xid %#x' % (cpm['xid'], nx['xid']))
        sp_pa = eph[nx['nx_spaceman_oid']]
        sp = Spaceman(blk(mv, sp_pa))
        cib_pa = locate_cib(mv, sp, nx['nx_block_count'])
        cib = CIB(blk(mv, cib_pa))
        if sum(c['ci_free_count'] for c in cib.ci) != sp.dev[0]['sm_free_count']:
            fail('spaceman free_count %d != sum of CIB free counts'
                 % sp.dev[0]['sm_free_count'])
        for c in cib.ci:
            if c['ci_bitmap_addr']:
                bm = blk(mv, c['ci_bitmap_addr'])
                v = int.from_bytes(bm, 'little') & ((1 << c['ci_block_count']) - 1)
                if c['ci_block_count'] - v.bit_count() != c['ci_free_count']:
                    fail('chunk %#x bitmap disagrees with ci_free_count' % c['ci_addr'])
            elif c['ci_free_count'] != c['ci_block_count']:
                fail('chunk %#x has no bitmap but is not fully free' % c['ci_addr'])

        an = analyse(mv, leaf_paddrs)
        ds_all = set(an['extents'])
        ds_known = set(an['plain']) | set(an['t4']) | set(an['t9s'])
        if ds_all != ds_known:
            fail('dstream classification mismatch: %d extents, %d classified'
                 % (len(ds_all), len(ds_known)))
        fi_total = 0
        for dsid in ds_all:
            size = an['plain'].get(dsid, an['t4'].get(dsid, an['t9s'].get(dsid)))
            fi_total += (size + CHUNK - 1) // CHUNK
        print('input: %d fs records, %d fext, %d dstreams, %d FILE_INFO records'
              % (an['records'], an['counts'].get(JT_FILE_EXTENT, 0), len(ds_all),
                 fi_total), file=sys.stderr)

        fib = FIBuffer()
        for n, dsid in enumerate(sorted(ds_all)):
            ex = an['extents'][dsid]
            if dsid in an['plain']:
                hash_dstream(mv, ex, 'plain', an['plain'][dsid], 0, fib.emit, dsid)
            elif dsid in an['t4']:
                hash_dstream(mv, ex, 't4', an['t4'][dsid], an['blob'][dsid],
                             fib.emit, dsid)
            else:
                hash_dstream(mv, ex, 't9s', an['t9s'][dsid], 0, fib.emit, dsid)
            if (n + 1) % 10000 == 0:
                print('  hashed %d/%d dstreams (%d records, %.0fs)'
                      % (n + 1, len(ds_all), fib.n, time.time() - t0), file=sys.stderr)
        if fib.n != fi_total:
            fail('FILE_INFO count %d != expected %d' % (fib.n, fi_total))

        # ---------------------------------------------------------- build plan
        if not args.dry_run:
            out_f = open(args.out, 'xb')
            out_created = True
            CH = 32 * 1024 * 1024
            pos = 0
            while pos < st.st_size:
                out_f.write(mv[pos:pos + CH])
                pos += CH
        w = Writer(out_f) if out_f else (lambda p, d: None)
        alloc = Allocator(mv, cib)
        plan = []
        root_oid = nx['nx_next_oid']       # virtual oids live in the container space
        now = vsb['apfs_last_mod_time']    # not the clock: one input always gives one image
        snap_name = b'com.apple.os.update-%x\0' % XID
        snk, snv = build_snap_name(dict(obj_id_and_type=(JT_SNAP_NAME << 60) | MAX_KEY,
                                        name_len=len(snap_name), name=snap_name,
                                        snap_xid=XID))

        # 1. hashed fs tree
        c0 = alloc.count
        stream = merged(iter_kept_records(mv, leaf_paddrs), iter_fi_records(fib))
        st_fs, next_oid = build_fs_tree(stream, root_oid, alloc.alloc, w, XID)
        plan.append(('fs tree nodes', alloc.count - c0, st_fs['nodes'][0][1],
                     'root oid %#x paddr %#x' % (root_oid, st_fs['root_paddr'])))

        # 2. fext tree (physical, fixed-KV)
        fext_recs = []
        for dsid in sorted(an['extents']):
            for la, pbn, ln in an['extents'][dsid]:
                fext_recs.append((struct.pack('<QQ', dsid, la),
                                  struct.pack('<QQ', ln, pbn)))
        c0 = alloc.count
        fext_root, fext_nodes = build_phys_fixed_tree(
            fext_recs, key_size=16, leaf_val_size=16, subtype=SUB_FEXT, xid=XID,
            alloc=alloc.alloc, write=w)
        # the snapshot gets its own copy of the fext tree (separate blocks)
        snap_fext_root, snap_fext_nodes = build_phys_fixed_tree(
            fext_recs, key_size=16, leaf_val_size=16, subtype=SUB_FEXT, xid=XID,
            alloc=alloc.alloc, write=w)
        plan.append(('fext tree nodes', alloc.count - c0, fext_root,
                     '%d records (live + snapshot copies)' % len(fext_recs)))

        # 3. live empty extentref tree / integrity meta / snap_meta_ext / snapshot sb
        extref_pa = alloc.alloc()
        extref_blk = build_node(
            [], level=0, is_root=True, fixed=False, key_size=0, leaf_val_size=0,
            footer=dict(bt_flags=0x52, bt_node_size=BS, bt_key_size=0, bt_val_size=0,
                        bt_longest_key=8, bt_longest_val=20,
                        bt_key_count=0, bt_node_count=1),
            oid=extref_pa, xid=XID, o_type=OBJ_PHYS | T_BTREE, o_subtype=0x0f)
        im_oid = next_oid
        sme_oid = next_oid + 1
        next_oid += 2
        im_pa = alloc.alloc()
        sme_pa = alloc.alloc()
        sblock_pa = alloc.alloc()
        smk, smv = build_snap_meta(dict(
            obj_id_and_type=(1 << 60) | XID,
            extentref_tree_oid=vsb['apfs_extentref_tree_oid'],
            sblock_oid=sblock_pa, create_time=now, change_time=now,
            inum=vsb['apfs_next_obj_id'],
            extentref_tree_type=vsb['apfs_extentref_tree_type'], flags=0,
            name_len=len(snap_name), name=snap_name))
        snap_recs = sorted([(smk, smv), (snk, snv)],
                           key=lambda kv: struct.unpack_from('<Q', kv[0], 0)[0])
        snapmeta_pa = alloc.alloc()
        snapmeta_blk = build_node(
            snap_recs, level=0, is_root=True, fixed=False, key_size=0, leaf_val_size=0,
            footer=dict(bt_flags=0x52, bt_node_size=BS, bt_key_size=0, bt_val_size=0,
                        bt_longest_key=max(len(k) for k, _ in snap_recs),
                        bt_longest_val=max(len(v) for _, v in snap_recs),
                        bt_key_count=len(snap_recs), bt_node_count=1),
            oid=snapmeta_pa, xid=XID, o_type=OBJ_PHYS | T_BTREE, o_subtype=SUB_SNAP_META)

        # 4. volume omap (tree + omap snapshot tree + omap object)
        omap_recs = [(struct.pack('<QQ', oid, XID), struct.pack('<IIQ', 8, BS, pa))
                     for oid, pa in st_fs['nodes']]
        omap_recs.append((struct.pack('<QQ', im_oid, XID), struct.pack('<IIQ', 0, BS, im_pa)))
        omap_recs.append((struct.pack('<QQ', sme_oid, XID), struct.pack('<IIQ', 0, BS, sme_pa)))
        omap_recs.sort(key=lambda kv: struct.unpack_from('<QQ', kv[0], 0))
        c0 = alloc.count
        vomap_root, vomap_nodes = build_phys_fixed_tree(
            omap_recs, key_size=16, leaf_val_size=16, subtype=SUB_OMAP, xid=XID,
            alloc=alloc.alloc, write=w)
        osnap_pa = alloc.alloc()
        osnap_blk = build_node(
            [(struct.pack('<Q', XID), struct.pack('<IIQ', 0, 0, 0))], level=0,
            is_root=True, fixed=True, key_size=8, leaf_val_size=16,
            footer=dict(bt_flags=18, bt_node_size=BS, bt_key_size=8, bt_val_size=16,
                        bt_longest_key=8, bt_longest_val=16, bt_key_count=1,
                        bt_node_count=1),
            oid=osnap_pa, xid=XID, o_type=OBJ_PHYS | T_BTREE, o_subtype=SUB_OMAP_SNAP)
        vomap_pa = alloc.alloc()
        v_omap = dict(vomap)
        v_omap.update(oid=vomap_pa, xid=XID, o_type=OBJ_PHYS | T_OMAP, o_subtype=0,
                      om_flags=0, om_snap_count=1, om_tree_type=OBJ_PHYS | T_BTREE,
                      om_snapshot_tree_type=OBJ_PHYS | T_BTREE, om_tree_oid=vomap_root,
                      om_snapshot_tree_oid=osnap_pa, om_most_recent_snap=XID,
                      om_pending_revert_min=0, om_pending_revert_max=0)
        vomap_blk = build_omap(v_omap)
        plan.append(('volume omap nodes', alloc.count - c0, vomap_root,
                     '%d entries' % len(omap_recs)))

        # 5. live volume superblock block
        live_pa = alloc.alloc()
        # every block so far belongs to the volume; the live and snapshot
        # superblocks are FS-type objects and do not count in fs_alloc_count
        new_vol = alloc.count - 2

        freed_vol = sorted({pa for _, pa in fs_all_nodes}
                           | set(walk_tree_phys_nodes(mv, vomap['om_tree_oid'], 16, 16))
                           | {vsb['apfs_omap_oid']}
                           | set(walk_tree_phys_nodes(mv, vsb['apfs_snap_meta_tree_oid'])))
        freed_cont = sorted({nx['nx_omap_oid'], vol_pa}
                            | set(walk_tree_phys_nodes(mv, com_omap['om_tree_oid'], 16, 16)))
        freed_all = sorted(set(freed_vol) | set(freed_cont))
        freed_runs = ranges(freed_all)

        im_blk = build_im(dict(cksum=0, oid=im_oid, xid=XID, o_type=T_IM, o_subtype=0,
                               im_version=2, im_flags=0, im_hash_type=1,
                               im_root_hash_offset=0x80, im_broken_xid=0,
                               im_reserved=b'\0' * 72), st_fs['root_hash'])
        sme_blk = bytearray(BS)
        struct.pack_into('<QQQII', sme_blk, 0, 0, sme_oid, XID, T_SME, 0)
        struct.pack_into('<IIQ', sme_blk, 0x20, 1, 0, XID)
        sme_blk[0x30:0x40] = hashlib.sha256(
            b'marble-snap-meta-ext' + vsb['apfs_vol_uuid'] + struct.pack('<Q', XID)).digest()[:16]
        struct.pack_into('<Q', sme_blk, 0x40, 0)
        set_cksum(sme_blk)

        old_mod = [vsb['apfs_modified_by'][i * 48:(i + 1) * 48] for i in range(8)]
        new_mod = [b'apfs'.ljust(32, b'\0') + struct.pack('<QQ', now, XID)] + old_mod[:7]
        live = dict(vsb)
        live.update(
            oid=vol_oid, xid=XID, o_type=0xd, o_subtype=0,
            apfs_incompatible_features=0x28,
            apfs_omap_oid=vomap_pa,
            apfs_root_tree_oid=root_oid,
            apfs_snap_meta_tree_oid=snapmeta_pa,
            apfs_next_obj_id=vsb['apfs_next_obj_id'] + 1,
            apfs_num_snapshots=1,
            apfs_fs_alloc_count=vsb['apfs_fs_alloc_count'] - len(freed_vol) + new_vol,
            apfs_total_blocks_alloced=vsb['apfs_total_blocks_alloced'] + new_vol,
            apfs_total_blocks_freed=vsb['apfs_total_blocks_freed'] + len(freed_vol),
            apfs_last_mod_time=now,
            apfs_modified_by=b''.join(new_mod),
            apfs_root_to_xid=0,
            apfs_extentref_tree_oid=extref_pa,
            apfs_snap_meta_ext_oid=sme_oid,
            apfs_integrity_meta_oid=im_oid,
            apfs_fext_tree_oid=fext_root,
            apfs_fext_tree_type=OBJ_PHYS | T_BTREE,
            undoc_420_xid=XID,
            undoc_460_xid=XID,
        )
        live_blk = build_volsb(live)
        snap = dict(live)
        snap.update(oid=sblock_pa, xid=XID, o_type=OBJ_PHYS | 0xd, apfs_root_to_xid=0,
                    apfs_num_snapshots=1, apfs_omap_oid=0, apfs_extentref_tree_oid=0,
                    apfs_snap_meta_tree_oid=0, apfs_fext_tree_oid=snap_fext_root)
        snap_blk = build_volsb(snap)

        # 6. container omap
        crecs = [(struct.pack('<QQ', vol_oid, XID), struct.pack('<IIQ', 0, BS, live_pa))]
        c0 = alloc.count
        com_root, com_nodes = build_phys_fixed_tree(
            crecs, key_size=16, leaf_val_size=16, subtype=SUB_OMAP, xid=XID,
            alloc=alloc.alloc, write=w)
        com_pa = alloc.alloc()
        c_omap = dict(com_omap)
        c_omap.update(oid=com_pa, xid=XID, o_type=OBJ_PHYS | T_OMAP, o_subtype=0,
                      om_tree_oid=com_root)
        com_blk = build_omap(c_omap)
        plan.append(('container omap', alloc.count - c0, com_root,
                     'tree root %#x' % com_root))

        # 7. checkpoint ring: ephemeral objects
        fq_old_pa = eph[sp.fq[1]['sfq_tree_oid']]
        _fl, fq_lvl, _fn, fq_old = parse_node(mv, fq_old_pa, 16, 8)
        assert fq_lvl == 0
        fq_recs = list(fq_old) + [(struct.pack('<QQ', XID, p),
                                   None if n == 1 else struct.pack('<Q', n))
                                  for p, n in freed_runs]
        for i in range(1, len(fq_recs)):
            assert struct.unpack_from('<QQ', fq_recs[i][0], 0) > \
                struct.unpack_from('<QQ', fq_recs[i - 1][0], 0), 'fq records unsorted'
        fq_cap = fixed_caps(16, 8)(False, True)
        n_fq_leaves = (len(fq_recs) + fq_cap - 1) // fq_cap
        n_new_oids = n_fq_leaves if n_fq_leaves > 1 else 0
        n_ring = 5 + n_new_oids
        desc_blocks = nx['nx_xp_desc_blocks']
        data_blocks = nx['nx_xp_data_blocks']
        desc_base = nx['nx_xp_desc_base']
        data_base = nx['nx_xp_data_base']
        new_desc_index = nx['nx_xp_desc_next'] % desc_blocks
        ndi = nx['nx_xp_data_next'] % data_blocks
        if ndi + n_ring > data_blocks:
            fail('checkpoint data ring would wrap')
        ring = [data_base + ndi + i for i in range(n_ring)]
        leaf_oids = list(range(next_oid, next_oid + n_new_oids))
        fq_root_oid, fq_nodes, _lo, _lp = build_ephemeral_fixed_tree(
            fq_recs, key_size=16, leaf_val_size=8, subtype=SUB_FQ, xid=XID,
            root_oid=sp.fq[1]['sfq_tree_oid'], root_paddr=ring[3],
            oids=leaf_oids, leaf_paddrs=ring[5:], write=w)

        reap_list_oid = None
        for m in cpm['cpm_map']:
            if (m['cpm_type'] & 0xffff) == 0x12:
                reap_list_oid = m['cpm_oid']
        assert reap_list_oid is not None
        old_maps = {m['cpm_oid']: m for m in cpm['cpm_map']}
        eph_new = [(nx['nx_reaper_oid'], ring[0]),
                   (reap_list_oid, ring[1]),
                   (nx['nx_spaceman_oid'], ring[2]),
                   (sp.fq[1]['sfq_tree_oid'], ring[3]),
                   (sp.fq[0]['sfq_tree_oid'], ring[4])] + \
                  [(o, ring[5 + i]) for i, o in enumerate(leaf_oids)]
        cpm_maps = []
        for oid, pa in eph_new:
            default_type = OBJ_EPH | (T_BTREE_NODE if pa in ring[5:] else T_BTREE)
            m = dict(old_maps.get(oid, dict(cpm_type=default_type, cpm_subtype=SUB_FQ,
                                            cpm_size=BS, cpm_pad=0, cpm_fs_oid=0)))
            m['cpm_oid'] = oid
            m['cpm_paddr'] = pa
            cpm_maps.append(m)
        cpm_pa = desc_base + new_desc_index
        nxsb_pa = desc_base + new_desc_index + 1
        new_cpm = dict(cpm)
        new_cpm.update(oid=cpm_pa, xid=XID, o_type=0x4000000c, o_subtype=0,
                       cpm_flags=1,   # APFS_CHECKPOINT_MAP_LAST: single map block
                       cpm_count=len(cpm_maps), cpm_map=cpm_maps)
        cpm_blk = build_cpm(new_cpm)

        sp2 = Spaceman(blk(mv, sp_pa))
        sp2.h['xid'] = XID
        sp2.dev[0]['sm_free_count'] -= alloc.count
        sp2.fq[1]['sfq_count'] += len(freed_all)
        sp_blk = sp2.build()
        cib2 = CIB(blk(mv, cib_pa))
        cib2.h['xid'] = XID
        for i, n in alloc.per_chunk.items():
            cib2.ci[i]['ci_free_count'] -= n
            cib2.ci[i]['ci_xid'] = XID
        cib_blk = cib2.build()

        def bump(raw):
            b = bytearray(raw)
            struct.pack_into('<Q', b, 16, XID)
            set_cksum(b)
            return bytes(b)

        reaper_blk = bump(blk(mv, eph[nx['nx_reaper_oid']]))
        reaplist_blk = bump(blk(mv, eph[reap_list_oid]))
        fqip_blk = bump(blk(mv, eph[sp.fq[0]['sfq_tree_oid']]))

        old_desc_nx = parse_nx(blk(mv, desc_base + nx['nx_xp_desc_index'] + 1))

        def counters_plus1(raw):
            b = bytearray(raw)
            struct.pack_into('<Q', b, 0, struct.unpack_from('<Q', b, 0)[0] + 1)
            return bytes(b)

        nxn = dict(nx)
        nxn.update(xid=XID, nx_next_xid=XID + 1,
                   nx_next_oid=next_oid + n_new_oids,
                   nx_xp_desc_next=(new_desc_index + 2) % desc_blocks,
                   nx_xp_desc_index=new_desc_index, nx_xp_desc_len=2,
                   nx_xp_data_next=(ndi + n_ring) % data_blocks,
                   nx_xp_data_index=ndi, nx_xp_data_len=n_ring,
                   nx_omap_oid=com_pa,
                   nx_counters=counters_plus1(old_desc_nx['nx_counters']))
        nxsb_blk = build_nx(nxn)
        b0 = dict(nxn)
        b0['nx_counters'] = counters_plus1(nx['nx_counters'])
        b0_blk = build_nx(b0)

        # ---------------------------------------------------------- writes
        for pa, data in ((0, b0_blk), (cpm_pa, cpm_blk), (nxsb_pa, nxsb_blk),
                         (ring[0], reaper_blk), (ring[1], reaplist_blk),
                         (ring[2], sp_blk), (ring[4], fqip_blk),
                         (im_pa, im_blk), (sme_pa, bytes(sme_blk)),
                         (extref_pa, extref_blk),
                         (snapmeta_pa, snapmeta_blk), (vomap_pa, vomap_blk),
                         (osnap_pa, osnap_blk), (sblock_pa, snap_blk),
                         (live_pa, live_blk), (com_pa, com_blk), (cib_pa, cib_blk)):
            w(pa, data)
        for i, bm in alloc.bitmaps.items():
            w(cib.ci[i]['ci_bitmap_addr'], bytes(bm))
        if out_f:
            out_f.flush()
            os.fsync(out_f.fileno())
            out_f.close()

        summary = dict(
            input=args.input, output=args.out,
            blocks_total=nx['nx_block_count'], blocks_allocated=alloc.count,
            fs_records_in=an['records'],
            fs_records_out=st_fs['records'],
            file_info_records=fib.n,
            fs_nodes=st_fs['leaves'] + st_fs['internal'],
            fext_nodes=fext_nodes, omap_nodes=vomap_nodes,
            root_hash=st_fs['root_hash'].hex(),
            volume_uuid=str(uuid.UUID(bytes=bytes(vsb['apfs_vol_uuid']))).upper(),
            snapshot_name=snap_name.rstrip(b'\0').decode(),
            root_hash_blob_hex=(struct.pack('<4I', 2, 0, 1, 32)
                                + st_fs['root_hash']).ljust(208, b'\0').hex(),
            elapsed_s=round(time.time() - t0, 1))
        if args.dry_run:
            print('dry run: nothing written')
            print('  fs tree: %d records -> %d nodes (leaves %d, internal %d, levels %d)'
                  % (st_fs['records'], len(st_fs['nodes']), st_fs['leaves'],
                     st_fs['internal'], st_fs['levels']))
            print('  FILE_INFO records: %d' % fib.n)
            print('  fext tree: %d records, %d nodes live + %d nodes snapshot, roots %#x/%#x'
                  % (len(fext_recs), fext_nodes, snap_fext_nodes, fext_root,
                     snap_fext_root))
            print('  volume omap: %d entries, %d nodes; container omap %d nodes'
                  % (len(omap_recs), vomap_nodes, com_nodes))
            print('  oids: fs nodes %#x..%#x, im %#x, sme %#x, fq leaves %s, '
                  'next_oid %#x, next_obj_id %#x'
                  % (root_oid, im_oid - 1, im_oid, sme_oid,
                     ('%#x..%#x' % (leaf_oids[0], leaf_oids[-1])) if leaf_oids else 'none',
                     next_oid + n_new_oids, vsb['apfs_next_obj_id'] + 1))
            print('  blocks: %d allocated from spaceman, %d freed in %d runs, '
                  'checkpoint desc %#x/%#x data %#x..%#x (%d), fq %d recs/%d leaves'
                  % (alloc.count, len(freed_all), len(freed_runs), cpm_pa, nxsb_pa,
                     ring[0], ring[-1], n_ring, len(fq_recs), n_fq_leaves))
            for label, n, first, extra in plan:
                print('  %-20s %6d blocks, first paddr %#x %s' % (label, n, first, extra))
            print('  per-chunk allocations: %s'
                  % {hex(cib.ci[i]['ci_addr']): n for i, n in alloc.per_chunk.items()})
            print('  UNPROVEN (%d):' % len(UNPROVEN))
            for i, u in enumerate(UNPROVEN, 1):
                print('   %2d. %s' % (i, u))
        else:
            print(json.dumps(summary))
            verify(args.out, summary, XID)
            if args.json:
                with open(args.json, 'w') as jf:
                    json.dump(summary, jf, indent=1)
        ok = True
    finally:
        if out_f is not None and not out_f.closed:
            out_f.close()
        if out_created and not ok:
            try:
                os.unlink(args.out)
            except OSError:
                pass
        in_f.close()
    return summary


# ---------------------------------------------------------------- verification


def chunk_hash(mv, extents, kind, size, blob_size, lba):
    n = min(CHUNK, size - lba)
    hlen = (n + BS - 1) // BS
    if kind == 'plain':
        data = read_logical(mv, extents, lba, n)
    elif kind == 't9s':
        data = read_logical(mv, extents, 17 + lba, n)
    else:
        blob = read_logical(mv, extents, 0, blob_size)
        out = bytearray()
        for piece in t4_chunks(blob):
            out += piece
            if len(out) >= lba + n:
                break
        data = bytes(out[lba:lba + n])
    return hlen, hashlib.sha256(data + b'\0' * (hlen * BS - len(data))).digest()


def verify(path, summary, XID):
    """Self-verify the written image by re-opening it read-only."""
    f = open_image(path)
    try:
        st = os.fstat(f.fileno())
        mv = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)

        def need(cond, msg):
            if not cond:
                fail('verify: ' + msg)

        # (c) fletcher-64 on every structure we wrote
        nx = parse_nx(blk(mv, 0))
        need(cksum_ok(blk(mv, 0)), 'nx superblock checksum')
        need(nx['xid'] == XID and nx['nx_next_xid'] == XID + 1, 'nx xid')
        need(nx['nx_block_count'] * BS == st.st_size, 'image size')
        cpm = parse_cpm(blk(mv, nx['nx_xp_desc_base'] + nx['nx_xp_desc_index']))
        need(cksum_ok(blk(mv, nx['nx_xp_desc_base'] + nx['nx_xp_desc_index'])),
             'checkpoint map checksum')
        need(cpm['xid'] == XID, 'checkpoint map xid')
        need(cksum_ok(blk(mv, nx['nx_xp_desc_base'] + nx['nx_xp_desc_index'] + 1)),
             'nx superblock copy checksum')
        eph = {m['cpm_oid']: m['cpm_paddr'] for m in cpm['cpm_map']}

        com_om = parse_omap(blk(mv, nx['nx_omap_oid']))
        need(cksum_ok(blk(mv, nx['nx_omap_oid'])), 'container omap checksum')
        com_entries = {}
        com_nodes = 0
        for p in walk_tree_phys(mv, com_om['om_tree_oid'], 16, 16):
            need(cksum_ok(blk(mv, p)), 'container omap tree checksum at %#x' % p)
            com_nodes += 1
            _f, _l, _n, ents = parse_node(mv, p, 16, 16)
            for k, v in ents:
                oid, xid = struct.unpack_from('<QQ', k, 0)
                flags, size, pa = struct.unpack_from('<IIQ', v, 0)
                com_entries.setdefault(oid, []).append((xid, flags, size, pa))
        for lst in com_entries.values():
            lst.sort()
        vol_oid = nx['fs_oids'][0]
        # (f) container omap resolves 0x402 to the new live volume superblock
        need(len(com_entries.get(vol_oid, ())) == 1,
             'container omap keeps an old volume sb entry')
        live_pa = pick(com_entries, vol_oid, XID)[3]
        need(live_pa != 0x10000, 'container omap still points at the old volume sb')
        live = parse_volsb(blk(mv, live_pa))
        need(cksum_ok(blk(mv, live_pa)), 'live volume sb checksum')
        need(live['xid'] == XID, 'live volume sb xid')
        need(live['apfs_incompatible_features'] == 0x28, 'live incompat != 0x28')
        need(live['apfs_num_snapshots'] == 1, 'num_snapshots != 1')
        need(live['apfs_root_to_xid'] == 0, 'live root_to_xid != 0')
        need(cksum_ok(blk(mv, live['apfs_extentref_tree_oid'])),
             'live extentref tree checksum')
        _ef, _el, _en, _ee = parse_node(mv, live['apfs_extentref_tree_oid'])
        need(_en == 0 and not _ee, 'live extentref tree not empty')
        need(live['undoc_420_xid'] == XID and live['undoc_460_xid'] == XID, 'undoc xids')
        need(live['apfs_modified_by'][:32].rstrip(b'\0') == b'apfs', 'modified_by ring')

        # volume omap
        vom = parse_omap(blk(mv, live['apfs_omap_oid']))
        need(cksum_ok(blk(mv, live['apfs_omap_oid'])), 'volume omap checksum')
        need(vom['om_snap_count'] == 1 and vom['om_most_recent_snap'] == XID,
             'volume omap snapshot bookkeeping')
        ventries = {}
        vomap_all = walk_tree_phys_nodes(mv, vom['om_tree_oid'], 16, 16)
        vomap_nodes = len(vomap_all)
        for p in vomap_all:
            need(cksum_ok(blk(mv, p)), 'volume omap tree checksum at %#x' % p)
        for p in walk_tree_phys(mv, vom['om_tree_oid'], 16, 16):
            _f, _l, _n, ents = parse_node(mv, p, 16, 16)
            for k, v in ents:
                oid, xid = struct.unpack_from('<QQ', k, 0)
                flags, size, pa = struct.unpack_from('<IIQ', v, 0)
                ventries.setdefault(oid, []).append((xid, flags, size, pa))
        for lst in ventries.values():
            lst.sort()
        need(vomap_nodes == summary['omap_nodes'], 'volume omap node count')
        need(cksum_ok(blk(mv, vom['om_snapshot_tree_oid'])), 'omap snapshot tree checksum')
        _sf, _sl, _sn, sents = parse_node(mv, vom['om_snapshot_tree_oid'], 8, 16)
        need(len(sents) == 1 and struct.unpack_from('<Q', sents[0][0], 0)[0] == XID,
             'omap snapshot tree record')

        # (e) volume omap resolves the hashed root oid and the integrity meta oid
        root_oid = live['apfs_root_tree_oid']
        root_pa = pick(ventries, root_oid, XID)[3]
        im_oid = live['apfs_integrity_meta_oid']
        im_pa = pick(ventries, im_oid, XID)[3]
        sme_pa = pick(ventries, live['apfs_snap_meta_ext_oid'], XID)[3]

        # (d) integrity meta
        im = parse_im(blk(mv, im_pa))
        need(cksum_ok(blk(mv, im_pa)), 'integrity meta checksum')
        need(im['im_version'] == 2, 'im_version != 2')
        need(im['im_flags'] == 0, 'im_flags != 0')
        need(im['im_hash_type'] == 1, 'im_hash_type != 1')
        need(im['im_root_hash_offset'] == 0x80, 'im_root_hash_offset != 0x80')
        im_root_hash = bytes(blk(mv, im_pa)[0x80:0xa0])

        # (a) hashed fs tree: every node hash against the parent, root vs im
        need(cksum_ok(blk(mv, sme_pa)), 'snap_meta_ext checksum')
        need(struct.unpack_from('<QQII', blk(mv, sme_pa), 8) ==
             (live['apfs_snap_meta_ext_oid'], XID, T_SME, 0), 'snap_meta_ext header')
        fs_nodes = [0]
        fs_recs = [0]
        n_extent_recs = [0]
        plain = {}
        inode_dsize = {}
        dsid_of = {}
        rf = {}
        dec9 = {}
        cur_usz = [0]
        fi_keys = []
        fi_n = [0]
        rng = random.Random(0x5ea1)
        SAMPLE = 2000

        def check_hash(oid, pa, expect, is_root):
            b = blk(mv, pa)
            if expect is not None:
                need(hashlib.sha256(b).digest() == expect,
                     'node %#x hash mismatch' % pa)
            need(b[:32] == b'\0' * 32, 'node %#x header not zeroed' % pa)
            flags, level, nk, ents = parse_node(mv, pa)
            need(flags & BTN_HASHED and flags & BTN_NOHEADER, 'node %#x flags %#x' % (pa, flags))
            need(bool(flags & BTN_ROOT) == is_root, 'node %#x root flag' % pa)
            fs_nodes[0] += 1
            if level == 0:
                need(flags & BTN_LEAF, 'leaf flag at %#x' % pa)
                for k, v in ents:
                    fs_recs[0] += 1
                    ot = struct.unpack_from('<Q', k, 0)[0]
                    typ = ot >> 60
                    oid_ = ot & MAX_KEY
                    if typ == JT_FILE_EXTENT:
                        n_extent_recs[0] += 1
                    elif typ == JT_INODE:
                        cur_usz[0] = struct.unpack_from('<Q', v, 0x54)[0]
                        xf = parse_xfields(v, 0x5c)
                        if 8 in xf:
                            inode_dsize[oid_] = struct.unpack_from('<Q', xf[8], 0)[0]
                    elif typ == JT_XATTR:
                        nl = struct.unpack_from('<H', k, 8)[0]
                        name = bytes(k[10:10 + nl]).rstrip(b'\0')
                        xflags, xlen = struct.unpack_from('<HH', v, 0)
                        xd = v[4:4 + xlen]
                        if name == b'com.apple.ResourceFork' and (xflags & 1):
                            rf[struct.unpack_from('<Q', xd, 0)[0]] = (
                                struct.unpack_from('<Q', xd, 8)[0], cur_usz[0])
                        elif name == b'com.apple.decmpfs' and (xflags & 1) and not (xflags & 2):
                            dec9[struct.unpack_from('<Q', xd, 0)[0]] = \
                                struct.unpack_from('<Q', xd, 8)[0]
                    elif typ == 6:
                        dsid_of[oid_] = struct.unpack_from('<I', v, 0)[0]
                    elif typ == JT_FILE_INFO:
                        fi_n[0] += 1
                        item = (oid_, struct.unpack_from('<Q', k, 8)[0] & 0xffffffffffffff, v)
                        if len(fi_keys) < SAMPLE:
                            fi_keys.append(item)
                        else:
                            j = rng.randrange(fi_n[0])
                            if j < SAMPLE:
                                fi_keys[j] = item
            else:
                for _k, v in ents:
                    delta = struct.unpack_from('<Q', v, 0)[0]
                    check_hash(root_oid + delta, pick(ventries, root_oid + delta, XID)[3],
                               bytes(v[8:40]), False)

        check_hash(root_oid, root_pa, None, True)
        root_block_hash = hashlib.sha256(blk(mv, root_pa)).digest()
        need(root_block_hash == im_root_hash, 'root hash != integrity meta root hash')
        need(root_block_hash.hex() == summary['root_hash'], 'root hash != summary')
        need(fs_nodes[0] == summary['fs_nodes'], 'fs node count %d != %d'
             % (fs_nodes[0], summary['fs_nodes']))
        need(fs_recs[0] == summary['fs_records_out'], 'fs record count')
        need(n_extent_recs[0] == 0, '(b) fs tree still has %d FILE_EXTENT records'
             % n_extent_recs[0])

        # fext tree
        fext_root = live['apfs_fext_tree_oid']
        extents = {}
        fext_all = walk_tree_phys_nodes(mv, fext_root, 16, 16)
        fext_nodes = len(fext_all)
        for p in fext_all:
            need(cksum_ok(blk(mv, p)), 'fext node checksum at %#x' % p)
        for p in walk_tree_phys(mv, fext_root, 16, 16):
            _f, _l, _n, ents = parse_node(mv, p, 16, 16)
            for k, v in ents:
                priv, la = struct.unpack_from('<QQ', k, 0)
                lf, pbn = struct.unpack_from('<QQ', v, 0)
                extents.setdefault(priv, []).append((la, pbn, lf & 0xffffffffffff))
        need(fext_nodes == summary['fext_nodes'], 'fext node count')
        for lst in extents.values():
            lst.sort()

        # snap_meta tree / snapshot sb
        sents = []
        pending = [live['apfs_snap_meta_tree_oid']]
        while pending:
            p = pending.pop()
            need(cksum_ok(blk(mv, p)), 'snap_meta node checksum at %#x' % p)
            _sf, sl, _sn, ents = parse_node(mv, p)
            if sl == 0:
                sents.extend(ents)
            else:
                pending.extend(struct.unpack_from('<Q', v, 0)[0] for _k, v in ents)
        need(len(sents) == 2, 'snap_meta record count %d != 2' % len(sents))
        meta_recs = [(k, v) for k, v in sents if (struct.unpack_from('<Q', k, 0)[0] >> 60) == 1]
        name_recs = [(k, v) for k, v in sents if (struct.unpack_from('<Q', k, 0)[0] >> 60) == 11]
        need(len(meta_recs) == 1, 'snap_meta metadata record count')
        need(len(name_recs) == 1, 'snap_meta name record count')
        sm = parse_snap_meta(*meta_recs[0])
        sn = parse_snap_name(*name_recs[0])
        need((sm['obj_id_and_type'] & MAX_KEY) == XID, 'snap_meta objid != snapshot xid')
        need(sn['snap_xid'] == XID, 'SNAP_NAME snap_xid %#x != %#x' % (sn['snap_xid'], XID))
        need(sn['name'].rstrip(b'\0') == sm['name'].rstrip(b'\0'),
             'SNAP_NAME name != SNAP_METADATA name')
        snap_blk = blk(mv, sm['sblock_oid'])
        need(cksum_ok(snap_blk), 'snapshot sb checksum')
        snap = parse_volsb(snap_blk)
        need(snap['oid'] == sm['sblock_oid'], 'snapshot sb oid')
        need(snap['apfs_num_snapshots'] == 1 and snap['apfs_root_to_xid'] == 0,
             'snapshot sb fields')
        need(snap['apfs_omap_oid'] == 0 and snap['apfs_extentref_tree_oid'] == 0 and
             snap['apfs_snap_meta_tree_oid'] == 0, 'snapshot sb oids not zeroed')
        need(snap['apfs_fext_tree_oid'] and
             snap['apfs_fext_tree_oid'] != live['apfs_fext_tree_oid'],
             'snapshot fext tree not separate')
        need(cksum_ok(blk(mv, snap['apfs_fext_tree_oid'])),
             'snapshot fext root checksum')
        snap_fext_nodes = walk_tree_phys_nodes(mv, snap['apfs_fext_tree_oid'], 16, 16)
        need(len(snap_fext_nodes) == fext_nodes and
             all(cksum_ok(blk(mv, p)) for p in snap_fext_nodes),
             'snapshot fext tree differs from live')
        need(sm['extentref_tree_oid'] != live['apfs_extentref_tree_oid'],
             'live and snapshot share the extentref tree')
        need(sm['inum'] == live['apfs_next_obj_id'] - 1, 'snap_meta inum')

        # (c) remaining checksums
        need(cksum_ok(blk(mv, eph[nx['nx_spaceman_oid']])), 'spaceman checksum')
        sp = Spaceman(blk(mv, eph[nx['nx_spaceman_oid']]))
        cib_pa = locate_cib(mv, sp, nx['nx_block_count'])
        need(cksum_ok(blk(mv, cib_pa)), 'CIB checksum')
        cib = CIB(blk(mv, cib_pa))
        need(cksum_ok(blk(mv, eph[nx['nx_reaper_oid']])), 'reaper checksum')
        for m in cpm['cpm_map']:
            if (m['cpm_type'] & 0xffff) == 0x12:
                need(cksum_ok(blk(mv, m['cpm_paddr'])), 'reap list checksum')
        fq_root_pa = eph[sp.fq[1]['sfq_tree_oid']]
        need(cksum_ok(blk(mv, fq_root_pa)), 'free queue root checksum')
        fq_total = 0
        _ff, fq_lvl, _fn, fq_ents = parse_node(mv, fq_root_pa, 16, 8)
        fq_recs = []
        pending = [(fq_root_pa, fq_lvl, fq_ents)]
        while pending:
            cp, lvl, ents = pending.pop()
            if lvl == 0:
                fq_recs.extend(ents)
                continue
            for _k, v in ents:
                child = eph[struct.unpack_from('<Q', v, 0)[0]]
                need(cksum_ok(blk(mv, child)), 'free queue node checksum at %#x' % child)
                _f, cl, _n, ce = parse_node(mv, child, 16, 8)
                pending.append((child, cl, ce))
        for k, v in fq_recs:
            xid_, p_ = struct.unpack_from('<QQ', k, 0)
            cnt = 1 if v is None else struct.unpack_from('<Q', v, 0)[0]
            fq_total += cnt
            need(xid_ <= XID, 'free queue xid')
            for b in range(p_, p_ + cnt):
                need(b < nx['nx_block_count'], 'free queue block out of range')
        need(fq_total == sp.fq[1]['sfq_count'], 'free queue count %d != sfq_count %d'
             % (fq_total, sp.fq[1]['sfq_count']))
        need(cksum_ok(blk(mv, eph[sp.fq[0]['sfq_tree_oid']])), 'ip free queue checksum')
        need(sp.dev[0]['sm_free_count'] == sum(c['ci_free_count'] for c in cib.ci),
             'spaceman free_count != CIB sum')

        # (g) recompute sampled FILE_INFO records from the output image
        t9s = {}
        for dsid in dec9:
            hdr = read_logical(mv, extents[dsid], 0, 17)
            need(hdr[:4] == b'fpmc', 'decmpfs stream magic')
            t9s[dsid] = struct.unpack_from('<Q', hdr, 8)[0]
        plain = dict(inode_dsize)
        t4 = {dsid: usz for dsid, (_blob, usz) in rf.items()}
        blob = {dsid: b for dsid, (b, _usz) in rf.items()}
        need(fi_n[0] == summary['file_info_records'], 'FILE_INFO record count %d != %d'
             % (fi_n[0], summary['file_info_records']))
        need(len(fi_keys) >= min(1000, summary['file_info_records']),
             'too few FILE_INFO records sampled: %d' % len(fi_keys))
        checked = 0
        for objid, lba, v in fi_keys:
            need(objid in extents, 'FILE_INFO objid %#x has no extents' % objid)
            if objid in plain:
                kind, size, bsz = 'plain', plain[objid], 0
            elif objid in t4:
                kind, size, bsz = 't4', t4[objid], blob[objid]
            elif objid in t9s:
                kind, size, bsz = 't9s', t9s[objid], 0
            else:
                fail('verify: FILE_INFO objid %#x is not a known dstream' % objid)
            hlen, digest = chunk_hash(mv, extents[objid], kind, size, bsz, lba)
            need(struct.unpack_from('<HB', v, 0) == (hlen, 32),
                 'FILE_INFO header mismatch for %#x lba %#x' % (objid, lba))
            need(bytes(v[3:35]) == digest,
                 'FILE_INFO hash mismatch for %#x lba %#x' % (objid, lba))
            checked += 1
        print('verify: ok (%d fs nodes, %d fs records, 0 FILE_EXTENT, %d FILE_INFO '
              'recomputed, %d fext nodes, %d omap nodes, %d container omap nodes, '
              'fq %d entries)' % (fs_nodes[0], fs_recs[0], checked, fext_nodes,
                                  vomap_nodes, com_nodes, len(fq_recs)), file=sys.stderr)
    finally:
        f.close()


# ---------------------------------------------------------------- cli


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog='apfs_seal.py',
        description='Seal the unsealed OS APFS root volume (one transaction).')
    ap.add_argument('--in', dest='input', required=True, metavar='INPUT.dmg')
    ap.add_argument('--out', dest='out', required=True, metavar='OUTPUT.dmg')
    ap.add_argument('--dry-run', action='store_true',
                    help='compute the whole transaction, print counts, write nothing')
    ap.add_argument('--json', metavar='PATH', help='also write the summary here; the device tree reads it as '
                         'the sealed volume metadata')
    args = ap.parse_args(argv)
    if not os.path.isfile(args.input):
        fail('input not found: %s' % args.input)
    if os.path.lexists(args.out):
        fail('refusing to overwrite existing output: %s' % args.out)
    if os.path.realpath(args.out) == os.path.realpath(args.input):
        fail('output resolves to the input: %s' % args.out)
    seal(args)


if __name__ == '__main__':
    main()
