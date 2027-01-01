"""Synthetic-image unittest suite for the final APFS sealer (apfs_seal.py).

Builds a small (32 MiB) synthetic UNSEALED APFS volume in a temp dir, then runs
`apfs_seal.py --in syn.img --out syn_sealed.img --json out.json` and checks the
sealed result (root hash, hashed fs tree, fext tree, FILE_INFO hashes, summary
JSON, snap_meta tree snapshot name) plus the refusal cases (out exists, out ==
in, already sealed, truncated, missing input, no partial output on failure).

The generator builds the superblock/omap/checkpoint/spaceman/CIB objects with
unixnu.apfs_codec; the parsers used to check the sealed output (parse_node,
load_vol, sealed_report, snap_meta_records) are local and independent.
Run from the repo root:
  $PY -m unittest discover -s scripts/tests -p 'test_*.py'

Layout mirrors the real 24C101 unsealed OS volume:
nx superblock + checkpoint ring + spaceman/CIB/bitmap + container omap ->
volume superblock (incompat 0x8, integrity_meta_oid 0, fext_tree_oid 0,
fext_tree_type 0x40000002) + volume omap + variable-KV fs tree + extentref
tree + empty snap_meta tree.

Synthetic files (all 4 shapes the sealer must handle):
  A plain 20 KiB file with one 5-block extent             (inode 0x1001)
  B decmpfs type 9, payload inline in the xattr            (inode 0x1002)
  C decmpfs type 4, 2 zlib chunks in a ResourceFork stream (inode 0x1003, stream 0x2003)
  D decmpfs type 9, payload in a decmpfs xattr dstream     (inode 0x1004, stream 0x2004)
"""
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[1] / 'shared/source/scripts'
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(HERE.parent))
from unixnu import apfs_codec, apfs_seal, apfs_verify

SEALER = str(SCRIPTS / 'unixnu/apfs_seal.py')
VERIFIER = str(SCRIPTS / 'unixnu/apfs_verify.py')
PY = sys.executable

BS = 4096
NB = 8192                     # 32 MiB image
XID = 2
NEXT_XID = 3

# ---- block map (paddrs)
DESC_BASE, DESC_BLOCKS = 0x30, 8
DATA_BASE, DATA_BLOCKS = 0x40, 32
REAPER_PA, REAPLIST_PA, SPACEMAN_PA, FQMAIN_PA, FQIP_PA = 0x40, 0x41, 0x42, 0x43, 0x44
OMAP_C_PA, OMAP_C_TREE_PA = 0x100, 0x101
VOL_SB_PA = 0x110
OMAP_V_PA, OMAP_V_TREE_PA = 0x120, 0x121
FS_ROOT_PA, FS_LEAF1_PA, FS_LEAF2_PA = 0x130, 0x131, 0x132
EXTREF_PA = 0x140
SNAPMETA_PA = 0x141
CIB_PA, BITMAP_PA, IPBM_PA = 0x150, 0x151, 0x152
IP_BASE, IP_BLOCKS = 0x160, 8
PLAIN_PA = 0x200            # 5 blocks: file A content
RF_PA = 0x210               # resource-fork blob (file C)
DS9_PA = 0x220              # decmpfs xattr dstream blob (file D)

VOL_OID = 0x402
ROOT_OID, LEAF1_OID, LEAF2_OID = 0x404, 0x405, 0x406
INO_ROOT, INO_A, INO_B, INO_C, INO_D = 0x1000, 0x1001, 0x1002, 0x1003, 0x1004
XOBJ_C, XOBJ_D = 0x2003, 0x2004

BTN_ROOT, BTN_LEAF, BTN_FIXED, BTN_HASHED, BTN_NOHEADER = 1, 2, 4, 8, 0x10
JT_SNAP_META, JT_EXTENT, JT_INODE, JT_XATTR, JT_DSTREAM_ID = 1, 2, 3, 4, 6
JT_FILE_EXTENT, JT_DIR_REC, JT_FILE_INFO = 8, 9, 13


# ------------------------------------------------------------------ checksums
def fletcher64(block):
    """APFS obj_phys_t.o_cksum: Fletcher-64 over the 1022 LE u32 words at offset 8."""
    s1 = s2 = 0
    for (w,) in struct.iter_unpack('<I', bytes(block[8:8 + 4088])):
        s1 += w
        s2 += s1
    s1 %= 0xffffffff
    s2 %= 0xffffffff
    c1 = 0xffffffff - ((s1 + s2) % 0xffffffff)
    if c1 == 0xffffffff:
        c1 = 0
    return (s2 << 32) | c1


def cksum_ok(b):
    return struct.unpack_from('<Q', b, 0)[0] == fletcher64(b)


def put_obj_hdr(b, oid, xid, typ, subtype=0):
    struct.pack_into('<QQQII', b, 0, 0, oid, xid, typ, subtype)


# ------------------------------------------------------------------ j-keys
def jkey(objid, typ):
    return struct.pack('<Q', (typ << 60) | objid)


def xattr_key(objid, name):
    nb = name + b'\0'
    return jkey(objid, JT_XATTR) + struct.pack('<H', len(nb)) + nb


def dirrec_key(parent, name):
    nb = name + b'\0'
    return jkey(parent, JT_DIR_REC) + struct.pack('<H', len(nb)) + nb


def fext_rec_key(objid, laddr):
    return jkey(objid, JT_FILE_EXTENT) + struct.pack('<Q', laddr)


def fext_rec_val(length, paddr):
    return struct.pack('<QQQ', length, paddr, 0)


def dstream_xfield(size, alloced):
    """INO_EXT_TYPE_DSTREAM xfield body: size, alloced, crypto, written, read."""
    return struct.pack('<QQQQQ', size, alloced, 0, size, 0)


