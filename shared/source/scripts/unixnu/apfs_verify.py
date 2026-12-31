#!/usr/bin/env python3
"""Independent verifier for Apple sealed APFS volumes (read-only, streaming).

Recomputes, from the image bytes alone:
  1. the fsroot hashed B-tree (sha256 over each whole 4096-byte node block;
     root hash stored in integrity_meta_phys_t at im_root_hash_offset;
     child oid = (root_tree_oid + raw 8-byte value) mod 2^64),
  2. every APFS_TYPE_FILE_INFO (type 13) data hash: sha256 over the logical
     file bytes [lba, lba + hashed_len*block_size) zero-padded past EOF,
     with holes zero-filled and decmpfs compressed streams (type 4 rsrc-zlib,
     type 9 xattr-dstream, type 10 rsrc-uncompressed, type 14 rsrc-lzbitmap)
     hashed as their *uncompressed* bytes,
  3. the integrity metadata object (header, hash type/size, root-hash slot,
     Fletcher-64 object checksum).

Library: verify_image(path, im4p_path=None) -> dict with ok/errors/root_hash/counts.
CLI: apfs_verify.py IMAGE [--json OUT] [--im4p PATH] [--no-lzbitmap] [--quiet]
Exit 0 = PASS, 1 = FAIL.  Python stdlib only; LZBITMAP blocks are decoded
through the system libcompression.dylib (ctypes, COMPRESSION_LZBITMAP=0x702);
stored blocks (marker 0x06/0xff) are decoded without it.
"""
import argparse
import ctypes
import hashlib
import json
import os
import struct
import sys
import zlib
from collections import Counter, defaultdict
from typing import Any

BS = 4096
OBJ_PHYSICAL = 0x40000000
OBJ_TYPE_OMAP = 0x0b
OBJ_TYPE_BTREE = 0x02
OBJ_TYPE_INTEGRITY_META = 0x1e
OBJ_TYPE_FEXT_TREE = 0x1f
BTNODE_ROOT, BTNODE_LEAF, BTNODE_FIXED, BTNODE_HASHED, BTNODE_NOHEADER = 1, 2, 4, 8, 16
HASH_TYPES = {1: ('sha256', 32), 2: ('sha512_256', 32), 3: ('sha384', 48), 4: ('sha512', 64)}
JTYPES = {1: 'SNAP_META', 2: 'EXTENT', 3: 'INODE', 4: 'XATTR', 5: 'SIB_LINK', 6: 'DSTREAM_ID',
          7: 'CRYPTO', 8: 'FILE_EXTENT', 9: 'DIR_REC', 10: 'DIR_STATS', 11: 'SNAP_NAME',
          12: 'SIB_MAP', 13: 'FILE_INFO', 14: 'DIR_ENTRY'}
DECMPFS_TYPES = {1: 'attr-uncompressed', 3: 'attr-zlib', 4: 'rsrc-zlib', 7: 'attr-lzvn',
                 8: 'rsrc-lzvn', 9: 'attr-uncompressed', 10: 'rsrc-uncompressed',
                 11: 'attr-lzfse', 12: 'rsrc-lzfse', 13: 'attr-lzbitmap', 14: 'rsrc-lzbitmap'}


class Image:
    def __init__(self, path):
        self.path = path
        self.f = open(path, 'rb')
        self.size = os.fstat(self.f.fileno()).st_size

    def read(self, off, n):
        if off < 0 or off + n > self.size:
            return None
        return os.pread(self.f.fileno(), n, off)

    def block(self, paddr, count=1):
        return self.read(paddr * BS, BS * count)

    def close(self):
        if not self.f.closed:
            self.f.close()

    def __del__(self):
        self.close()


def fletcher64(data):
    """APFS Fletcher-64 over data (object bytes after the 8-byte checksum)."""
    mod = 0xffffffff
    s1 = s2 = 0
    n = len(data) // 4 * 4
    for (w,) in struct.iter_unpack('<I', data[:n]):
        s1 = (s1 + w) % mod
        s2 = (s2 + s1) % mod
    c1 = mod - ((s1 + s2) % mod)
    c2 = mod - ((s1 + c1) % mod)
    return (c2 << 32) | c1


def obj_checksum_ok(b):
    if b is None or len(b) < 8:
        return False
    return struct.unpack_from('<Q', b, 0)[0] == fletcher64(b[8:])


def obj_hdr(b):
    ck, oid, xid, typ, sub = struct.unpack_from('<QQQII', b, 0)
    return dict(cksum=ck, oid=oid, xid=xid, type=typ, subtype=sub)


def parse_node(b, tree_info):
    """Parse btree_node_phys_t. tree_info = (key_size, val_size) or None."""
    flags, level, nkeys = struct.unpack_from('<HHI', b, 0x20)
    ts_off, ts_len, fs_off, fs_len = struct.unpack_from('<HHHH', b, 0x28)
    kfl_off, kfl_len, vfl_off, vfl_len = struct.unpack_from('<HHHH', b, 0x30)
    is_root = bool(flags & BTNODE_ROOT)
    is_leaf = bool(flags & BTNODE_LEAF)
    fixed = bool(flags & BTNODE_FIXED)
    toc_off = 56 + ts_off
    keys_start = toc_off + ts_len
    vals_end = BS - (40 if is_root else 0)
    info = None
    if is_root and vals_end >= 40:
        info = struct.unpack_from('<IIIIIIQQ', b, vals_end)
    ks = vs = 0
    if fixed:
        if info:
            ks, vs = info[2], info[3]
        elif tree_info:
            ks, vs = tree_info
        else:
            raise ValueError('fixed-size node without tree_info')
    toc_sz = 4 if fixed else 8
    entries = []
    for i in range(nkeys):
        to = toc_off + i * toc_sz
        if to + toc_sz > BS:
            raise ValueError('toc out of range')
        if fixed:
            koff, voff = struct.unpack_from('<HH', b, to)
            klen = ks
            vlen = vs if is_leaf else 8
        else:
            koff, klen, voff, vlen = struct.unpack_from('<HHHH', b, to)
        if keys_start + koff + klen > BS:
            raise ValueError('key out of range')
        vstart = vals_end - voff
        if vlen and (vstart < 0 or vstart + vlen > BS):
            raise ValueError('value out of range')
        k = b[keys_start + koff: keys_start + koff + klen]
        v = b[vstart: vstart + vlen] if vlen else b''
        entries.append((k, v))
    node: dict[str, Any] = dict(
                flags=flags, level=level, nkeys=nkeys, is_root=is_root, is_leaf=is_leaf,
                fixed=fixed, hashed=bool(flags & BTNODE_HASHED),
                noheader=bool(flags & BTNODE_NOHEADER), toc_off=toc_off,
                keys_start=keys_start, vals_end=vals_end, info=info, entries=entries)
    return node


