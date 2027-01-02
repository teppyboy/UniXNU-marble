# SPDX-License-Identifier: BSD-2-Clause-Patent
"""Version-locked native iOS 27.3.1 (24C101) Bluetooth routing and image metadata."""
import hashlib
import importlib.util
import struct
from pathlib import Path

_spec = importlib.util.spec_from_file_location('qbt_inspect_ios', Path(__file__).with_name('inspect-ios.py'))
_inspect = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_inspect)

ORIGINAL_SHA256 = '8b20ab44a337fe5565509cee6704beaf98e0231aed6fd7597386a372dc3cb33b'
ORIGINAL_UUID = '07044890-3ED8-3D2C-8BB1-AF919B8C758B'
ORIGINAL_UUID_BYTES = '{0x07,0x04,0x48,0x90,0x3e,0xd8,0x3d,0x2c,0x8b,0xb1,0xaf,0x91,0x9b,0x8c,0x75,0x8b}'
BASE = 0x100000000
CAVE = 0x100badb40
CAVE_END = 0x100bb0000
DESCRIPTORS = 0x100c31b30
DESCRIPTOR_COUNT = 0x118
SUPPORT_TABLE = 0x100cc2948
SUPPORT_BYTES = 64
LE_FEATURES = 0x100cc2826
FACTORIES = (0x100518ae0, 0x10051a004, 0x10051a04c)
CONTROLLER_THUNK = 0x1004b1804
CONTROLLER_INIT = 0x1004b0ad4
VIRTUAL_MACHINE_CHECK = 0x100577e9c
UNKNOWN_PRODUCT_CHECK = 0x10051a3e0
HOST_BUFFER_STATUS = 0x100330568
HOST_FLOW_UNSUPPORTED = 0x1003305a0
ERRONEOUS_STATUS = 0x10033065c
ADDRESS_REFRESH = 0x1003ad0e8
ADDRESS_REFRESH_TARGET = 0x10038feac
ADDRESS_INDEX = 0x100c4c006
ADDRESS_ENTRIES = 0x100c4c007
ADV_ADDRESS_CACHED = 0x1000dec14
ADDRESS_FALLBACK = 0x1003ad210
ADDRESS_FINISH = 0x1003ad178
ADDRESS_RETURN = 0x1003ad18c
COMMAND_SUBMIT = 0x100065464
SET_RANDOM_ADDRESS = 0xa5
SCAN_PARAMS_SUBMIT = 0x10008be3c
SCAN_ENABLE_SUBMIT = 0x1000eb60c
SCAN_ENABLE_RETURN = 0x1000eb610
SCAN_ENABLE_NEXT = 0x1000eb79c
REGISTER = 0x10037d29c
REGISTERED_CHIP = 0x100c3363c
REGISTERED_CONTEXT = 0x100c40f38
VENDOR_INIT = 0x10037d0d4
VENDOR_INIT_SITE = 0x10037d0f4
VENDOR_INIT_DONE = 0x10037d274
VENDOR_CHIP = 0x100c40310
VENDOR_OPS = 0x100c40420
VENDOR_OPS_BYTES = 0xb08
VENDOR_HOOKS = (0x100c3fb40, 0x100c3fb60, 0x100c3f760, 0x100c40f28)
VENDOR_OPCODES = 0x100c40f30
CALLBACKS = ((0x10037d410, 0x10037d434, 0x10037d4e0, 0x100c40f78),
             (0x10037d538, 0x10037d55c, 0x10037d5d0, 0x100c41128))
OPTIONAL_STEP = 0x10032f434
OPTIONAL_SUPPORT_BIT = 0x100cc295a
FEATURE_CALLBACKS = ((0, 0x10032fe88, 0x10032ff74, 0x10032ff84, 1),
                     (1, 0x10032fcf0, 0x10032fe58, 0x10032fe68, 2))
CHAIN_NEXT = 0x1003dcf84
CHAIN_FAIL = 0x1003dd078
CHAIN_CONTEXT = 0x100c3f6f0
MODEL_GETTER = 0x1000071f0
MODEL_VTABLE = 0x100bc4070
MODEL_CAPABILITIES = dict(ext_adv=0xa30, periodic_adv=0xa38, periodic_sync=0xa40,
    past_sender=0xa48, past_recipient=0xa50, ext_scan=0xac0, enhanced_connection=0xac8,
    spec_adv=0xad8, coded_phy=0xba8, phy_2m=0xbb8, adv_sets=0x1138)
