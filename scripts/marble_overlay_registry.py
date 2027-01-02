"""Build and validate NOVRLY01 composable overlay registries and NGPUADD2 budgets."""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field
from typing import Mapping, Sequence

MAGIC = b'NOVRLY01'
VERSION = 1
FLAG_DEFAULT_ON = 1 << 0
FLAG_REPLACE_OWNER = 1 << 1
MOUNT_UNION = 1 << 0
MAX_FEATURES = 32
MAX_MOUNTS = 8
MAX_PROBES = 4
MAX_REQUIRES = 8
MAX_STR = 160
ADDON_LIMIT_BYTES = 128 << 20
DEFAULT_RESERVE_BYTES = 12 << 20


@dataclass(frozen=True)
class OverlayMount:
    source: str
    target: str
    union: bool = True
    probes: tuple[str, ...] = ()


@dataclass(frozen=True)
class OverlayFeature:
    id: str
    priority: int
    arg_name: str = ''
    arg_value: int = 1
    default_on: bool = False
    replace_owner: bool = False
    budget_bytes: int = 0
    mounts: tuple[OverlayMount, ...] = ()
    requires: tuple[str, ...] = ()
    prefixes: tuple[str, ...] = field(default=())


def _has_dotdot(path: str) -> bool:
    return '..' in path.split('/')


def _pack_str(value: str, min_len: int, max_len: int, label: str) -> bytes:
    raw = value.encode('utf-8')
    if b'\0' in raw or not (min_len <= len(raw) <= max_len):
        raise ValueError(f'Invalid {label}: {value!r}')
    return struct.pack('<H', len(raw)) + raw


def validate_features(features: Sequence[OverlayFeature], files: Mapping[str, tuple[int, bytes]] | None = None):
    if not (1 <= len(features) <= MAX_FEATURES):
        raise ValueError(f'Feature count out of range: {len(features)}')
    seen_ids: set[str] = set()
    replace_owners: dict[str, str] = {}
    union_paths: dict[tuple[str, str], bytes] = {}
    for f in features:
        if f.id in seen_ids:
            raise ValueError(f'Duplicate overlay feature id: {f.id}')
        seen_ids.add(f.id)
        if not (0 <= f.priority <= 0xFFFF):
            raise ValueError(f'Priority out of range for {f.id}: {f.priority}')
        if len(f.mounts) > MAX_MOUNTS:
            raise ValueError(f'Too many mounts for {f.id}')
        if len(f.requires) > MAX_REQUIRES:
            raise ValueError(f'Too many requires for {f.id}')
        for m in f.mounts:
            if not m.source or m.source.startswith('/') or _has_dotdot(m.source):
                raise ValueError(f'Invalid mount source for {f.id}: {m.source!r}')
            if not m.target.startswith('/') or _has_dotdot(m.target):
                raise ValueError(f'Invalid mount target for {f.id}: {m.target!r}')
            if len(m.probes) > MAX_PROBES:
                raise ValueError(f'Too many probes for {f.id}:{m.target}')
            for p in m.probes:
                if not p.startswith('/') or _has_dotdot(p):
                    raise ValueError(f'Invalid probe path for {f.id}: {p!r}')
            if not m.union:
                prev = replace_owners.get(m.target)
                if prev is not None and prev != f.id:
                    raise ValueError(f'Multiple replace owners for {m.target}: {prev} and {f.id}')
                replace_owners[m.target] = f.id
            elif files is not None:
                prefix = m.source.rstrip('/') + '/'
                for key, (_mode, data) in files.items():
                    if not key.startswith(prefix):
                        continue
                    rel = key[len(prefix):]
                    slot = (m.target, rel)
                    prev = union_paths.get(slot)
                    if prev is not None and prev != data:
                        raise ValueError(f'Conflicting union path on {m.target}: {rel}')
                    union_paths[slot] = data
    by_id = {f.id: f for f in features}
    for f in features:
        for req in f.requires:
            if req not in seen_ids:
                raise ValueError(f'Feature {f.id} requires unknown feature {req}')
            if req == f.id:
                raise ValueError(f'Feature {f.id} requires itself')
    state: dict[str, int] = {}
    def visit(fid: str):
        state[fid] = 1
        for req in by_id[fid].requires:
            if state.get(req) == 1:
                raise ValueError(f'Requires cycle involving {fid} and {req}')
            if state.get(req, 0) == 0:
                visit(req)
        state[fid] = 2
    for f in features:
        if state.get(f.id, 0) == 0:
            visit(f.id)


