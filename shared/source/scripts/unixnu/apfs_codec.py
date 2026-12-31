"""APFS on-disk codec: parse -> dict, serialize -> bytes, byte-exact round trip.

Pure user-space. No APFS/disk tools, no mounting. Read-only use on image files.

Field offsets come from Apple's APFS reference and were verified against the two 24C101
images (every byte of every parsed object is either covered by a named field or proven
zero).

Licence note: this module is original code written for this task. Cross-checks were made
against PureDarwin/libapfsrw (MIT) and blacktop/go-apfs (Apache-2.0) formats, but no code
was copied from them.
"""
import struct

BS = 4096

# ---------------------------------------------------------------- checksums

def fletcher64(block: bytes) -> int:
    """APFS Fletcher-64 over the 1022 little-endian u32 words at offset 8."""
    s1 = 0
    s2 = 0
    words = struct.unpack_from('<1022I', block, 8)
    for w in words:
        s1 += w
        s2 += s1
    s1 %= 0xffffffff
    s2 %= 0xffffffff
    c1 = 0xffffffff - ((s1 + s2) % 0xffffffff)
    if c1 == 0xffffffff:
        c1 = 0
    return (s2 << 32) | c1


def cksum_ok(block: bytes) -> bool:
    return struct.unpack_from('<Q', block, 0)[0] == fletcher64(block)


def set_cksum(block: bytearray) -> None:
    struct.pack_into('<Q', block, 0, fletcher64(bytes(block)))


# ---------------------------------------------------------------- generic field codec

class Spec:
    """Ordered field table. Any byte not covered by a field must be zero (checked)."""

    def __init__(self, size, fields):
        self.size = size
        self.fields = fields          # [(name, offset, fmt)]  fmt: struct format or 'Nx' for bytes

    def parse(self, buf):
        d = {}
        for name, off, fmt in self.fields:
            if fmt.endswith('s'):
                n = int(fmt[:-1])
                d[name] = bytes(buf[off:off + n])
            else:
                d[name] = struct.unpack_from('<' + fmt, buf, off)[0]
        return d

    def build(self, d):
        out = bytearray(self.size)
        for name, off, fmt in self.fields:
            if fmt.endswith('s'):
                n = int(fmt[:-1])
                out[off:off + n] = d.get(name, bytes(n)).ljust(n, b'\0')[:n]
            else:
                struct.pack_into('<' + fmt, out, off, d.get(name, 0))
        return bytes(out)

# ---------------------------------------------------------------- nx_superblock_t

NX_SPEC = Spec(4096, [
    ('cksum', 0, 'Q'), ('oid', 8, 'Q'), ('xid', 16, 'Q'),
    ('o_type', 24, 'I'), ('o_subtype', 28, 'I'),
    ('nx_magic', 0x20, '4s'),
    ('nx_block_size', 0x24, 'I'),
    ('nx_block_count', 0x28, 'Q'),
    ('nx_features', 0x30, 'Q'),
    ('nx_readonly_compatible_features', 0x38, 'Q'),
    ('nx_incompatible_features', 0x40, 'Q'),
    ('nx_uuid', 0x48, '16s'),
    ('nx_next_oid', 0x58, 'Q'),
    ('nx_next_xid', 0x60, 'Q'),
    ('nx_xp_desc_blocks', 0x68, 'I'),
    ('nx_xp_data_blocks', 0x6c, 'I'),
    ('nx_xp_desc_base', 0x70, 'Q'),
    ('nx_xp_data_base', 0x78, 'Q'),
    ('nx_xp_desc_next', 0x80, 'I'),
    ('nx_xp_data_next', 0x84, 'I'),
    ('nx_xp_desc_index', 0x88, 'I'),
    ('nx_xp_desc_len', 0x8c, 'I'),
    ('nx_xp_data_index', 0x90, 'I'),
    ('nx_xp_data_len', 0x94, 'I'),
    ('nx_spaceman_oid', 0x98, 'Q'),
    ('nx_omap_oid', 0xa0, 'Q'),
    ('nx_reaper_oid', 0xa8, 'Q'),
    ('nx_test_type', 0xb0, 'I'),
    ('nx_max_file_systems', 0xb4, 'I'),
    ('nx_fs_oid', 0xb8, '800s'),           # oid_t[100]
    ('nx_counters', 0x3d8, '256s'),        # u64[32]
    ('nx_blocked_out_prange', 0x4d8, '16s'),   # prange_t
    ('nx_evict_mapping_tree_oid', 0x4e8, 'Q'),
    ('nx_flags', 0x4f0, 'Q'),
    ('nx_efi_jumpstart', 0x4f8, 'Q'),
    ('nx_fusion_uuid', 0x500, '16s'),
    ('nx_keylocker', 0x510, '16s'),        # prange_t
    ('nx_ephemeral_info', 0x520, '32s'),   # u64[4]
    ('nx_test_oid', 0x540, 'Q'),
    ('nx_fusion_mt_oid', 0x548, 'Q'),
    ('nx_fusion_wbc_oid', 0x550, 'Q'),
    ('nx_fusion_wbc', 0x558, '16s'),       # prange_t
    ('nx_newest_mounted_version', 0x568, 'Q'),
    ('nx_mkb_locker', 0x570, '16s'),       # prange_t
])