H4_PRESTOP = 0x10030d62c
ROOT_KEY_STORE_CHECK = 0x1008692cc
ROOT_KEY_FAILURE = 0x100869398
ROOT_KEY_LOAD_RESULT = 0x10086941c
ROOT_KEY_READS = (0x100868dbc, 0x100868e78, 0x100868f30, 0x100868f80, 0x10086900c, 0x100869300)
ROOT_KEY_WRITES = (0x100868e24, 0x100868edc, 0x10086904c, 0x100869128, 0x10086916c, 0x100869214,
                   0x10086929c, 0x100869370)
TRANSPORT = 0x100c31aa0
H4_TABLE = 0x100c319f8
NATIVE_STATE = 0x100cc3f80
NATIVE_STATE_BYTES = 128
NATIVE_DYLIB = b'/usr/lib/QcaBTType0.dylib'
ADV_START = 0x1007d8234
ADV_MODE = 0x90
ADV_CAPACITY = 6
CAP_OFFSETS = {name: 16 + index for index, name in enumerate(MODEL_CAPABILITIES) if name != 'adv_sets'}
CAP_OFFSETS['adv_sets'] = 28
NATIVE_BINDINGS = dict(STATE=NATIVE_STATE, STATE_BYTES=NATIVE_STATE_BYTES,
    DESCRIPTORS=DESCRIPTORS, DESCRIPTOR_COUNT=DESCRIPTOR_COUNT,
    SUPPORT_TABLE=SUPPORT_TABLE, SUPPORT_BYTES=SUPPORT_BYTES, LE_FEATURES=LE_FEATURES,
    SUBMIT=COMMAND_SUBMIT, ADVANCE=0x10032c598, CHAIN_FAIL=CHAIN_FAIL,
    CHAIN_CONTEXT=CHAIN_CONTEXT, INIT_SUBMIT_FLAG=0x100cc292c, MODEL=MODEL_GETTER,
    SET_EXT_ADV=0x10038edf0, SET_SPEC_ADV=0x10038ede4, SET_ADV_HANDLES=0x10038ee0c,
    SET_ENH_CONNECTION=0x10039e574, SET_EXT_SCAN=0x1003b4820, SET_EXT_SCAN_HCI=0x1003b47ac,
    SET_CODED_SCAN=0x1003b4834,
    SET_PERIODIC_ADV=0x100390200, SET_PERIODIC_SYNC=0x10029bd60,
    CACHE_EXT_ADV=0x100c51e20, CACHE_EXT_SCAN=0x100c51e10, CACHE_SPEC_ADV=0x100c51f88,
    CACHE_ENH_CONNECTION=0x100c51f98, CACHE_PERIODIC_ADV=0x100c51e30,
    CACHE_PERIODIC_SYNC=0x100c51e40, CACHE_PAST_SEND=0x100c51e50,
    CACHE_PAST_RECV=0x100c51e60, CACHE_CODED_PHY=0x100c51f40, CACHE_PHY_2M=0x100c33df0,
    LEGACY_STEP=0x100a1e4da, ALL_STEP=0x100a1e46a, MODEL_MULTIPLE_ADV=0xa0,
    ADV_MODE=ADV_MODE, ADV_CAPACITY=ADV_CAPACITY, ID_ADV_SETS=0xd1)
SETTER_DESTINATIONS = dict(SET_EXT_ADV=0x100c46100, SET_SPEC_ADV=0x100c460b9,
    SET_ADV_HANDLES=0x100c411b0, SET_ENH_CONNECTION=0x100c46f7a,
    SET_EXT_SCAN=0x100c4cca5, SET_EXT_SCAN_HCI=0x100c4cca7, SET_CODED_SCAN=0x100c4cca3,
    SET_PERIODIC_ADV=0x100c46e30, SET_PERIODIC_SYNC=0x100c3b0b0)
EXPECTED_SLOT_TARGETS = dict(periodic_sync='0x1004b21a0', adv_sets='0x1004d290c')
VARIANT_STUB = 0x10000d940
BZERO = 0x1009176fc
PACIBSP = 0xd503237f
RET = 0xd65f03c0


