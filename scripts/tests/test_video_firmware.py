import hashlib
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_device as build
import marble_video as video
from target import DEVICE

BLOB = b'signed vpu20_4v mbn'


def manifest_for(data):
    return {'files': {'vpu20_4v.mbn': {'sha256': hashlib.sha256(data).hexdigest()}}}


class VideoFirmware(unittest.TestCase):
    def test_prefix_and_name_match_the_kernel_loader(self):
        header = (DEVICE / 'package/MarbleVideoFirmware.h').read_text()
        match = re.search(r'#define MARBLE_VIDEO_FIRMWARE_PREFIX "([^"]+)"', header)
        self.assertIsNotNone(match)
        self.assertEqual(match.group(1) if match else None, video.PREFIX)
        self.assertEqual(video.PREFIX + '/vpu20_4v.mbn', 'firmware/qcom/sm7475/marble/vpu20_4v.mbn')
        self.assertIn('"/private/var/ngpu/" MARBLE_VIDEO_FIRMWARE_PREFIX "/vpu20_4v.mbn"', header)
        self.assertEqual(set(json.loads(video.MANIFEST.read_text())['files']), {'vpu20_4v.mbn'})

    def test_manifest_pins_the_stock_blob(self):
        spec = json.loads(video.MANIFEST.read_text())['files']['vpu20_4v.mbn']
        self.assertEqual(spec['sha256'],
                         '00298babea729d11ef9d3eaab261f48fd741ade59a79e1993c8891bde26a0c8a')
        self.assertEqual(spec['source'], '/vendor/firmware/vpu20_4v.mbn')

    def test_stage_verifies_the_pinned_hash(self):
        files = {}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(FileNotFoundError):
                video.stage(files, root, manifest_for(BLOB))
            (root / 'vpu20_4v.mbn').write_bytes(b'bad blob')
            with self.assertRaisesRegex(ValueError, 'pinned manifest'):
                video.stage(files, root, manifest_for(BLOB))
            (root / 'vpu20_4v.mbn').write_bytes(BLOB)
            video.stage(files, root, manifest_for(BLOB))
        self.assertEqual(files['firmware/qcom/sm7475/marble/vpu20_4v.mbn'], (0o644, BLOB))

    def test_stage_verifies_a_base_addon_copy(self):
        key = 'firmware/qcom/sm7475/marble/vpu20_4v.mbn'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video.stage({key: (0o644, BLOB)}, root, manifest_for(BLOB))
            with self.assertRaisesRegex(ValueError, 'pinned manifest'):
                video.stage({key: (0o644, b'tampered')}, root, manifest_for(BLOB))
            with self.assertRaises(FileNotFoundError):
                video.stage({}, root, manifest_for(BLOB))

    def test_runtime_requires_the_video_firmware(self):
        files = {
            'bin/marble-cellular': (0o755, b'x'),
            'bin/unixnu-wpa_supplicant': (0o755, b'x'),
            'daemons/org.unixnu.wifi.supplicant.plist': (0o644, b'x'),
            'wired-hal/MarbleHaptics.driver/MarbleHaptics': (0o755, b'x'),
            'wp-local/DefaultWallpapers~iphone.plist': (0o644, b'x'),
            'appleauth-lib/libunixnu_apple_auth_store.dylib': (0o755, b'x'),
            'appleauth-lib/libunixnu-ldid.dylib': (0o755, b'x'),
            'bin/unixnu-anisetted': (0o755, b'x'),
            'bin/unixnu-nacd': (0o755, b'x'),
            'daemons/org.unixnu.anisetted.plist': (0o644, b'x'),
            'daemons/org.unixnu.nacd.plist': (0o644, b'x'),
            **{f'firmware/ath11k/WCN6855/hw2.1/{name}': (0o644, b'x') for name in build.FIRMWARE},
        }
        with self.assertRaisesRegex(ValueError, 'firmware/qcom/sm7475/marble/vpu20_4v.mbn'):
            build.require_runtime_files(files)
        files['firmware/qcom/sm7475/marble/vpu20_4v.mbn'] = (0o644, BLOB)
        build.require_runtime_files(files)


if __name__ == '__main__':
    unittest.main()