def load_omap(img, omap_paddr, errors, label):
    """Read an omap object at omap_paddr and return {oid: (xid, flags, size, paddr)}."""
    b = img.block(omap_paddr)
    if b is None:
        errors.append(f'{label}: omap block {omap_paddr:#x} unreadable')
        return {}, dict(nodes=0, entries=0)
    h = obj_hdr(b)
    if h['type'] != OBJ_PHYSICAL | OBJ_TYPE_OMAP:
        errors.append(f'{label}: omap object {omap_paddr:#x} bad type {h["type"]:#x}')
    if h['oid'] != omap_paddr:
        errors.append(f'{label}: omap object oid {h["oid"]:#x} != paddr {omap_paddr:#x}')
    if not obj_checksum_ok(b):
        errors.append(f'{label}: omap object {omap_paddr:#x} Fletcher-64 mismatch')
    tree_oid = struct.unpack_from('<Q', b, 0x30)[0]
    m = {}
    stats = Counter()
    seen = set()

    def rec(paddr, tree_info, level):
        if paddr in seen:
            errors.append(f'{label}: omap tree cycle at {paddr:#x}')
            return
        seen.add(paddr)
        nb = img.block(paddr)
        if nb is None:
            errors.append(f'{label}: omap node {paddr:#x} unreadable')
            return
        hh = obj_hdr(nb)
        if hh['oid'] != paddr:
            errors.append(f'{label}: omap node {paddr:#x} header oid {hh["oid"]:#x}')
        if not obj_checksum_ok(nb):
            errors.append(f'{label}: omap node {paddr:#x} Fletcher-64 mismatch')
        stats['nodes'] += 1
        n = parse_node(nb, tree_info)
        ti = (n['info'][2], n['info'][3]) if n['info'] else tree_info
        if n['is_leaf']:
            for k, v in n['entries']:
                oid, xid = struct.unpack_from('<QQ', k, 0)
                fl, sz, pa = struct.unpack_from('<IIQ', v, 0)
                stats['entries'] += 1
                old = m.get(oid)
                if old is None or xid > old[0]:
                    m[oid] = (xid, fl, sz, pa)
        else:
            for k, v in n['entries']:
                child = struct.unpack_from('<Q', v, 0)[0]
                rec(child, ti, level + 1)
    rec(tree_oid, None, 0)
    stats['root'] = tree_oid
    return m, dict(stats)


def parse_volume_sb(b):
    f = {}
    f['oid'], f['xid'], f['type'], f['subtype'] = struct.unpack_from('<QQII', b, 8)
    f['fs_index'] = struct.unpack_from('<I', b, 0x24)[0]
    f['features'], f['ro_compat'], f['incompat'] = struct.unpack_from('<QQQ', b, 0x28)
    f['root_tree_type'], f['extentref_tree_type'], f['snap_meta_tree_type'] = struct.unpack_from('<III', b, 0x74)
    f['omap_oid'], f['root_tree_oid'], f['extentref_tree_oid'], f['snap_meta_tree_oid'] = struct.unpack_from('<QQQQ', b, 0x80)
    f['next_oid'] = struct.unpack_from('<Q', b, 0xb0)[0]
    f['num_files'], f['num_dirs'], f['num_symlinks'], f['num_other'], f['num_snapshots'] = struct.unpack_from('<QQQQQ', b, 0xb8)
    f['name'] = b[0x2c0:0x3c0].split(b'\0')[0].decode('utf-8', 'replace')
    f['next_doc_id'] = struct.unpack_from('<I', b, 0x3c0)[0]
    f['role'] = struct.unpack_from('<H', b, 0x3c4)[0]
    f['integrity_meta_oid'] = struct.unpack_from('<Q', b, 0x400)[0]
    f['fext_tree_oid'] = struct.unpack_from('<Q', b, 0x408)[0]
    f['fext_tree_type'] = struct.unpack_from('<I', b, 0x410)[0]
    return f


# ---------------------------------------------------------------- LZBITMAP
_libcomp: Any = None


def get_libcomp():
    global _libcomp
    if _libcomp is None:
        try:
            lib = ctypes.CDLL('/usr/lib/libcompression.dylib')
            lib.compression_decode_buffer.restype = ctypes.c_size_t
            lib.compression_decode_buffer.argtypes = [ctypes.c_void_p, ctypes.c_size_t,
                                                      ctypes.c_void_p, ctypes.c_size_t,
                                                      ctypes.c_void_p, ctypes.c_uint32]
            _libcomp = lib
        except Exception:
            _libcomp = False
    return _libcomp or None


def lzbitmap_block(blk, want):
    """Decode one 64 KiB decmpfs LZBITMAP block. Marker 0x06/0xff = stored."""
    if not blk:
        raise ValueError('empty block')
    if blk[0] in (0x06, 0xff):
        payload = blk[1:]
        if len(payload) < want:
            raise ValueError(f'stored block holds {len(payload)} bytes, want {want}')
        return payload[:want]
    lib = get_libcomp()
    if lib is None:
        raise RuntimeError('libcompression unavailable for LZBITMAP block')
    dst = ctypes.create_string_buffer(want)
    n = lib.compression_decode_buffer(dst, want, blk, len(blk), None, 0x702)
    if n != want:
        raise ValueError(f'LZBITMAP decode returned {n}, want {want}')
    return dst.raw[:want]