def encode_registry(features: Sequence[OverlayFeature], files: Mapping[str, tuple[int, bytes]] | None = None) -> bytes:
    ordered = sorted(features, key=lambda f: (f.priority, f.id))
    validate_features(ordered, files)
    body = bytearray()
    for f in ordered:
        flags = 0
        if f.default_on:
            flags |= FLAG_DEFAULT_ON
        if f.replace_owner:
            flags |= FLAG_REPLACE_OWNER
        body += _pack_str(f.id, 1, 32, 'feature id')
        body += struct.pack('<HI', f.priority, flags)
        body += _pack_str(f.arg_name, 0, 63, 'arg name')
        body += struct.pack('<IQI', f.arg_value, f.budget_bytes, len(f.mounts))
        for m in f.mounts:
            body += _pack_str(m.source, 1, MAX_STR, 'mount source')
            body += _pack_str(m.target, 1, MAX_STR, 'mount target')
            body += struct.pack('<II', MOUNT_UNION if m.union else 0, len(m.probes))
            for p in m.probes:
                body += _pack_str(p, 1, MAX_STR, 'probe path')
        body += struct.pack('<I', len(f.requires))
        for req in f.requires:
            body += _pack_str(req, 1, 32, 'require id')
    return MAGIC + struct.pack('<IIQ', VERSION, len(ordered), 24 + len(body)) + body


def effective_mounts(features: Sequence[OverlayFeature]) -> tuple[OverlayMount, ...]:
    """Deduplicate identical (source, target, union) mounts shared across features."""
    seen: dict[tuple[str, str, bool], OverlayMount] = {}
    for f in sorted(features, key=lambda item: (item.priority, item.id)):
        for m in f.mounts:
            key = (m.source, m.target, m.union)
            previous = seen.get(key)
            if previous is None:
                seen[key] = m
            elif previous.probes != m.probes:
                probes = tuple(dict.fromkeys((*previous.probes, *m.probes)))[:MAX_PROBES]
                seen[key] = OverlayMount(previous.source, previous.target, previous.union, probes)
    return tuple(seen.values())


def feature_compressed_sizes(features: Sequence[OverlayFeature],
                             files: Mapping[str, tuple[int, bytes]]) -> dict[str, int]:
    """Compute compressed NGPUADD2 byte footprint per feature."""
    sizes = {f.id: 0 for f in features}
    owners: list[tuple[str, str]] = []
    for f in features:
        for p in f.prefixes:
            owners.append((p, f.id))
        for m in f.mounts:
            owners.append((m.source.rstrip('/') + '/', f.id))
    owners.sort(key=lambda item: -len(item[0]))
    for name, (_mode, data) in files.items():
        if name == 'registry.novrl':
            continue
        encoded = name.encode('utf-8') + b'\0'
        packed = zlib.compress(data, 9)
        entry_bytes = 24 + ((len(encoded) + 7) & ~7) + ((len(packed) + 7) & ~7)
        for prefix, fid in owners:
            if name.startswith(prefix):
                sizes[fid] += entry_bytes
                break
    return sizes


def check_addon_budget(features: Sequence[OverlayFeature],
                       files: Mapping[str, tuple[int, bytes]],
                       limit_bytes: int = ADDON_LIMIT_BYTES,
                       reserve_bytes: int = DEFAULT_RESERVE_BYTES) -> dict[str, int]:
    """Validate actual compressed feature footprints, not the sum of budgets."""
    sizes = feature_compressed_sizes(features, files)
    for f in features:
        if f.budget_bytes and sizes[f.id] > f.budget_bytes:
            raise ValueError(f'Overlay feature {f.id} uses {sizes[f.id]} B > budget {f.budget_bytes} B')
    total = sum(sizes.values())
    if total + reserve_bytes > limit_bytes:
        raise ValueError(f'Overlay total {total} B + reserve {reserve_bytes} B exceeds {limit_bytes} B')
    return sizes