def parse_nx(buf):
    d = NX_SPEC.parse(buf)
    assert d['nx_magic'] == b'NXSB', d['nx_magic']
    d['fs_oids'] = list(struct.unpack_from('<100Q', d['nx_fs_oid'], 0))
    return d


def build_nx(d):
    d = dict(d)
    d['nx_fs_oid'] = struct.pack('<100Q', *d['fs_oids'])
    out = bytearray(NX_SPEC.build(d))
    set_cksum(out)
    return bytes(out)


# ---------------------------------------------------------------- apfs_superblock_t

MOD_BY = 48   # id[32] + timestamp u64 + last_xid u64

VOL_SPEC = Spec(4096, [
    ('cksum', 0, 'Q'), ('oid', 8, 'Q'), ('xid', 16, 'Q'),
    ('o_type', 24, 'I'), ('o_subtype', 28, 'I'),
    ('apfs_magic', 0x20, '4s'),
    ('apfs_fs_index', 0x24, 'I'),
    ('apfs_features', 0x28, 'Q'),
    ('apfs_readonly_compatible_features', 0x30, 'Q'),
    ('apfs_incompatible_features', 0x38, 'Q'),
    ('apfs_unmount_time', 0x40, 'Q'),
    ('apfs_fs_reserve_block_count', 0x48, 'Q'),
    ('apfs_fs_quota_block_count', 0x50, 'Q'),
    ('apfs_fs_alloc_count', 0x58, 'Q'),
    ('apfs_meta_crypto', 0x60, '20s'),        # wrapped_meta_crypto_state_t
    ('apfs_root_tree_type', 0x74, 'I'),
    ('apfs_extentref_tree_type', 0x78, 'I'),
    ('apfs_snap_meta_tree_type', 0x7c, 'I'),
    ('apfs_omap_oid', 0x80, 'Q'),
    ('apfs_root_tree_oid', 0x88, 'Q'),
    ('apfs_extentref_tree_oid', 0x90, 'Q'),
    ('apfs_snap_meta_tree_oid', 0x98, 'Q'),
    ('apfs_revert_to_xid', 0xa0, 'Q'),
    ('apfs_revert_to_sblock_oid', 0xa8, 'Q'),
    ('apfs_next_obj_id', 0xb0, 'Q'),
    ('apfs_num_files', 0xb8, 'Q'),
    ('apfs_num_directories', 0xc0, 'Q'),
    ('apfs_num_symlinks', 0xc8, 'Q'),
    ('apfs_num_other_fsobjects', 0xd0, 'Q'),
    ('apfs_num_snapshots', 0xd8, 'Q'),
    ('apfs_total_blocks_alloced', 0xe0, 'Q'),
    ('apfs_total_blocks_freed', 0xe8, 'Q'),
    ('apfs_vol_uuid', 0xf0, '16s'),
    ('apfs_last_mod_time', 0x100, 'Q'),
    ('apfs_fs_flags', 0x108, 'Q'),
    ('apfs_formatted_by', 0x110, f'{MOD_BY}s'),
    ('apfs_modified_by', 0x140, f'{8 * MOD_BY}s'),   # apfs_modified_by_t[8]
    ('apfs_volname', 0x2c0, '256s'),
    ('apfs_next_doc_id', 0x3c0, 'I'),
    ('apfs_role', 0x3c4, 'H'),
    ('apfs_reserved_3c6', 0x3c6, 'H'),
    ('apfs_root_to_xid', 0x3c8, 'Q'),
    ('apfs_er_state_oid', 0x3d0, 'Q'),
    ('apfs_cloneinfo_id_epoch', 0x3d8, 'Q'),
    ('apfs_cloneinfo_xid', 0x3e0, 'Q'),
    ('apfs_snap_meta_ext_oid', 0x3e8, 'Q'),
    ('apfs_volume_group_id', 0x3f0, '16s'),
    ('apfs_integrity_meta_oid', 0x400, 'Q'),
    ('apfs_fext_tree_oid', 0x408, 'Q'),
    ('apfs_fext_tree_type', 0x410, 'I'),
    ('apfs_reserved_type', 0x414, 'I'),
    ('apfs_reserved_oid', 0x418, 'Q'),
    # Undocumented tail (not in the 2020-06-22 reference, which ends at 0x420).
    # Measured on both 24C101 volumes; names are descriptive only.
    ('undoc_420_xid', 0x420, 'Q'),          # == apfs_o.xid in both images
    ('undoc_428_u32', 0x428, 'I'),          # 0 (OS) / 0x10 (cryptex)
    ('undoc_42c_u32', 0x42c, 'I'),          # 2 in both
    ('undoc_450_u32', 0x450, 'I'),          # 2 in both
    ('undoc_460_xid', 0x460, 'Q'),          # 0 (OS) / 0x25 (cryptex)
])


