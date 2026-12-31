"""Generate the four original-class ABI headers from the pinned 24B119 kernelcache.

The derivation is the vendored subset of the historical D83 producer
scripts/build_ios27_drivers.py (project history commit
1be2d21dfc5a73cae1a244a1ae43eec69c6f1896, blob SHA-256
2453b3814e8e813a19f29b565beb3daac75d4277d747c86eb9efd84ee008b3ca); the
kernelcache decoding helpers it shares already live in scripts/audio_abi.py.
The two prior-generation profiles its slot semantics need are committed at
profiles/abi/prior/ from the same commit, pinned below.

Inputs: the kernelcache pinned by profiles/os/kernel/profile.toml
(["kernel"."prelink"."kernelcache_sha256"]), profiles/abi/kernel/*.json
(constructor bindings, and the derived-profile byte comparison) and
profiles/abi/prior/*.json. Nothing is read from outputs/ or a git history.

Outputs: OriginalLegacyFramebufferABI.h, OriginalUsbXdciABI.h,
OriginalPMGRABI.h and GuardedPMGRSlots.inc in --output (default
BUILD/kernel, the build's -I directory). Each emitted SHA-256 is asserted
against the pinned value and the derived profiles must stay byte-identical
to profiles/abi/kernel/*.json.

CLI: python scripts/abi_headers.py [--kernelcache K] [--output D]
"""
import argparse
import ctypes
import hashlib
import json
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

from audio_abi import BASE_SLOTS, Collection, derive_class, require
from target import BUILD, KERNEL, SDK

ROOT = Path(__file__).resolve().parents[1]
PRIOR = ROOT / 'profiles/abi/prior'
TARGET = {'os': 'iOS', 'version': '27.2', 'build': '24B119',
          'xnu': '12377.121.6', 'arch': 'arm64e', 'device': 'iPhone12,1',
          'board': 'N104AP'}
PRIOR_PROFILES = {  # 1be2d21d:profiles/<name>, byte-identical to that commit
    'usb-xdci-22G100.json':
        'f67a72a2d933d6ae43773100f397cec08f85840c8f716e81441cb6030fdfab33',
    'legacy-display-22H384.json':
        'dd80b7a06938d620126999189e682996eb46ce46bd30cc4212959aafaed440f9',
}
EMIT_CLASSES = ('AppleUSBXDCI', 'ApplePMGR', 'IOMobileFramebufferLegacy')
EXPECTED = {
    'OriginalLegacyFramebufferABI.h':
        '1cf95c01d933a8293ec5de8f2e9112ea0d891e9bd42fdf1043d79677064f0583',
    'OriginalUsbXdciABI.h':
        'c4e404595d5ff4285e3765a731ea05f2899e970b6c4a92763bcb86a3f4584210',
    'OriginalPMGRABI.h':
        '2510806b4080aee472bd9688536fa63322c653363b56f19a84f335d588983eef',
    'GuardedPMGRSlots.inc':
        '4bfa731e54d19ba7b1318bb5b3917284cebd51133a47adf09e0fa99fb4836f95',
}


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


SIPHASH_KEY = bytes.fromhex('b5d4c9eb79104a796fec8b1b428781d4')


def _rotl(value, count):
    return ((value << count) | (value >> (64 - count))) & 0xffffffffffffffff


def _sipround(v):
    v0, v1, v2, v3 = v
    v0 = (v0 + v1) & 0xffffffffffffffff
    v1 = _rotl(v1, 13) ^ v0
    v0 = _rotl(v0, 32)
    v2 = (v2 + v3) & 0xffffffffffffffff
    v3 = _rotl(v3, 16) ^ v2
    v0 = (v0 + v3) & 0xffffffffffffffff
    v3 = _rotl(v3, 21) ^ v0
    v2 = (v2 + v1) & 0xffffffffffffffff
    v1 = _rotl(v1, 17) ^ v2
    v2 = _rotl(v2, 32)
    return v0, v1, v2, v3


def siphash24(data):
    k0, k1 = struct.unpack_from('<2Q', SIPHASH_KEY)
    v = (0x736f6d6570736575 ^ k0, 0x646f72616e646f6d ^ k1,
         0x6c7967656e657261 ^ k0, 0x7465646279746573 ^ k1)
    length = len(data)
    for at in range(0, length - length % 8, 8):
        m, = struct.unpack_from('<Q', data, at)
        v = v[0], v[1], v[2], v[3] ^ m
        v = _sipround(_sipround(v))
        v = v[0] ^ m, v[1], v[2], v[3]
    b = length << 56
    for i, byte in enumerate(data[length - length % 8:]):
        b |= byte << (8 * i)
    v = v[0], v[1], v[2], v[3] ^ b
    v = _sipround(_sipround(v))
    v = v[0] ^ b, v[1], v[2] ^ 0xff, v[3]
    for _ in range(4):
        v = _sipround(v)
    return v[0] ^ v[1] ^ v[2] ^ v[3]


