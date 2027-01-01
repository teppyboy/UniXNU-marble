#!/usr/bin/env python3
"""Build panel-sized wallpaper resources from the selected iOS restore volume."""
import hashlib
from pathlib import Path
import plistlib
import re
import subprocess

from marble_display_geometry import display_geometry, display_layout


def wallpaper_screen():
    display, layout = display_geometry(), display_layout()
    return (f'{round(layout["logical_width"])}w-{round(layout["logical_height"])}h'
            f'@{display["scale"]}x~iphone')


def wallpaper_resources(ios_root, identity, cache):
    source = ios_root / 'Library/Wallpaper'
    cache.mkdir(parents=True, exist_ok=True)
    resources = {}
    converted = 0
    native = 0
    display, layout = display_geometry(), display_layout()
    screen = wallpaper_screen()

    def add(path, destination, names=None):
        nonlocal converted
        names = names or {}
        if path.suffix.upper() == '.HEIC':
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            titanium = 'Titanium-D83-D84.wallpaperCollection' in path.parts
            # Keep the native Titanium layers capped at 1704px on marble's 3x
            # compositor (see commit 75720d00). Use JPEG only for opaque
            # backgrounds, preserving alpha in PNGs.
            opaque = titanium and path.stem in ('AOD', 'HOME', 'LOCK', 'AOD_to_LOCK_One', 'AOD_to_LOCK_Two')
            suffix = '.jpg' if opaque else '.png'
            limit = min(round(layout['logical_height'] * display['scale']), 1704) if titanium else 0
            if titanium and not opaque:
                limit = min(limit, 1280)
            asset = cache / (digest + (f'-{limit}' if limit else '') + suffix)
            if not asset.exists():
                options = ['-Z', str(limit)] if limit else []
                options += ['-s', 'format', 'jpeg', '-s', 'formatOptions', '88'] if opaque else ['-s', 'format', 'png']
                subprocess.run(['sips', *options, path, '--out', asset],
                               check=True, stdout=subprocess.DEVNULL)
            data = asset.read_bytes()
            destination = str(Path(destination).with_suffix(suffix))
            converted += 1
        else:
            data = path.read_bytes()
            if path.suffix in ('.caml', '.xml'):
                data = data.replace(b'.HEIC', b'.png')
                for original, replacement in names.items():
                    data = data.replace(original.encode(), replacement.encode())
        resources['wallpaper/' + destination] = (0o644, data)

    collections = {}
    for collection in sorted((source / 'Collections').iterdir()):
        if not collection.is_dir():
            continue
        metadata = plistlib.loads((collection / 'WallpaperCollection.plist').read_bytes())
        collections[metadata['identifier']] = metadata
        prefix = 'Collections/' + collection.name
        for path in sorted(collection.rglob('*')):
            relative = path.relative_to(collection)
            if path.is_file() and relative.parts[0] != 'Wallpapers':
                add(path, f'{prefix}/{relative.as_posix()}')
        for wallpaper in sorted((collection / 'Wallpapers').iterdir()):
            if not wallpaper.is_dir():
                continue
            metadata = plistlib.loads((wallpaper / 'Wallpaper.plist').read_bytes())
            # Titanium's original asset name exceeds the 160-byte addon path field.
            names = {'Seamless-High-Contrast-Alpha-Noise.png': 'AlphaNoise.png'}
            if collection.name == 'Titanium-D83-D84.wallpaperCollection':
                for stem in ('AOD', 'HOME', 'LOCK', 'AOD_to_LOCK_One', 'AOD_to_LOCK_Two'):
                    names[stem + '.png'] = stem + '.jpg'
            folder = wallpaper.name
            if metadata['logicalScreenClass'] != 'any':
                folder = re.sub(r'\d+w-\d+h@\dx~iphone', screen, folder)
                metadata['logicalScreenClass'] = screen
                native += 1
                for variants in metadata['assets'].values():
                    for properties in variants.values():
                        for key, value in properties.items():
                            if isinstance(value, str) and value.endswith('.ca'):
                                short = key.split('Animation', 1)[0].capitalize() + '.ca'
                                names[value] = short
                                properties[key] = short
            target = f'{prefix}/Wallpapers/{folder}'
            for path in sorted(wallpaper.rglob('*')):
                if not path.is_file() or path.name == 'Wallpaper.plist':
                    continue
                relative = path.relative_to(wallpaper)
                parts = list(relative.parts)
                parts[0] = names.get(parts[0], parts[0])
                if len(parts) > 1:
                    leaf = Path(parts[-1])
                    if leaf.suffix.upper() == '.HEIC':
                        leaf = leaf.with_suffix('.png')
                    parts[-1] = names.get(leaf.name, parts[-1])
                add(path, f'{target}/{"/".join(parts)}', names)
            resources[f'wallpaper/{target}/Wallpaper.plist'] = (
                0o644, plistlib.dumps(metadata, fmt=plistlib.FMT_BINARY))

    defaults = plistlib.loads((source / 'DefaultWallpapers~iphone.plist').read_bytes())
    default = defaults['default']
    if default['collectionIdentifier'] not in collections:
        raise ValueError('Default wallpaper collection is absent from the restore volume')
    for model in (identity['product'], identity['compatible_device_fallback']):
        defaults[model] = {'default': dict(default)}
    resources['wallpaper/DefaultWallpapers~iphone.plist'] = (
        0o644, plistlib.dumps(defaults, fmt=plistlib.FMT_BINARY))
    order = plistlib.loads((source / 'Collections/Collections~iphone.plist').read_bytes())
    order['order'] = [item for item in order['order'] if item in collections]
    resources['wallpaper/Collections/Collections~iphone.plist'] = (
        0o644, plistlib.dumps(order, fmt=plistlib.FMT_BINARY))
    return resources, dict(source=str(source), screen=screen, product=identity['product'],
                collections=order['order'], native_variants=native,
                converted_layers=converted, files=len(resources),
                resource_bytes=sum(len(data) for _, data in resources.values()),
                default=default)