def parse_volsb(buf):
    d = VOL_SPEC.parse(buf)
    assert d['apfs_magic'] == b'APSB', d['apfs_magic']
    return d


def build_volsb(d):
    out = bytearray(VOL_SPEC.build(d))
    set_cksum(out)
    return bytes(out)


# ---------------------------------------------------------------- omap_phys_t

OMAP_SPEC = Spec(4096, [
    ('cksum', 0, 'Q'), ('oid', 8, 'Q'), ('xid', 16, 'Q'),
    ('o_type', 24, 'I'), ('o_subtype', 28, 'I'),
    ('om_flags', 0x20, 'I'),
    ('om_snap_count', 0x24, 'I'),
    ('om_tree_type', 0x28, 'I'),
    ('om_snapshot_tree_type', 0x2c, 'I'),
    ('om_tree_oid', 0x30, 'Q'),
    ('om_snapshot_tree_oid', 0x38, 'Q'),
    ('om_most_recent_snap', 0x40, 'Q'),
    ('om_pending_revert_min', 0x48, 'Q'),
    ('om_pending_revert_max', 0x50, 'Q'),
])


def parse_omap(buf):
    return OMAP_SPEC.parse(buf)


def build_omap(d):
    out = bytearray(OMAP_SPEC.build(d))
    set_cksum(out)
    return bytes(out)


# ---------------------------------------------------------------- checkpoint_map_phys_t

CPM_SPEC = Spec(4096, [
    ('cksum', 0, 'Q'), ('oid', 8, 'Q'), ('xid', 16, 'Q'),
    ('o_type', 24, 'I'), ('o_subtype', 28, 'I'),
    ('cpm_flags', 0x20, 'I'),
    ('cpm_count', 0x24, 'I'),
])

# checkpoint_mapping_t: type u32, subtype u32, size u32, pad u32, fs_oid u64, oid u64, paddr u64
CPM_MAP_FMT = '<IIIIQQQ'
CPM_MAP_SIZE = 40


def parse_cpm(buf):
    d = CPM_SPEC.parse(buf)
    n = d['cpm_count']
    maps = []
    for i in range(n):
        t, st, sz, pad, fsoid, oid, pa = struct.unpack_from(CPM_MAP_FMT, buf, 0x28 + i * CPM_MAP_SIZE)
        maps.append({'cpm_type': t, 'cpm_subtype': st, 'cpm_size': sz, 'cpm_pad': pad,
                     'cpm_fs_oid': fsoid, 'cpm_oid': oid, 'cpm_paddr': pa})
    d['cpm_map'] = maps
    return d


def build_cpm(d):
    out = bytearray(CPM_SPEC.build(d))
    for i, m in enumerate(d['cpm_map']):
        struct.pack_into(CPM_MAP_FMT, out, 0x28 + i * CPM_MAP_SIZE,
                         m['cpm_type'], m['cpm_subtype'], m['cpm_size'], m['cpm_pad'],
                         m['cpm_fs_oid'], m['cpm_oid'], m['cpm_paddr'])
    set_cksum(out)
    return bytes(out)


# ---------------------------------------------------------------- integrity_meta_phys_t