def decode_lzbitmap_stream(stream, usize):
    """Decode a CMP_RSRC_LZBITMAP (type 14) fork: u32 offset table + blocks."""
    if len(stream) < 4:
        raise ValueError('stream too short')
    first = struct.unpack_from('<I', stream, 0)[0]
    if first == 0 or first % 4 or first > len(stream):
        raise ValueError(f'bad offset table size {first:#x}')
    noff = first // 4
    if noff < 2:
        raise ValueError('no block offsets')
    offs = struct.unpack_from('<%dI' % noff, stream, 0)
    out = bytearray()
    for i in range(noff - 1):
        s, e = offs[i], offs[i + 1]
        if e <= s or e > len(stream):
            raise ValueError(f'block {i} span [{s:#x},{e:#x}) invalid')
        want = min(0x10000, usize - len(out))
        if want <= 0:
            break
        out += lzbitmap_block(stream[s:e], want)
    if len(out) != usize:
        raise ValueError(f'decoded {len(out)} bytes, want {usize}')
    return bytes(out)


# ---------------------------------------------------------------- verifier
def _verify(path, im4p=None, use_lzbitmap=True, verbose=True):
    img = Image(path)
    errors = []
    res: dict[str, Any] = dict(image=path, size=img.size, errors=errors, ok=False)

    # --- NX superblock
    b0 = img.block(0)
    if b0 is None or b0[0x20:0x24] != b'NXSB':
        errors.append('block 0: not an NXSB superblock')
        return res
    nx: dict[str, Any] = dict(
        oid=struct.unpack_from('<Q', b0, 8)[0], xid=struct.unpack_from('<Q', b0, 16)[0],
        block_size=struct.unpack_from('<I', b0, 0x24)[0],
        block_count=struct.unpack_from('<Q', b0, 0x28)[0],
        features=struct.unpack_from('<Q', b0, 0x30)[0],
        ro_compat=struct.unpack_from('<Q', b0, 0x38)[0],
        incompat=struct.unpack_from('<Q', b0, 0x40)[0],
        next_oid=struct.unpack_from('<Q', b0, 0x58)[0],
        next_xid=struct.unpack_from('<Q', b0, 0x60)[0],
        omap_oid=struct.unpack_from('<Q', b0, 0xa0)[0],
        max_file_systems=struct.unpack_from('<I', b0, 0xb4)[0],
    )
    res['nx'] = nx
    if nx['block_size'] != BS:
        errors.append(f'nx block_size {nx["block_size"]} != {BS}')
        return res
    if nx['block_count'] * BS > img.size:
        errors.append(f'image truncated: block_count*BS={nx["block_count"]*BS} > size={img.size}')
    nfs = min(nx['max_file_systems'], 64)
    nx['fs_oids'] = list(struct.unpack_from('<%dQ' % nfs, b0, 0xb8))
    if not obj_checksum_ok(b0):
        errors.append('nx superblock Fletcher-64 mismatch')

    # --- container omap -> volume superblocks
    cmap, cstats = load_omap(img, nx['omap_oid'], errors, 'container-omap')
    res['container_omap'] = cstats
    vols = []
    for oid in nx['fs_oids']:
        if oid == 0:
            continue
        e = cmap.get(oid)
        if e is None:
            errors.append(f'volume oid {oid:#x} not in container omap')
            continue
        sb = img.block(e[3])
        if sb is None or sb[0x20:0x24] != b'APSB':
            errors.append(f'volume oid {oid:#x} at {e[3]:#x}: not APSB')
            continue
        if not obj_checksum_ok(sb):
            errors.append(f'volume superblock {e[3]:#x} Fletcher-64 mismatch')
        vols.append((oid, e[3], parse_volume_sb(sb), sb))
    res['volumes'] = []
    for oid, sbpa, f, sb in vols:
        vr = dict(oid=oid, paddr=sbpa, name=f['name'], incompat=f['incompat'], role=f['role'],
                  root_tree_oid=f['root_tree_oid'], integrity_meta_oid=f['integrity_meta_oid'],
                  fext_tree_oid=f['fext_tree_oid'], fext_tree_type=f['fext_tree_type'],
                  omap_oid=f['omap_oid'])
        res['volumes'].append(vr)
        if not (f['incompat'] & 0x20):
            errors.append(f'volume oid {oid:#x} is not sealed (no APFS_INCOMPAT_SEALED_VOLUME)')
            continue
        verify_volume(img, f, vr, errors, im4p, use_lzbitmap, verbose)
    res['ok'] = not errors
    return res


