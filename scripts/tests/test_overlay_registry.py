"""Host tests for NOVRLY01 overlay registry serialization, conflict checks, and C parser."""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import marble_overlay_registry as reg

ROOT = Path(__file__).resolve().parents[2]


class OverlayRegistryTests(unittest.TestCase):
    def test_default_manifest_allows_concurrent_usr_lib_unions(self):
        features = reg.default_marble_features()
        blob = reg.encode_registry(features)
        self.assertTrue(blob.startswith(b'NOVRLY01'))
        ids = {f.id for f in features}
        self.assertTrue({'bluetooth', 'appsync', 'appleauth', 'wifi', 'haptics'} <= ids)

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