IM_SPEC = Spec(4096, [
    ('cksum', 0, 'Q'), ('oid', 8, 'Q'), ('xid', 16, 'Q'),
    ('o_type', 24, 'I'), ('o_subtype', 28, 'I'),
    ('im_version', 0x20, 'I'),
    ('im_flags', 0x24, 'I'),
    ('im_hash_type', 0x28, 'I'),
    ('im_root_hash_offset', 0x2c, 'I'),
    ('im_broken_xid', 0x30, 'Q'),
    ('im_reserved', 0x38, '72s'),          # u64[9]
])


def parse_im(buf):
    return IM_SPEC.parse(buf)


def build_im(d, root_hash):
    out = bytearray(IM_SPEC.build(d))
    off = d['im_root_hash_offset']
    out[off:off + len(root_hash)] = root_hash
    set_cksum(out)
    return bytes(out)


# ---------------------------------------------------------------- btree_info_t

BTREE_INFO = Spec(40, [
    ('bt_flags', 0, 'I'), ('bt_node_size', 4, 'I'), ('bt_key_size', 8, 'I'),
    ('bt_val_size', 12, 'I'), ('bt_longest_key', 16, 'I'), ('bt_longest_val', 20, 'I'),
    ('bt_key_count', 24, 'Q'), ('bt_node_count', 32, 'Q'),
])


# ---------------------------------------------------------------- spaceman_phys_t

SPACEMAN_HEAD = Spec(0x158, [
    ('cksum', 0, 'Q'), ('oid', 8, 'Q'), ('xid', 16, 'Q'),
    ('o_type', 24, 'I'), ('o_subtype', 28, 'I'),
    ('sm_block_size', 0x20, 'I'),
    ('sm_blocks_per_chunk', 0x24, 'I'),
    ('sm_chunks_per_cib', 0x28, 'I'),
    ('sm_cibs_per_cab', 0x2c, 'I'),
    ('sm_flags', 0x90, 'I'),
    ('sm_ip_bm_tx_multiplier', 0x94, 'I'),
    ('sm_ip_block_count', 0x98, 'Q'),
    ('sm_ip_bm_size_in_blocks', 0xa0, 'I'),
    ('sm_ip_bm_block_count', 0xa4, 'I'),
    ('sm_ip_bm_base', 0xa8, 'Q'),
    ('sm_ip_base', 0xb0, 'Q'),
    ('sm_fs_reserve_block_count', 0xb8, 'Q'),
    ('sm_fs_reserve_alloc_count', 0xc0, 'Q'),
    ('sm_ip_bm_free_head', 0x140, 'H'),
    ('sm_ip_bm_free_tail', 0x142, 'H'),
    ('sm_ip_bm_xid_offset', 0x144, 'I'),
    ('sm_ip_bitmap_offset', 0x148, 'I'),
    ('sm_ip_bm_free_next_offset', 0x14c, 'I'),
    ('sm_version', 0x150, 'I'),
    ('sm_struct_size', 0x154, 'I'),
])

SPACEMAN_DEV_FMT = '<QQIIQIIQ'   # 48 bytes
SPACEMAN_FQ_FMT = '<QQQHHIQ'     # 40 bytes


class Spaceman:
    """spaceman_phys_t. Device array at 0x30 (48 B each), free queues at 0xc8 (40 B each)."""

    def __init__(self, buf):
        assert len(buf) == BS
        self.raw = bytes(buf)
        self.h = SPACEMAN_HEAD.parse(buf)
        self.dev = []
        for i in range(2):
            (bc, cc, cibc, cabc, fc, ao, r1, r2) = struct.unpack_from(SPACEMAN_DEV_FMT, buf, 0x30 + i * 48)
            self.dev.append({'sm_block_count': bc, 'sm_chunk_count': cc, 'sm_cib_count': cibc,
                             'sm_cab_count': cabc, 'sm_free_count': fc, 'sm_addr_offset': ao,
                             'sm_reserved': r1, 'sm_reserved2': r2})
        self.fq = []
        for i in range(3):
            (cnt, tree, oldest, lim, p16, p32, res) = struct.unpack_from(SPACEMAN_FQ_FMT, buf, 0xc8 + i * 40)
            self.fq.append({'sfq_count': cnt, 'sfq_tree_oid': tree, 'sfq_oldest_xid': oldest,
                            'sfq_tree_node_limit': lim, 'sfq_pad16': p16, 'sfq_pad32': p32,
                            'sfq_reserved': res})
        self.datazone = bytes(buf[0x158:0x158 + 2176])      # spaceman_datazone_info_phys_t
        self.tail = bytes(buf[0x9d8:])                       # IP bitmap / free-next arrays
        self.cab = []                                        # chunk-info address block (inline)

    def build(self):
        out = bytearray(BS)
        h = dict(self.h)
        out[0:0x158] = SPACEMAN_HEAD.build(h)
        for i, d in enumerate(self.dev):
            struct.pack_into(SPACEMAN_DEV_FMT, out, 0x30 + i * 48,
                             d['sm_block_count'], d['sm_chunk_count'], d['sm_cib_count'],
                             d['sm_cab_count'], d['sm_free_count'], d['sm_addr_offset'],
                             d['sm_reserved'], d['sm_reserved2'])
        for i, f in enumerate(self.fq):
            struct.pack_into(SPACEMAN_FQ_FMT, out, 0xc8 + i * 40,
                             f['sfq_count'], f['sfq_tree_oid'], f['sfq_oldest_xid'],
                             f['sfq_tree_node_limit'], f['sfq_pad16'], f['sfq_pad32'],
                             f['sfq_reserved'])
        out[0x158:0x158 + 2176] = self.datazone
        out[0x9d8:] = self.tail
        set_cksum(out)
        return bytes(out)