def inode_val(ino, parent, iflags, usz, xfields):
    """xfields: [(type, flags, payload)]."""
    v = bytearray(0x5c + 4 + sum(4 + ((len(p) + 7) // 8 * 8) for _, _, p in xfields))
    struct.pack_into('<QQ', v, 0, parent, ino)
    struct.pack_into('<Q', v, 0x30, iflags)
    struct.pack_into('<Q', v, 0x54, usz)
    struct.pack_into('<HH', v, 0x5c, len(xfields), 4 * len(xfields) +
                     sum((len(p) + 7) // 8 * 8 for _, _, p in xfields))
    p = 0x60
    for t, f, payload in xfields:
        struct.pack_into('<BBH', v, p, t, f, len(payload))
        p += 4
    p = 0x60 + 4 * len(xfields)
    for t, f, payload in xfields:
        v[p:p + len(payload)] = payload
        p += (len(payload) + 7) // 8 * 8
    return bytes(v)


def xattr_val(xfl, data):
    return struct.pack('<HH', xfl, len(data)) + data


def j_xattr_dstream(xobj, size, alloced):
    return struct.pack('<Q', xobj) + struct.pack('<QQQQQ', size, alloced, 0, size, 0)


# ------------------------------------------------------------------ decmpfs blobs
FPMC = b'fpmc'


def decmpfs_inline(ctype, usz, payload):
    """decmpfs xattr data, xfl=2: fpmc + u32 type + u64 usz (+ 0xcc + payload for type 9)."""
    hdr = FPMC + struct.pack('<IQ', ctype, usz)
    return hdr if ctype != 9 else hdr + b'\xcc' + payload


def rsrc_blob(chunks):
    """decmpfs type 4 resource-fork blob: 16-byte BE header, zeros to 0x100,
    BE u32 @0x100, LE u32 count @0x104, count (off_from_0x104, size) pairs, chunks.
    Chunk starting 0xff = stored raw, else one zlib stream."""
    data_start = 0x108 + 8 * len(chunks)
    blobs = []
    for c in chunks:
        if c[0] == 0xff:
            blobs.append(c)
        else:
            blobs.append(zlib.compress(c, 9))
    body = b''.join(blobs)
    total = data_start + len(body)
    out = bytearray(data_start)
    struct.pack_into('>IIII', out, 0, 256, total - 50, total - 50 - 256, 50)
    struct.pack_into('>I', out, 0x100, total - 50 - 260)
    struct.pack_into('<I', out, 0x104, len(chunks))
    off = data_start - 0x104
    for i, b in enumerate(blobs):
        struct.pack_into('<II', out, 0x108 + 8 * i, off, len(b))
        off += len(b)
    return bytes(out) + body


def decode_rsrc_blob(blob, usz):
    cnt = struct.unpack_from('<I', blob, 0x104)[0]
    out = b''
    for i in range(cnt):
        off, sz = struct.unpack_from('<II', blob, 0x108 + 8 * i)
        slot = blob[0x104 + off:0x104 + off + sz]
        out += bytes(slot[1:]) if slot[0] == 0xff else zlib.decompress(slot)
    if len(out) != usz:
        raise ValueError(f'rsrc blob decoded {len(out)}, want {usz}')
    return out


# ------------------------------------------------------------------ node builders
def build_node(records, level, is_root, obj=None, fixed=None, footer=None):
    """btree_node_phys_t. records=[(key,val)] sorted; obj=(oid,xid,type,subtype) or None."""
    b = bytearray(BS)
    nk = len(records)
    ks, vs = fixed if fixed else (None, None)
    ts_len = ((nk * (4 if fixed else 8) + 63) // 64) * 64 if nk else 0
    toc_off = 0x38
    keys_start = toc_off + ts_len
    vals_end = BS - (40 if is_root else 0)
    koff = voff = 0
    for i, (k, v) in enumerate(records):
        b[keys_start + koff:keys_start + koff + len(k)] = k
        voff += len(v)
        t = toc_off + i * (4 if fixed else 8)
        if fixed:
            struct.pack_into('<HH', b, t, koff, voff)
        else:
            struct.pack_into('<HHHH', b, t, koff, len(k), voff, len(v))
        b[vals_end - voff:vals_end - voff + len(v)] = v
        koff += len(k)
    fs_off = koff
    fs_len = (vals_end - voff) - (keys_start + koff)
    assert fs_len >= 0, ('node overflow', level, nk, fs_len)
    flags = (BTN_ROOT if is_root else 0) | (BTN_LEAF if level == 0 else 0) | \
            (BTN_FIXED if fixed else 0)
    struct.pack_into('<HHI', b, 0x20, flags, level, nk)
    struct.pack_into('<HH', b, 0x28, 0, ts_len)
    struct.pack_into('<HH', b, 0x2c, fs_off, fs_len)
    struct.pack_into('<HH', b, 0x30, 0xffff, 0)
    struct.pack_into('<HH', b, 0x34, 0xffff, 0)
    if is_root:
        f = footer or (0, BS, ks or 0, vs or 0, 0, 0, nk, 1)
        struct.pack_into('<IIIIIIQQ', b, vals_end, *f)
    if obj:
        put_obj_hdr(b, obj[0], obj[1], obj[2], obj[3])
        apfs_codec.set_cksum(b)
    return bytes(b)


def omap_entries(pairs):
    """pairs: [(oid, xid, flags, size, paddr)] -> sorted [(key, val)]."""
    return sorted((struct.pack('<QQ', o, x), struct.pack('<IIQ', fl, sz, pa))
                  for o, x, fl, sz, pa in pairs)


def build_omap_tree(oid, xid, pairs):
    recs = omap_entries(pairs)
    return build_node(recs, 0, True, obj=(oid, xid, 0x40000002, 0x0b), fixed=(16, 16),
                      footer=(18, BS, 16, 16, 16, 16, len(recs), 1))


# The nx / volume superblock / omap / checkpoint / spaceman / CIB objects are built with
# unixnu.apfs_codec (the same field tables the sealer uses); test_generator parses the
# resulting image back with the local parsers below to check the layout independently.
def omap_obj(oid, xid, tree_oid, flags=0):
    return apfs_codec.build_omap({
        'oid': oid, 'xid': xid, 'o_type': 0x4000000b, 'om_flags': flags,
        'om_tree_type': 0x40000002, 'om_snapshot_tree_type': 0x40000002,
        'om_tree_oid': tree_oid,
    })


def nx_block(xid, uuid):
    return apfs_codec.build_nx({
        'oid': 1, 'xid': xid, 'nx_magic': b'NXSB', 'nx_block_size': BS,
        'nx_block_count': NB, 'nx_incompatible_features': 2, 'nx_uuid': uuid,
        'nx_next_oid': 0x200, 'nx_next_xid': NEXT_XID,
        'nx_xp_desc_blocks': DESC_BLOCKS, 'nx_xp_data_blocks': DATA_BLOCKS,
        'nx_xp_desc_base': DESC_BASE, 'nx_xp_data_base': DATA_BASE,
        'nx_xp_desc_next': 2, 'nx_xp_data_next': 5,
        'nx_xp_desc_len': 2, 'nx_xp_data_len': 5,
        'nx_spaceman_oid': 0xe29d, 'nx_omap_oid': OMAP_C_PA, 'nx_reaper_oid': 0x401,
        'nx_max_file_systems': 1, 'fs_oids': [VOL_OID] + [0] * 99,
    })


def vol_sb(**kw):
    mod_by = b'apfs-test'.ljust(32, b'\0') + struct.pack('<QQ', 1700000000, XID)
    return apfs_codec.build_volsb({
        'oid': VOL_OID, 'xid': kw['xid'], 'apfs_magic': b'APSB', 'apfs_features': 0x12,
        'apfs_incompatible_features': kw['incompat'],
        'apfs_fs_alloc_count': kw['alloc_count'],
        'apfs_root_tree_type': 0x2, 'apfs_extentref_tree_type': 0x40000002,
        'apfs_snap_meta_tree_type': 0x40000002,
        'apfs_omap_oid': kw['omap_oid'], 'apfs_root_tree_oid': kw['root_tree_oid'],
        'apfs_extentref_tree_oid': kw['extentref_tree_oid'],
        'apfs_snap_meta_tree_oid': kw['snap_meta_tree_oid'],
        'apfs_next_obj_id': kw['next_obj_id'], 'apfs_num_files': kw['num_files'],
        'apfs_num_directories': kw['num_dirs'],
        'apfs_vol_uuid': kw['uuid'], 'apfs_last_mod_time': 1700000000,
        'apfs_fs_flags': 1, 'apfs_formatted_by': mod_by,
        'apfs_modified_by': mod_by + bytes(336),
        'apfs_volname': b'TestSeal\0', 'apfs_role': kw['role'],
        'apfs_root_to_xid': kw['root_to_xid'],
        'apfs_snap_meta_ext_oid': kw['snap_meta_ext_oid'],
        'apfs_integrity_meta_oid': kw['integrity_meta_oid'],
        'apfs_fext_tree_oid': kw['fext_tree_oid'], 'apfs_fext_tree_type': 0x40000002,
        'undoc_420_xid': kw['xid'], 'undoc_42c_u32': 2, 'undoc_450_u32': 2,
    })


def cpm_block(paddr, xid, maps):
    """maps: [(type, subtype, oid, paddr)]."""
    return apfs_codec.build_cpm({
        'oid': paddr, 'xid': xid, 'o_type': 0x4000000c, 'cpm_flags': 1,
        'cpm_count': len(maps),
        'cpm_map': [{'cpm_type': t, 'cpm_subtype': st, 'cpm_size': BS, 'cpm_pad': 0,
                     'cpm_fs_oid': 0, 'cpm_oid': oid, 'cpm_paddr': pa}
                    for t, st, oid, pa in maps],
    })


def spaceman_block(oid, xid, free_count, fq0_tree, fq1_tree, ip_base, ip_blocks, ip_bm_base,
                   ip_bm_blocks):
    sm = apfs_codec.Spaceman(bytes(BS))
    sm.h.update(
        oid=oid, xid=xid, o_type=0x80000005,
        sm_block_size=BS, sm_blocks_per_chunk=0x8000, sm_chunks_per_cib=126,
        sm_cibs_per_cab=507, sm_flags=1, sm_ip_bm_tx_multiplier=16,
        sm_ip_block_count=ip_blocks, sm_ip_bm_size_in_blocks=1,
        sm_ip_bm_block_count=ip_bm_blocks, sm_ip_bm_base=ip_bm_base, sm_ip_base=ip_base,
        sm_ip_bm_free_head=0xffff, sm_ip_bm_free_tail=0xffff,
        sm_ip_bm_xid_offset=0x9d8, sm_ip_bitmap_offset=0x9e0,
        sm_ip_bm_free_next_offset=0x9e8, sm_version=1, sm_struct_size=0x9d8)
    sm.dev[0].update(sm_block_count=NB, sm_chunk_count=1, sm_cib_count=1,
                     sm_free_count=free_count, sm_addr_offset=0xa08)
    sm.dev[1]['sm_addr_offset'] = 0xa10
    sm.fq[0].update(sfq_tree_oid=fq0_tree, sfq_tree_node_limit=1)
    sm.fq[1].update(sfq_tree_oid=fq1_tree, sfq_tree_node_limit=512)
    return sm.build()


def cib_block(paddr, xid, block_count, free_count, bitmap_addr):
    cib = apfs_codec.CIB(bytes(BS))
    cib.h.update(oid=paddr, xid=xid, o_type=0x40000007, cib_chunk_info_count=1)
    cib.ci = [{'ci_xid': xid, 'ci_addr': 0, 'ci_block_count': block_count,
               'ci_free_count': free_count, 'ci_bitmap_addr': bitmap_addr}]
    return cib.build()


def build_fq_node(oid, xid):
    return build_node([], 0, True, obj=(oid, xid, 0x80000002, 0x9), fixed=(16, 8),
                      footer=(14, BS, 16, 8, 16, 0, 0, 1))


def build_reaper(oid, xid, typ, next_oid):
    b = bytearray(BS)
    put_obj_hdr(b, oid, xid, typ, 0)
    struct.pack_into('<QQQQII', b, 0x20, 1, 0, next_oid, next_oid, 1, 1)
    apfs_codec.set_cksum(b)
    return bytes(b)


# ------------------------------------------------------------------ synthetic image
def make_content(seed, n):
    return bytes((i * seed + 7) & 0xff for i in range(n))


def build_image(path, incompat=0x8):
    """Write the synthetic unsealed image. Returns the expectation dict."""
    blocks = {}

    # ---- file payloads
    content_a = make_content(31, 20480)
    payload_b = make_content(17, 300)
    content_c = make_content(13, 20480)
    payload_d = make_content(29, 5000)

    blob_c = rsrc_blob([content_c[:16384], content_c[16384:]])
    alloced_c = (len(blob_c) + BS - 1) // BS * BS
    blob_d = decmpfs_inline(9, len(payload_d), payload_d)      # 17 + 5000 bytes
    alloced_d = (len(blob_d) + BS - 1) // BS * BS

    # ---- fs tree records: (sort_key, key, value)
    recs = []

    def add(objid, typ, key, val):
        recs.append(((objid, typ, key[8:]), key, val))

    add(INO_ROOT, JT_INODE, jkey(INO_ROOT, JT_INODE),
        inode_val(INO_ROOT, INO_ROOT, 0x8000, 0, [(4, 2, b'root\0')]))
    for name, ino in ((b'plain.bin', INO_A), (b'inline9.txt', INO_B),
                      (b'rsrc4.bin', INO_C), (b'dstream9.txt', INO_D)):
        add(INO_ROOT, JT_DIR_REC, dirrec_key(INO_ROOT, name),
            struct.pack('<QQH', ino, 1700000000, 4))

    add(INO_A, JT_INODE, jkey(INO_A, JT_INODE),
        inode_val(INO_A, INO_ROOT, 0x8000, 0,
                  [(4, 2, b'plain.bin\0'), (8, 0x20, dstream_xfield(len(content_a), len(content_a)))]))
    add(INO_A, JT_DSTREAM_ID, jkey(INO_A, JT_DSTREAM_ID), struct.pack('<I', 1))
    add(INO_A, JT_FILE_EXTENT, fext_rec_key(INO_A, 0), fext_rec_val(len(content_a), PLAIN_PA))

    add(INO_B, JT_INODE, jkey(INO_B, JT_INODE),
        inode_val(INO_B, INO_ROOT, 0x48000, len(payload_b), [(4, 2, b'inline9.txt\0')]))
    add(INO_B, JT_XATTR, xattr_key(INO_B, b'com.apple.decmpfs'),
        xattr_val(2, decmpfs_inline(9, len(payload_b), payload_b)))

    add(INO_C, JT_INODE, jkey(INO_C, JT_INODE),
        inode_val(INO_C, INO_ROOT, 0x44000, len(content_c), [(4, 2, b'rsrc4.bin\0')]))
    add(INO_C, JT_XATTR, xattr_key(INO_C, b'com.apple.ResourceFork'),
        xattr_val(1, j_xattr_dstream(XOBJ_C, len(blob_c), alloced_c)))
    add(INO_C, JT_XATTR, xattr_key(INO_C, b'com.apple.decmpfs'),
        xattr_val(2, decmpfs_inline(4, len(content_c), None)))

    add(INO_D, JT_INODE, jkey(INO_D, JT_INODE),
        inode_val(INO_D, INO_ROOT, 0x48000, len(payload_d), [(4, 2, b'dstream9.txt\0')]))
    add(INO_D, JT_XATTR, xattr_key(INO_D, b'com.apple.decmpfs'),
        xattr_val(1, j_xattr_dstream(XOBJ_D, len(blob_d), alloced_d)))

    add(XOBJ_C, JT_FILE_EXTENT, fext_rec_key(XOBJ_C, 0), fext_rec_val(alloced_c, RF_PA))
    add(XOBJ_D, JT_FILE_EXTENT, fext_rec_key(XOBJ_D, 0), fext_rec_val(alloced_d, DS9_PA))

    recs.sort(key=lambda r: r[0])
    flat = [(k, v) for _, k, v in recs]

    # ---- fs tree: root (level 1) -> 2 leaves
    split = 11
    leaf1, leaf2 = flat[:split], flat[split:]
    b_leaf1 = build_node(leaf1, 0, False, obj=(LEAF1_OID, XID, 0x2, 0x0e), footer=None)
    b_leaf2 = build_node(leaf2, 0, False, obj=(LEAF2_OID, XID, 0x2, 0x0e), footer=None)
    root_recs = [(leaf1[0][0], struct.pack('<Q', LEAF1_OID)),
                 (leaf2[0][0], struct.pack('<Q', LEAF2_OID))]
    lk = max(len(k) for k, _ in flat)
    lv = max(len(v) for _, v in flat)
    b_root = build_node(root_recs, 1, True, obj=(ROOT_OID, XID, 0x2, 0x0e),
                        footer=(66, BS, 0, 0, lk, lv, len(flat), 3))

    # ---- extentref tree (physical, var KV, key 8, val 20)
    erefs = sorted([(PLAIN_PA, len(content_a) // BS, INO_A),
                    (RF_PA, alloced_c // BS, XOBJ_C),
                    (DS9_PA, alloced_d // BS, XOBJ_D)])
    eref_recs = [(jkey(pbn, JT_EXTENT), struct.pack('<QQI', nblk, owner, 1))
                 for pbn, nblk, owner in erefs]
    b_extref = build_node(eref_recs, 0, True, obj=(EXTREF_PA, XID, 0x40000002, 0x0f),
                          footer=(82, BS, 0, 0, 8, 20, len(eref_recs), 1))

    # ---- snap_meta tree (physical, var KV, empty)
    b_snapmeta = build_node([], 0, True, obj=(SNAPMETA_PA, XID, 0x40000002, 0x10),
                            footer=(82, BS, 0, 0, 0, 0, 0, 1))

    # ---- block accounting
    used = {0}
    used |= set(range(DESC_BASE, DESC_BASE + DESC_BLOCKS))
    used |= set(range(DATA_BASE, DATA_BASE + DATA_BLOCKS))
    used |= {OMAP_C_PA, OMAP_C_TREE_PA, VOL_SB_PA, OMAP_V_PA, OMAP_V_TREE_PA}
    used |= {FS_ROOT_PA, FS_LEAF1_PA, FS_LEAF2_PA, EXTREF_PA, SNAPMETA_PA}
    used |= {CIB_PA, BITMAP_PA, IPBM_PA}
    used |= set(range(IP_BASE, IP_BASE + IP_BLOCKS))
    used |= set(range(PLAIN_PA, PLAIN_PA + len(content_a) // BS))
    used |= set(range(RF_PA, RF_PA + alloced_c // BS))
    used |= set(range(DS9_PA, DS9_PA + alloced_d // BS))
    free_count = NB - len(used)

    # ---- objects
    uuid = bytes(range(16))
    blocks[0] = nx_block(XID, uuid)
    maps = [(0x80000011, 0, 0x401, REAPER_PA), (0x80000012, 0, 0xe29c, REAPLIST_PA),
            (0x80000005, 0, 0xe29d, SPACEMAN_PA), (0x80000002, 0x9, 0xe29e, FQMAIN_PA),
            (0x80000002, 0x9, 0xe29f, FQIP_PA)]
    blocks[DESC_BASE] = cpm_block(DESC_BASE, XID, maps)
    blocks[DESC_BASE + 1] = nx_block(XID, uuid)
    blocks[REAPER_PA] = build_reaper(0x401, XID, 0x80000011, 0x200)
    blocks[REAPLIST_PA] = build_reaper(0xe29c, XID, 0x80000012, 0x200)
    blocks[SPACEMAN_PA] = spaceman_block(0xe29d, XID, free_count, 0xe29f, 0xe29e,
                                         IP_BASE, IP_BLOCKS, IPBM_PA, 1)
    blocks[FQMAIN_PA] = build_fq_node(0xe29e, XID)
    blocks[FQIP_PA] = build_fq_node(0xe29f, XID)
    blocks[OMAP_C_PA] = omap_obj(OMAP_C_PA, XID, OMAP_C_TREE_PA, flags=1)
    blocks[OMAP_C_TREE_PA] = build_omap_tree(OMAP_C_TREE_PA, XID,
                                             [(VOL_OID, XID, 0, BS, VOL_SB_PA)])
    blocks[VOL_SB_PA] = vol_sb(xid=XID, incompat=incompat, alloc_count=14,
                               omap_oid=OMAP_V_PA, root_tree_oid=ROOT_OID,
                               extentref_tree_oid=EXTREF_PA, snap_meta_tree_oid=SNAPMETA_PA,
                               next_obj_id=0x3000, num_files=4, num_dirs=1,
                               uuid=bytes(range(16, 32)), role=1, root_to_xid=0,
                               snap_meta_ext_oid=0, integrity_meta_oid=0,
                               fext_tree_oid=0)
    blocks[OMAP_V_PA] = omap_obj(OMAP_V_PA, XID, OMAP_V_TREE_PA)
    blocks[OMAP_V_TREE_PA] = build_omap_tree(OMAP_V_TREE_PA, XID,
                                             [(ROOT_OID, XID, 0, BS, FS_ROOT_PA),
                                              (LEAF1_OID, XID, 0, BS, FS_LEAF1_PA),
                                              (LEAF2_OID, XID, 0, BS, FS_LEAF2_PA)])
    blocks[FS_ROOT_PA] = b_root
    blocks[FS_LEAF1_PA] = b_leaf1
    blocks[FS_LEAF2_PA] = b_leaf2
    blocks[EXTREF_PA] = b_extref
    blocks[SNAPMETA_PA] = b_snapmeta
    blocks[CIB_PA] = cib_block(CIB_PA, XID, NB, free_count, BITMAP_PA)
    bm = bytearray(BS)
    for p in used:
        bm[p >> 3] |= 1 << (p & 7)
    blocks[BITMAP_PA] = bytes(bm)
    blocks[IPBM_PA] = bytes(BS)

    def put_blob(paddr, data):
        for i in range(0, len(data), BS):
            blk = bytearray(BS)
            chunk = data[i:i + BS]
            blk[:len(chunk)] = chunk
            blocks[paddr + i // BS] = bytes(blk)

    put_blob(PLAIN_PA, content_a)
    put_blob(RF_PA, blob_c)
    put_blob(DS9_PA, blob_d)

    img = bytearray(NB * BS)
    for pa, data in blocks.items():
        assert len(data) == BS, (pa, len(data))
        img[pa * BS:(pa + 1) * BS] = data
    with open(path, 'wb') as fh:
        fh.write(img)

    # ---- expectations
    def chunks_of(content):
        out = []
        for lba in range(0, len(content), 0x4000):
            seg = content[lba:lba + 0x4000]
            hlen = (len(seg) + BS - 1) // BS
            padded = seg + b'\0' * (hlen * BS - len(seg))
            out.append((lba, hlen, hashlib.sha256(padded).hexdigest()))
        return out

    fi = {}                                     # objid -> [(lba, hlen, hash)]
    fi[INO_A] = chunks_of(content_a)
    fi[XOBJ_C] = chunks_of(content_c)
    fi[XOBJ_D] = chunks_of(blob_d)
    fi_inline_b = chunks_of(payload_b)         # optional (measured cryptex: none)
    return {'path': path, 'free_count': free_count, 'used': used, 'fs_records': len(flat),
                'extents': [(INO_A, 0, len(content_a), PLAIN_PA),
                         (XOBJ_C, 0, alloced_c, RF_PA),
                         (XOBJ_D, 0, alloced_d, DS9_PA)],
                'file_info': fi, 'file_info_inline_b': fi_inline_b,
                'content_a': content_a, 'content_c': content_c, 'payload_d': payload_d,
                'payload_b': payload_b, 'blob_c': blob_c, 'blob_d': blob_d}


# ------------------------------------------------------------------ own parsers (stdlib)
def parse_node(b, ks=0, vs=0):
    flags, level, nkeys = struct.unpack_from('<HHI', b, 0x20)
    ts_off, ts_len = struct.unpack_from('<HH', b, 0x28)
    is_root = bool(flags & BTN_ROOT)
    is_leaf = bool(flags & BTN_LEAF)
    fixed = bool(flags & BTN_FIXED)
    toc_off = 56 + ts_off
    keys_start = toc_off + ts_len
    vals_end = BS - (40 if is_root else 0)
    info = None
    if is_root:
        info = struct.unpack_from('<IIIIIIQQ', b, vals_end)
        if fixed:
            ks, vs = info[2], info[3]
    entries = []
    for i in range(nkeys):
        if fixed:
            koff, voff = struct.unpack_from('<HH', b, toc_off + 4 * i)
            klen = ks
            vlen = vs if is_leaf else 8
        else:
            koff, klen, voff, vlen = struct.unpack_from('<HHHH', b, toc_off + 8 * i)
        k = bytes(b[keys_start + koff:keys_start + koff + klen])
        v = bytes(b[vals_end - voff:vals_end - voff + vlen]) if vlen else b''
        entries.append((k, v))
    return {'flags': flags, 'level': level, 'nkeys': nkeys, 'is_root': is_root, 'is_leaf': is_leaf,
                'fixed': fixed, 'hashed': bool(flags & BTN_HASHED),
                'noheader': bool(flags & BTN_NOHEADER), 'info': info, 'entries': entries}


def read_img_blocks(path):
    with open(path, 'rb') as fh:
        return fh.read()


def parse_omap_obj(b):
    d: dict[str, int] = dict(zip(('om_flags', 'om_snap_count', 'om_tree_type', 'om_snapshot_tree_type'),
                 struct.unpack_from('<IIII', b, 0x20), strict=True))
    d['om_tree_oid'], d['om_snapshot_tree_oid'], d['om_most_recent_snap'] = \
        struct.unpack_from('<QQQ', b, 0x30)
    d['oid'], d['xid'] = struct.unpack_from('<QQ', b, 8)
    return d


def walk_omap(data, omap_pa):
    b = data[omap_pa * BS:(omap_pa + 1) * BS]
    o = parse_omap_obj(b)
    m = {}

    def rec(pa):
        n = parse_node(data[pa * BS:(pa + 1) * BS], 16, 16)
        if n['is_leaf']:
            for k, v in n['entries']:
                oid, xid = struct.unpack_from('<QQ', k, 0)
                fl, sz, p = struct.unpack_from('<IIQ', v, 0)
                if oid not in m or xid > m[oid][0]:
                    m[oid] = (xid, fl, sz, p)
        else:
            for k, v in n['entries']:
                rec(struct.unpack_from('<Q', v, 0)[0])
    rec(o['om_tree_oid'])
    return o, m


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def read_volsb(b):
    f = {}
    f['oid'], f['xid'], f['type'], f['subtype'] = struct.unpack_from('<QQII', b, 8)
    f['features'], f['ro_compat'], f['incompat'] = struct.unpack_from('<QQQ', b, 0x28)
    f['root_tree_type'], f['extentref_tree_type'], f['snap_meta_tree_type'] = \
        struct.unpack_from('<III', b, 0x74)
    (f['omap_oid'], f['root_tree_oid'], f['extentref_tree_oid'],
     f['snap_meta_tree_oid']) = struct.unpack_from('<QQQQ', b, 0x80)
    f['next_obj_id'] = struct.unpack_from('<Q', b, 0xb0)[0]
    f['num_snapshots'] = struct.unpack_from('<Q', b, 0xd8)[0]
    f['name'] = b[0x2c0:0x3c0].split(b'\0')[0].decode('utf-8', 'replace')
    f['role'] = struct.unpack_from('<H', b, 0x3c4)[0]
    f['root_to_xid'] = struct.unpack_from('<Q', b, 0x3c8)[0]
    f['snap_meta_ext_oid'] = struct.unpack_from('<Q', b, 0x3e8)[0]
    f['integrity_meta_oid'] = struct.unpack_from('<Q', b, 0x400)[0]
    f['fext_tree_oid'] = struct.unpack_from('<Q', b, 0x408)[0]
    f['fext_tree_type'] = struct.unpack_from('<I', b, 0x410)[0]
    return f


def load_vol(path):
    """Read nx + container omap + volume sb + volume omap of an image."""
    data = read_img_blocks(path)
    nx = {'xid': struct.unpack_from('<Q', data, 16)[0],
              'block_size': struct.unpack_from('<I', data, 0x24)[0],
              'block_count': struct.unpack_from('<Q', data, 0x28)[0],
              'incompat': struct.unpack_from('<Q', data, 0x40)[0],
              'omap_oid': struct.unpack_from('<Q', data, 0xa0)[0],
              'max_fs': struct.unpack_from('<I', data, 0xb4)[0]}
    fs_oids = struct.unpack_from(f"<{min(nx['max_fs'], 64)}Q", data, 0xb8)
    comap_obj, comap = walk_omap(data, nx['omap_oid'])
    sbpa = comap[fs_oids[0]][3]
    sb = read_volsb(data[sbpa * BS:(sbpa + 1) * BS])
    vomap_obj, vomap = walk_omap(data, sb['omap_oid'])
    return {'data': data, 'nx': nx, 'fs_oids': fs_oids, 'comap_obj': comap_obj, 'comap': comap,
                'sbpa': sbpa, 'sb': sb, 'vomap_obj': vomap_obj, 'vomap': vomap}


def sealed_report(path):
    """Walk a sealed image's hashed fs tree + fext tree. Returns a report dict."""
    L = load_vol(path)
    data, sb, vomap = L['data'], L['sb'], L['vomap']
    rep = {'sb': sb, 'errors': []}
    rep['incompat'] = sb['incompat']
    rep['im_oid'] = sb['integrity_meta_oid']
    rep['fext_oid'] = sb['fext_tree_oid']
    rep['root_oid'] = sb['root_tree_oid']
    if sb['integrity_meta_oid'] not in vomap:
        rep['errors'].append('integrity_meta_oid not in volume omap')
        return rep
    impa = vomap[sb['integrity_meta_oid']][3]
    im = data[impa * BS:(impa + 1) * BS]
    rep['im_checksum_ok'] = cksum_ok(im)
    ver, flags, htype, hoff = struct.unpack_from('<IIII', im, 0x20)
    rep['im'] = {'version': ver, 'flags': flags, 'hash_type': htype, 'root_hash_offset': hoff,
                     'broken_xid': struct.unpack_from('<Q', im, 0x30)[0],
                     'oid': struct.unpack_from('<Q', im, 8)[0],
                     'xid': struct.unpack_from('<Q', im, 16)[0],
                     'type': struct.unpack_from('<I', im, 24)[0]}
    rep['root_hash'] = im[hoff:hoff + 32].hex()
    rep['im_tail_zero'] = all(x == 0 for x in im[hoff + 32:BS])
    rep['im_reserved_zero'] = all(x == 0 for x in im[0x38:0x80])

    root_oid = sb['root_tree_oid']
    if root_oid not in vomap:
        rep['errors'].append('root_tree_oid not in volume omap')
        return rep
    root_pa = vomap[root_oid][3]
    root_block = data[root_pa * BS:(root_pa + 1) * BS]
    rep['root_hash_ok'] = hashlib.sha256(root_block).hexdigest() == rep['root_hash']
    rep['root_pa'] = root_pa

    recs = []
    stats = {'nodes': 0, 'hashes_ok': 0, 'hashes_bad': 0, 'levels': {}}
    seen = set()

    def walk(oid, expect):
        e = vomap.get(oid)
        if e is None:
            rep['errors'].append(f'missing node oid {oid:#x}')
            return
        pa = e[3]
        b = data[pa * BS:(pa + 1) * BS]
        h = hashlib.sha256(b).digest()
        stats['nodes'] += 1
        if expect is not None:
            if h == expect:
                stats['hashes_ok'] += 1
            else:
                stats['hashes_bad'] += 1
                rep['errors'].append(f'node hash mismatch oid {oid:#x} pa {pa:#x}')
        if oid in seen:
            rep['errors'].append(f'cycle {oid:#x}')
            return
        seen.add(oid)
        n = parse_node(b)
        stats['levels'][n['level']] = stats['levels'].get(n['level'], 0) + 1
        if not (n['hashed'] and n['noheader']):
            rep['errors'].append(f'node {oid:#x} missing HASHED|NOHEADER')
        if b[:32] != b'\0' * 32:
            rep['errors'].append(f'node {oid:#x} first 32 bytes not zero')
        if n['level'] == 0:
            for k, v in n['entries']:
                recs.append((k, v))
        else:
            for k, v in n['entries']:
                raw = struct.unpack_from('<Q', v, 0)[0]
                walk((root_oid + raw) & 0xffffffffffffffff, v[8:40])

    walk(root_oid, bytes.fromhex(rep['root_hash']))
    rep['tree'] = stats
    rep['records'] = recs

    # fext tree
    fext = {}
    fext_oid = sb['fext_tree_oid']
    rep['fext'] = {'entries': 0, 'nodes': 0, 'oid': fext_oid}
    if fext_oid:
        fb = data[fext_oid * BS:(fext_oid + 1) * BS]
        rep['fext']['checksum_ok'] = cksum_ok(fb)
        rep['fext']['oid_ok'] = struct.unpack_from('<Q', fb, 8)[0] == fext_oid
        rep['fext']['type_ok'] = (struct.unpack_from('<I', fb, 24)[0] == 0x40000002 and
                                  struct.unpack_from('<I', fb, 28)[0] == 0x1f)

        def frec(pa, ti):
            nb = data[pa * BS:(pa + 1) * BS]
            n = parse_node(nb, *(ti or (0, 0)))
            rep['fext']['nodes'] += 1
            if n['info']:
                ti = (n['info'][2], n['info'][3])
            if n['is_leaf']:
                for k, v in n['entries']:
                    priv, laddr = struct.unpack_from('<QQ', k, 0)
                    lf, pbn = struct.unpack_from('<QQ', v, 0)
                    fext.setdefault(priv, []).append((laddr, lf & 0xffffffffffff, pbn))
                    rep['fext']['entries'] += 1
            else:
                for k, v in n['entries']:
                    frec(struct.unpack_from('<Q', v, 0)[0], ti)
        frec(fext_oid, None)
    rep['fext_map'] = fext

    # classify fs records
    fi = {}
    types = {}
    n_extent = 0
    for k, v in recs:
        kv = struct.unpack_from('<Q', k, 0)[0]
        jt = kv >> 60
        objid = kv & 0x0fffffffffffffff
        types[jt] = types.get(jt, 0) + 1
        if jt == JT_FILE_EXTENT:
            n_extent += 1
        elif jt == JT_FILE_INFO:
            lba = struct.unpack_from('<Q', k, 8)[0] & 0x00ffffffffffffff
            hlen, hs = struct.unpack_from('<HB', v, 0)
            fi.setdefault(objid, []).append((lba, hlen, v[3:3 + hs].hex()))
    rep['record_types'] = types
    rep['n_extent'] = n_extent
    rep['file_info'] = fi
    return rep


def run(cmd, cwd, timeout=300):
    t0 = time.time()
    p = subprocess.run(cmd, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=timeout, check=False)
    return p.returncode, p.stdout.decode('utf-8', 'replace'), time.time() - t0


def sealer_cmd(inp, out, js=None):
    cmd = [PY, SEALER, '--in', inp, '--out', out]
    if js:
        cmd += ['--json', js]
    return cmd


JT_SNAP_NAME = 11
TMP = ''
SEALED = {}


def setUpModule():
    global TMP
    TMP = tempfile.mkdtemp(prefix='apfs-seal-test-')


def tearDownModule():
    if TMP:
        shutil.rmtree(TMP, ignore_errors=True)


def fresh_dir(name):
    d = os.path.join(TMP, name)
    os.makedirs(d, exist_ok=True)
    return d


def do_seal():
    if SEALED:
        return SEALED
    if not os.path.exists(SEALER):
        raise unittest.SkipTest(f'sealer not present at {SEALER}')
    d = os.path.join(TMP, 'seal')
    os.makedirs(d, exist_ok=True)
    syn = os.path.join(d, 'syn.img')
    out = os.path.join(d, 'syn_sealed.img')
    js = os.path.join(d, 'out.json')
    exp = build_image(syn)
    before = sha256_file(syn)
    rc, log, dt = run(sealer_cmd(syn, out, js), cwd=d)
    SEALED.update(dir=d, syn=syn, out=out, js=js, exp=exp, sha_before=before,
                  rc=rc, log=log, dt=dt)
    return SEALED


def snap_meta_records(path):
    """All (key, value) records of the sealed volume's snap_meta tree."""
    L = load_vol(path)
    data, sb = L['data'], L['sb']
    root = sb['snap_meta_tree_oid']
    recs = []
    if not root:
        return recs
    seen = set()

    def walk(pa):
        if pa in seen:
            return
        seen.add(pa)
        n = parse_node(data[pa * BS:(pa + 1) * BS])
        if n['is_leaf']:
            recs.extend(n['entries'])
        else:
            for _k, v in n['entries']:
                walk(struct.unpack_from('<Q', v, 0)[0])

    walk(root)
    return recs


class TestGenerator(unittest.TestCase):
    def test_generator(self):
        d = fresh_dir('gen')
        p = os.path.join(d, 'syn.img')
        exp = build_image(p)
        assert os.path.getsize(p) == NB * BS
        L = load_vol(p)
        data, nx, sb = L['data'], L['nx'], L['sb']
        assert nx['block_size'] == BS and nx['block_count'] == NB
        assert data[0x20:0x24] == b'NXSB' and cksum_ok(data[:BS])
        # checkpoint ring: cpm + nx copy, both checksummed, mapped blocks valid
        cpm = data[DESC_BASE * BS:(DESC_BASE + 1) * BS]
        assert cksum_ok(cpm) and struct.unpack_from('<I', cpm, 0x20)[0] == 1
        cnt = struct.unpack_from('<I', cpm, 0x24)[0]
        for i in range(cnt):
            t, _st, _sz, _pad, _fsoid, oid, pa = struct.unpack_from('<IIIIQQQ', cpm, 0x28 + 40 * i)
            blk = data[pa * BS:(pa + 1) * BS]
            assert cksum_ok(blk), ('cpm mapped block checksum', hex(pa))
            assert struct.unpack_from('<I', blk, 24)[0] == t, ('cpm type mismatch', hex(pa))
            assert struct.unpack_from('<Q', blk, 8)[0] == oid, ('cpm oid mismatch', hex(pa))
        nxc = data[(DESC_BASE + 1) * BS:(DESC_BASE + 2) * BS]
        assert cksum_ok(nxc) and struct.unpack_from('<Q', nxc, 16)[0] == XID
        # volume superblock
        assert cksum_ok(data[L['sbpa'] * BS:(L['sbpa'] + 1) * BS])
        assert data[L['sbpa'] * BS + 0x20:L['sbpa'] * BS + 0x24] == b'APSB'
        assert sb['incompat'] == 0x8, hex(sb['incompat'])
        assert sb['integrity_meta_oid'] == 0 and sb['fext_tree_oid'] == 0
        assert sb['fext_tree_type'] == 0x40000002
        assert sb['name'] == 'TestSeal' and sb['root_to_xid'] == 0 and sb['num_snapshots'] == 0
        # volume omap -> fs tree
        assert set(L['vomap']) == {ROOT_OID, LEAF1_OID, LEAF2_OID}
        root = parse_node(data[L['vomap'][ROOT_OID][3] * BS:(L['vomap'][ROOT_OID][3] + 1) * BS])
        assert root['is_root'] and root['level'] == 1 and root['nkeys'] == 2
        assert not root['hashed'] and not root['noheader']
        flat = []
        for k, v in root['entries']:
            child = struct.unpack_from('<Q', v, 0)[0]
            nb = data[L['vomap'][child][3] * BS:(L['vomap'][child][3] + 1) * BS]
            n = parse_node(nb)
            assert n['level'] == 0 and n['is_leaf'] and not n['hashed']
            assert n['entries'][0][0] == k, 'root separator key != child first key'
            flat.extend(n['entries'])
        types = {}
        for k, v in flat:
            jt = struct.unpack_from('<Q', k, 0)[0] >> 60
            types[jt] = types.get(jt, 0) + 1
        assert len(flat) == 17, len(flat)
        assert types == {JT_INODE: 5, JT_XATTR: 4, JT_DIR_REC: 4, JT_DSTREAM_ID: 1,
                         JT_FILE_EXTENT: 3}, types
        keys = [(struct.unpack_from('<Q', k, 0)[0] & 0x0fffffffffffffff,
                 struct.unpack_from('<Q', k, 0)[0] >> 60, k[8:]) for k, _ in flat]
        assert keys == sorted(keys), 'fs tree records not in j-key order'
        # extentref + snap_meta trees
        er = parse_node(data[EXTREF_PA * BS:(EXTREF_PA + 1) * BS])
        assert er['is_root'] and er['is_leaf'] and er['nkeys'] == 3
        for k, v in er['entries']:
            assert struct.unpack_from('<Q', k, 0)[0] >> 60 == JT_EXTENT
            assert len(v) == 20
        sm = parse_node(data[SNAPMETA_PA * BS:(SNAPMETA_PA + 1) * BS])
        assert sm['is_root'] and sm['is_leaf'] and sm['nkeys'] == 0
        assert struct.unpack_from('<I', data, SNAPMETA_PA * BS + 28)[0] == 0x10
        # spaceman / CIB / bitmap consistency
        smb = data[SPACEMAN_PA * BS:(SPACEMAN_PA + 1) * BS]
        assert cksum_ok(smb)
        bc, cc, cibc, _cabc, fc = struct.unpack_from('<QQIIQ', smb, 0x30)
        assert bc == NB and cc == 1 and cibc == 1 and fc == exp['free_count']
        bm = data[BITMAP_PA * BS:(BITMAP_PA + 1) * BS]
        pop = sum((b).bit_count() for b in bm)
        assert pop == len(exp['used']) and pop + fc == NB
        cib = data[CIB_PA * BS:(CIB_PA + 1) * BS]
        assert cksum_ok(cib)
        _, _, ci_bc, ci_fc, ci_bm = struct.unpack_from('<QQIIQ', cib, 0x28)
        assert ci_bc == NB and ci_fc == fc and ci_bm == BITMAP_PA
        for pa in exp['used']:
            assert (bm[pa >> 3] >> (pa & 7)) & 1, ('used block not marked allocated', hex(pa))
        # every used block that carries an object passes its checksum
        for pa in sorted(exp['used']):
            blk = data[pa * BS:(pa + 1) * BS]
            if struct.unpack_from('<I', blk, 24)[0] & 0x80000000:
                assert cksum_ok(blk), ('object checksum bad', hex(pa))
        # decmpfs payloads decode back to the expected content
        assert decode_rsrc_blob(exp['blob_c'], len(exp['content_c'])) == exp['content_c']
        assert exp['blob_d'][:4] == FPMC and exp['blob_d'][17:] == exp['payload_d']
        assert len(exp['blob_d']) == 17 + len(exp['payload_d'])
        hdr = exp['blob_c'][:16]
        total = struct.unpack_from('>I', hdr, 4)[0]
        assert struct.unpack_from('>IIII', hdr, 0)[:2] == (256, total)
        assert total + 50 == len(exp['blob_c'])


class TestSealed(unittest.TestCase):
    def test_seal_exit_and_output(self):
        S = do_seal()
        self.assertEqual(S['rc'], 0, f"sealer exit {S['rc']}:\n{S['log'][-3000:]}")
        self.assertTrue(os.path.exists(S['out']), 'no output file')
        self.assertEqual(os.path.getsize(S['out']), NB * BS)

    def test_same_input_gives_same_image(self):
        S = do_seal()
        out = os.path.join(fresh_dir('again'), 'sealed.img')
        with patch.object(apfs_seal.time, 'time', return_value=4102444800.0):
            apfs_seal.main(['--in', S['syn'], '--out', out])
        self.assertEqual(sha256_file(out), sha256_file(S['out']))

    def test_input_unchanged(self):
        S = do_seal()
        self.assertEqual(sha256_file(S['syn']), S['sha_before'], 'input image was modified')

    def test_no_stray_files(self):
        S = do_seal()
        got = sorted(os.listdir(S['dir']))
        self.assertEqual(got, ['out.json', 'syn.img', 'syn_sealed.img'],
                         f'stray/missing files: {got}')

    def test_summary_json(self):
        S = do_seal()
        self.assertTrue(os.path.exists(S['js']), 'no --json file written')
        with open(S['js']) as fh:
            j = json.load(fh)
        self.assertIsInstance(j, dict)
        self.assertGreaterEqual(len(j), 3, f'summary json has {len(j)} keys: {sorted(j)}')
        ints = set()

        def collect(o):
            if isinstance(o, dict):
                for v in o.values():
                    collect(v)
            elif isinstance(o, list):
                for v in o:
                    collect(v)
            elif isinstance(o, int) and not isinstance(o, bool):
                ints.add(o)
        collect(j)
        n_fi = sum(len(v) for v in S['exp']['file_info'].values())
        ok_counts = {n_fi, n_fi + len(S['exp']['file_info_inline_b'])}
        self.assertTrue(ints & ok_counts,
                        f'summary json does not report the FILE_INFO count {sorted(ok_counts)}; ints={sorted(ints)[:20]} keys={sorted(j)}')

    def test_summary_feeds_device_tree(self):
        from unixnu.devicetree import sealed_volume_properties
        S = do_seal()
        with open(S['js']) as fh:
            summary = json.load(fh)
        properties = dict(sealed_volume_properties(S['js'], summary['volume_uuid']))
        root_hash = bytes.fromhex(sealed_report(S['out'])['root_hash'])
        self.assertEqual(properties['system-volume-auth-blob'][16:48], root_hash)
        self.assertEqual(properties['root-snapshot-name'],
                         b'com.apple.os.update-%x\0' % NEXT_XID)

    def test_verify_rejects_unsealed(self):
        res = apfs_verify.verify_image(do_seal()['syn'])
        self.assertFalse(res['ok'])
        self.assertIn('is not sealed', ' '.join(res['errors']))

    def test_verify_sealed(self):
        S = do_seal()
        rep = sealed_report(S['out'])
        vd = fresh_dir('verify')
        jpath = os.path.join(vd, 'verify.json')
        rc, log, _dt = run([PY, VERIFIER, S['out'], '--json', jpath, '--quiet'], cwd=vd)
        self.assertEqual(rc, 0, f'apfs_verify exit {rc}:\n{log[-2000:]}')
        self.assertTrue(os.path.exists(jpath), f'apfs_verify wrote no json:\n{log[-2000:]}')
        with open(jpath) as fh:
            res = json.load(fh)
        self.assertTrue(res.get('ok'), 'apfs_verify errors: {}'.format(res.get('errors')))
        self.assertEqual(res.get('errors'), [])
        self.assertTrue(res['volumes'], 'no volumes in verify result: {}'.format(res.get('errors')))
        v = res['volumes'][0]
        self.assertEqual(v['integrity_meta']['root_hash'], rep['root_hash'])
        self.assertIs(v['fsroot_tree']['root_hash_ok'], True)
        self.assertEqual(v['fsroot_tree']['hashes_bad'], 0)
        self.assertEqual(v['fsroot_tree']['hashes_ok'], rep['tree']['nodes'])
        self.assertTrue(v['fext_tree']['header_oid_ok'] and v['fext_tree']['type_ok'])
        self.assertTrue(v['fext_tree']['fletcher64_ok'])
        self.assertEqual(v['fext_tree']['entries'], len(S['exp']['extents']))
        self.assertGreaterEqual(v['file_info']['verified'], len(S['exp']['file_info'][INO_A]))
        self.assertEqual(v['file_info']['mismatched'], 0)

    def test_apfs_verify_image_ok(self):
        S = do_seal()
        res = apfs_verify.verify_image(S['out'])
        rep = sealed_report(S['out'])
        self.assertTrue(res.get('ok'), 'verify_image not ok: {}'.format(res.get('errors')))
        self.assertEqual(res.get('errors'), [])
        self.assertEqual(res.get('root_hash'), rep['root_hash'])
        c = res['counts']
        self.assertEqual(c['nodes'], rep['tree']['nodes'])
        self.assertEqual(c['hashes_bad'], 0)
        self.assertEqual(c['hashes_ok'], rep['tree']['nodes'])
        self.assertEqual(c['fext_entries'], len(S['exp']['extents']))
        self.assertEqual(c['file_info_mismatched'], 0)
        self.assertEqual(c['file_info_verified'], c['file_info_records'])
        self.assertGreaterEqual(c['file_info_verified'], len(S['exp']['file_info'][INO_A]))

    def test_sealed_tree(self):
        S = do_seal()
        exp = S['exp']
        rep = sealed_report(S['out'])
        self.assertFalse(rep['errors'], rep['errors'][:5])
        self.assertEqual(rep['incompat'], 0x28, hex(rep['incompat']))
        self.assertTrue(rep['root_hash_ok'], 'integrity_meta root hash != sha256(root node block)')
        self.assertTrue(rep['im_checksum_ok'] and rep['im_reserved_zero'] and rep['im_tail_zero'])
        self.assertIn(rep['im']['version'], (1, 2))
        self.assertEqual(rep['im']['hash_type'], 1)
        self.assertEqual(rep['im']['root_hash_offset'], 0x80)
        self.assertEqual(rep['im']['flags'], 0)
        self.assertEqual(rep['im']['broken_xid'], 0)
        self.assertEqual(rep['tree']['hashes_bad'], 0)
        self.assertEqual(rep['n_extent'], 0,
                         f"{rep['n_extent']} FILE_EXTENT records left in the sealed fs tree")
        # FILE_INFO hashes must equal sha256 of the 16 KiB logical chunks
        fi = rep['file_info']
        for objid, want in exp['file_info'].items():
            got = sorted(fi.get(objid, []))
            w = sorted((lba, hlen, h) for lba, hlen, h in want)
            self.assertEqual(got, w, f'FILE_INFO mismatch for objid {objid:#x}')
        # type 9 inline: measured cryptex has 0 FILE_INFO records for these; accept
        # either 0 or a record carrying the correct hash.
        inline = sorted(fi.get(INO_B, []))
        if inline:
            self.assertEqual(inline, sorted(exp['file_info_inline_b']),
                             f'inline type 9 hash wrong: {inline}')
        extra = set(fi) - set(exp['file_info']) - {INO_B}
        self.assertFalse(extra, 'FILE_INFO records for unexpected objids: %s'
                         % [hex(x) for x in extra])

    def test_fext_tree(self):
        S = do_seal()
        rep = sealed_report(S['out'])
        fx = rep['fext']
        self.assertEqual(fx['oid'], rep['fext_oid'])
        self.assertTrue(fx['oid'], 'apfs_fext_tree_oid not set')
        self.assertTrue(fx['checksum_ok'] and fx['oid_ok'] and fx['type_ok'], fx)
        self.assertEqual(fx['entries'], len(S['exp']['extents']), fx)
        # each original FILE_EXTENT maps to the same (private_id, logical_addr) -> paddr
        for objid, laddr, length, paddr in S['exp']['extents']:
            ents = rep['fext_map'].get(objid, [])
            self.assertTrue(ents, f'no fext entry for objid {objid:#x}')
            for off in range(0, length, BS):
                got = None
                for eladdr, elen, epbn in ents:
                    if eladdr <= laddr + off < eladdr + elen:
                        got = epbn + (laddr + off - eladdr) // BS
                self.assertEqual(got, paddr + off // BS,
                                 f'fext map wrong for objid {objid:#x} offset {off}')

    def test_snapshot_findable_by_name_in_snap_meta_tree(self):
        S = do_seal()
        want = b'com.apple.os.update-%x' % NEXT_XID
        recs = snap_meta_records(S['out'])
        self.assertTrue(recs, 'snap_meta tree is empty')
        names = []
        metas = []
        for k, v in recs:
            ot = struct.unpack_from('<Q', k, 0)[0]
            typ, objid = ot >> 60, ot & 0x0fffffffffffffff
            if typ == JT_SNAP_NAME:
                nlen = struct.unpack_from('<H', k, 8)[0]
                name = k[10:10 + nlen].rstrip(b'\0')
                snap_xid = struct.unpack_from('<Q', v, 0)[0]
                names.append((name, snap_xid))
            elif typ == JT_SNAP_META:
                nlen = struct.unpack_from('<H', v, 48)[0]
                name = v[50:50 + nlen].rstrip(b'\0')
                metas.append((objid, name))
        self.assertIn((want, NEXT_XID), names,
                      f'SNAP_NAME {want!r} (xid {NEXT_XID}) not in snap_meta tree; '
                      f'names={names!r} metas={metas!r}')
        self.assertIn((NEXT_XID, want), metas,
                      f'SNAP_METADATA xid {NEXT_XID} name {want!r} not in snap_meta tree; '
                      f'metas={metas!r}')
        # the SNAP_NAME record no longer lives in the fs tree
        rep = sealed_report(S['out'])
        self.assertEqual(rep['record_types'].get(JT_SNAP_NAME, 0), 0,
                         'SNAP_NAME record still present in the fs tree')

    def test_decmpfs_xattr_dstream_layout(self):
        # File D: com.apple.decmpfs xattr held in a dstream (flags bit 0).
        # Observed in ios-14 kernel-final.log on 24B119: apfs.kext looks up
        # FILE_INFO keyed by the xattr stream objid and hashes the raw dstream
        # bytes stream[0:csize] zero-padded to block size (no 17-byte fpmc skip).
        S = do_seal()
        exp = S['exp']
        rep = sealed_report(S['out'])
        fi = rep['file_info']

        def chunks(content):
            out = []
            for lba in range(0, len(content), 0x4000):
                seg = content[lba:lba + 0x4000]
                hlen = (len(seg) + BS - 1) // BS
                padded = seg + b'\0' * (hlen * BS - len(seg))
                out.append((lba, hlen, hashlib.sha256(padded).hexdigest()))
            return out

        want = sorted(chunks(exp['blob_d']))
        got = sorted(fi.get(XOBJ_D, []))
        self.assertEqual(got, want,
                         'type 9 xattr dstream FILE_INFO must hash raw stream[0:csize]')
        # not the header-stripped payload
        stripped = sorted(chunks(exp['payload_d']))
        self.assertNotEqual(got, stripped,
                            'header-stripped payload was hashed instead of raw stream[0:csize]')
        # keyed by the xattr stream objid, not the inode
        self.assertEqual(fi.get(INO_D, []), [],
                         'type 9 xattr dstream FILE_INFO keyed by inode oid')
        # 16 KiB chunks, last one padded to a block
        self.assertEqual([c[0] for c in got], list(range(0, len(exp['blob_d']), 0x4000)))
        self.assertTrue(all(1 <= c[1] <= 4 for c in got), got)


class TestRefusal(unittest.TestCase):
    def test_refuse_out_exists(self):
        d = fresh_dir('out_exists')
        syn = os.path.join(d, 'syn.img')
        out = os.path.join(d, 'syn_sealed.img')
        build_image(syn)
        sentinel = b'EXISTING OUTPUT - MUST NOT BE TOUCHED'
        with open(out, 'wb') as fh:
            fh.write(sentinel)
        before = sha256_file(syn)
        rc, _log, _dt = run(sealer_cmd(syn, out), cwd=d)
        self.assertNotEqual(rc, 0, 'sealer accepted an existing --out (exit 0)')
        with open(out, 'rb') as fh:
            self.assertEqual(fh.read(), sentinel, 'existing --out was modified')
        self.assertEqual(sha256_file(syn), before, 'input modified on refusal')
        self.assertEqual(sorted(os.listdir(d)), ['syn.img', 'syn_sealed.img'],
                         'stray files after refusing existing --out')

    def test_refuse_out_eq_in(self):
        d = fresh_dir('out_eq_in')
        syn = os.path.join(d, 'syn.img')
        build_image(syn)
        before = sha256_file(syn)
        rc, _log, _dt = run(sealer_cmd(syn, syn), cwd=d)
        self.assertNotEqual(rc, 0, 'sealer accepted --out == --in (exit 0)')
        self.assertEqual(sha256_file(syn), before, 'input modified when --out == --in')

    def test_refuse_already_sealed(self):
        d = fresh_dir('sealed_in')
        syn = os.path.join(d, 'syn.img')
        out = os.path.join(d, 'syn_sealed.img')
        build_image(syn, incompat=0x28)
        before = sha256_file(syn)
        rc, _log, _dt = run(sealer_cmd(syn, out), cwd=d)
        self.assertNotEqual(rc, 0, 'sealer accepted a volume with incompat 0x28 (already sealed)')
        self.assertFalse(os.path.exists(out), 'output created on refusal')
        self.assertEqual(sha256_file(syn), before)

    def test_refuse_truncated(self):
        d = fresh_dir('trunc')
        syn = os.path.join(d, 'syn.img')
        out = os.path.join(d, 'syn_sealed.img')
        build_image(syn)
        with open(syn, 'rb') as fh:
            raw = fh.read()
        with open(syn, 'wb') as fh:
            fh.write(raw[:100 * BS])
        before = sha256_file(syn)
        rc, _log, _dt = run(sealer_cmd(syn, out), cwd=d)
        self.assertNotEqual(rc, 0, 'sealer accepted a truncated image')
        self.assertFalse(os.path.exists(out), 'output created on refusal')
        self.assertEqual(sha256_file(syn), before)

    def test_unreadable_image_is_reported(self):
        with patch('sys.stderr') as err, self.assertRaises(SystemExit) as stop:
            apfs_seal.open_image(fresh_dir('unreadable'))
        self.assertEqual(stop.exception.code, 1)
        self.assertIn('cannot open image', ''.join(call.args[0] for call in err.write.call_args_list))

    def test_refuse_missing_input(self):
        d = fresh_dir('missing')
        out = os.path.join(d, 'syn_sealed.img')
        rc, _log, _dt = run(sealer_cmd(os.path.join(d, 'nope.img'), out), cwd=d)
        self.assertNotEqual(rc, 0, 'sealer accepted a missing input')
        self.assertFalse(os.path.exists(out), 'output created on missing input')

    def test_no_partial_output_on_failure(self):
        d = fresh_dir('partial')
        syn = os.path.join(d, 'syn.img')
        out = os.path.join(d, 'syn_sealed.img')
        build_image(syn)
        before = sha256_file(syn)
        bad_json = os.path.join(d, 'no-such-dir', 'out.json')
        rc, _log, _dt = run(sealer_cmd(syn, out, bad_json), cwd=d)
        self.assertNotEqual(rc, 0, 'sealer succeeded with an unwritable --json path')
        self.assertFalse(os.path.exists(out),
                         'sealer left a partial output file after failing mid-way')
        self.assertEqual(sha256_file(syn), before, 'input modified on mid-way failure')
        self.assertEqual(sorted(os.listdir(d)), ['syn.img'],
                         f'partial/stray files left after mid-way failure: {sorted(os.listdir(d))}')


if __name__ == '__main__':
    unittest.main()
