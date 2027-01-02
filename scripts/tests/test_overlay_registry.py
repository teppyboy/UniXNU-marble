"""Host tests for NOVRLY01 overlay registry serialization, conflict checks, and C parser."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import marble_overlay_registry as reg

ROOT = Path(__file__).resolve().parents[2]


def default_files() -> dict[str, tuple[int, bytes]]:
    return {
        'addons/NativeAdrenoMetal.bundle/NativeAdrenoMetal': (0o755, b'gpu'),
        'wp-local/DefaultWallpapers~iphone.plist': (0o644, b'wp'),
        'posters-local/EmojiPosterExtension.appex/EmojiPosterExtension': (0o755, b'poster'),
        'bluetooth-lib/QcaBTType0.dylib': (0o755, b'btlib'),
        'bluetooth-bin/QcaBluetooth.runtime': (0o755, b'btbin'),
        'appsync/lib/UniXNUAppSync.dylib': (0o755, b'appsync'),
        'appsync/libexec/unixnu-appinst': (0o755, b'inst'),
        'appsync/helper/UniXNUAppSync.runtime': (0o755, b'helper'),
        'appsync/coreservices/SpringBoard.app/UniXNUAppSync.runtime': (0o755, b'sb'),
        'appleauth-lib/libunixnu_apple_auth_store.dylib': (0o755, b'auth'),
        'appleauth-lib/libunixnu-ldid.dylib': (0o755, b'ldid'),
        'bin/unixnu-anisetted': (0o755, b'ani'),
        'bin/unixnu-nacd': (0o755, b'nacd'),
        'bin/unixnu-sapd': (0o755, b'sapd'),
        'bin/unixnu-wpa_supplicant': (0o755, b'wpa'),
        'xpc/launchd.plist.sig': (0o644, b'sig'),
        'wired-hal/MarbleHaptics.driver/Info.plist': (0o644, b'hal'),
    }


def subset(*ids: str):
    features = reg.default_marble_features()
    chosen = [f for f in features if f.id in ids]
    assert {f.id for f in chosen} == set(ids), ids
    return tuple(chosen)


C_PARSER = r'''
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "MarbleOverlayRegistry.h"
int main(int argc, char **argv) {
    assert(argc >= 3);
    FILE *f = fopen(argv[1], "rb");
    assert(f);
    fseek(f, 0, SEEK_END);
    long n = ftell(f);
    fseek(f, 0, SEEK_SET);
    uint8_t *buf = malloc((size_t)n);
    assert(buf && fread(buf, 1, (size_t)n, f) == (size_t)n);
    fclose(f);
    struct MarbleOverlayRegistry r;
    assert(marble_ov_parse(buf, (uint64_t)n, &r));
    assert(r.count == (uint32_t)atoi(argv[2]));
    for (int i = 0; i < argc - 3; ++i) {
        int found = 0;
        for (uint32_t j = 0; j < r.count; ++j)
            if (marble_ov_str_eq(r.features[j].id, r.features[j].id_len, argv[3 + i])) found = 1;
        assert(found);
    }
    free(buf);
    /* Corrupt magic, truncated length and bad version must all fail. */
    buf = malloc((size_t)n);
    f = fopen(argv[1], "rb");
    assert(f && fread(buf, 1, (size_t)n, f) == (size_t)n);
    fclose(f);
    assert(!marble_ov_parse(buf, (uint64_t)n - 1, &r));
    buf[0] ^= 1;
    assert(!marble_ov_parse(buf, (uint64_t)n, &r));
    buf[0] ^= 1;
    buf[8] = 2;
    assert(!marble_ov_parse(buf, (uint64_t)n, &r));
    free(buf);
    assert(marble_ov_has_dotdot("a/../b", 6));
    assert(marble_ov_has_dotdot("../a", 4));
    assert(!marble_ov_has_dotdot("a..b/c", 6));
    puts("PASS: MarbleOverlayRegistry C parser");
    return 0;
}
'''


def build_parser(directory: Path) -> Path:
    harness = directory / 'test.c'
    harness.write_text(C_PARSER)
    exe = directory / 'test'
    subprocess.run(['xcrun', 'clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
                    '-fsanitize=address,undefined', '-I', str(ROOT / 'package'),
                    str(harness), '-o', str(exe)], check=True)
    return exe


class OverlayRegistryTests(unittest.TestCase):
    def test_default_manifest_allows_concurrent_usr_lib_unions(self):
        features = reg.default_marble_features()
        blob = reg.encode_registry(features)
        self.assertTrue(blob.startswith(b'NOVRLY01'))
        ids = {f.id for f in features}
        self.assertTrue({'bluetooth', 'appsync', 'appleauth', 'wifi', 'haptics'} <= ids)

    def test_default_manifest_matches_metal_overlay_mounts(self):
        metal = (ROOT / 'package/MarbleMetal.c').read_text()
        features = reg.default_marble_features()
        for feature in features:
            self.assertIn(f'"{feature.arg_name}"', metal, feature.id)
            for mount in feature.mounts:
                self.assertIn(f'"/private/var/ngpu/{mount.source}"', metal, f'{feature.id}:{mount.source}')
                self.assertIn(f'"{mount.target}"', metal, f'{feature.id}:{mount.target}')
        by_id = {f.id: f for f in features}
        # Bluetooth does not depend on Wi-Fi; AppleAuth shares bin/xpc with it
        # and the kernel mounts those whenever either feature is enabled.
        self.assertEqual(by_id['bluetooth'].requires, ('gpu',))
        self.assertEqual(by_id['appleauth'].requires, ('gpu',))
        self.assertIn('if (wifi_service || auth_compat) {', metal)
        shared = {(m.source, m.target) for m in reg.effective_mounts(features)}
        self.assertEqual(len(shared), len({(m.source, m.target, m.union) for f in features for m in f.mounts}))
        self.assertIn(('bin', '/usr/libexec'), shared)
        self.assertIn(('xpc', '/System/Library/xpc'), shared)

    def test_overlay_combinations_encode_and_parse(self):
        files = default_files()
        combinations = {
            'auth_bt': ('gpu', 'bluetooth', 'appleauth'),
            'auth_appsync': ('gpu', 'appsync', 'appleauth'),
            'auth_bt_appsync': ('gpu', 'bluetooth', 'appsync', 'appleauth'),
            # RootHide is kernel policy (marble-roothide=1) on the Data jbroot,
            # not an addon overlay; its boot config still enables every overlay.
            'roothide_full': tuple(f.id for f in reg.default_marble_features()),
        }
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            parser = build_parser(td)
            for label, ids in combinations.items():
                with self.subTest(combination=label):
                    features = subset(*ids)
                    blob = reg.encode_registry(features, files)
                    self.assertTrue(blob.startswith(b'NOVRLY01'))
                    blob_path = td / f'{label}.bin'
                    blob_path.write_bytes(blob)
                    subprocess.run([str(parser), str(blob_path), str(len(features)), *ids], check=True)
                    reg.check_addon_budget(features, files, limit_bytes=reg.ADDON_LIMIT_BYTES)
                    mounts = reg.effective_mounts(features)
                    self.assertEqual(len(mounts), len({(m.source, m.target, m.union) for f in features for m in f.mounts}))
                    if 'appleauth' in ids:
                        self.assertIn(('bin', '/usr/libexec'), {(m.source, m.target) for m in mounts})
                        self.assertIn(('xpc', '/System/Library/xpc'), {(m.source, m.target) for m in mounts})
            # Shared /usr/lib and /usr/libexec unions reject conflicting bytes.
            conflicting = dict(files)
            conflicting['appleauth-lib/QcaBTType0.dylib'] = (0o755, b'other-bt')
            with self.assertRaisesRegex(ValueError, 'Conflicting union path'):
                reg.encode_registry(subset('gpu', 'bluetooth', 'appleauth'), conflicting)
            conflicting2 = dict(files)
            conflicting2['appsync/libexec/unixnu-anisetted'] = (0o755, b'other-auth')
            with self.assertRaisesRegex(ValueError, 'Conflicting union path'):
                reg.encode_registry(subset('gpu', 'appsync', 'appleauth'), conflicting2)

    def test_roothide_is_not_an_overlay_feature(self):
        features = reg.default_marble_features()
        self.assertFalse(any('roothide' in f.arg_name or 'roothide' in f.id for f in features))
        metal = (ROOT / 'package/MarbleMetal.c').read_text()
        self.assertNotIn('marble-roothide', metal)

    def test_union_conflict_and_dedupe(self):
        bt = reg.OverlayFeature('bt', 10, mounts=(reg.OverlayMount('bt-lib', '/usr/lib', True),))
        aa = reg.OverlayFeature('aa', 20, mounts=(reg.OverlayMount('aa-lib', '/usr/lib', True),))
        # Disjoint passes
        reg.encode_registry((bt, aa), {
            'bt-lib/QcaBTType0.dylib': (0o755, b'bt'),
            'aa-lib/libunixnu_apple_auth_store.dylib': (0o755, b'aa'),
        })
        # Identical duplicate dedupes cleanly
        reg.encode_registry((bt, aa), {
            'bt-lib/shared.dylib': (0o755, b'same'),
            'aa-lib/shared.dylib': (0o755, b'same'),
        })
        # Conflicting bytes fail
        with self.assertRaisesRegex(ValueError, 'Conflicting union path'):
            reg.encode_registry((bt, aa), {
                'bt-lib/shared.dylib': (0o755, b'one'),
                'aa-lib/shared.dylib': (0o755, b'two'),
            })

    def test_multiple_replace_owners_rejected(self):
        w1 = reg.OverlayFeature('w1', 10, replace_owner=True, mounts=(reg.OverlayMount('wp1', '/Library/Wallpaper', False),))
        w2 = reg.OverlayFeature('w2', 20, replace_owner=True, mounts=(reg.OverlayMount('wp2', '/Library/Wallpaper', False),))
        with self.assertRaisesRegex(ValueError, 'Multiple replace owners'):
            reg.encode_registry((w1, w2))

    def test_budget_check_enforces_reserve_and_feature_cap(self):
        f1 = reg.OverlayFeature('gpu', 10, budget_bytes=200, mounts=(reg.OverlayMount('addons', '/System/Library/Extensions'),))
        files = {'addons/a': (0o644, b'x' * 50)}
        sizes = reg.check_addon_budget((f1,), files, limit_bytes=512, reserve_bytes=128)
        self.assertGreater(sizes['gpu'], 0)
        with self.assertRaisesRegex(ValueError, 'exceeds'):
            reg.check_addon_budget((f1,), files, limit_bytes=128, reserve_bytes=100)
        f_small = reg.OverlayFeature('gpu', 10, budget_bytes=10, mounts=(reg.OverlayMount('addons', '/System/Library/Extensions'),))
        with self.assertRaisesRegex(ValueError, 'budget'):
            reg.check_addon_budget((f_small,), files, limit_bytes=4096, reserve_bytes=0)

    def test_c_parser_accepts_valid_and_rejects_corrupt(self):
        blob = reg.encode_registry(reg.default_marble_features())
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            (td / 'reg.bin').write_bytes(blob)
            harness = td / 'test.c'
            harness.write_text(r'''
#include <assert.h>
#include <stdio.h>
#include <stdlib.h>
#include "MarbleOverlayRegistry.h"
int main(int argc, char **argv) {
    assert(argc == 2);
    FILE *f = fopen(argv[1], "rb");
    assert(f);
    fseek(f, 0, SEEK_END);
    long n = ftell(f);
    fseek(f, 0, SEEK_SET);
    uint8_t *buf = malloc((size_t)n);
    assert(buf && fread(buf, 1, (size_t)n, f) == (size_t)n);
    fclose(f);
    struct MarbleOverlayRegistry r;
    assert(marble_ov_parse(buf, (uint64_t)n, &r));
    assert(r.count == 8);
    assert(marble_ov_str_eq(r.features[0].id, r.features[0].id_len, "gpu"));
    assert(marble_ov_str_eq(r.features[5].id, r.features[5].id_len, "appleauth"));
    /* Corrupt magic, truncated length, bad version must all fail. */
    assert(!marble_ov_parse(buf, (uint64_t)n - 1, &r));
    buf[0] ^= 1;
    assert(!marble_ov_parse(buf, (uint64_t)n, &r));
    buf[0] ^= 1;
    buf[8] = 2;
    assert(!marble_ov_parse(buf, (uint64_t)n, &r));
    free(buf);
    /* Traversal checks */
    assert(marble_ov_has_dotdot("a/../b", 6));
    assert(marble_ov_has_dotdot("../a", 4));
    assert(!marble_ov_has_dotdot("a..b/c", 6));
    puts("PASS: MarbleOverlayRegistry C parser");
    return 0;
}
''')
            exe = td / 'test'
            subprocess.run(['xcrun', 'clang', '-std=c11', '-O1', '-g', '-Wall', '-Wextra', '-Werror',
                            '-fsanitize=address,undefined', '-I', str(ROOT / 'package'),
                            str(harness), '-o', str(exe)], check=True)
            subprocess.run([str(exe), str(td / 'reg.bin')], check=True)


if __name__ == '__main__':
    unittest.main()