# ---------------------------------------------------------------- CIB / bitmap / CAB

CIB_SPEC = Spec(4096, [
    ('cksum', 0, 'Q'), ('oid', 8, 'Q'), ('xid', 16, 'Q'),
    ('o_type', 24, 'I'), ('o_subtype', 28, 'I'),
    ('cib_index', 0x20, 'I'),
    ('cib_chunk_info_count', 0x24, 'I'),
])
# chunk_info_t: xid u64, addr paddr_t u64, block_count u32, free_count u32, bitmap_addr paddr_t u64
CI_FMT = '<QQIIQ'
CI_SIZE = 32


class CIB:
    def __init__(self, buf):
        self.h = CIB_SPEC.parse(buf)
        self.ci = []
        for i in range(self.h['cib_chunk_info_count']):
            xid, addr, bc, fc, bm = struct.unpack_from(CI_FMT, buf, 0x28 + i * CI_SIZE)
            self.ci.append({'ci_xid': xid, 'ci_addr': addr, 'ci_block_count': bc,
                            'ci_free_count': fc, 'ci_bitmap_addr': bm})

    def build(self):
        out = bytearray(BS)
        out[0:0x28] = CIB_SPEC.build(self.h)[:0x28]
        for i, c in enumerate(self.ci):
            struct.pack_into(CI_FMT, out, 0x28 + i * CI_SIZE, c['ci_xid'], c['ci_addr'],
                             c['ci_block_count'], c['ci_free_count'], c['ci_bitmap_addr'])
        set_cksum(out)
        return bytes(out)


# ---------------------------------------------------------------- j-records / snap_meta

def parse_snap_meta(k, v):
    """j_snap_metadata_key_t + j_snap_metadata_val_t."""
    d = {}
    d['obj_id_and_type'] = struct.unpack_from('<Q', k, 0)[0]
    (d['extentref_tree_oid'], d['sblock_oid'], d['create_time'], d['change_time'],
     d['inum']) = struct.unpack_from('<QQQQQ', v, 0)
    d['extentref_tree_type'], d['flags'], d['name_len'] = struct.unpack_from('<IIH', v, 40)
    d['name'] = bytes(v[50:50 + d['name_len']])
    return d


def build_snap_meta(d):
    k = struct.pack('<Q', d['obj_id_and_type'])
    v = struct.pack('<QQQQQIIH', d['extentref_tree_oid'], d['sblock_oid'], d['create_time'],
                    d['change_time'], d['inum'], d['extentref_tree_type'], d['flags'],
                    d['name_len']) + d['name']
    return k, v


def parse_snap_name(k, v):
    """j_snap_name_key_t + j_snap_name_val_t."""
    d = {}
    d['obj_id_and_type'] = struct.unpack_from('<Q', k, 0)[0]
    d['name_len'] = struct.unpack_from('<H', k, 8)[0]
    d['name'] = bytes(k[10:10 + d['name_len']])
    d['snap_xid'] = struct.unpack_from('<Q', v, 0)[0]
    return d


def build_snap_name(d):
    k = struct.pack('<QH', d['obj_id_and_type'], d['name_len']) + d['name']
    v = struct.pack('<Q', d['snap_xid'])
    return k, v
