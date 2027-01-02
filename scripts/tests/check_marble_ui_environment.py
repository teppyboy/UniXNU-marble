"""Source-level checks for MarbleUiPolicy27 RootHide environment/injection wiring."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UI = (ROOT / 'package/runtime/MarbleUiPolicy27.c').read_text()
POLICY_H = (ROOT / 'package/runtime/MarbleRootHidePolicy27.h').read_text()
SERIES = (ROOT / 'patches/xnu-12377/series').read_text()
PATCH = (ROOT / 'patches/xnu-12377/marble-roothide-inject.patch').read_text()


def require(text, needle, where):
    if needle not in text:
        raise SystemExit(f'{where}: missing {needle!r}')


def main():
    require(UI, '#include "MarbleRootHidePolicy27.h"', 'MarbleUiPolicy27.c')
    require(UI, '/private/var/db/marble/jbrand', 'MarbleUiPolicy27.c')
    require(UI, '/private/var/containers/Bundle/Application/', 'MarbleUiPolicy27.c')
    require(UI, 'MarbleRootHideHook.dylib', 'MarbleUiPolicy27.c')
    require(UI, 'marble_roothide_parse_jbrand', 'MarbleUiPolicy27.c')
    require(UI, 'marble_roothide_format_jbroot', 'MarbleUiPolicy27.c')
    require(UI, 'native_marble_roothide_marker_path_valid', 'MarbleUiPolicy27.c')
    require(UI, '.marble-roothide', 'MarbleUiPolicy27.c')
    require(UI, 'const char *native_marble_roothide_environment(vnode_t executable)',
            'MarbleUiPolicy27.c')
    require(UI, '__MARBLE_JBROOT=%s', 'MarbleUiPolicy27.c')
    require(UI, 'native_marble_roothide_should_inject(path, base)', 'MarbleUiPolicy27.c')
    require(UI, 'flags |= 1u << 1;', 'MarbleUiPolicy27.c')
    require(UI, 'roothide=%d', 'MarbleUiPolicy27.c')

    # The platform-bit early return must happen after executable path resolution
    # so non-platform user .app targets can receive ALLOW_PATH_VARS.
    dyld_start = UI.index('int native_marble_ui_dyld_policy(')
    dyld_end = UI.index('static bool marble_ui_dylib_exists', dyld_start)
    dyld = UI[dyld_start:dyld_end]
    require(dyld, 'proc_getexecutablevnode(process)', 'native_marble_ui_dyld_policy')
    require(dyld, 'vn_getpath(executable, path, &length)', 'native_marble_ui_dyld_policy')
    if dyld.index('csproc_get_platform_binary(process)') < dyld.index('vn_getpath(executable'):
        raise SystemExit('native_marble_ui_dyld_policy: platform check precedes path resolution')
    if dyld.index('csproc_get_platform_binary(process)') < dyld.index('if (error || call != 0x5a)'):
        raise SystemExit('native_marble_ui_dyld_policy: platform check precedes AMFI call gate')

    require(POLICY_H, 'native_marble_roothide_should_inject', 'MarbleRootHidePolicy27.h')
    require(POLICY_H, 'native_marble_roothide_allow_path', 'MarbleRootHidePolicy27.h')
    require(POLICY_H, 'native_marble_roothide_marker_path_valid', 'MarbleRootHidePolicy27.h')
    require(POLICY_H, 'marble_roothide_parse_jbrand', 'MarbleRootHidePolicy27.h')
    require(POLICY_H, 'marble_roothide_format_jbroot', 'MarbleRootHidePolicy27.h')

    require(SERIES, 'marble-roothide-inject.patch', 'patches/xnu-12377/series')
    require(PATCH, 'native_marble_roothide_environment(imgp->ip_vp)', 'marble-roothide-inject.patch')
    require(PATCH, '__MARBLE_JBROOT', 'marble-roothide-inject.patch')
    require(PATCH, 'native_marble_roothide_allow_path', 'marble-roothide-inject.patch')
    require(PATCH, 'P_LMARBLE_ROOTHIDE', 'marble-roothide-inject.patch')
    require(PATCH, 'VSUID | VSGID', 'marble-roothide-inject.patch')
    require(PATCH, 'native_marble_roothide_injected_mark', 'marble-roothide-inject.patch')
    require(PATCH, 'MarbleRootHideHook.dylib', 'marble-roothide-inject.patch')
    require(PATCH, 'mac_vnode_check_access', 'marble-roothide-inject.patch')
    require(PATCH, 'mac_vnode_check_write', 'marble-roothide-inject.patch')

    print('PASS: MarbleUiPolicy27 RootHide environment, jbroot resolution, and injection patch wiring')
    return 0


if __name__ == '__main__':
    sys.exit(main())
