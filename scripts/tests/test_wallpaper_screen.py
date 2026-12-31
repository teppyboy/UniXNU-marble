import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from prepare_wallpaper import wallpaper_screen

ROOT = Path(__file__).resolve().parents[2]


class WallpaperScreen(unittest.TestCase):
    def test_kernel_boot_check_names_the_built_wallpaper(self):
        """The kernel stops the boot when this folder is absent from the mounted wallpapers."""
        header = (ROOT / 'package/display/AddonPaths.h').read_text()
        self.assertEqual(re.findall(r'#define MARBLE_WALLPAPER_SCREEN "([^"]+)"', header), [wallpaper_screen()])
        source = (ROOT / 'package/MarbleMetal.c').read_text()
        self.assertIn('Wallpapers/7565.iOS_17-" \\\n    MARBLE_WALLPAPER_SCREEN ".wallpaper/"', source)


if __name__ == '__main__':
    unittest.main()