_sip_lib = None
_sip_dir = None


def _load_sip_lib():
    """Compiled SipHash helper for the discriminator search: the pure Python
    loop is ~400x slower over the ~40M candidates. None when clang is absent."""
    global _sip_lib, _sip_dir
    if _sip_lib is not None:
        return _sip_lib
    try:
        _sip_dir = Path(tempfile.mkdtemp(prefix='marble-abi-siphash-'))
        source = _sip_dir / 'libsip.c'
        source.write_text(r"""
#include <stdint.h>
static uint64_t rotl(uint64_t v, int c){return (v<<c)|(v>>(64-c));}
uint64_t sip24(const void *p, uint64_t n, const unsigned char k[16]){
  const unsigned char *d=p; uint64_t k0,k1,m,b;
  __builtin_memcpy(&k0,k,8); __builtin_memcpy(&k1,k+8,8);
  uint64_t v0=0x736f6d6570736575ULL^k0, v1=0x646f72616e646f6dULL^k1,
           v2=0x6c7967656e657261ULL^k0, v3=0x7465646279746573ULL^k1;
  uint64_t i;
#define R() v0+=v1;v1=rotl(v1,13);v1^=v0;v0=rotl(v0,32);v2+=v3;v3=rotl(v3,16);v3^=v2;v0+=v3;v3=rotl(v3,21);v3^=v0;v2+=v1;v1=rotl(v1,17);v1^=v2;v2=rotl(v2,32);
  for(i=0;i+8<=n;i+=8){__builtin_memcpy(&m,d+i,8);v3^=m;R();R();v0^=m;}
  b=n<<56; for(i=0;i<n%8;i++)b|=(uint64_t)d[n-n%8+i]<<(8*i);
  v3^=b;R();R();v0^=b;v2^=0xff;R();R();R();R();
  return v0^v1^v2^v3;
}
""")
        lib = _sip_dir / 'libsip.dylib'
        subprocess.check_call(['clang', '-O2', '-shared', '-o', str(lib), str(source)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _sip_lib = ctypes.CDLL(str(lib))
        _sip_lib.sip24.restype = ctypes.c_uint64
        _sip_lib.sip24.argtypes = [ctypes.c_char_p, ctypes.c_uint64, ctypes.c_char_p]
    except Exception:
        _sip_lib = False
    return _sip_lib or None


def siphash24_fast(data):
    lib = _load_sip_lib()
    if lib:
        return lib.sip24(data, len(data), SIPHASH_KEY)
    return siphash24(data)


def discriminator(mangled):
    """Clang's arm64e vtable diversity for a mangled root-declaration name."""
    return siphash24(mangled.encode()) % 0xffff + 1


def discriminator_fast(mangled_bytes):
    return siphash24_fast(mangled_bytes) % 0xffff + 1


assert discriminator('isa') == 0x6ae1
assert discriminator('_ZN10IOWatchdog10enable3234Ev') == 0xe2f7
assert discriminator('_ZN3Foo10enable3234Ev') == 0x4db7


def mangle(classname, decl, signature='Ev', const=False):
    """Itanium mangled name for classname::decl(signature); const raises _ZNK."""
    k = 'K' if const else ''
    return f'_ZN{k}{len(classname)}{classname}{len(decl)}{decl}{signature}'


def find_disc_name(classname, label, slot, want, signature='Ev', const=False):
    """Shortest `label<slot>_<counter>` name hashing to diversity `want`."""
    k = 'K' if const else ''
    head = f'_ZN{k}{len(classname)}{classname}'
    for counter in range(1, 4000000):
        name = f'{label}{slot}_{counter}'
        if discriminator_fast(f'{head}{len(name)}{name}{signature}'.encode()) == want:
            return name
    return None




# ---------------------------------------------------------------------------
# Per-class semantic specifications and bound-class registry.
# ---------------------------------------------------------------------------

PRIOR_WATCHDOG_DIVERSITIES = {  # 22H384 own slots 168..171 (reviewed)
    'enable': 0xe2f7, 'disable': 0x59b4, 'pet': 0x7d00, 'properties': 0xb78a}
PRIOR_USB_SLOTS = {  # usb-xdci-22G100.json macros -> prior slot index
    'XDCI_KEEP_CONFIGURATIONS': 179, 'XDCI_CABLE_CONNECT': 204,
    'XDCI_CABLE_DISCONNECT': 205, 'XDCI_TRANSPORT_ACTIVE': 260,
    'XDCI_POWER_ON': 261, 'XDCI_POWER_OFF': 262, 'XDCI_PARAMETERS': 263,
    'XDCI_CONTROLLER_RESET': 268, 'XDCI_PERIODIC_USAGE': 270,
    'XDCI_PERIODIC_SET': 271}
PMGR_REAL_NAMES = {  # ApplePMGR methods named in the staged source
    # label: (real method name, param-mangle, returns, params)
    'enableCPUCore64': ('enableCPUCore', 'jm', 'void', 'unsigned, uint64_t'),
    'enableCPUCore': ('enableCPUCore', 'j', 'void', 'unsigned'),
    'disableCPUCore': ('disableCPUCore', 'j', 'void', 'unsigned'),
    'enableCPUCluster': ('enableCPUCluster', 'j', 'void', 'unsigned'),
    'disableCPUCluster': ('disableCPUCluster', 'j', 'void', 'unsigned'),
    'initCPUIdle': ('initCPUIdle', 'P19ml_processor_info_t', 'void',
                    'ml_processor_info_t *'),
    'enterCPUIdle': ('enterCPUIdle', 'Py', 'void', 'UInt64 *'),
    'exitCPUIdle': ('exitCPUIdle', 'Py', 'void', 'UInt64 *'),
    'updateCPUIdle': ('updateCPUIdle', 'Py', 'void', 'UInt64 *'),
    'readAon': ('readAon', 'v', 'uint32_t', ''),
    'writeAon': ('writeAon', 'y', 'void', 'uint64_t')}
HID_REAL_NAMES = {  # IOHIDDevice methods the sources override
    # semantic: (param-mangle, returns, params, const)
    'newTransportString': ('v', 'OSString *', '', True),
    'newProductString': ('v', 'OSString *', '', True),
    'newReportDescriptor': ('PP17IOMemoryDescriptor', 'IOReturn',
                            'IOMemoryDescriptor **', True),
    'handleReport': (('P17IOMemoryDescriptor15IOHIDReportTypem',
                      'P17IOMemoryDescriptor15IOHIDReportTypej',
                      'P17IOMemoryDescriptorii'),
                     'IOReturn',
                     'IOMemoryDescriptor *, IOHIDReportType, IOOptionBits', False)}


def prior_slots(profile_path):
    try:
        data = Path(profile_path).read_bytes()
    except OSError as error:
        raise SystemExit(f'{profile_path}: {error}') from error
    require(hashlib.sha256(data).hexdigest() == PRIOR_PROFILES[profile_path.name],
            f'{profile_path.name}: prior profile changed')
    try:
        return json.loads(data)
    except ValueError as error:
        raise SystemExit(f'{profile_path}: invalid JSON: {error}') from error


def build_semantics(classname, collection, derived):
    """Resolve the semantic slot map for `classname` against its 24B119 vtable.

    Returns {semantic_or_macro: {'slot': n, 'diversity': '0x..', 'returns':..,
    'parameters':..}} plus a 'names' map {slot: emitted C++ decl info}.
    """
    entries = derived['entries']
    out = {}
    div_to_slot = {}
    for i, e in enumerate(entries):
        div_to_slot.setdefault(e['diversity'], []).append(i)

    def by_diversity(want, evidence):
        hits = div_to_slot.get(want, [])
        require(len(hits) == 1,
                f'{classname}: diversity {want:#x} matches {len(hits)} slots ({evidence})')
        return hits[0]

    if classname == 'IOWatchdog':
        for semantic, want in PRIOR_WATCHDOG_DIVERSITIES.items():
            out[semantic] = {'slot': by_diversity(want, f'watchdog {semantic}'),
                             'returns': 'void', 'parameters': ''}
    elif classname == 'AppleUSBXDCI':
        prior = prior_slots(PRIOR / 'usb-xdci-22G100.json')
        for macro, old_slot in PRIOR_USB_SLOTS.items():
            want = int(prior['slots'][old_slot][1], 16)
            method = prior['methods'].get(str(old_slot), {})
            out[macro] = {'slot': by_diversity(want, f'usb {macro}'),
                          'returns': method.get('returns', 'void'),
                          'parameters': method.get('parameters', ''),
                          'signature': 'Ej' if macro == 'XDCI_PERIODIC_SET' else 'Ev'}
    elif classname == 'IOHIDDevice':
        for real, spec in HID_REAL_NAMES.items():
            signatures, returns, params, const = spec
            if isinstance(signatures, str):
                signatures = (signatures,)
            for signature in signatures:
                want = discriminator(mangle('IOHIDDevice', real,
                                            'E' + signature, const))
                hits = div_to_slot.get(want, [])
                if hits:
                    out[real] = {'slot': hits[0], 'returns': returns,
                                 'parameters': params, 'const': const,
                                 'real_name': real,
                                 'signature': 'E' + signature}
                    break
    elif classname == 'IOMobileFramebufferLegacy':
        prior = prior_slots(PRIOR / 'legacy-display-22H384.json')
        for semantic, old_slot in prior['methods'].items():
            if isinstance(old_slot, dict):
                old_slot = old_slot.get('slot')
            want = int(prior['slots'][old_slot][1], 16)
            hits = div_to_slot.get(want, [])
            caller = prior.get('caller_diversity', {}).get(str(old_slot))
            if not hits and caller and int(caller['diversity'], 16) == want:
                hits = div_to_slot.get(int(caller['vtable_diversity'], 16), [])
            if hits:
                out[semantic] = {'slot': hits[0], 'prior_slot': old_slot,
                                 'signature': prior['names'][semantic][1]}
        for slot_s, caller in prior.get('caller_diversity', {}).items():
            # The prior key is the OLD slot index; the new slot is found via the
            # slot's stored vtable diversity, while callers authenticate the
            # different declared-method disc.
            stored = int(caller.get('vtable_diversity', '0'), 16)
            hits = div_to_slot.get(stored, [])
            if hits:
                out[f'caller:{slot_s}'] = {'slot': hits[0],
                                           'caller_diversity':
                                               int(caller['diversity'], 16)}
    elif classname == 'ApplePMGR':
        for label, (real, sig, returns, params) in PMGR_REAL_NAMES.items():
            want = discriminator(mangle('ApplePMGR', real, 'E' + sig))
            hits = div_to_slot.get(want, [])
            if hits:
                out[label] = {'slot': hits[0], 'real_name': real,
                              'returns': returns, 'parameters': params}
    return out


BOUND_CLASSES = {
    'IOWatchdog': {
        'bundle': 'com.apple.driver.AppleARMWatchdogTimer',
        'base': 'IOService', 'header': 'OriginalWatchdogABI.h',
        'aliases': {  # source name -> semantic key
            'enable3234': 'enable', 'disable13331': 'disable',
            'pet65562': 'pet', 'properties34074': 'properties'},
        'overrides': [
            'void stop(IOService *) override;',
            'IOReturn newUserClient(task_t, void *, UInt32, OSDictionary *,'
            ' IOUserClient **) override;'],
        'extra_bindings': {
            '_marble_original_watchdog_properties': '_ZN10IOWatchdog15properties34074Ev',
            '_marble_original_watchdog_initialize': {
                'address': 0xfffffff00834d930, 'bytes': 1204,
                'sha256': '6fa7940728582fd95d340406acf95e013d22804a6b384872cae0714d66af1d12'}},
        'defines': False},
    'IOHIDDevice': {
        'bundle': 'com.apple.iokit.IOHIDFamily',
        'base': 'IOService', 'header': 'OriginalHidDeviceABI.h'},
    'IOAESAccelerator': {
        'bundle': 'com.apple.iokit.IOCryptoAcceleratorFamily',
        'base': 'IOService', 'header': 'OriginalAESABI.h'},
    'IOMobileFramebufferLegacy': {
        'bundle': 'com.apple.iokit.IOMobileGraphicsFamily',
        'base': 'IOService', 'header': 'OriginalLegacyFramebufferABI.h',
        'template': 'legacy'},
    'IOMobileFramebuffer': {
        'bundle': 'com.apple.iokit.IOMobileGraphicsFamily',
        'base': 'IOService', 'header': 'OriginalMobileFramebufferABI.h',
        'alias_prefix': 'unclassified'},
    'AppleUSBXDCI': {
        'bundle': 'com.apple.driver.AppleUSBXDCI',
        'base': 'IOService', 'header': 'OriginalUsbXdciABI.h'},
    'IOAcceleratorES': {
        'bundle': 'com.apple.iokit.IOGPUFamily',
        'base': 'IOService', 'header': 'OriginalAcceleratorABI.h'},
    'IOGPU': {
        'bundle': 'com.apple.iokit.IOGPUFamily',
        'base': 'IOService', 'header': 'OriginalGPUProviderABI.h',
        'alias_prefix': 'abiSlot'},
    'ApplePMGR': {
        'bundle': 'com.apple.driver.ApplePMGR',
        'base': 'IOService', 'header': 'OriginalPMGRABI.h',
        'alias_prefix': 'opaque', 'guard_inc': 'GuardedPMGRSlots.inc',
        'guard_from': 177, 'extra_includes': ['IOKit/IOPMGR.h']},
    'IOService': {
        'bundle': 'com.apple.kernel',
        'base': 'OSMetaClassBase', 'header': 'OriginalServiceABI.h',
        'no_header': True,
        # Native XNU provides IOService's symbols; the profile exists as
        # base-slot evidence and never produces import bindings.
        'native': True},
}


LEGACY_DISPLAY_OFFSETS = {  # verified on the 24B119 IOMobileGraphics member:
    # getDisplayDimensions reads self+7152/+7156; the vsync client queue base
    # 6760+5*16 lands on 6840; remaining offsets follow the same-generation
    # 24A446 layout the offsets were cross-checked against.
    'current': 6720, 'head': 6728, 'tail': 6736, 'vsync_clients': 6840,
    'width': 7152, 'height': 7156, 'default_surface': 7000,
    'surface_root': 6976}
LEGACY_REQUEST_OFFSETS = {  # same-generation request layout
    'rect0': 17, 'rect1': 81, 'masks': 984, 'options': 996, 'dims': 1008,
    'surfaces': 2944, 'next': 3384, 'prev': 3392}
LEGACY_PROTOTYPES = {
    'isMainDisplay': 'bool isMainDisplay()',
    'getDotPitch': 'IOReturn getDotPitch(uint32_t *)',
    'supportedFrameInfo': ('IOReturn supportedFrameInfo(uint32_t,'
                           'uint32_t *,char *,uint32_t *)=0'),
    'getDisplayDimensions': ('void getDisplayDimensions(uint32_t *,'
                             'uint32_t *)'),
    'startHardware': 'bool startHardware()',
    'kickSwapQueue': 'void kickSwapQueue()',
    'completeCurrentSwap': 'void completeCurrentSwap()',
    'validateSwap': 'bool validateSwap(const OriginalLegacySwapRequest *)',
    'getRefreshAttributes': 'bool getRefreshAttributes(uint64_t *,bool)',
    'collectCompletionReports': ('IOReturn collectCompletionReports(uint32_t,'
                                 'void *,uint32_t *,uint32_t)=0'),
    'applyStateRequest': ('int applyStateRequest('
                          'OriginalLegacyStateRequest *,bool)'),
    'cancelSwapsAfterTimeout': 'bool cancelSwapsAfterTimeout()',
    'create_default_fb_surface': 'void create_default_fb_surface()'}


def emit_legacy_header(spec, derived, semantics, out_dir):
    """The IOMobileFramebufferLegacy header: opaque storage plus the real
    prototypes the owned display backend overrides, the swap-queue accessors
    the source drives, and the default-surface factory hook for iOS27's
    backboardd path."""
    entries = derived['entries']
    pure = {i for i, e in enumerate(entries) if e['pure']}
    D, R = LEGACY_DISPLAY_OFFSETS, LEGACY_REQUEST_OFFSETS
    caller_map = {v['slot']: v['caller_diversity'] for k, v in semantics.items()
                  if k.startswith('caller:')}
    prototype_slots = {}
    prototype_signatures = {}
    for name, v in semantics.items():
        if name.startswith('caller:') or 'slot' not in v:
            continue
        if name in LEGACY_PROTOTYPES:
            prototype_slots[v['slot']] = name
            prototype_signatures[v['slot']] = v['signature']
    leaves = sorted(pure - set(prototype_slots))
    renames, decls = {}, []
    for i in range(BASE_SLOTS, len(entries)):
        if i in prototype_slots:
            semantic = prototype_slots[i]
            diversity = caller_map.get(i, entries[i]['diversity'])
            name = find_disc_name('IOMobileFramebufferLegacy', semantic, i,
                                  diversity, prototype_signatures[i])
            require(name, f'legacy slot {i}: method discriminator name absent')
            renames[semantic] = name
            decls.append(f' virtual {LEGACY_PROTOTYPES[semantic]};')
            continue
        diversity = caller_map.get(i, entries[i]['diversity'])
        name = find_disc_name('IOMobileFramebufferLegacy', 'opaque', i, diversity)
        require(name, f'legacy slot {i}: no name for diversity {diversity:#x}')
        renames[f'opaque{i}'] = name
        if i in pure:
            decls.append(f' virtual __attribute__((noreturn)) void opaque{i}()=0;')
        else:
            decls.append(' virtual __attribute__((deprecated("Unclassified ABI:'
                         f' never call from source"))) void opaque{i}();')
    leaf_list = ' '.join(f'LEAF({i})' for i in leaves)
    rename_definitions = ''.join(f'#define {o} {n}\n'
                                 for o, n in sorted(renames.items()))
    header = f'''// Generated 24B119 arm64e ABI for the original IOMobileFramebufferLegacy.
// Own slots start at {BASE_SLOTS}; opaque names carry the diversity original
// callers authenticate with. Private fields stay opaque.
#pragma once
#include <IOKit/IOService.h>
#include <libkern/libkern.h>
extern "C" OSObject *native_legacy_default_surface_create(OSObject *,uint32_t,uint32_t,IOService *);
struct OriginalLegacySwapRequest;
struct OriginalLegacyStateRequest {{uint32_t skipRequested,requested,skipPowered,powered;uint8_t changed;uint8_t pad[11];}};
static constexpr unsigned kLegacyVsyncClients={D['vsync_clients']};
static constexpr unsigned kRequestRect0={R['rect0']},kRequestRect1={R['rect1']},kRequestMasks={R['masks']},kRequestOptions={R['options']},kRequestDims={R['dims']},kRequestSurfaces={R['surfaces']};
#define NATIVE_LEGACY_LEAVES(LEAF) {leaf_list}
#define NATIVE_LEGACY_DEFAULT_SURFACE 1
#define NATIVE_LEGACY_CANCEL_SWAPS 1
static constexpr unsigned kLegacyDefaultSurface={D['default_surface']};
{rename_definitions}class IOMobileFramebufferLegacy : public IOService {{
 OSDeclareAbstractStructors(IOMobileFramebufferLegacy)
 unsigned char originalPrivate[{derived['instance_size']}-sizeof(IOService)];
public:
 bool installDefaultSurface(uint32_t width,uint32_t height) {{
  auto self=reinterpret_cast<unsigned char *>(this);
  OSObject *root=nullptr,*surface=nullptr;
  memcpy(&surface,self+kLegacyDefaultSurface,sizeof(surface));
  if(surface)return true;
  memcpy(&root,self+{D['surface_root']},sizeof(root));
  if(!root)return false;
  surface=native_legacy_default_surface_create(root,width,height,getProvider());
  if(!surface)return false;
  // Transfer the factory reference to the family; its stop path releases this field.
  memcpy(self+kLegacyDefaultSurface,&surface,sizeof(surface));
  return true;
 }}
 void installBootDimensions(uint32_t width,uint32_t height) {{
  memcpy(reinterpret_cast<unsigned char *>(this)+{D['width']},&width,4);memcpy(reinterpret_cast<unsigned char *>(this)+{D['height']},&height,4);
 }}
 const OriginalLegacySwapRequest *pendingSwapRequest() const {{
  const OriginalLegacySwapRequest *request=nullptr;
  memcpy(&request,reinterpret_cast<const unsigned char *>(this)+{D['head']},sizeof(request));return request;
 }}
 // Tail queue: head {D['head']}, tail pointer {D['tail']}, each request's next {R['next']} and previous-link {R['prev']}; the head moves
 // to the current-swap slot {D['current']} for the original completion body.
 bool activateOnlyPendingSwap(const OriginalLegacySwapRequest *request) {{
  auto self=reinterpret_cast<unsigned char *>(this);
  auto bytes=reinterpret_cast<const unsigned char *>(request);
  const void *current=nullptr,*head=nullptr,*tail=nullptr,*next=nullptr,*previous=nullptr;
  memcpy(&current,self+{D['current']},8);memcpy(&head,self+{D['head']},8);memcpy(&tail,self+{D['tail']},8);
  if(!request || current || head!=request)return false;
  memcpy(&next,bytes+{R['next']},8);memcpy(&previous,bytes+{R['prev']},8);
  if(previous!=self+{D['head']})return false;
  if(next) {{
   const void *link=self+{D['head']};
   memcpy(const_cast<unsigned char *>(reinterpret_cast<const unsigned char *>(next))+{R['prev']},&link,8);
  }} else if(tail!=bytes+{R['next']})return false;
  memcpy(self+{D['current']},&request,8);
  if(next) {{memcpy(self+{D['head']},&next,8);}}
  else {{const void *empty=nullptr,*emptyTail=self+{D['head']};memcpy(self+{D['head']},&empty,8);memcpy(self+{D['tail']},&emptyTail,8);}}
  return true;
 }}
 void free() override;
 bool init(OSDictionary *properties=nullptr) override;
 IOReturn setProperties(OSObject *) override;
 void systemWillShutdown(IOOptionBits) override;
 IOService *probe(IOService *,SInt32 *) override;
 bool start(IOService *) override;
 void stop(IOService *) override;
 IOWorkLoop *getWorkLoop() const override;
 IOReturn newUserClient(task_t,void *,UInt32,IOUserClient **) override;
 IOReturn setPowerState(unsigned long,IOService *) override;
{chr(10).join(decls)}
}};
static_assert(sizeof(IOMobileFramebufferLegacy)=={derived['instance_size']},"Actual original instance extent");
'''
    path = out_dir / spec['header']
    path.write_text(header)
    return path, renames


def emit_header(classname, spec, derived, semantics, out_dir):
    if spec.get('template') == 'legacy':
        return emit_legacy_header(spec, derived, semantics, out_dir)
    """Generate Original*ABI.h for `classname` from its derived vtable.

    The class declares only its own slots (everything past the base's vtable):
    redeclaring inherited slots under fresh names would append duplicate
    virtuals and shift every own slot. Inherited methods the sources need
    (qualified calls, explicit overrides) emit real-signature override decls
    from the spec. Own-slot names carry the PAC diversity original callers
    authenticate with, so unoverridden subclasses bind the original impl.
    """
    entries = derived['entries']
    base_slots = spec.get('base_slots', BASE_SLOTS)
    alias_prefix = spec.get('alias_prefix')
    semantic_slots = {v['slot']: (k, v) for k, v in semantics.items()
                      if not k.startswith('caller:') and 'slot' in v}
    caller_map = {v['slot']: v['caller_diversity'] for k, v in semantics.items()
                  if k.startswith('caller:')}
    lines = [f'// Generated 24B119 arm64e ABI for the original {classname}.',
             f'// {len(entries)} slots; own virtuals start at {base_slots}.',
             '// Private fields stay opaque; virtual declaration names carry',
             '// the PAC diversity the original callers authenticate with.',
             '#pragma once', '#include <IOKit/IOService.h>']
    for inc in spec.get('extra_includes', []):
        lines.append(f'#include <{inc}>')
    lines += [f'class {classname} : public {spec["base"]} {{',
              f' OSDeclareAbstractStructors({classname})',
              f' unsigned char originalPrivate[{derived["instance_size"]}-sizeof({spec["base"]})];',
              'public:']
    lines += [f' {decl}' for decl in spec.get('overrides', ())]
    defines = {}
    for slot in range(base_slots, len(entries)):
        entry = entries[slot]
        diversity = caller_map.get(slot, entry['diversity'])
        semantic = semantic_slots.get(slot)
        if semantic and semantic[1].get('real_name'):
            info = semantic[1]
            name = info['real_name']
            const = bool(info.get('const'))
            sig = info.get('signature', 'Ev')
            want = discriminator(mangle(classname, name, sig, const))
            require(want == diversity,
                    f'{classname} slot {slot}: real name {name} disc {want:#x}'
                    f' != expected {diversity:#x}')
            ret = info.get('returns', 'void')
            params = info.get('parameters', '')
            lines.append(f" virtual {ret} {name}({params}){' const' if const else ''};")
            continue
        if semantic and not semantic[0].startswith('caller:'):
            label = semantic[0]
        elif alias_prefix:
            label = alias_prefix
        else:
            label = 'opaque'
        signature = semantic[1].get('signature', 'Ev') if semantic else 'Ev'
        name = find_disc_name(classname, label, slot, diversity, signature)
        require(name, f'{classname} slot {slot}: no name under 4M for diversity {diversity:#x}')
        if semantic:
            info = semantic[1]
            ret = info.get('returns', 'void')
            params = info.get('parameters', '')
            decl = f' virtual {ret} {name}({params});'
            source_name = next((a for a, sem in spec.get('aliases', {}).items()
                                if sem == semantic[0]), semantic[0])
            if source_name != name:
                defines[source_name] = name
        else:
            decl = f' virtual void {name}();'
            if alias_prefix:
                defines[f'{alias_prefix}{slot}'] = name
        lines.append(decl)
    lines.append('};')
    if classname == 'IOAcceleratorES':
        lines.append('#define NATIVE_ACCELERATOR_BASE IOAcceleratorES')
    for alias, name in sorted(defines.items()):
        lines.append(f'#define {alias} {name}')
    lines.append(f'static_assert(sizeof({classname}) == '
                 f'{derived["instance_size"]}, "24B119 {classname} instance size");')
    path = out_dir / spec['header']
    path.write_text('\n'.join(lines) + '\n')
    # Guarded slot overrides for probe subclasses that panic on unimplemented
    # original operations (ShengPlatformPower's GuardedPMGRSlots.inc).
    if spec.get('guard_inc'):
        semantic = {v['slot'] for k, v in semantics.items()
                    if not k.startswith('caller:') and 'slot' in v}
        guards = ['// Generated unavailable() guards for unimplemented slots.']
        for slot in range(spec.get('guard_from', 0), len(entries)):
            if slot not in semantic:
                guards.append(f' void {alias_prefix}{slot}() override '
                              f'{{ unavailable({slot}); }}')
        (out_dir / spec['guard_inc']).write_text('\n'.join(guards) + '\n')
    return path, defines



# ---------------------------------------------------------------------------
# Derived ABI profiles (compared against profiles/abi/kernel).
# ---------------------------------------------------------------------------


def write_profile(classname, spec, derived, semantics, out_dir):
    profile = {'class': classname, 'bundle': derived['bundle'],
               'build': TARGET['build'], 'xnu': TARGET['xnu'],
               'kernelcache_sha256': derived.get('sha256'),
               'vtable': f"0x{derived['vtable']:x}",
               'metaclass': f"0x{derived['metaclass']:x}" if derived['metaclass'] else None,
               'metaclass_ctor': f"0x{derived['metaclass_ctor']:x}",
               'instance_size': derived['instance_size'],
               'slots': [[f"0x{e['target']:x}", f"0x{e['diversity']:x}",
                          e['key'], e['address_diversity']] for e in derived['entries']],
               'constructors': [f'0x{a:x}' for a in derived['constructors']],
               'destructors': [f'0x{a:x}' for a in derived['destructors']],
               'get_meta_class': (f"0x{derived['get_meta_class']:x}"
                                  if derived['get_meta_class'] else None),
               'semantics': dict(semantics)}
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f'{classname.lower()}.json'
    with tempfile.NamedTemporaryFile(mode='w', dir=out_dir,
                                     prefix=path.name + '.', delete=False) as stream:
        stream.write(json.dumps(profile, indent=2) + '\n')
        temporary = Path(stream.name)
    temporary.replace(path)
    return path



# ---------------------------------------------------------------------------
# Collection derivation.
# ---------------------------------------------------------------------------


def derive_abi(kernelcache, out_dir):
    """Derive every bound original class from the 24B119 collection."""
    collection = Collection(kernelcache)
    report = {}
    derived_all = {}
    for classname, spec in BOUND_CLASSES.items():
        try:
            derived = derive_class(collection, spec['bundle'], classname)
            derived['sha256'] = collection.sha256
            semantics = build_semantics(classname, collection, derived)
            derived_all[classname] = (spec, derived, semantics)
            report[classname] = {'status': 'derived', 'slots': derived['slots'],
                                 'vtable': f"0x{derived['vtable']:x}",
                                 'semantics': len(semantics)}
        except SystemExit as e:
            report[classname] = {'status': 'pending', 'evidence': str(e)}
    # __cxa_pure_virtual: the single most common function target across the
    # derived vtables' entries (every abstract slot points at it).
    frequency = {}
    for _, derived, _ in derived_all.values():
        for e in derived['entries']:
            frequency[e['target']] = frequency.get(e['target'], 0) + 1
    if frequency:
        derived_all['__cxa_pure_virtual'] = max(frequency, key=lambda t: frequency[t])
        pure_target = derived_all['__cxa_pure_virtual']
        for item in derived_all.values():
            if isinstance(item, tuple):
                for e in item[1]['entries']:
                    e['pure'] = e['target'] == pure_target
    for classname, item in list(derived_all.items()):
        if isinstance(item, tuple):
            spec, derived, semantics = item
            write_profile(classname, spec, derived, semantics, out_dir)
    return report, derived_all




def generate(kernelcache=SDK / 'kernelcache.decompressed', output=BUILD / 'kernel'):
    """Emit the four headers into output and return {name: sha256}."""
    kernelcache, output = Path(kernelcache), Path(output)
    pin = KERNEL['kernel']['prelink']['kernelcache_sha256']
    actual = sha256(kernelcache)
    require(actual == pin, f'kernelcache SHA-256 {actual} != profile pin {pin}')
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='marble-abi-profiles-') as tmp:
        profiles = Path(tmp)
        report, derived = derive_abi(kernelcache, profiles)
        for path in sorted(profiles.glob('*.json')):
            current = ROOT / 'profiles/abi/kernel' / path.name
            require(current.is_file() and current.read_bytes() == path.read_bytes(),
                    f'{path.name}: derived profile differs from profiles/abi/kernel')
        emitted = {}
        for classname in EMIT_CLASSES:
            require(classname in derived and isinstance(derived[classname], tuple),
                    f'{classname} did not derive: {report.get(classname)}')
            spec, info, semantics = derived[classname]
            path, _ = emit_header(classname, spec, info, semantics, output)
            emitted[path.name] = sha256(path)
        guard = output / 'GuardedPMGRSlots.inc'
        require(guard.is_file(), 'GuardedPMGRSlots.inc was not emitted')
        emitted[guard.name] = sha256(guard)
    for name, want in EXPECTED.items():
        require(emitted.get(name) == want,
                f'{name}: sha256 {emitted.get(name)} != pinned {want}')
    return emitted


def main():
    ap = argparse.ArgumentParser(description='Generate the pinned 24B119 ABI headers.')
    ap.add_argument('--kernelcache', type=Path, default=SDK / 'kernelcache.decompressed')
    ap.add_argument('--output', type=Path, default=BUILD / 'kernel')
    args = ap.parse_args()
    try:
        emitted = generate(args.kernelcache, args.output)
    finally:
        if _sip_dir is not None:
            shutil.rmtree(_sip_dir, ignore_errors=True)
    for name, digest in sorted(emitted.items()):
        print(name, digest)


if __name__ == '__main__':
    main()