def default_marble_features() -> tuple[OverlayFeature, ...]:
    """Canonical non-exclusive overlay manifest for marble."""
    return (
        OverlayFeature(
            id='gpu', priority=10, arg_name='sheng-gpu-addon', arg_value=1,
            budget_bytes=20 << 20,
            mounts=(OverlayMount('addons', '/System/Library/Extensions', union=True,
                                 probes=('/System/Library/Extensions/NativeAdrenoMetal.bundle/NativeAdrenoMetal',)),),
        ),
        OverlayFeature(
            id='wallpaper', priority=20, arg_name='sheng-gpu-addon', arg_value=1,
            replace_owner=True, budget_bytes=80 << 20,
            mounts=(OverlayMount('wp-local', '/Library/Wallpaper', union=False,
                                 probes=('/Library/Wallpaper/DefaultWallpapers~iphone.plist',)),),
            requires=('gpu',),
        ),
        OverlayFeature(
            id='posters', priority=30, arg_name='sheng-gpu-addon', arg_value=1,
            budget_bytes=8 << 20,
            mounts=(OverlayMount('posters-local', '/System/Library/ExtensionKit/Extensions', union=True),),
            requires=('gpu',),
        ),
        OverlayFeature(
            id='bluetooth', priority=40, arg_name='bluetooth', arg_value=1,
            budget_bytes=6 << 20,
            mounts=(
                OverlayMount('bluetooth-lib', '/usr/lib', union=True, probes=('/usr/lib/QcaBTType0.dylib',)),
                OverlayMount('bluetooth-bin', '/usr/sbin', union=True, probes=('/usr/sbin/QcaBluetooth.runtime',)),
            ),
            requires=('gpu',),
        ),
        OverlayFeature(
            id='appsync', priority=50, arg_name='appsync', arg_value=1,
            budget_bytes=6 << 20,
            mounts=(
                OverlayMount('appsync/lib', '/usr/lib', union=True, probes=('/usr/lib/UniXNUAppSync.dylib',)),
                OverlayMount('appsync/libexec', '/usr/libexec', union=True, probes=('/usr/libexec/unixnu-appinst',)),
                OverlayMount('appsync/helper',
                             '/System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/'
                             'com.apple.MobileInstallationHelperService.xpc',
                             union=True,
                             probes=('/System/Library/PrivateFrameworks/MobileInstallation.framework/XPCServices/'
                                     'com.apple.MobileInstallationHelperService.xpc/UniXNUAppSync.runtime',)),
                OverlayMount('appsync/coreservices', '/System/Library/CoreServices', union=True,
                             probes=('/System/Library/CoreServices/SpringBoard.app/UniXNUAppSync.runtime',)),
            ),
            requires=('gpu',),
        ),
        OverlayFeature(
            id='appleauth', priority=60, arg_name='ios-auth-compat', arg_value=1,
            default_on=True, budget_bytes=2 << 20,
            mounts=(
                OverlayMount('appleauth-lib', '/usr/lib', union=True,
                             probes=('/usr/lib/libunixnu_apple_auth_store.dylib', '/usr/lib/libunixnu-ldid.dylib')),
                # Daemons and their launchd jobs share the addon bin/ and xpc/
                # trees with Wi-Fi; the kernel mounts them when either feature
                # is enabled, so auth never depends on marble-wifi-service.
                OverlayMount('bin', '/usr/libexec', union=True,
                             probes=('/usr/libexec/unixnu-anisetted', '/usr/libexec/unixnu-nacd',
                                     '/usr/libexec/unixnu-sapd')),
                OverlayMount('xpc', '/System/Library/xpc', union=True,
                             probes=('/System/Library/xpc/launchd.plist.sig',)),
            ),
            requires=('gpu',),
        ),
        OverlayFeature(
            id='wifi', priority=90, arg_name='marble-wifi-service', arg_value=1,
            budget_bytes=4 << 20,
            mounts=(
                OverlayMount('bin', '/usr/libexec', union=True, probes=('/usr/libexec/unixnu-wpa_supplicant',)),
                OverlayMount('xpc', '/System/Library/xpc', union=True, probes=('/System/Library/xpc/launchd.plist.sig',)),
            ),
            requires=('gpu',),
        ),
        OverlayFeature(
            id='haptics', priority=100, arg_name='marble-haptics', arg_value=2,
            replace_owner=True, budget_bytes=1 << 20,
            mounts=(
                OverlayMount('wired-hal', '/System/Library/Audio/Plug-Ins/HAL', union=False,
                             probes=('/System/Library/Audio/Plug-Ins/HAL/MarbleHaptics.driver/Info.plist',)),
            ),
            requires=('gpu',),
        ),
    )
