"""Precompile the installed system Metal libraries for marble's A725."""
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile

from target import INPUTS, OS_VOLUME, SYSTEM, digest, save
from marble_native_metal import NM_REPO, build_air_precompiler

TOOLS = NM_REPO/'cpp/air-to-nir/tools'
# GESS/mlx alone exceeds the 128 MiB runtime addon loader limit (~95 MiB IR3);
# MercuryPosterExtension/default consistently hits the 1800s precompile timeout.
SKIP_LIBRARIES = {
    'System/Library/PrivateFrameworks/GESS.framework/mlx.metallib',
    'System/Library/ExtensionKit/Extensions/MercuryPosterExtension.appex/default.metallib',
}


def restore_pack(pack, staging):
    """Resume a matching build by reusing atomically published shader entries."""
    data = pack.read_bytes()
    magic, count, reserved = struct.unpack_from('<8sII', data)
    if magic != b'NMAIRPK1' or reserved or count > (len(data) - 16) // 48:
        raise ValueError('Invalid AIR seed index')
    for i in range(count):
        key, offset, size = struct.unpack_from('<32sQQ', data, 16 + 48*i)
        if size < 128 or offset + size > len(data) or data[offset+64:offset+96] != key:
            raise ValueError('Invalid AIR seed entry')
        dst = staging / key.hex()[:2] / key.hex()[2:4] / (key.hex() + '.nmir3')
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data[offset:offset+size])


def prepare(root, compiler=None):
    system, build = OS_VOLUME, SYSTEM['build']
    compiler = compiler or build_air_precompiler(root.parent / 'metal-host')
    library_index = INPUTS / 'system/libraries.json'
    name = 'air-cache-system'
    output = root/(name + '.nmpack')
    report = root/(name + '.json')
    # Runtime and bundled shader variants must use the same sample lowering.
    compiler_env = dict(os.environ, NATIVE_METAL_SINGLE_SAMPLE='1')
    volume = SYSTEM['images']['OS']['volume_uuid']
    restored = {}
    index_hash = digest(library_index) if library_index.is_file() else None
    if output.exists() and report.exists():
        prior = json.loads(report.read_text())
        if (prior.get('ordered_merge') and prior.get('index_sha256') == index_hash and
                prior.get('native_msaa') is False and prior['build'] == build and prior.get('volume_uuid') == volume and
                prior['sha256'] == digest(output) and prior['compiler'] == digest(compiler)):
            if not any(r.get('timeout') or 'exit' in r for r in prior['libraries'].values()):
                return output
            restored = {name: r for name, r in prior['libraries'].items() if not r.get('timeout') and 'exit' not in r}
    roots = [system]
    if library_index and library_index.is_file():
        index = json.loads(library_index.read_text())
        if index['build'] != build or index.get('volume_uuid') != volume:
            raise ValueError('Metal library index targets a different system')
        libraries = [system/name for name in index['libraries'] if name not in SKIP_LIBRARIES]
    else:
        libraries = sorted(path for folder in roots for path in folder.rglob('*.metallib')
                           if path.is_file() and str(path.relative_to(system)) not in SKIP_LIBRARIES)
    if system/'System/Library/Frameworks/QuartzCore.framework/default.metallib' not in libraries:
        raise ValueError(f'Mount the {build} OS image before generating the shader cache')
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as staging:
        if restored:
            restore_pack(output, Path(staging) / 'merged')

        # Compilers can publish the same cache key for multiple system
        # libraries. Merge private output directories in library order.
        merged = Path(staging) / 'merged'
        merged.mkdir(exist_ok=True)
        def compile_one(path):
            rel = str(path.relative_to(system))
            if rel in restored:
                return rel, restored[rel]
            folder = Path(staging) / hashlib.sha256(rel.encode()).hexdigest()
            folder.mkdir()
            try:
                result = subprocess.run([compiler, path, '--cache-dir', folder, '--chip', 'a725', '--fs-desc-set-1'],
                                        env=compiler_env, capture_output=True, text=True, errors='replace',
                                        timeout=1800)
            except subprocess.TimeoutExpired:
                # The compiler publishes complete entries atomically. Keep those for large libraries.
                return str(path.relative_to(system)), dict(timeout=True)
            lines = [line for line in result.stdout.splitlines() if line.startswith('{')]
            return str(path.relative_to(system)), json.loads(lines[-1]) if lines else dict(exit=result.returncode)
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = dict(pool.map(compile_one, sorted(libraries)))
        for rel in results:
            folder = Path(staging) / hashlib.sha256(rel.encode()).hexdigest()
            if not folder.exists():
                continue
            for entry in folder.rglob('*.nmir3'):
                dst = merged / entry.relative_to(folder)
                if not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    entry.rename(dst)
        quartz = results['System/Library/Frameworks/QuartzCore.framework/default.metallib']
        if not (quartz.get('cache_stores') or quartz.get('cache_hits')):
            raise ValueError('QuartzCore produced no cached shaders')
        subprocess.run([sys.executable, TOOLS/'pack_air_cache.py', '--stage-dir', merged, '--out', output], check=True)
    save(report, dict(ordered_merge=True, index_sha256=index_hash, build=build, volume_uuid=volume, native_msaa=False, compiler=digest(compiler),
                      sha256=digest(output), libraries=results))
    return output