def relative(pc, target, bits):
    delta = target - pc
    if delta % 4 or not -(1 << (bits + 1)) <= delta < (1 << (bits + 1)):
        raise ValueError(f'branch outside aligned range: {pc:#x} -> {target:#x}')
    return (delta // 4) & ((1 << bits) - 1)


def branch(pc, target, link=False):
    return (0x94000000 if link else 0x14000000) | relative(pc, target, 26)


def cbnz(pc, reg, target):
    return 0x35000000 | relative(pc, target, 19) << 5 | reg


def adrp(pc, reg, target):
    pages = ((target & ~4095) - (pc & ~4095)) >> 12
    if not -(1 << 20) <= pages < (1 << 20):
        raise ValueError('ADRP outside range')
    pages &= (1 << 21) - 1
    return 0x90000000 | (pages & 3) << 29 | (pages >> 2) << 5 | reg


def add(reg, source, value):
    if not 0 <= value < 4096:
        raise ValueError('ADD immediate outside range')
    return 0x91000000 | value << 10 | source << 5 | reg


def memory(op, reg, base, offset, scale):
    if offset % scale or not 0 <= offset // scale < 4096:
        raise ValueError('load/store offset outside range')
    return op | (offset // scale) << 10 | base << 5 | reg


def mov_w(reg, value):
    if not 0 <= value <= 65535:
        raise ValueError('MOV immediate outside range')
    return 0x52800000 | value << 5 | reg


class NativeImage(_inspect.Image):
    def __init__(self, path):
        super().__init__(path)
        if hashlib.sha256(self.data).hexdigest() != ORIGINAL_SHA256:
            raise ValueError('bluetoothd must match the locked iOS 27.3.1 (24C101) original SHA-256')
        if self.uuid != ORIGINAL_UUID or self.subtype != 0x80000002:
            raise ValueError('bluetoothd UUID or arm64e subtype differs')
        self.original = self.data
        self.data = bytearray(self.data)
        self.cursor = CAVE
        self.patches = []
        self.entries = {}
        self.fixups = self.chained_fixups()
        start, end = self.offset(CAVE), self.offset(CAVE_END - 1) + 1
        if any(self.data[start:end]):
            raise ValueError('executable tail is occupied')
        for section in self.sections:
            if max(CAVE, section['address']) < min(CAVE_END, section['address'] + section['size']):
                raise ValueError('executable tail overlaps a section')
        text = next(s for s in self.segments if s[0] == '__TEXT')
        if CAVE_END > text[1] + text[4]:
            raise ValueError('executable tail is not file-backed __TEXT')
        if self.stubs.get('_bzero') != BZERO:
            raise ValueError('bzero import differs')
        self.validate_layout()

    def validate_layout(self):
        def require(site, actual, expected, what):
            if actual != expected:
                raise ValueError(f'{what} encoding differs at {site:#x}: {actual:#x} != {expected:#x}')
        if SUPPORT_TABLE != 0x100cc2948:
            raise ValueError('24C101 support table address differs')
        require(0x100331ee4, self.word(0x100331ee4), adrp(0x100331ee4, 23, SUPPORT_TABLE & ~4095),
                'supported-commands store ADRP')
        require(0x100331ee8, self.word(0x100331ee8), add(23, 23, SUPPORT_TABLE & 4095),
                'supported-commands store ADD')
        require(0x100331eec, self.word(0x100331eec), 0xad010ee2, 'supported-commands upper store')
        require(0x100331ef0, self.word(0x100331ef0), 0xad0006e0, 'supported-commands lower store')
        for adrp_site, add_site, load_site in (
                (0x10032e67c, 0x10032e680, 0x10032e684),
                (0x1000655a0, 0x1000655a4, 0x1000655a8),
                (0x1000fa520, 0x1000fa524, 0x1000fa528)):
            require(adrp_site, self.word(adrp_site), adrp(adrp_site, 10, SUPPORT_TABLE & ~4095),
                    'supported-commands load ADRP')
            require(add_site, self.word(add_site), add(10, 10, SUPPORT_TABLE & 4095),
                    'supported-commands load ADD')
            require(load_site, self.word(load_site), 0x38696949, 'supported-commands load')
        require(0x10031e6a0, self.word(0x10031e6a0), adrp(0x10031e6a0, 9, LE_FEATURES & ~4095),
                'LE-features store ADRP')
        require(0x10031e6a4, self.word(0x10031e6a4), add(9, 9, LE_FEATURES & 4095),
                'LE-features store ADD')
        require(0x10031e6a8, self.word(0x10031e6a8), 0xf9000928, 'LE-features upper store')
        require(0x10031e6ac, self.word(0x10031e6ac), 0x3d800120, 'LE-features lower store')
        require(0x10006c130, self.word(0x10006c130), 0x7104601f, 'descriptor count check')
        require(0x10006c144, self.word(0x10006c144), adrp(0x10006c144, 9, DESCRIPTORS & ~4095),
                'descriptor lookup ADRP')
        require(0x10006c148, self.word(0x10006c148), add(9, 9, DESCRIPTORS & 4095),
                'descriptor lookup ADD')
        require(0x10006c14c, self.word(0x10006c14c), 0x8b080120, 'descriptor lookup add')
        require(ADDRESS_REFRESH, self.word(ADDRESS_REFRESH),
                branch(ADDRESS_REFRESH, ADDRESS_REFRESH_TARGET, True), 'address refresh call')
        require(ADDRESS_REFRESH + 4, self.word(ADDRESS_REFRESH + 4), 0x39400268,
                'address refresh flag load')
        require(0x10008be38, self.word(0x10008be38), mov_w(0, 0xab), 'legacy scan params descriptor')
        require(SCAN_PARAMS_SUBMIT, self.word(SCAN_PARAMS_SUBMIT),
                branch(SCAN_PARAMS_SUBMIT, COMMAND_SUBMIT, True), 'legacy scan params submit')
        require(0x1000eb5e0, self.word(0x1000eb5e0), mov_w(0, 0xd8), 'extended scan enable descriptor')
        require(0x1000eb5e4, self.word(0x1000eb5e4), branch(0x1000eb5e4, SCAN_ENABLE_SUBMIT, False),
                'extended scan enable submit branch')
        require(0x1000eb608, self.word(0x1000eb608), mov_w(0, 0xac), 'legacy scan enable descriptor')
        require(SCAN_ENABLE_SUBMIT, self.word(SCAN_ENABLE_SUBMIT),
                branch(SCAN_ENABLE_SUBMIT, COMMAND_SUBMIT, True), 'scan enable submit')
        require(SCAN_ENABLE_RETURN, self.word(SCAN_ENABLE_RETURN),
                branch(SCAN_ENABLE_RETURN, SCAN_ENABLE_NEXT, False), 'scan enable return branch')

    def chained_fixups(self):
        at = 32
        payload = None
        count = struct.unpack_from('<I', self.data, 16)[0]
        for _ in range(count):
            command, size = struct.unpack_from('<II', self.data, at)
            if command == 0x80000034:
                payload, length = struct.unpack_from('<II', self.data, at + 8)
                if payload + length > len(self.data):
                    raise ValueError('chained fixups extend beyond image')
            at += size
        if payload is None:
            raise ValueError('native image has no chained fixups')
        version, starts = struct.unpack_from('<II', self.data, payload)
        if version != 0:
            raise ValueError('unknown chained fixup version')
        starts += payload
        count = struct.unpack_from('<I', self.data, starts)[0]
        if count != len(self.segments):
            raise ValueError('chained fixup segment count differs')
        result = {}
        for index, segment in enumerate(self.segments):
            delta = struct.unpack_from('<I', self.data, starts + 4 + index * 4)[0]
            if not delta:
                continue
            header = starts + delta
            size, page_size, form, offset, _, pages = struct.unpack_from('<IHHQIH', self.data, header)
            if form != 12 or page_size != 16384 or size < 22 + pages * 2:
                raise ValueError('native USERLAND24 page format differs')
            if self.base + offset != segment[1]:
                raise ValueError('chained fixup segment address differs')
            for page in range(pages):
                first = struct.unpack_from('<H', self.data, header + 22 + page * 2)[0]
                if first == 0xffff:
                    continue
                if first & 0x8000 or first >= page_size:
                    raise ValueError('unsupported multi-start native fixup page')
                page_va = self.base + offset + page * page_size
                va = page_va + first
                while True:
                    if va in result or va + 8 > page_va + page_size:
                        raise ValueError('native fixup chain crosses its page')
                    raw = struct.unpack_from('<Q', self.data, self.offset(va))[0]
                    result[va] = raw
                    step = (raw >> 51) & 0x7ff
                    if not step:
                        break
                    va += step * 8
        return result

    def capability_slots(self):
        result = {}
        for name, slot in MODEL_CAPABILITIES.items():
            address = MODEL_VTABLE + slot
            raw = self.fixups.get(address)
            if raw is None or raw >> 62 != 2 or (raw >> 49) & 3 != 0:
                raise ValueError(f'{name} is not an authenticated IA rebase')
            result[name] = dict(slot=hex(slot), address=hex(address),
                                target=hex(self.base + (raw & 0xffffffff)),
                                diversity=hex((raw >> 32) & 65535),
                                address_diversity=bool((raw >> 48) & 1))
        return result

    def put(self, va, words, expected=None):
        if expected is not None:
            actual = [self.word(va + 4 * n) for n in range(len(expected))]
            if actual != expected:
                raise ValueError(f'instruction mismatch at {va:#x}: {[hex(w) for w in actual]} != {[hex(w) for w in expected]}')
        for n, word in enumerate(words):
            struct.pack_into('<I', self.data, self.offset(va + 4 * n), word)
        if expected is not None:
            self.patches.append(dict(address=hex(va), original=[hex(w) for w in expected],
                                     patched=[hex(w) for w in words]))

    def emit(self, name, words):
        start = self.cursor
        if start + 4 * len(words) > CAVE_END:
            raise ValueError('native trampoline tail exhausted')
        self.put(start, [word(start + n * 4) if callable(word) else word for n, word in enumerate(words)])
        self.cursor += 4 * len(words)
        self.entries[name] = hex(start)
        return start

    def address_words(self, reg, address):
        return [lambda pc: adrp(pc, reg, address), add(reg, reg, address & 4095)]

    def descriptor(self, opcode):
        matches = []
        for index in range(DESCRIPTOR_COUNT):
            va = DESCRIPTORS + index * 24
            op, bits = struct.unpack_from('<HHH', self.data, self.offset(va))[1:]
            if op == opcode:
                matches.append((index, bits))
        if len(matches) != 1:
            raise ValueError(f'opcode {opcode:#x} has no unique native descriptor')
        return matches[0]

    def vendor_routing(self):
        for site in FACTORIES:
            self.put(site, [mov_w(1, 0)], [mov_w(1, 15)])
        entry = self.emit('controller_type', [mov_w(1, 0),
            lambda pc: branch(pc, CONTROLLER_INIT)])
        self.put(CONTROLLER_THUNK, [branch(CONTROLLER_THUNK, entry)],
                 [branch(CONTROLLER_THUNK, CONTROLLER_INIT)])
        self.put(UNKNOWN_PRODUCT_CHECK, [0xd503201f], [0x340002a0])
        self.put(VIRTUAL_MACHINE_CHECK, [mov_w(0, 0), RET], [PACIBSP, 0xd10083ff])
        self.put(HOST_BUFFER_STATUS, [0xaa1f03e0], [0xaa1303e0])
        self.put(HOST_FLOW_UNSUPPORTED, [0xd503201f], [0x540001c1])
        self.put(ERRONEOUS_STATUS, [0xaa1f03e0], [0xaa1303e0])
        start = self.cursor
        skip = start + 8 * 4
        entry = self.emit('address_first', [lambda pc: branch(pc, ADDRESS_REFRESH_TARGET, True), 0x39400268,
            lambda pc: 0x34000008 | relative(pc, skip, 19) << 5, 0x91000668, 0xf90003e8,
            0xaa1f03e1, mov_w(0, SET_RANDOM_ADDRESS), lambda pc: branch(pc, COMMAND_SUBMIT, True),
            lambda pc: branch(pc, ADDRESS_REFRESH + 4)])
        self.put(ADDRESS_REFRESH, [branch(ADDRESS_REFRESH, entry)],
                 [branch(ADDRESS_REFRESH, ADDRESS_REFRESH_TARGET, True)])
        self.put(ADV_ADDRESS_CACHED, [0xd503201f], [0x54000320])
        self.put(ADDRESS_FALLBACK, [branch(ADDRESS_FALLBACK, ADDRESS_FINISH)],
                 [branch(ADDRESS_FALLBACK, ADDRESS_RETURN)])
        # A scan enable with a random own address must be queued after 0x2005
        # Set Random Address. Submit the current per-set address first through
        # the native command queue, then continue the original scan enable call.
        start = self.cursor
        skip = start + 15 * 4
        entry = self.emit('scan_enable_guard', [
            0xd10103ff,  # sub sp, sp, #0x40
            0xa90207e0,  # stp x0, x1, [sp, #0x20]
            lambda pc: adrp(pc, 8, ADDRESS_INDEX & ~4095),
            memory(0x39400000, 9, 8, ADDRESS_INDEX & 4095, 1),
            0xd37df12a,  # lsl x10, x9, #3
            0xcb09014a,  # sub x10, x10, x9
            0x91001d4a,  # add x10, x10, #7
            0x8b0a010a,  # add x10, x8, x10
            memory(0x39400000, 11, 10, 0, 1),
            lambda pc: 0x34000000 | relative(pc, skip, 19) << 5 | 11,
            0x9100054a,  # add x10, x10, #1
            0xf90003ea,  # str x10, [sp]
            0xaa1f03e1,  # mov x1, xzr
            mov_w(0, SET_RANDOM_ADDRESS),
            lambda pc: branch(pc, COMMAND_SUBMIT, True),
            0xa94207e0,  # ldp x0, x1, [sp, #0x20]
            0x910103ff,  # add sp, sp, #0x40
            lambda pc: branch(pc, COMMAND_SUBMIT, True),
            lambda pc: branch(pc, SCAN_ENABLE_RETURN)])
        self.put(SCAN_ENABLE_SUBMIT, [branch(SCAN_ENABLE_SUBMIT, entry)],
                 [branch(SCAN_ENABLE_SUBMIT, COMMAND_SUBMIT, True)])
        start = self.cursor
        entry = self.emit('registration', [lambda pc: cbnz(pc, 0, start + 8),
            lambda pc: branch(pc, REGISTER + 16), 0x51000409,
            lambda pc: branch(pc, REGISTER + 4)])
        self.put(REGISTER, [branch(REGISTER, entry)], [0x51000409])

        start = self.cursor
        words = [None] + self.address_words(0, VENDOR_OPS) + [mov_w(1, VENDOR_OPS_BYTES),
                  lambda pc: branch(pc, BZERO, True)]
        for address in VENDOR_HOOKS:
            words.extend([lambda pc, a=address: adrp(pc, 8, a),
                          memory(0xf9000000, 31, 8, address & 4095, 8)])
        words.extend([lambda pc: adrp(pc, 8, VENDOR_OPCODES),
                      memory(0xb9000000, 31, 8, VENDOR_OPCODES & 4095, 4),
                      mov_w(0, 0), lambda pc: branch(pc, VENDOR_INIT_DONE)])
        original = start + 4 * len(words)
        words[0] = lambda pc: cbnz(pc, 0, original)
        words.extend([0x51000408, lambda pc: branch(pc, VENDOR_INIT_SITE + 4)])
        entry = self.emit('vendor_init', words)
        self.put(VENDOR_INIT_SITE, [branch(VENDOR_INIT_SITE, entry)], [0x51000408])

        for n, (_, site, epilogue, _) in enumerate(CALLBACKS):
            start = self.cursor
            entry = self.emit(f'callbacks_{n}', [lambda pc, t=start + 8: cbnz(pc, 8, t),
                lambda pc, t=epilogue: branch(pc, t), 0x51000509,
                lambda pc, t=site + 4: branch(pc, t)])
            self.put(site, [branch(site, entry)], [0x51000509])

        index, bits = self.descriptor(0x0c5b)
        if (index, bits) != (0x7c, 0x1208):
            raise ValueError('optional command descriptor differs')
        byte, mask = bits >> 8, bits & 255
        if byte >= SUPPORT_BYTES or mask != 8:
            raise ValueError('optional command support bit differs')
        address = SUPPORT_TABLE + byte
        if address != OPTIONAL_SUPPORT_BIT:
            raise ValueError('optional command support bit address differs')
        start = self.cursor
        entry = self.emit('optional_0c5b', [lambda pc: adrp(pc, 16, address),
            memory(0x39400000, 16, 16, address & 4095, 1),
            lambda pc: 0x36180010 | relative(pc, start + 20, 14) << 5,
            0xd100c3ff, lambda pc: branch(pc, OPTIONAL_STEP + 8),
            lambda pc: adrp(pc, 8, CHAIN_CONTEXT),
            memory(0xf9400000, 0, 8, CHAIN_CONTEXT & 4095, 8),
            0xd50323ff,
            lambda pc: branch(pc, CHAIN_NEXT)])
        site = OPTIONAL_STEP + 4
        self.put(site, [branch(site, entry)], [0xd100c3ff])
        return self

    def volatile_root_keys(self):
        for site in ROOT_KEY_READS:
            word = self.word(site)
            if word & 0xff00001f != 0x54000001:
                raise ValueError(f'root key read branch differs at {site:#x}: {word:#x}')
            target = site + ((word >> 5 & 0x7ffff) << 2)
            self.put(site, [branch(site, target)], [word])
        for site in ROOT_KEY_WRITES:
            word = self.word(site)
            if word & 0xff00001f != 0x34000000:
                raise ValueError(f'root key write branch differs at {site:#x}: {word:#x}')
            offset = word >> 5 & 0x7ffff
            offset = offset - (1 << 19) if offset >> 18 else offset
            self.put(site, [branch(site, site + (offset << 2))], [word])
        self.put(ROOT_KEY_STORE_CHECK, [0xd503201f], [0x350016c0])
        self.put(ROOT_KEY_FAILURE, [mov_w(24, 0)], [mov_w(24, 0x82)])
        self.put(ROOT_KEY_LOAD_RESULT, [0xaa1f03f8], [0xaa0003f8])
        return self

    def h4_shutdown(self):
        if self.word(H4_TABLE) != 1 or struct.unpack_from('<Q', self.data, self.offset(H4_TABLE) + 0x60)[0]:
            raise ValueError('native H4 table or empty pre-stop extension differs')
        expected = [adrp(H4_PRESTOP, 8, TRANSPORT),
                    memory(0xf9400000, 8, 8, TRANSPORT & 4095, 8),
                    memory(0xb9400000, 9, 8, 0, 4),
                    0x7100013f,  # cmp w9, #0
                    0x7a4b1924,  # ccmp w9, #0xb, #4, ne
                    0x54000041]  # b.ne H4_PRESTOP+28
        if [self.word(H4_PRESTOP + i * 4) for i in range(6)] != expected:
            raise ValueError('native pre-stop transport lookup differs')
        start = self.cursor
        entry = self.emit('h4_prestop', [
            lambda pc: adrp(pc, 8, TRANSPORT), expected[1], expected[2],
            0x7100053f,  # cmp w9, #1 (H4)
            lambda pc: 0x54000000 | relative(pc, start + 32, 19) << 5,  # b.eq ret
            0x7100013f,  # cmp w9, #0
            0x7a4b1924,  # ccmp w9, #0xb, #4, ne
            lambda pc: 0x54000001 | relative(pc, start + 36, 19) << 5,  # b.ne H4_PRESTOP+20
            RET,
            lambda pc: branch(pc, H4_PRESTOP + 20)])
        self.put(H4_PRESTOP, [branch(H4_PRESTOP, entry)], expected[:1])
        return self

    def capability_adapter(self):
        segment = next(s for s in self.segments if s[0] == '__DATA')
        if not segment[1] <= NATIVE_STATE or NATIVE_STATE + NATIVE_STATE_BYTES > segment[1] + segment[2]:
            raise ValueError('native capability storage is outside writable data')
        for section in self.sections:
            if max(NATIVE_STATE, section['address']) < min(NATIVE_STATE + NATIVE_STATE_BYTES,
                                                          section['address'] + section['size']):
                raise ValueError('native capability storage overlaps a section')
        self.capability_slots()
        for name, slot in MODEL_CAPABILITIES.items():
            address = NATIVE_STATE + CAP_OFFSETS[name]
            op, scale = (0xb9400000, 4) if name == 'adv_sets' else (0x39400000, 1)
            getter = self.emit('get_' + name, [0xd503245f,
                lambda pc, a=address: adrp(pc, 8, a),
                memory(op, 0, 8, address & 4095, scale), RET])
            raw = self.fixups[MODEL_VTABLE + slot]
            new = (raw & 0xffffffff00000000) | (getter - self.base)
            self.put(MODEL_VTABLE + slot, [new & 0xffffffff, new >> 32],
                     [raw & 0xffffffff, raw >> 32])

        publisher = self.emit('publish', [PACIBSP, 0xa9bf7bfd, 0x910003fd,
            lambda pc: adrp(pc, 16, NATIVE_STATE),
            memory(0xf9400000, 16, 16, NATIVE_STATE & 4095, 8),
            0xd63f0a1f,
            0xa8c17bfd, 0xd65f0fff])
        for kind, entry, tail, epilogue, parameter in FEATURE_CALLBACKS:
            displaced = self.word(entry + 4)
            if self.word(entry) != PACIBSP or displaced not in (0xd10103ff, 0xd10183ff):
                raise ValueError('native feature callback prologue differs')
            capture = self.emit(f'features_{kind}', [lambda pc: adrp(pc, 8, NATIVE_STATE),
                memory(0xb9000000, 0, 8, (NATIVE_STATE & 4095) + 64, 4),
                mov_w(9, kind), memory(0xb9000000, 9, 8, (NATIVE_STATE & 4095) + 68, 4),
                memory(0xf9000000, parameter, 8, (NATIVE_STATE & 4095) + 72, 8),
                displaced, lambda pc, e=entry: branch(pc, e + 8)])
            self.put(entry + 4, [branch(entry + 4, capture)], [displaced])
            name = NATIVE_BINDINGS['ALL_STEP' if kind else 'LEGACY_STEP']
            expected = [adrp(tail, 1, name), add(1, 1, name & 4095), mov_w(0, 0),
                        branch(tail + 12, NATIVE_BINDINGS['ADVANCE'], True)]
            self.put(tail, [branch(tail, publisher, True), branch(tail + 4, epilogue),
                            0xd503201f, 0xd503201f], expected)

        prepare = self.emit('prepare_advertising', [0xa9bf7be0,
            lambda pc: adrp(pc, 16, NATIVE_STATE),
            memory(0xf9400000, 16, 16, (NATIVE_STATE & 4095) + 8, 8), 0xd63f0a1f,
            0xa8c17be0, 0xd10143ff, lambda pc: branch(pc, ADV_START + 8)])
        if self.word(ADV_START) != PACIBSP:
            raise ValueError('native broadcaster entry differs')
        self.put(ADV_START + 4, [branch(ADV_START + 4, prepare)], [0xd10143ff])

        at = self.load_commands_end
        size = (24 + len(NATIVE_DYLIB) + 1 + 7) & ~7
        first_section = min(s['offset'] for s in self.sections if s['segment'] == '__TEXT')
        if at + size > first_section or any(self.data[at:at + size]):
            raise ValueError('no empty load-command room for native library')
        command = struct.pack('<6I', 0xc, size, 24, 2, 0x10000, 0x10000) + NATIVE_DYLIB
        words = struct.unpack('<' + 'I' * (size // 4), command.ljust(size, b'\0'))
        self.put(self.base + at, words, [0] * len(words))
        count, total = struct.unpack_from('<II', self.data, 16)
        self.put(self.base + 16, [count + 1, total + size], [count, total])
        self.entries['capability_state'] = hex(NATIVE_STATE)
        self.entries['library'] = NATIVE_DYLIB.decode()
        return self

    def report(self):
        return dict(input_sha256=ORIGINAL_SHA256, input_uuid=self.uuid,
                    output_sha256=hashlib.sha256(self.data).hexdigest(),
                    stage='native-capability-adapter' if 'library' in self.entries else 'vendor-routing-and-h4-shutdown',
                    adapter_ready='library' in self.entries, hardware_verified=False,
                    cave_start=hex(CAVE), cave_end=hex(self.cursor),
                    entries=self.entries, patches=self.patches,
                    capability_slots=self.capability_slots(),
                    pending=([] if 'library' in self.entries else ['native capability publication']) +
                            ['payload installation and device verification'])


def layout_header():
    lines = ['/* Generated by native_ios27_24c101.py; external Apple image stays local. */',
             '#ifndef QBT_IOS27_LAYOUT_H', '#define QBT_IOS27_LAYOUT_H',
             '#include <stdint.h>', '#include <stddef.h>']
    lines += [f'#define QBT_{name} 0x{address:x}ULL' for name, address in NATIVE_BINDINGS.items()]
    lines += ['struct qbt_native_state {',
              '    void (*publish)(void);', '    void (*prepare)(void *);']
    lines += [f'    uint8_t {name};' for name in MODEL_CAPABILITIES if name != 'adv_sets']
    lines += ['    uint8_t reserved[2];', '    uint32_t adv_sets;',
              '    uint8_t reserved_tail[32];', '    uint32_t status, kind;',
              '    uintptr_t parameters;', '};']
    for name, offset in CAP_OFFSETS.items():
        lines += [f'_Static_assert(offsetof(struct qbt_native_state, {name}) == {offset}, "{name} ABI");']
    lines += ['_Static_assert(offsetof(struct qbt_native_state, status) == 64, "status ABI");',
              '_Static_assert(offsetof(struct qbt_native_state, parameters) == 72, "parameters ABI");',
              '#endif', '']
    return '\n'.join(lines)
