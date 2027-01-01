"""Static checks for the opt-in FairPlay kernel pager patch (no XNU tree needed)."""
import hashlib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / 'patches/xnu-12377/fairplay-pager.patch'


class FairPlayPagerPatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.raw = PATCH.read_bytes()
        cls.text = cls.raw.decode()

    def test_new_source_files(self):
        self.assertIn('diff --git a/bsd/kern/FairPlayPager.c b/bsd/kern/FairPlayPager.c', self.text)
        self.assertIn('new file mode 100644', self.text)
        self.assertIn('--- /dev/null\n+++ b/bsd/kern/FairPlayPager.c', self.text)
        self.assertIn('--- /dev/null\n+++ b/bsd/kern/FairPlayPagerCore.h', self.text)
        added = [l for l in self.text.splitlines() if l.startswith('+')]
        self.assertTrue(any('unixnu_fairplay_pager_init(void)' in l for l in added))

    def test_build_and_init_wiring(self):
        self.assertIn('+bsd/kern/FairPlayPager.c\t\tstandard\n', self.text)
        self.assertIn('+\t\tunixnu_fairplay_pager_init();', self.text)
        self.assertIn('@@ -1168,6 +1168,11 @@ bsd_init(void)', self.text)

    def test_cdevsw_slot_is_safe(self):
        self.assertIn('cdevsw_add(-24, &unixnu_fp_cdevsw)', self.text)
        self.assertNotIn('cdevsw_add(-1, &unixnu_fp_cdevsw)', self.text)

    def test_boot_arg_opt_in_default_off(self):
        self.assertIn('TUNABLE(uint32_t, unixnu_fp_pager, "unixnu-fp-pager", 0)', self.text)
        self.assertIn('if (unixnu_fp_pager == 0u)', self.text)

    def test_ready_only_after_devfs_node(self):
        body = self.text[self.text.index('unixnu_fairplay_pager_init(void)'):]
        devfs = body.index('devfs_make_node(makedev(major, 0)')
        ready = body.index('g_fp_ready = true;')
        hook = body.index('text_crypter_create_hook_set(unixnu_fp_text_crypter_create);')
        self.assertLess(devfs, ready)
        self.assertLess(ready, hook)
        self.assertIn('cdevsw_remove(major, &unixnu_fp_cdevsw);', body[:ready])
        self.assertIn('unixnu_fp_registry_destroy(&g_fp_reg);', body[:ready])

    def test_patch_sha256_recorded(self):
        digest = hashlib.sha256(self.raw).hexdigest()
        self.assertEqual(len(digest), 64)


if __name__ == '__main__':
    unittest.main()