def verify_volume(img, f, vr, errors, im4p, use_lzbitmap, verbose):
    # --- volume omap
    vmap, vstats = load_omap(img, f['omap_oid'], errors, 'volume-omap')
    vr['volume_omap'] = vstats
    # --- integrity metadata
    im_oid = f['integrity_meta_oid']
    ime = vmap.get(im_oid)
    im = None
    hname, hsize, roothash = '', 0, b''
    if ime is None:
        errors.append(f'integrity_meta oid {im_oid:#x} not in volume omap')
    else:
        impa = ime[3]
        im = img.block(impa)
        if im is None:
            errors.append(f'integrity_meta block {impa:#x} unreadable')
        else:
            h = obj_hdr(im)
            imr: dict[str, Any] = dict(paddr=impa, oid=h['oid'], xid=h['xid'], type=h['type'],
                       subtype=h['subtype'], fletcher64_ok=obj_checksum_ok(im))
            if h['oid'] != im_oid:
                errors.append(f'integrity_meta oid {h["oid"]:#x} != {im_oid:#x}')
            if h['type'] != OBJ_TYPE_INTEGRITY_META:
                errors.append(f'integrity_meta type {h["type"]:#x} != {OBJ_TYPE_INTEGRITY_META:#x}')
            if not imr['fletcher64_ok']:
                errors.append(f'integrity_meta Fletcher-64 mismatch at {impa:#x}')
            ver, flags, htype, hoff = struct.unpack_from('<IIII', im, 0x20)
            broken = struct.unpack_from('<Q', im, 0x30)[0]
            imr.update(version=ver, flags=flags, hash_type=htype, root_hash_offset=hoff,
                       broken_xid=broken)
            if ver not in (1, 2):
                errors.append(f'integrity_meta version {ver} unsupported')
            if flags & 1:
                errors.append(f'integrity_meta APFS_SEAL_BROKEN set (flags={flags:#x})')
            if htype not in HASH_TYPES:
                errors.append(f'integrity_meta hash_type {htype} invalid')
                vr['integrity_meta'] = imr
                return
            hname, hsize = HASH_TYPES[htype]
            imr['hash_name'] = hname
            imr['hash_size'] = hsize
            if hoff + hsize > BS:
                errors.append(f'integrity_meta root hash offset {hoff:#x} out of block')
                vr['integrity_meta'] = imr
                return
            roothash = im[hoff:hoff + hsize]
            imr['root_hash'] = roothash.hex()
            imr['reserved_zero'] = all(x == 0 for x in im[0x38:0x80])
            imr['tail_zero'] = all(x == 0 for x in im[hoff + hsize:BS])
            if not imr['reserved_zero']:
                errors.append('integrity_meta im_reserved[9] not zero')
            if not imr['tail_zero']:
                errors.append('integrity_meta bytes after root hash not zero')
            vr['integrity_meta'] = imr
            if im4p:
                try:
                    pb = open(im4p, 'rb').read()
                    # IM4P DER: 208-byte payload at offset 0x15
                    pay = pb[0x15:0x15 + 208] if len(pb) >= 0x15 + 208 else b''
                    slots = [pay[0x10:0x30], pay[0x50:0x70], pay[0x90:0xb0]]
                    imr['im4p'] = dict(path=im4p, header=struct.unpack_from('<IIII', pay, 0)[:4],
                                       slot4k=slots[0].hex(), slot8k=slots[1].hex(), slot16k=slots[2].hex())
                    if slots[0] != roothash:
                        errors.append('im4p 4K slot != integrity_meta root hash')
                    if any(x != 0 for x in slots[1]):
                        errors.append('im4p 8K slot not zero')
                    if any(x != 0 for x in slots[2]):
                        errors.append('im4p 16K slot not zero')
                except Exception as e:
                    errors.append(f'im4p read failed: {e}')

    # --- fsroot hashed tree
    root_oid = f['root_tree_oid']
    tre: dict[str, Any] = dict(root_oid=root_oid)
    vr['fsroot_tree'] = tre
    if im is None or ime is None:
        return
    re_ = vmap.get(root_oid)
    if re_ is None:
        errors.append(f'root_tree oid {root_oid:#x} not in volume omap')
        return
    root_pa = re_[3]
    tre['root_paddr'] = root_pa
    root_block = img.block(root_pa)
    if root_block is None:
        errors.append(f'root node block {root_pa:#x} unreadable')
        return
    tre['root_hash_ok'] = hashlib.new(hname, root_block).digest() == roothash
    if not tre['root_hash_ok']:
        errors.append(f'root node hash mismatch at paddr {root_pa:#x} oid {root_oid:#x}: '
                      f'expected {roothash.hex()} got {hashlib.new(hname, root_block).hexdigest()}')
    # prove the hashed byte range is the whole 4096-byte block
    h = lambda x: hashlib.new(hname, x).digest()
    tre['range_proof'] = {
        'full4096': h(root_block) == roothash,
        'skip32_header': h(root_block[32:]) == roothash,
        'drop40_footer': h(root_block[:BS - 40]) == roothash,
        'skip32_drop40': h(root_block[32:BS - 40]) == roothash,
    }
    if tre['range_proof']['full4096'] and (tre['range_proof']['skip32_header'] or
                                           tre['range_proof']['drop40_footer']):
        errors.append('root hash range ambiguous')

    stats = Counter()
    levels = Counter()
    flags_hist = Counter()
    rec_types = Counter()
    fi = defaultdict(list)           # objid -> [(lba, hlen, hsize, hash)]
    inodes = {}                     # objid -> dict(size, uncompressed_size, iflags)
    xattrs = defaultdict(list)      # objid -> [(name, flags, data)]
    dstreams = set()
    seen = set()
    node_hashes = {}                # oid -> hex hash (for reporting)

    def walk(oid, expected, parent_pa):
        e = vmap.get(oid)
        if e is None:
            errors.append(f'missing tree node oid {oid:#x} referenced by {parent_pa:#x}')
            return
        pa = e[3]
        b = img.block(pa)
        if b is None:
            errors.append(f'node block {pa:#x} (oid {oid:#x}) unreadable')
            return
        actual = hashlib.new(hname, b).digest()
        node_hashes[oid] = actual.hex()
        stats['nodes'] += 1
        if expected is not None:
            if actual == expected:
                stats['hashes_ok'] += 1
            else:
                stats['hashes_bad'] += 1
                errors.append(f'node hash mismatch paddr {pa:#x} oid {oid:#x} '
                              f'expected {expected.hex()} got {actual.hex()}')
        if oid in seen:
            errors.append(f'tree cycle: oid {oid:#x} at paddr {pa:#x}')
            return
        seen.add(oid)
        try:
            n = parse_node(b, None)
        except Exception as ex:
            errors.append(f'malformed node paddr {pa:#x} oid {oid:#x}: {ex}')
            return
        levels[n['level']] += 1
        flags_hist[(n['flags'], n['level'] == 0)] += 1
        if not n['noheader']:
            errors.append(f'hashed node paddr {pa:#x} oid {oid:#x} missing BTNODE_NOHEADER')
        if not n['hashed']:
            errors.append(f'hashed node paddr {pa:#x} oid {oid:#x} missing BTNODE_HASHED')
        if b[:32] != b'\0' * 32:
            errors.append(f'hashed node paddr {pa:#x} oid {oid:#x} first 32 bytes not zero')
        if n['level'] == 0:
            if not n['is_leaf']:
                errors.append(f'level-0 node {pa:#x} not BTNODE_LEAF')
            for k, v in n['entries']:
                if len(k) < 8:
                    continue
                kv = struct.unpack_from('<Q', k, 0)[0]
                jt = kv >> 60
                objid = kv & 0x0fffffffffffffff
                rec_types[JTYPES.get(jt, str(jt))] += 1
                stats['records'] += 1
                if jt == 13 and len(k) >= 16 and len(v) >= 3:
                    info_lba = struct.unpack_from('<Q', k, 8)[0]
                    itype = info_lba >> 56
                    lba = info_lba & 0x00ffffffffffffff
                    hlen, fhs = struct.unpack_from('<HB', v, 0)
                    hv = v[3:3 + fhs]
                    if itype != 1:
                        rec_types['FILE_INFO_bad_type'] += 1
                    if len(v) != 3 + fhs:
                        rec_types['FILE_INFO_bad_vlen'] += 1
                    fi[objid].append((lba, hlen, fhs, hv))
                elif jt == 3 and len(v) >= 0x5c:
                    parent, priv = struct.unpack_from('<QQ', v, 0)
                    iflags = struct.unpack_from('<Q', v, 0x30)[0]
                    usz = struct.unpack_from('<Q', v, 0x54)[0]
                    ds = parse_inode_xfields(v, 0x5c).get(8)
                    size = struct.unpack_from('<Q', ds[0], 0)[0] if ds and len(ds[0]) >= 8 else None
                    inodes[objid] = dict(parent=parent, private=priv, iflags=iflags,
                                         uncompressed_size=usz, size=size)
                elif jt == 4 and len(k) >= 10:
                    nlen = struct.unpack_from('<H', k, 8)[0]
                    name = k[10:10 + nlen].split(b'\0')[0]
                    xfl, dlen = struct.unpack_from('<HH', v, 0)
                    xattrs[objid].append((name, xfl, v[4:4 + dlen]))
                elif jt == 6:
                    dstreams.add(objid)
        else:
            for k, v in n['entries']:
                if len(v) < 8 + hsize:
                    errors.append(f'hashed internal entry too short at {pa:#x} oid {oid:#x}: {len(v)}')
                    continue
                raw = struct.unpack_from('<Q', v, 0)[0]
                ch = v[8:8 + hsize]
                child_oid = (root_oid + raw) & 0xffffffffffffffff
                if child_oid not in vmap:
                    errors.append(f'relative child oid {child_oid:#x} (raw {raw:#x}) not in volume omap')
                    continue
                walk(child_oid, ch, pa)

    walk(root_oid, roothash, 0)
    tre.update(nodes=stats['nodes'], hashes_ok=stats['hashes_ok'], hashes_bad=stats['hashes_bad'],
               levels=dict(sorted(levels.items())), node_flags={f'{k[0]:#x}/leaf={k[1]}': c for k, c in flags_hist.items()},
               records=stats['records'], record_types=dict(sorted(rec_types.items())))
    # child oid arithmetic proof: test alternatives over all internal entries
    alt_root = Counter()
    for oid in seen:
        e = vmap.get(oid)
        if not e:
            continue
        b = img.block(e[3])
        try:
            n = parse_node(b, None)
        except Exception:
            continue
        if n['level'] == 0:
            continue
        for k, v in n['entries']:
            if len(v) < 8 + hsize:
                continue
            raw = struct.unpack_from('<Q', v, 0)[0]
            ch = v[8:8 + hsize]
            for label, cand in (('root+raw', (root_oid + raw) & 0xffffffffffffffff),
                                ('parent+raw', (oid + raw) & 0xffffffffffffffff),
                                ('raw', raw)):
                ce = vmap.get(cand)
                if ce is None:
                    continue
                cb = img.block(ce[3])
                if cb is not None and hashlib.new(hname, cb).digest() == ch:
                    alt_root[label] += 1
    tre['child_oid_arithmetic'] = dict(alt_root)
    tre['root_info'] = None
    rb = img.block(root_pa)
    if rb:
        try:
            rn = parse_node(rb, None)
            if rn['info']:
                tre['root_info'] = dict(flags=rn['info'][0], node_size=rn['info'][1],
                                        key_size=rn['info'][2], val_size=rn['info'][3],
                                        longest_key=rn['info'][4], longest_val=rn['info'][5],
                                        key_count=rn['info'][6], node_count=rn['info'][7])
                if rn['info'][6] != stats['records']:
                    errors.append(f'tree_info key_count {rn["info"][6]} != records {stats["records"]}')
                if rn['info'][7] != stats['nodes']:
                    errors.append(f'tree_info node_count {rn["info"][7]} != nodes {stats["nodes"]}')
        except Exception as ex:
            errors.append(f'root node parse: {ex}')

    # --- fext tree
    fext = defaultdict(list)
    fx: dict[str, Any] = dict(oid=f['fext_tree_oid'])
    vr['fext_tree'] = fx
    if f['fext_tree_oid']:
        fb = img.block(f['fext_tree_oid'])
        if fb is None:
            errors.append(f'fext tree block {f["fext_tree_oid"]:#x} unreadable')
        else:
            hh = obj_hdr(fb)
            fx['paddr'] = f['fext_tree_oid']
            fx['header_oid_ok'] = hh['oid'] == f['fext_tree_oid']
            fx['type_ok'] = (hh['type'] == OBJ_PHYSICAL | OBJ_TYPE_BTREE and hh['subtype'] == OBJ_TYPE_FEXT_TREE)
            fx['fletcher64_ok'] = obj_checksum_ok(fb)
            if not fx['header_oid_ok']:
                errors.append(f'fext tree header oid {hh["oid"]:#x} != {f["fext_tree_oid"]:#x}')
            if not fx['type_ok']:
                errors.append(f'fext tree header type/subtype {hh["type"]:#x}/{hh["subtype"]:#x} unexpected')
            if not fx['fletcher64_ok']:
                errors.append('fext tree root Fletcher-64 mismatch')
            fstats = Counter()
            flevels = Counter()
            seenf = set()

            def frec(paddr, tree_info, level):
                if paddr in seenf:
                    errors.append(f'fext tree cycle at {paddr:#x}')
                    return
                seenf.add(paddr)
                nb = img.block(paddr)
                if nb is None:
                    errors.append(f'fext node {paddr:#x} unreadable')
                    return
                if not obj_checksum_ok(nb):
                    errors.append(f'fext node {paddr:#x} Fletcher-64 mismatch')
                n = parse_node(nb, tree_info)
                fstats['nodes'] += 1
                flevels[n['level']] += 1
                if n['is_leaf']:
                    for k, v in n['entries']:
                        priv, laddr = struct.unpack_from('<QQ', k, 0)
                        lf, pbn = struct.unpack_from('<QQ', v, 0)
                        ln = lf & 0xffffffffffff
                        fl = lf >> 56
                        fext[priv].append((laddr, ln, pbn, fl))
                        fstats['entries'] += 1
                else:
                    ti = (n['info'][2], n['info'][3]) if n['info'] else tree_info
                    for k, v in n['entries']:
                        child = struct.unpack_from('<Q', v, 0)[0]
                        cb = img.block(child)
                        if cb is None or obj_hdr(cb)['oid'] != child:
                            errors.append(f'fext child {child:#x} header oid mismatch/missing')
                        frec(child, ti, level + 1)
            frec(f['fext_tree_oid'], None, 0)
            fx.update(fstats)
            fx['levels'] = dict(sorted(flevels.items()))
            if fb:
                n = parse_node(fb, None)
                if n['info']:
                    fx['root_info'] = dict(flags=n['info'][0], node_size=n['info'][1],
                                           key_size=n['info'][2], val_size=n['info'][3],
                                           key_count=n['info'][6], node_count=n['info'][7])

    # --- classify FILE_INFO streams and verify hashes
    rf_map = {}       # stream objid -> (inode objid, csize, xattr objid)
    decmpfs = {}      # inode objid -> (type, usize)
    for ino, xs in xattrs.items():
        for name, xfl, data in xs:
            if name == b'com.apple.decmpfs' and len(data) >= 16:
                if xfl & 1 and not (xfl & 2):
                    # decmpfs header lives in a dstream xattr: data is
                    # j_xattr_dstream_t {xobj, size, alloced, ...}; the fpmc
                    # header (type, uncompressed size) is in the stream itself
                    xobj = struct.unpack_from('<Q', data, 0)[0]
                    csize = struct.unpack_from('<Q', data, 8)[0]
                    rf_map[xobj] = (ino, csize, xobj)
                    decmpfs[ino] = (9, None)
                else:
                    ctype, usize = struct.unpack_from('<IQ', data, 4)
                    decmpfs[ino] = (ctype, usize)
            elif name == b'com.apple.ResourceFork' and (xfl & 1) and len(data) >= 16:
                xobj = struct.unpack_from('<Q', data, 0)[0]
                csize = struct.unpack_from('<Q', data, 8)[0]
                rf_map[xobj] = (ino, csize, xobj)

    plain_objs = [o for o in fi if o not in rf_map]
    comp_objs = [o for o in fi if o in rf_map]
    fr: dict[str, Any] = dict(records=sum(len(v) for v in fi.values()),
              plain_streams=len(plain_objs), compressed_streams=len(comp_objs),
              verified=0, mismatched=0, skipped=0, bytes_hashed=0,
              plain_verified=0, plain_mismatched=0,
              compressed_verified=0, compressed_mismatched=0,
              mismatches=[], decode_errors=[],
              hash_size_hist=Counter(), hlen_hist=Counter(),
              last_record_partial_padded=0, tail_nonzero=0)
    vr['file_info'] = fr
    for o in fi:
        for lba, hlen, hsize, hv in fi[o]:
            fr['hash_size_hist'][hsize] += 1
            fr['hlen_hist'][hlen] += 1
    if any(hs != hsize for hs in fr['hash_size_hist']):
        errors.append('FILE_INFO hash_size values differ from integrity_meta hash size')
    fr['hash_size_hist'] = dict(sorted(fr['hash_size_hist'].items()))
    fr['hlen_hist'] = dict(sorted(fr['hlen_hist'].items()))

    def verify_records(objid, kind, content_fn, file_size):
        recs = sorted(fi[objid])
        for idx, (lba, hlen, hsize, hv) in enumerate(recs):
            want = hlen * BS
            seg = content_fn(lba, want)
            if len(seg) < want:
                seg = seg + b'\0' * (want - len(seg))
                if file_size is not None and lba + len(seg) >= file_size:
                    fr['last_record_partial_padded'] += 1
            calc = hashlib.new(hname, seg).digest()
            fr['bytes_hashed'] += want
            if calc == hv:
                fr['verified'] += 1
                fr['plain_verified' if kind == 'plain' else 'compressed_verified'] += 1
            else:
                fr['mismatched'] += 1
                fr['plain_mismatched' if kind == 'plain' else 'compressed_mismatched'] += 1
                if len(fr['mismatches']) < 20:
                    fr['mismatches'].append(dict(kind=kind, objid=hex(objid), lba=lba, hlen=hlen,
                                                 expected=hv.hex(), actual=calc.hex()))
                errors.append(f'record hash mismatch objid {objid:#x} lba {lba} hlen {hlen}: '
                              f'expected {hv.hex()} got {calc.hex()}')

    # plain streams: logical bytes from fext extents, holes zero
    for objid in plain_objs:
        recs = sorted(fi[objid])
        if not recs:
            continue
        cover = max(lba + hlen * BS for lba, hlen, _, _ in recs)
        ext = sorted(fext.get(objid, []))
        ino = inodes.get(objid)
        size = ino['size'] if ino else None
        if size is None:
            # fall back to covered length; record a fact
            fr.setdefault('plain_without_dstream_size', 0)
            fr['plain_without_dstream_size'] += 1
            size = cover
        # verify tail bytes beyond EOF in the last physical block are zero
        if size % BS:
            lastblk = size // BS
            for laddr, ln, pbn, fl in ext:
                if laddr <= lastblk * BS < laddr + ln:
                    off = lastblk * BS - laddr
                    blk = img.block(pbn + off // BS)
                    if blk and any(x != 0 for x in blk[size % BS:]):
                        fr['tail_nonzero'] += 1
        def plain_content(lba, want, ext=ext):
            out = bytearray(want)
            a, b = lba, lba + want
            for laddr, ln, pbn, fl in ext:
                s, e = max(a, laddr), min(b, laddr + ln)
                if s < e:
                    off = pbn * BS + (s - laddr)
                    chunk = img.read(off, e - s)
                    if chunk is None:
                        errors.append(f'plain stream {objid:#x} extent read out of range')
                        chunk = b'\0' * (e - s)
                    out[s - a:e - a] = chunk
            return bytes(out)
        verify_records(objid, 'plain', plain_content, size)

    # compressed (decmpfs resource fork) streams: hashes cover uncompressed bytes
    for objid in comp_objs:
        ino, csize, xobj = rf_map[objid]
        if ino not in decmpfs:
            errors.append(f'compressed stream {objid:#x}: no decmpfs xattr on inode {ino:#x}')
            continue
        ctype, usize = decmpfs[ino]
        ext = sorted(fext.get(objid, []))
        # assemble the compressed stream bytes
        stream = bytearray(csize)
        for laddr, ln, pbn, fl in ext:
            s, e = max(0, laddr), min(csize, laddr + ln)
            if s < e:
                off = pbn * BS + (s - laddr)
                chunk = img.read(off, e - s)
                if chunk is None:
                    errors.append(f'compressed stream {objid:#x} extent read out of range')
                    chunk = b'\0' * (e - s)
                stream[s:e] = chunk
        stream = bytes(stream)
        if ctype == 14:
            if not use_lzbitmap:
                fr['skipped'] += len(fi[objid])
                continue
            try:
                content = decode_lzbitmap_stream(stream, usize)
            except Exception as ex:
                fr['decode_errors'].append(dict(objid=hex(objid), inode=hex(ino), error=str(ex)))
                errors.append(f'compressed stream {objid:#x} decode failed: {ex}')
                continue
        elif ctype == 10:
            # CMP_RSRC_UNCOMPRESSED: 64k chunks with offset table, stored blocks
            content = decode_uncompressed_rsrc(stream, usize)
        elif ctype == 4:
            # CMP_RSRC_ZLIB: 64k chunks, zlib streams or 0xff stored blocks
            try:
                content = decode_rsrc_zlib(stream, usize)
            except Exception as ex:
                fr['decode_errors'].append(dict(objid=hex(objid), inode=hex(ino), error=str(ex)))
                errors.append(f'compressed stream {objid:#x} decode failed: {ex}')
                continue
        elif ctype == 9:
            # type 9 stored as a dstream: fpmc header (17 bytes) then the
            # uncompressed payload; usize comes from the fpmc header.
            # Rule source: APFS kext 24B119 hashes decompressed content for
            # compressed inodes (apfs_verify_uncompressed_data 0xa6d8000,
            # chunk = hashed_len * block_size, zero-padded tail), and for a
            # type-14 xattr dstream Apple's cryptex keys FILE_INFO by the
            # xattr stream objid. Type 9 xattr dstreams are never validated by
            # the kext (0xa6d7d44 rejects a non-embedded decmpfs xattr).
            try:
                if len(stream) < 17 or stream[:4] != b'fpmc':
                    raise ValueError('bad decmpfs dstream header')
                if struct.unpack_from('<I', stream, 4)[0] != 9:
                    raise ValueError('decmpfs dstream type != 9')
                usize = struct.unpack_from('<Q', stream, 8)[0]
                content = stream[17:17 + usize]
                if len(content) != usize:
                    raise ValueError(f'payload {len(content)} bytes, want {usize}')
            except Exception as ex:
                fr['decode_errors'].append(dict(objid=hex(objid), inode=hex(ino), error=str(ex)))
                errors.append(f'compressed stream {objid:#x} decode failed: {ex}')
                continue
        else:
            fr['decode_errors'].append(dict(objid=hex(objid), inode=hex(ino),
                                            error=f'unsupported decmpfs type {ctype}'))
            errors.append(f'compressed stream {objid:#x}: unsupported decmpfs type {ctype}')
            continue
        def decoded_content(lba, want, content=content):
            return content[lba:lba + want]
        verify_records(objid, 'compressed', decoded_content, usize)

    fr['hash_size_hist'] = {str(k): v for k, v in fr['hash_size_hist'].items()}
    fr['hlen_hist'] = {str(k): v for k, v in fr['hlen_hist'].items()}


def decode_rsrc_zlib(stream, usize):
    """Decode a CMP_RSRC_ZLIB (type 4) fork: chunk table at 0x104, zlib or 0xff-stored."""
    if len(stream) < 0x108:
        raise ValueError('rsrc stream too short')
    count = struct.unpack_from('<I', stream, 0x104)[0]
    out = bytearray()
    for i in range(count):
        off, sz = struct.unpack_from('<II', stream, 0x108 + 8 * i)
        s, e = 0x104 + off, 0x104 + off + sz
        if s < 0x108 or e > len(stream):
            raise ValueError(f'rsrc chunk {i} span [{s:#x},{e:#x}) invalid')
        slot = stream[s:e]
        if not slot:
            raise ValueError(f'rsrc chunk {i} empty')
        out += slot[1:] if slot[0] == 0xff else zlib.decompress(slot)
        if len(out) >= usize:
            break
    if len(out) != usize:
        raise ValueError(f'decoded {len(out)} bytes, want {usize}')
    return bytes(out)


def decode_uncompressed_rsrc(stream, usize):
    first = struct.unpack_from('<I', stream, 0)[0]
    noff = first // 4
    offs = struct.unpack_from('<%dI' % noff, stream, 0)
    out = bytearray()
    for i in range(noff - 1):
        s, e = offs[i], offs[i + 1]
        want = min(0x10000, usize - len(out))
        if want <= 0:
            break
        blk = stream[s:e]
        if blk[0] in (0x06, 0xff):
            out += blk[1:1 + want]
        else:
            out += blk[:want]
    if len(out) != usize:
        raise ValueError(f'decoded {len(out)} bytes, want {usize}')
    return bytes(out)


def parse_inode_xfields(v, off):
    if off + 4 > len(v):
        return {}
    num, used = struct.unpack_from('<HH', v, off)
    fields = []
    p = off + 4
    for _ in range(num):
        if p + 4 > len(v):
            break
        xt, xf, xs = struct.unpack_from('<BBH', v, p)
        p += 4
        fields.append((xt, xf, xs))
    out = {}
    p = off + 4 + 4 * num
    for xt, xf, xs in fields:
        out[xt] = (v[p:p + xs], xf)
        p += (xs + 7) // 8 * 8
    return out


def verify_image(path, im4p_path=None, use_lzbitmap=True):
    """Verify one sealed APFS image. Returns a dict with ok/errors/root_hash/counts."""
    res = _verify(path, im4p=im4p_path, use_lzbitmap=use_lzbitmap, verbose=False)
    res['root_hash'] = None
    res['counts'] = dict(nodes=0, hashes_ok=0, hashes_bad=0, records=0,
                         fext_entries=0, file_info_records=0,
                         file_info_verified=0, file_info_mismatched=0)
    for v in res.get('volumes', []):
        im = v.get('integrity_meta')
        if not im:
            continue
        res['root_hash'] = im.get('root_hash')
        tre = v.get('fsroot_tree', {})
        fr = v.get('file_info', {})
        res['counts'] = dict(
            nodes=tre.get('nodes', 0), hashes_ok=tre.get('hashes_ok', 0),
            hashes_bad=tre.get('hashes_bad', 0), records=tre.get('records', 0),
            fext_entries=(v.get('fext_tree') or {}).get('entries', 0),
            file_info_records=fr.get('records', 0),
            file_info_verified=fr.get('verified', 0),
            file_info_mismatched=fr.get('mismatched', 0))
        break
    return res


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('image')
    ap.add_argument('--json')
    ap.add_argument('--im4p')
    ap.add_argument('--no-lzbitmap', action='store_true')
    ap.add_argument('--quiet', action='store_true')
    a = ap.parse_args(argv)
    res = verify_image(a.image, im4p_path=a.im4p, use_lzbitmap=not a.no_lzbitmap)
    if a.json:
        with open(a.json, 'w') as fh:
            json.dump(res, fh, indent=1, default=str)
    if not a.quiet:
        print_summary(res)
    return 0 if res.get('ok') else 1


def print_summary(res):
    print('image:', res['image'], 'size:', res['size'])
    nx = res.get('nx', {})
    print('nx: block_size=%s block_count=%s incompat=%#x omap_oid=%#x' % (
        nx.get('block_size'), nx.get('block_count'), nx.get('incompat', 0), nx.get('omap_oid', 0)))
    for v in res.get('volumes', []):
        print('volume: name=%r incompat=%#x sealed=%s role=%d root_tree_oid=%#x integrity_meta_oid=%#x fext_tree_oid=%#x' % (
            v.get('name'), v.get('incompat', 0), bool(v.get('incompat', 0) & 0x20), v.get('role', 0),
            v.get('root_tree_oid', 0), v.get('integrity_meta_oid', 0), v.get('fext_tree_oid', 0)))
        im = v.get('integrity_meta')
        if im:
            print('  integrity_meta: paddr=%#x oid=%#x xid=%#x version=%d flags=%#x hash_type=%d(%s) hash_size=%d root_hash_offset=%#x broken_xid=%d fletcher64_ok=%s reserved_zero=%s tail_zero=%s' % (
                im['paddr'], im['oid'], im['xid'], im['version'], im['flags'], im['hash_type'],
                im.get('hash_name'), im.get('hash_size', 0), im['root_hash_offset'], im['broken_xid'],
                im['fletcher64_ok'], im.get('reserved_zero'), im.get('tail_zero')))
            print('  root_hash:', im.get('root_hash'))
        t = v.get('fsroot_tree')
        if t:
            print('  fsroot_tree: root_oid=%#x root_paddr=%#x nodes=%s levels=%s hashes_ok=%s hashes_bad=%s records=%s root_hash_ok=%s' % (
                t.get('root_oid'), t.get('root_paddr', 0), t.get('nodes'), t.get('levels'),
                t.get('hashes_ok'), t.get('hashes_bad'), t.get('records'), t.get('root_hash_ok')))
            print('    hash range proof (root block):', t.get('range_proof'))
            print('    child_oid arithmetic matches:', t.get('child_oid_arithmetic'))
            print('    root tree_info:', t.get('root_info'))
            print('    record_types:', t.get('record_types'))
        fx = v.get('fext_tree')
        if fx:
            print('  fext_tree: paddr=%#x nodes=%s levels=%s entries=%s header_oid_ok=%s type_ok=%s fletcher64_ok=%s root_info=%s' % (
                fx.get('paddr', 0), fx.get('nodes'), fx.get('levels'), fx.get('entries'),
                fx.get('header_oid_ok'), fx.get('type_ok'), fx.get('fletcher64_ok'), fx.get('root_info')))
        fr = v.get('file_info')
        if fr:
            print('  FILE_INFO: records=%d verified=%d mismatched=%d skipped=%d bytes_hashed=%d' % (
                fr['records'], fr['verified'], fr['mismatched'], fr['skipped'], fr['bytes_hashed']))
            print('    plain: streams=%d verified=%d mismatched=%d; compressed: streams=%d verified=%d mismatched=%d' % (
                fr['plain_streams'], fr['plain_verified'], fr['plain_mismatched'],
                fr['compressed_streams'], fr['compressed_verified'], fr['compressed_mismatched']))
            print('    hash_size_hist=%s hlen_hist=%s partial_last_padded=%d tail_nonzero=%d' % (
                fr['hash_size_hist'], fr['hlen_hist'], fr['last_record_partial_padded'], fr['tail_nonzero']))
            for m in fr['mismatches'][:5]:
                print('    MISMATCH', m)
            for m in fr['decode_errors'][:5]:
                print('    DECODE_ERROR', m)
    errs = res.get('errors', [])
    if errs:
        print('errors (%d):' % len(errs))
        for e in errs[:30]:
            print('  FAIL', e)
    print('RESULT:', 'PASS' if res.get('ok') else 'FAIL')


if __name__ == '__main__':
    sys.exit(main())
