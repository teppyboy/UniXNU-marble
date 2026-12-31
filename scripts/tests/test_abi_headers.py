"""Offline checks for the pinned 24B119 original-class ABI header generator.

MARBLE_ABI_HEADERS=1 adds the end-to-end derivation, which needs the pinned
kernelcache and clang; run that one through B/swarm-boot/compile-slot.
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import abi_headers as abi

PURE = {'patch': None}


def entries(count, diversities):
    """Synthetic derived entries: `diversities` maps slot index -> diversity."""
    out = []
    for i in range(count):
        out.append({'target': 0x1000 + i * 4, 'auth': True, 'key': 0,
                    'diversity': diversities.get(i, 0x100 + i),
                    'address_diversity': 0, 'pure': i == count - 1})
    return out


def derived(entries_list, instance_size=4096, vtable=0x2000, metaclass=0x3000):
    return {'class': 'X', 'bundle': 'com.apple.x', 'vtable': vtable,
            'slots': len(entries_list), 'entries': entries_list,
            'metaclass': metaclass, 'metaclass_ctor': 0x4000,
            'instance_size': instance_size, 'get_meta_class': 0x5000,
            'constructors': [0x6000], 'destructors': [0x7000, 0x7004]}


class Discriminator(unittest.TestCase):
    def test_vectors(self):
        # Clang arm64e ptrauth vtable diversity, cross-checked in the producer
        # against compiled probes (1be2d21d:scripts/build_ios27_drivers.py:106).
        self.assertEqual(abi.discriminator('isa'), 0x6ae1)
        self.assertEqual(abi.discriminator('_ZN10IOWatchdog10enable3234Ev'), 0xe2f7)
        self.assertEqual(abi.discriminator('_ZN3Foo10enable3234Ev'), 0x4db7)

    def test_mangle(self):
        self.assertEqual(abi.mangle('Foo', 'bar'), '_ZN3Foo3barEv')
        self.assertEqual(abi.mangle('ApplePMGR', 'enableCPUCore', 'Ej'),
                         '_ZN9ApplePMGR13enableCPUCoreEj')
        self.assertEqual(abi.mangle('IOHIDDevice', 'newProductString', 'Ev', True),
                         '_ZNK11IOHIDDevice16newProductStringEv')

    def test_fast_matches_pure_python(self):
        for text in (b'', b'isa', b'_ZN3Foo10enable3234Ev', b'x' * 17):
            self.assertEqual(abi.siphash24_fast(text), abi.siphash24(text))

    def test_find_disc_name(self):
        with patch.object(abi, '_load_sip_lib', return_value=None):
            for counter in (1, 2, 7):
                name = f'opaque3_{counter}'
                want = abi.discriminator(abi.mangle('Foo', name))
                self.assertEqual(abi.find_disc_name('Foo', 'opaque', 3, want), name)


class PriorProfiles(unittest.TestCase):
    def test_pinned(self):
        for name, digest in abi.PRIOR_PROFILES.items():
            self.assertEqual(abi.sha256(abi.PRIOR / name), digest)
        self.assertTrue(json.loads((abi.PRIOR / 'legacy-display-22H384.json').read_text()))

    def test_changed_profile_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'usb-xdci-22G100.json'
            path.write_text('{}')
            with self.assertRaisesRegex(SystemExit, 'prior profile changed'):
                abi.prior_slots(path)

    def test_missing_profile_rejected(self):
        with tempfile.TemporaryDirectory() as tmp, \
                self.assertRaisesRegex(SystemExit, 'usb-xdci-22G100.json'):
            abi.prior_slots(Path(tmp) / 'usb-xdci-22G100.json')


class Semantics(unittest.TestCase):
    def prior(self, root, name, data):
        path = root / name
        path.write_text(json.dumps(data))
        return patch.dict(abi.PRIOR_PROFILES, {name: abi.sha256(path)}), \
            patch.object(abi, 'PRIOR', root)

    def test_usb(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slots = [['0x0', hex(0x100 + i)] for i in range(272)]
            pins, where = self.prior(root, 'usb-xdci-22G100.json',
                                     {'slots': slots, 'methods': {
                                         '204': {'returns': 'bool',
                                                 'parameters': 'unsigned'}}})
            info = derived(entries(272, {}))
            with pins, where:
                out = abi.build_semantics('AppleUSBXDCI', None, info)
            self.assertEqual(out['XDCI_CABLE_CONNECT'],
                             {'slot': 204, 'returns': 'bool',
                              'parameters': 'unsigned', 'signature': 'Ev'})
            self.assertEqual(out['XDCI_PERIODIC_SET']['signature'], 'Ej')
            self.assertEqual(len(out), len(abi.PRIOR_USB_SLOTS))

    def test_legacy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            slots = [['0x0', hex(0x100 + i)] for i in range(400)]
            slots[184][1] = '0x1234'
            data = {'slots': slots, 'methods': {'isMainDisplay': 184},
                    'names': {'isMainDisplay': ['isMainDisplay_1', 'Ev']},
                    'caller_diversity': {'184': {'diversity': '0x777',
                                                 'vtable_diversity': '0x1234'}}}
            pins, where = self.prior(root, 'legacy-display-22H384.json', data)
            info = derived(entries(400, {175: 0x1234, 190: 0x777}))
            with pins, where:
                out = abi.build_semantics('IOMobileFramebufferLegacy', None, info)
            self.assertEqual(out['isMainDisplay'],
                             {'slot': 175, 'prior_slot': 184, 'signature': 'Ev'})
            self.assertEqual(out['caller:184'], {'slot': 175, 'caller_diversity': 0x777})

    def test_pmgr_real_names(self):
        want = abi.discriminator(abi.mangle('ApplePMGR', 'writeAon', 'Ey'))
        out = abi.build_semantics('ApplePMGR', None, derived(entries(400, {172: want})))
        self.assertEqual(out, {'writeAon': {'slot': 172, 'real_name': 'writeAon',
                                            'returns': 'void',
                                            'parameters': 'uint64_t'}})

    def test_watchdog_prior_diversities(self):
        info = derived(entries(400, {168: 0xe2f7, 169: 0x59b4,
                                     170: 0x7d00, 171: 0xb78a}))
        out = abi.build_semantics('IOWatchdog', None, info)
        self.assertEqual({k: v['slot'] for k, v in out.items()},
                         {'enable': 168, 'disable': 169, 'pet': 170,
                          'properties': 171})


class Emit(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.name = self.enterContext(
            patch.object(abi, 'find_disc_name',
                         side_effect=lambda c, label, slot, want, sig='Ev':
                         f'{label}{slot}_n'))

    def test_pmgr_header_and_guards(self):
        spec = dict(abi.BOUND_CLASSES['ApplePMGR'], base_slots=2, guard_from=1)
        want = abi.discriminator(abi.mangle('ApplePMGR', 'writeAon', 'Ev'))
        info = derived(entries(4, {2: want}), instance_size=1234)
        semantics = {'writeAon': {'slot': 2, 'real_name': 'writeAon',
                                  'returns': 'void', 'parameters': 'uint64_t',
                                  'signature': 'Ev'}}
        path, defines = abi.emit_header('ApplePMGR', spec, info, semantics, self.out)
        text = path.read_text()
        self.assertIn('// 4 slots; own virtuals start at 2.', text)
        self.assertIn('#include <IOKit/IOPMGR.h>', text)
        self.assertIn('virtual void writeAon(uint64_t);', text)
        self.assertIn('virtual void opaque3_n();', text)
        self.assertIn('#define opaque3 opaque3_n', text)
        self.assertIn('static_assert(sizeof(ApplePMGR) == 1234', text)
        self.assertEqual(defines, {'opaque3': 'opaque3_n'})
        self.assertEqual((self.out / 'GuardedPMGRSlots.inc').read_text(),
                         '// Generated unavailable() guards for unimplemented slots.\n'
                         ' void opaque1() override { unavailable(1); }\n'
                         ' void opaque3() override { unavailable(3); }\n')

    def test_usb_header_semantic_signature(self):
        spec = abi.BOUND_CLASSES['AppleUSBXDCI']
        info = derived(entries(170, {}), instance_size=0x2440)
        semantics = {'XDCI_POWER_ON': {'slot': 169, 'returns': 'IOReturn',
                                       'parameters': 'unsigned', 'signature': 'Ej'}}
        path, defines = abi.emit_header('AppleUSBXDCI', spec, info, semantics, self.out)
        text = path.read_text()
        self.assertIn('virtual IOReturn XDCI_POWER_ON169_n(unsigned);', text)
        self.assertIn('#define XDCI_POWER_ON XDCI_POWER_ON169_n', text)
        self.assertIn('static_assert(sizeof(AppleUSBXDCI) == 9280', text)
        self.assertEqual(defines, {'XDCI_POWER_ON': 'XDCI_POWER_ON169_n'})

    def test_legacy_header(self):
        spec = abi.BOUND_CLASSES['IOMobileFramebufferLegacy']
        info = derived(entries(170, {}), instance_size=6592)
        semantics = {'isMainDisplay': {'slot': 168, 'signature': 'Ev'}}
        path, renames = abi.emit_header('IOMobileFramebufferLegacy', spec, info,
                                        semantics, self.out)
        text = path.read_text()
        self.assertIn('static constexpr unsigned kLegacyVsyncClients=6840;', text)
        self.assertIn('static constexpr unsigned kLegacyDefaultSurface=7000;', text)
        self.assertIn('kRequestRect0=17,kRequestRect1=81,kRequestMasks=984,'
                      'kRequestOptions=996,kRequestDims=1008,kRequestSurfaces=2944;', text)
        self.assertIn('#define NATIVE_LEGACY_DEFAULT_SURFACE 1', text)
        self.assertIn('virtual bool isMainDisplay();', text)
        self.assertIn('virtual __attribute__((noreturn)) void opaque169()=0;', text)
        self.assertIn('#define NATIVE_LEGACY_LEAVES(LEAF) LEAF(169)', text)
        self.assertIn('static_assert(sizeof(IOMobileFramebufferLegacy)==6592', text)
        self.assertEqual(renames, {'isMainDisplay': 'isMainDisplay168_n',
                                   'opaque169': 'opaque169_n'})


class Generate(unittest.TestCase):
    def test_pinned_headers_are_the_four_consumed(self):
        headers = {abi.BOUND_CLASSES[c]['header'] for c in abi.EMIT_CLASSES}
        self.assertEqual(headers, set(abi.EXPECTED) - {'GuardedPMGRSlots.inc'})
        for digest in abi.EXPECTED.values():
            self.assertEqual(len(digest), 64)
            int(digest, 16)

    def test_kernelcache_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / 'kernelcache.decompressed'
            fake.write_bytes(b'not the pinned collection')
            with self.assertRaisesRegex(SystemExit, 'kernelcache SHA-256 .* != profile pin'):
                abi.generate(fake, Path(tmp) / 'out')

    @unittest.skipUnless(os.getenv('MARBLE_ABI_HEADERS'),
                         'set MARBLE_ABI_HEADERS=1 for the full kernelcache derivation')
    def test_generate_matches_pinned_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            emitted = abi.generate(output=Path(tmp))
            self.assertEqual(emitted, abi.EXPECTED)
