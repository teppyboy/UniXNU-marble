#!/usr/bin/env python3
"""Build unixnu-nacd and unixnu-sapd (pure arm64 non-PAC, 16 KiB pages) from pinned AppleAuthStore.

Single-job only: every compile/link runs through the machine-wide compile-slot wrapper.
Apple CDN slices are fetched at runtime by the daemons, never at build time.
"""
import argparse
import hashlib
import inspect
import json
import os
import plistlib
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import zlib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PIN = {
    'apple_auth_store': '5dcd67fc9cec7cc8d71fd520f40c898de4a4c53d',
    'apple_auth_store_url': 'https://github.com/UniXNU/AppleAuthStore.git',
    'unicorn': '2.1.1',
    'unicorn_url': 'https://github.com/unicorn-engine/unicorn.git',
    'iosstore': '9883225cbacb7af257477d009eaa2ef1dda2abba',
    'iosstore_url': 'https://github.com/WindySha/iOSStore.git',
}
DEFAULT_SOURCE = (ROOT / 'outputs/UniXNU_marble/build/first-boot/orch-appleauth-research'
                  / 'slice1/scratch/AppleAuthStore')
DEFAULT_SLOT = ROOT / 'outputs/UniXNU_marble/build/swarm-boot/compile-slot'

# Pinned macOS restore slices fetched by nacd from Apple's CDN (iOSStore assets).
NACD_MACOS_VERSION = '27.0.1'
NACD_MACOS_BUILD = '26A434'
SAPD_REQUIRED_ENTITLEMENTS = {
    'com.apple.private.security.no-container': True,
    'com.apple.private.security.no-sandbox': True,
    'platform-application': True,
    'com.apple.security.cs.allow-jit': True,
    'com.apple.security.cs.allow-unsigned-executable-memory': True,
    'dynamic-codesigning': True,
}


def system_identity(root: Path = ROOT) -> tuple[str, str]:
    path = Path(root) / 'profiles/system.json'
    try:
        doc = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError) as exc:
        raise SystemExit(f'Cannot read system identity from {path}: {exc}') from exc
    version = doc.get('version')
    build = doc.get('build')
    for label, value in (('version', version), ('build', build)):
        if not isinstance(value, str) or not value or any(c in value for c in ' \t\r\n"\\'):
            raise SystemExit(f'Invalid system {label} in {path}: {value!r}')
    return version, build


def identity_defines(version: str, build: str, macos_version: str | None = None,
                     macos_build: str | None = None) -> list[str]:
    flags = [f'-DUNIXNU_IOS_VERSION="{version}"', f'-DUNIXNU_IOS_BUILD="{build}"']
    if macos_version is not None:
        flags.append(f'-DUNIXNU_NAC_MACOS_VERSION="{macos_version}"')
    if macos_build is not None:
        flags.append(f'-DUNIXNU_NAC_MACOS_BUILD="{macos_build}"')
    return flags


def manifest_features(components: dict) -> dict:
    return {
        'sapd': {
            'built': 'unixnu-sapd' in components,
            'engines_staged': False,
            'engines_reason': 'libCoreFP.so/libstoreapi.so/AOSKit slice are not staged; '
                              'sapd runs as a stub and /sign returns 503',
        },
    }

NACD_TARGET = 'arm64-apple-ios27.0'
SAPD_TARGET = 'arm64-apple-ios17.0'
UNICORN_ARCHES = 'aarch64;x86'
IOSSTORE_SOURCES = [
    'assets/apfs.cpp', 'assets/decmpfs.cpp', 'assets/dyld_cache.cpp', 'assets/dyld_export.cpp',
    'assets/lzbitmap.cpp', 'assets/lzfse.cpp', 'assets/sap_aea.cpp', 'assets/sap_archive.cpp',
    'assets/sap_remote.cpp', 'assets/sap_system_os.cpp',
    'core/bytes.cpp', 'core/compress.cpp', 'core/crypto.cpp', 'core/crypto_aes.cpp',
    'core/crypto_p256.cpp', 'core/crypto_rsa.cpp', 'core/der.cpp', 'core/error.cpp', 'core/fmt.cpp',
    'core/fs.cpp', 'core/http.cpp', 'core/io.cpp', 'core/json.cpp', 'core/log.cpp',
    'core/operation.cpp', 'core/strings.cpp', 'core/timeutil.cpp', 'core/url.cpp', 'core/zip.cpp',
    'emu/unicorn_engine.cpp',
    'sap/arm64_compat.cpp', 'sap/machfixups.cpp', 'sap/machimage.cpp', 'sap/sap_images.cpp',
    'sap/sap_machine.cpp', 'sap/sap_prelinked.cpp', 'sap/sap_shims.cpp', 'sap/sap_util.cpp',
]

IOS_CLANG_WRAPPER = """#!/bin/sh
set -e
out=""
skip_next=0
for arg in "$@"; do
    if [ "$skip_next" = "1" ]; then
        skip_next=0
        continue
    fi
    case "$arg" in
        -m64|-mcx16)
            continue
            ;;
        -arch)
            skip_next=1
            continue
            ;;
    esac
    escaped=$(printf "%s" "$arg" | sed "s/'/'\\\\''/g")
    out="$out '$escaped'"
done
eval "exec xcrun clang -target arm64-apple-ios17.0 -isysroot \\"$IOS_SDK\\" $out"
"""


def slot_path() -> Path:
    return Path(os.environ.get('UNIXNU_COMPILE_SLOT') or DEFAULT_SLOT)


def inside_slot() -> bool:
    if os.environ.get('UNIXNU_COMPILE_SLOT_ACTIVE'):
        return True
    try:
        lines = subprocess.check_output(['ps', '-axo', 'pid=,ppid=,command='], text=True).splitlines()
    except (OSError, subprocess.CalledProcessError):
        return False
    parents = {}
    commands = {}
    for line in lines:
        parts = line.strip().split(None, 2)
        if len(parts) != 3:
            continue
        pid, ppid, command = int(parts[0]), int(parts[1]), parts[2]
        parents[pid] = ppid
        commands[pid] = command
    pid = os.getpid()
    seen = 0
    while pid in parents and seen < 64:
        if 'compile-slot' in commands.get(pid, ''):
            return True
        pid = parents[pid]
        seen += 1
    return False


def run(cmd, **kwargs):
    cmd = [str(c) for c in cmd]
    if not inside_slot():
        slot = slot_path()
        if not slot.is_file():
            raise SystemExit(f'compile-slot wrapper not found: {slot}')
        cmd = [str(slot), *cmd]
    subprocess.run(cmd, check=True, **kwargs)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def zlib_size(path: Path) -> int:
    c = zlib.compressobj(9)
    total = 0
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            total += len(c.compress(chunk))
    return total + len(c.flush())


def ensure_source(source: Path, cache_dir: Path) -> Path:
    if source.is_dir() and (source / '.git').exists():
        head = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
        if head != PIN['apple_auth_store']:
            raise SystemExit(f'AppleAuthStore source {source} at {head}, expected {PIN["apple_auth_store"]}')
        return source
    dest = cache_dir / 'AppleAuthStore-src'
    if not (dest / '.git').exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        run(['git', 'init', '-q', str(dest)])
        run(['git', '-C', str(dest), 'remote', 'add', 'origin', PIN['apple_auth_store_url']])
    try:
        run(['git', '-C', str(dest), 'fetch', '--depth', '1', 'origin', PIN['apple_auth_store']],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError:
        run(['git', '-C', str(dest), 'fetch', 'origin'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run(['git', '-C', str(dest), 'checkout', '--force', PIN['apple_auth_store']],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    head = subprocess.check_output(['git', '-C', str(dest), 'rev-parse', 'HEAD'], text=True).strip()
    if head != PIN['apple_auth_store']:
        raise SystemExit(f'AppleAuthStore checkout {head} != {PIN["apple_auth_store"]}')
    return dest


def replace_once(path: Path, old: str, new: str, label: str) -> None:
    text = path.read_text(encoding='utf-8')
    count = text.count(old)
    if count != 1:
        raise SystemExit(f'Unicorn patch anchor mismatch ({label}) in {path}: found {count}, expected 1')
    path.write_text(text.replace(old, new, 1), encoding='utf-8')


def _replace_anchor(text: str, old: str, new: str, label: str, expected: int = 1) -> str:
    count = text.count(old)
    if count != expected:
        raise SystemExit(f'AppleAuthStore patch anchor mismatch ({label}): found {count}, expected {expected}')
    return text.replace(old, new, expected)


def patch_nacd_source(src: Path, dest: Path) -> Path:
    """Patch unixnu-nacd: safe --port parsing (B16) and configured identities (B15)."""
    text = src.read_text(encoding='utf-8')
    text = _replace_anchor(
        text,
        """      if (strcmp(argv[i], "--port") == 0 && i + 1 < argc) {
        port = static_cast<uint16_t>(atoi(argv[++i]));
      } else if (strcmp(argv[i], "--state-dir") == 0 && i + 1 < argc) {""",
        """      if (strcmp(argv[i], "--port") == 0 && i + 1 < argc) {
        const char* port_arg = argv[++i];
        char* port_end = nullptr;
        errno = 0;
        unsigned long parsed = strtoul(port_arg, &port_end, 10);
        if (errno != 0 || port_end == port_arg || *port_end != '\\0' ||
            parsed == 0 || parsed > 65535) {
          fprintf(stderr, "unixnu-nacd: invalid --port '%s' (expected 1..65535)\\n", port_arg);
          return 2;
        }
        port = static_cast<uint16_t>(parsed);
      } else if (strcmp(argv[i], "--state-dir") == 0 && i + 1 < argc) {""",
        'nacd port parsing',
    )
    text = _replace_anchor(
        text,
        '  std::string os_version = "24A446";',
        '  std::string os_version = UNIXNU_IOS_BUILD;',
        'nacd host identity build',
        expected=2,
    )
    text = _replace_anchor(
        text,
        '      else if (name == "kern.osproductversion") answer = "27.0.1";',
        '      else if (name == "kern.osproductversion") answer = UNIXNU_IOS_VERSION;',
        'nacd emulated product version',
    )
    text = _replace_anchor(
        text,
        '        @"BuildVersion" : @"26A434",',
        '        @"BuildVersion" : @UNIXNU_NAC_MACOS_BUILD,',
        'nacd activation build',
    )
    text = _replace_anchor(
        text,
        '        @"ProductVersion" : @"27.0.1",',
        '        @"ProductVersion" : @UNIXNU_NAC_MACOS_VERSION,',
        'nacd activation version',
    )
    text = _replace_anchor(
        text,
        '  std::string image_cache_path() const { return state_dir_ + "/AppleAccount_26A434"; }\n'
        '  std::string apsd_cache_path() const { return state_dir_ + "/apsd_26A434"; }',
        '  std::string image_cache_path() const { return state_dir_ + "/AppleAccount_" UNIXNU_NAC_MACOS_BUILD; }\n'
        '  std::string apsd_cache_path() const { return state_dir_ + "/apsd_" UNIXNU_NAC_MACOS_BUILD; }',
        'nacd cache paths',
    )
    text = _replace_anchor(
        text,
        '      @"signer": @"unixnu-nacd (Unicorn ARM64 W^X + macOS 26A434 NAC & Zero-VM APNs)",',
        '      @"signer": @"unixnu-nacd (Unicorn ARM64 W^X + macOS NAC & Zero-VM APNs)",',
        'nacd signer label',
    )
    text = _replace_anchor(
        text,
        '    logf("APNS   extracting macOS 27.0.1 (26A434) apsd via HTTP Range...");',
        '    logf("APNS   extracting macOS " UNIXNU_NAC_MACOS_VERSION " (" UNIXNU_NAC_MACOS_BUILD ") apsd via HTTP Range...");',
        'nacd apsd fetch log',
    )
    text = _replace_anchor(
        text,
        '        logf("APNS   cached verified apsd_26A434 (%zu B sha256=%.16s dl=%.2fMB reqs=%llu in %lldms)",',
        '        logf("APNS   cached verified apsd_" UNIXNU_NAC_MACOS_BUILD " (%zu B sha256=%.16s dl=%.2fMB reqs=%llu in %lldms)",',
        'nacd apsd cache log',
    )
    text = _replace_anchor(
        text,
        '        logf("WARN   verified apsd_26A434 (%zu B) but cache write failed (errno=%d)",',
        '        logf("WARN   verified apsd_" UNIXNU_NAC_MACOS_BUILD " (%zu B) but cache write failed (errno=%d)",',
        'nacd apsd cache warn',
    )
    text = _replace_anchor(
        text,
        '    logf("FETCH  extracting macOS 27.0.1 (26A434) AppleAccount via HTTP Range...");',
        '    logf("FETCH  extracting macOS " UNIXNU_NAC_MACOS_VERSION " (" UNIXNU_NAC_MACOS_BUILD ") AppleAccount via HTTP Range...");',
        'nacd appleaccount fetch log',
    )
    text = _replace_anchor(
        text,
        '        logf("FETCH  cached verified AppleAccount_26A434 (%zu B sha256=%.16s dl=%.2fMB reqs=%llu in %lldms)",',
        '        logf("FETCH  cached verified AppleAccount_" UNIXNU_NAC_MACOS_BUILD " (%zu B sha256=%.16s dl=%.2fMB reqs=%llu in %lldms)",',
        'nacd appleaccount cache log',
    )
    text = _replace_anchor(
        text,
        '        logf("WARN   verified AppleAccount_26A434 (%zu B) but failed to cache (errno=%d)",',
        '        logf("WARN   verified AppleAccount_" UNIXNU_NAC_MACOS_BUILD " (%zu B) but failed to cache (errno=%d)",',
        'nacd appleaccount cache warn',
    )
    text = _replace_anchor(
        text,
        '      if (err_out) *err_out = "AppleAccount_26A434 unavailable";',
        '      if (err_out) *err_out = "AppleAccount_" UNIXNU_NAC_MACOS_BUILD " unavailable";',
        'nacd appleaccount error',
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding='utf-8')
    return dest


def patch_sapd_entitlements(src: Path, dest: Path) -> Path:
    """Ensure sapd requests no-sandbox and platform-application (B3)."""
    data = plistlib.loads(src.read_bytes())
    if not isinstance(data, dict):
        raise SystemExit(f'Unexpected sapd entitlements root in {src}')
    data.update(SAPD_REQUIRED_ENTITLEMENTS)
    missing = [key for key, value in SAPD_REQUIRED_ENTITLEMENTS.items() if data.get(key) is not value]
    if missing:
        raise SystemExit(f'sapd entitlements missing required keys: {missing}')
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_XML))
    return dest


def patch_sapd_source(src: Path, dest: Path) -> Path:
    """Patch unixnu-sapd: configured identity (B15) and optional-engine reporting (B14)."""
    text = src.read_text(encoding='utf-8')
    text = _replace_anchor(
        text,
        '#include "../anisetted/anisetted_http.h"',
        '#include "anisetted_http.h"',
        'sapd include path',
    )
    text = _replace_anchor(
        text,
        'static NSString *const kSapUserAgent = @"AppStore/3.0 iOS/27.0.1 model/iPhone18,3 hwp/t8150 build/24A446 (6; dt:370) AMS/1";',
        'static NSString *const kSapUserAgent = @"AppStore/3.0 iOS/" UNIXNU_IOS_VERSION " model/iPhone18,3 hwp/t8150 build/" UNIXNU_IOS_BUILD " (6; dt:370) AMS/1";',
        'sapd user agent',
    )
    text = _replace_anchor(
        text,
        '    std::string serial = "FUXI24A4460001";',
        '    std::string serial = "FUXI" UNIXNU_IOS_BUILD "0001";',
        'sapd serial',
    )
    text = _replace_anchor(
        text,
        """    char buf[512];
    snprintf(buf, sizeof(buf),
             "{\\"ok\\":true,\\"sap_available\\":%s,\\"engine_loaded\\":%s,\\"sap_ready\\":%s,"
             "\\"signed\\":%llu,\\"handshakes\\":%llu,"
             "\\"nac_available\\":%s,\\"nac_engine_loaded\\":%s,\\"nac_ready\\":%s,"
             "\\"nac_signed\\":%llu,\\"nac_handshakes\\":%llu}",
             sap_avail ? "true" : "false",
             sap_loaded ? "true" : "false",
             sap_ready ? "true" : "false",
             (unsigned long long)sap_signed,
             (unsigned long long)sap_hs,
             nac_avail ? "true" : "false",
             nac_loaded ? "true" : "false",
             nac_ready ? "true" : "false",
             (unsigned long long)nac_signed,
             (unsigned long long)nac_hs);""",
        """    bool stub = !(sap_avail && nac_avail);
    char buf[640];
    snprintf(buf, sizeof(buf),
             "{\\"ok\\":true,\\"sap_available\\":%s,\\"engine_loaded\\":%s,\\"sap_ready\\":%s,"
             "\\"signed\\":%llu,\\"handshakes\\":%llu,"
             "\\"nac_available\\":%s,\\"nac_engine_loaded\\":%s,\\"nac_ready\\":%s,"
             "\\"nac_signed\\":%llu,\\"nac_handshakes\\":%llu,"
             "\\"stub\\":%s,\\"reason\\":\\"%s\\"}",
             sap_avail ? "true" : "false",
             sap_loaded ? "true" : "false",
             sap_ready ? "true" : "false",
             (unsigned long long)sap_signed,
             (unsigned long long)sap_hs,
             nac_avail ? "true" : "false",
             nac_loaded ? "true" : "false",
             nac_ready ? "true" : "false",
             (unsigned long long)nac_signed,
             (unsigned long long)nac_hs,
             stub ? "true" : "false",
             stub ? "optional_engines_not_staged" : "");""",
        'sapd unified health stub reporting',
    )
    text = _replace_anchor(
        text,
        """            bool nac_ok = g_nac.aoskit_available();
            bool mescal_ok = g_sap.libs_available();
            char buf[192];
            int n = snprintf(buf, sizeof(buf),
                             "{\\"status\\":\\"%s\\",\\"engine\\":\\"fuxi-sapd-nac\\",\\"aoskit\\":%s,\\"mescal\\":%s}",
                             nac_ok ? "ok" : "unavailable",
                             nac_ok ? "true" : "false",
                             mescal_ok ? "true" : "false");""",
        """            bool nac_ok = g_nac.aoskit_available();
            bool mescal_ok = g_sap.libs_available();
            bool stub = !(nac_ok && mescal_ok);
            char buf[256];
            int n = snprintf(buf, sizeof(buf),
                             "{\\"status\\":\\"%s\\",\\"engine\\":\\"fuxi-sapd-nac\\",\\"aoskit\\":%s,\\"mescal\\":%s,"
                             "\\"stub\\":%s,\\"reason\\":\\"%s\\"}",
                             nac_ok ? "ok" : "unavailable",
                             nac_ok ? "true" : "false",
                             mescal_ok ? "true" : "false",
                             stub ? "true" : "false",
                             stub ? "optional_engines_not_staged" : "");""",
        'sapd healthz stub reporting',
    )
    text = _replace_anchor(
        text,
        """    os_log_error(g_log, "unixnu-sapd: listening on 127.0.0.1:%u lib_dir=%{public}s fallback=%{public}s nac=%d sap=%d",
                 (unsigned)port, g_sap.eng.lib_dir.c_str(), g_sap.eng.fallback_lib_dir.c_str(),
                 g_nac.aoskit_available() ? 1 : 0, g_sap.libs_available() ? 1 : 0);""",
        """    os_log_error(g_log, "unixnu-sapd: listening on 127.0.0.1:%u lib_dir=%{public}s fallback=%{public}s nac=%d sap=%d",
                 (unsigned)port, g_sap.eng.lib_dir.c_str(), g_sap.eng.fallback_lib_dir.c_str(),
                 g_nac.aoskit_available() ? 1 : 0, g_sap.libs_available() ? 1 : 0);
    if (!g_sap.libs_available() || !g_nac.aoskit_available()) {
        os_log_error(g_log, "unixnu-sapd: optional engines not staged (libCoreFP.so/libstoreapi.so/AOSKit); running as stub (/sign and /absinthe-sign return 503)");
    }""",
        'sapd optional engine startup log',
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding='utf-8')
    return dest


def patch_unicorn_ios_wx(src_dir: Path) -> None:
    """Fail-closed iOS arm64 strict W^X patches (from pinned AppleAuthStore sapd/scripts/build-sapd.py)."""
    replace_once(
        src_dir / 'qemu/include/qemu/osdep.h',
        '#if defined(__APPLE__) && defined(HAVE_PTHREAD_JIT_PROTECT) && (defined(__arm__) || defined(__aarch64__))\n'
        '#define USE_MAP_JIT\n'
        '#endif',
        '#if 0 /* fuxi iOS arm64 strict W^X: no MAP_JIT or Apple SPRR */\n'
        '#define USE_MAP_JIT\n'
        '#endif',
        'osdep.h USE_MAP_JIT',
    )
    translate_all = src_dir / 'qemu/accel/tcg/translate-all.c'
    replace_once(
        translate_all,
        '#define DEFAULT_CODE_GEN_BUFFER_SIZE_1 (1 * GiB)',
        '#define DEFAULT_CODE_GEN_BUFFER_SIZE_1 (32 * MiB)',
        'translate-all.c DEFAULT_CODE_GEN_BUFFER_SIZE_1',
    )
    replace_once(
        translate_all,
        '    int prot = PROT_WRITE | PROT_READ | PROT_EXEC;\n'
        '    int flags = MAP_PRIVATE | MAP_ANONYMOUS;',
        '    int prot = PROT_WRITE | PROT_READ;\n'
        '    int flags = MAP_PRIVATE | MAP_ANONYMOUS;',
        'translate-all.c alloc_code_gen_buffer prot',
    )
    replace_once(
        translate_all,
        '#ifdef HAVE_PTHREAD_JIT_PROTECT\n'
        '    tb_exec_unlock(cpu->uc);\n'
        '#endif',
        '    tb_exec_unlock(cpu->uc);',
        'translate-all.c tb_gen_code unlock',
    )
    replace_once(
        translate_all,
        '#if defined(__APPLE__) && defined(HAVE_PTHREAD_JIT_PROTECT) && defined(HAVE_SPRR) && (defined(__arm__) || defined(__aarch64__))\n'
        'static bool tb_exec_is_locked(struct uc_struct *uc)\n'
        '{\n'
        '    return uc->current_executable;\n'
        '}\n'
        '\n'
        'static void tb_exec_change(struct uc_struct *uc, bool executable)\n'
        '{\n'
        '    assert(uc->current_executable == thread_executable());\n'
        '    if (uc->current_executable != executable) {\n'
        '        jit_write_protect(executable);\n'
        '        uc->current_executable = executable;\n'
        '        assert(\n'
        '            executable == thread_executable()\n'
        '        );\n'
        '    }\n'
        '}\n'
        '#else /* not needed on non-Darwin platforms */',
        '#if defined(__APPLE__) && (defined(__arm__) || defined(__aarch64__))\n'
        'static bool tb_exec_is_locked(struct uc_struct *uc)\n'
        '{\n'
        '    return uc->current_executable;\n'
        '}\n'
        '\n'
        'static void tb_exec_change(struct uc_struct *uc, bool executable)\n'
        '{\n'
        '    if (!uc || !uc->tcg_ctx || !uc->tcg_ctx->initial_buffer || !uc->tcg_ctx->initial_buffer_size) {\n'
        '        return;\n'
        '    }\n'
        '    if (uc->current_executable != executable) {\n'
        '        int prot = executable ? (PROT_READ | PROT_EXEC) : (PROT_READ | PROT_WRITE);\n'
        '        if (mprotect(uc->tcg_ctx->initial_buffer, uc->tcg_ctx->initial_buffer_size, prot) == 0) {\n'
        '            uc->current_executable = executable;\n'
        '        }\n'
        '    }\n'
        '}\n'
        '#else /* not needed on non-Darwin platforms */',
        'translate-all.c tb_exec_change',
    )
    replace_once(
        src_dir / 'qemu/accel/tcg/cpu-exec.c',
        '    /* See if we can patch the calling TB. */\n'
        '    if (last_tb) {\n'
        '        tb_add_jump(last_tb, tb_exit, tb);\n'
        '    }',
        '    /* See if we can patch the calling TB. */\n'
        '    if (last_tb) {\n'
        '        tb_exec_unlock(cpu->uc);\n'
        '        tb_add_jump(last_tb, tb_exit, tb);\n'
        '    }',
        'cpu-exec.c tb_find tb_add_jump unlock',
    )


def ensure_unicorn_archive(cache_dir: Path, sdk: str) -> tuple[Path, Path]:
    lib_path = cache_dir / 'libunicorn_all.a'
    inc_dir = cache_dir / 'include'
    arch_marker = cache_dir / 'unicorn-arch.txt'
    commit_marker = cache_dir / 'unicorn-commit.txt'
    patch_hash = hashlib.sha256(inspect.getsource(patch_unicorn_ios_wx).encode()).hexdigest()
    patch_marker = cache_dir / 'unicorn-patch.sha256'
    if (lib_path.is_file() and (inc_dir / 'unicorn/unicorn.h').is_file()
            and (inc_dir / 'unicorn/x86.h').is_file() and arch_marker.is_file()
            and arch_marker.read_text(encoding='utf-8').strip() == UNICORN_ARCHES
            and commit_marker.is_file() and commit_marker.read_text(encoding='utf-8').strip()
            and patch_marker.is_file() and patch_marker.read_text(encoding='utf-8').strip() == patch_hash):
        print(f'Using cached Unicorn archive: {lib_path}')
        return lib_path, inc_dir

    cache_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='unixnu-unicorn-', dir=cache_dir) as td:
        work = Path(td)
        src_dir = work / 'unicorn-src'
        build_dir = work / 'build'
        wrapper = work / 'ios-arm64-clang'
        wrapper.write_text(IOS_CLANG_WRAPPER, encoding='utf-8')
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

        run(['git', 'clone', '--depth', '1', '--branch', PIN['unicorn'], PIN['unicorn_url'], str(src_dir)])
        unicorn_sha = subprocess.check_output(['git', '-C', str(src_dir), 'rev-parse', 'HEAD'], text=True).strip()
        patch_unicorn_ios_wx(src_dir)

        env = dict(os.environ, IOS_SDK=sdk)
        gen = ['-G', 'Ninja'] if shutil.which('ninja') else []
        run([
            'cmake', '-S', str(src_dir), '-B', str(build_dir), *gen,
            '-DCMAKE_BUILD_TYPE=Release',
            '-DCMAKE_SYSTEM_NAME=Darwin',
            f'-DCMAKE_C_COMPILER={wrapper}',
            '-DBUILD_SHARED_LIBS=OFF',
            '-DUNICORN_BUILD_TESTS=OFF',
            '-DUNICORN_INSTALL=OFF',
            f'-DUNICORN_ARCH={UNICORN_ARCHES}',
        ], env=env)
        cfg_h = build_dir / 'config-host.h'
        cfg_text = cfg_h.read_text(encoding='utf-8')
        if 'HOST_AARCH64' not in cfg_text:
            cfg_h.write_text(cfg_text + '\n#define HOST_AARCH64 1\n', encoding='utf-8')
        run(['cmake', '--build', str(build_dir), '--parallel', '1'], env=env)

        archives = [
            build_dir / 'libunicorn-static.a',
            build_dir / 'libunicorn-common.a',
            build_dir / 'libaarch64-softmmu.a',
            build_dir / 'libx86_64-softmmu.a',
        ]
        for a in archives:
            if not a.is_file():
                raise SystemExit(f'Missing expected Unicorn static archive: {a}')
        tmp_lib = work / 'libunicorn_all.a'
        run(['libtool', '-static', '-o', str(tmp_lib), *[str(a) for a in archives]])
        lipo = subprocess.check_output(['lipo', '-info', str(tmp_lib)], text=True).strip()
        print(f'Built Unicorn archive: {lipo}')
        check_arm64_only(tmp_lib, 'Unicorn archive')
        if inc_dir.exists():
            shutil.rmtree(inc_dir)
        shutil.copytree(src_dir / 'include', inc_dir)
        shutil.move(str(tmp_lib), str(lib_path))
        arch_marker.write_text(UNICORN_ARCHES + '\n', encoding='utf-8')
        (cache_dir / 'unicorn-commit.txt').write_text(unicorn_sha + '\n', encoding='utf-8')
        patch_marker.write_text(patch_hash + '\n', encoding='utf-8')
    return lib_path, inc_dir


def ensure_iosstore(cache_dir: Path) -> Path:
    repo = cache_dir / 'iOSStore-src'
    stamp = cache_dir / 'iOSStore.sha'
    cpp = repo / 'app/src/main/cpp'
    if repo.is_dir() and cpp.is_dir() and stamp.is_file() and stamp.read_text().strip() == PIN['iosstore']:
        return cpp
    if repo.exists():
        shutil.rmtree(repo)
    cache_dir.mkdir(parents=True, exist_ok=True)
    run(['git', 'init', '-q', str(repo)])
    run(['git', '-C', str(repo), 'remote', 'add', 'origin', PIN['iosstore_url']])
    try:
        run(['git', '-C', str(repo), 'fetch', '--depth', '1', 'origin', PIN['iosstore']],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.CalledProcessError:
        run(['git', '-C', str(repo), 'fetch', 'origin'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    run(['git', '-C', str(repo), 'checkout', '--force', PIN['iosstore']],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    head = subprocess.check_output(['git', '-C', str(repo), 'rev-parse', 'HEAD'], text=True).strip()
    if head != PIN['iosstore']:
        raise SystemExit(f'iOSStore commit mismatch: got {head}, expected {PIN["iosstore"]}')
    stamp.write_text(PIN['iosstore'] + '\n', encoding='utf-8')
    return cpp


def ensure_ipa_nac_lib(cache_dir: Path, sdk: str, unicorn_inc: Path) -> Path:
    lib_path = cache_dir / 'libipa_nac_ios.a'
    stamp = cache_dir / 'libipa_nac_ios.stamp'
    want = hashlib.sha256(
        (PIN['iosstore'] + '\n' + NACD_TARGET + '\n' + '\n'.join(IOSSTORE_SOURCES)).encode('utf-8')
    ).hexdigest() + '\n'
    if lib_path.is_file() and stamp.is_file() and stamp.read_text(encoding='utf-8') == want:
        return lib_path
    cpp = ensure_iosstore(cache_dir)
    with tempfile.TemporaryDirectory(prefix='unixnu-iosstore-', dir=cache_dir) as td:
        obj_dir = Path(td)
        objs = []
        for rel in IOSSTORE_SOURCES:
            src = cpp / rel
            if not src.is_file():
                raise SystemExit(f'Missing iOSStore source: {src}')
            obj = obj_dir / (rel.replace('/', '_') + '.o')
            run([
                'xcrun', 'clang++',
                '-target', NACD_TARGET,
                '-isysroot', sdk,
                '-std=c++20', '-O2', '-g0',
                f'-I{cpp}',
                '-isystem', str(unicorn_inc),
                '-c', str(src),
                '-o', str(obj),
            ])
            objs.append(obj)
        tmp_lib = obj_dir / 'libipa_nac_ios.a'
        run(['xcrun', 'libtool', '-static', '-o', str(tmp_lib), *[str(o) for o in objs]])
        check_arm64_only(tmp_lib, 'iOSStore archive')
        shutil.move(str(tmp_lib), str(lib_path))
        stamp.write_text(want, encoding='utf-8')
    return lib_path


def check_arm64_only(path: Path, label: str) -> str:
    lipo = subprocess.check_output(['xcrun', 'lipo', '-info', str(path)], text=True).strip()
    if 'arm64e' in lipo or 'arm64' not in lipo:
        raise SystemExit(f'Expected pure arm64 (non-PAC) {label}, got: {lipo}')
    return lipo


def code_directory_page_size(path: Path) -> int:
    data = path.read_bytes()
    sig_off = data.find(struct.pack('>I', 0xfade0cc0))
    if sig_off < 0:
        raise SystemExit(f'No embedded signature in {path}')
    _magic, _length, count = struct.unpack_from('>III', data, sig_off)
    for i in range(count):
        slot_type, slot_off = struct.unpack_from('>II', data, sig_off + 12 + i * 8)
        if slot_type == 0:
            off = sig_off + slot_off
            magic, _len, _ver, _flags, _hash_off, _ident_off, _nspec, _ncode, _limit, _hsize, _htype, _platform, page_log2 = \
                struct.unpack_from('>9IBBBB', data, off)
            if magic != 0xfade0c02:
                raise SystemExit(f'Bad CodeDirectory magic in {path}')
            return 1 << page_log2
    raise SystemExit(f'No CodeDirectory in {path}')


def sign(path: Path, identifier: str, entitlements: Path, pagesize: int = 16384) -> str:
    run([
        'codesign', '--force', '--sign', '-', '--pagesize', str(pagesize),
        '--digest-algorithm', 'sha256',
        '--identifier', identifier, '--entitlements', str(entitlements), str(path),
    ])
    run(['codesign', '--verify', '--strict', str(path)])
    detail = subprocess.run(['codesign', '--display', '--verbose=4', str(path)],
                            check=True, capture_output=True, text=True).stderr
    match = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.MULTILINE)
    if not match:
        raise SystemExit(f'signed binary has no CDHash: {path}')
    actual = code_directory_page_size(path)
    if actual != pagesize:
        raise SystemExit(f'{path}: CodeDirectory page size {actual}, expected {pagesize}')
    m = re.search(r'Page size=(\d+)', detail)
    if m and int(m.group(1)) != pagesize:
        raise SystemExit(f'{path}: codesign reports page size {m.group(1)}')
    return match.group(1)


def build_nacd(src_root: Path, cache_dir: Path, sdk: str, unicorn_lib: Path,
               unicorn_inc: Path, out: Path) -> dict:
    nacd_dir = src_root / 'nacd'
    ipa_lib = ensure_ipa_nac_lib(cache_dir, sdk, unicorn_inc)
    version, build = system_identity()
    nacd_src = patch_nacd_source(nacd_dir / 'redwood_nacd.mm', cache_dir / 'patched' / 'redwood_nacd.mm')
    run([
        'xcrun', 'clang++',
        '-target', NACD_TARGET,
        '-isysroot', sdk,
        '-std=c++20', '-O2', '-g0', '-fobjc-arc',
        '-Wall', '-Wextra', '-Werror', '-Wno-deprecated-declarations',
        *identity_defines(version, build, NACD_MACOS_VERSION, NACD_MACOS_BUILD),
        f'-I{nacd_dir}',
        '-I', str(ensure_iosstore(cache_dir)),
        '-isystem', str(unicorn_inc),
        str(nacd_src),
        str(ipa_lib),
        str(unicorn_lib),
        '-framework', 'Foundation',
        '-framework', 'IOKit',
        '-framework', 'Security',
        '-lz', '-lpthread',
        '-o', str(out),
    ])
    out.chmod(0o755)
    lipo = check_arm64_only(out, 'unixnu-nacd')
    linked = subprocess.check_output(['xcrun', 'otool', '-L', str(out)], text=True)
    if 'PrivateFrameworks' in linked:
        raise SystemExit(f'unixnu-nacd unexpectedly links PrivateFrameworks:\n{linked}')
    data = out.read_bytes()
    for needle in (b'nac-sign', b'apns_identity.p12', b'deviceActivation?device=MacOS',
                   b'--mint-apns', b'--apns-status', b'qualify/session'):
        if needle not in data:
            raise SystemExit(f'unixnu-nacd missing expected marker: {needle!r}')
    cdhash = sign(out, 'org.unixnu.nacd', nacd_dir / 'entitlements.plist')
    return {'lipo': lipo, 'cdhash': cdhash}


def build_sapd(src_root: Path, sdk: str, unicorn_lib: Path, unicorn_inc: Path, out: Path) -> dict:
    sapd_dir = src_root / 'sapd'
    version, build = system_identity()
    with tempfile.TemporaryDirectory(prefix='unixnu-sapd-obj-') as obj_td:
        obj_dir = Path(obj_td)
        nac_obj = obj_dir / 'absinthe_nac.o'
        sapd_src = patch_sapd_source(sapd_dir / 'unixnu_sapd.mm', obj_dir / 'unixnu_sapd.mm')
        entitlements = patch_sapd_entitlements(
            sapd_dir / 'entitlements.plist', obj_dir / 'entitlements.plist'
        )
        run([
            'xcrun', 'clang',
            '-target', SAPD_TARGET,
            '-isysroot', sdk,
            '-std=c11', '-O2', '-g0',
            '-Wall', '-Wextra', '-Werror',
            '-DFUXI_NAC_USE_UNICORN_HEADERS=1',
            '-isystem', str(unicorn_inc),
            f'-I{sapd_dir}', f'-I{src_root / "anisetted"}',
            '-c', str(sapd_dir / 'absinthe_nac.c'),
            '-o', str(nac_obj),
        ])
        run([
            'xcrun', 'clang++',
            '-target', SAPD_TARGET,
            '-isysroot', sdk,
            '-std=c++17', '-O2', '-g0', '-fobjc-arc',
            '-Wall', '-Wextra',
            '-DFUXI_NAC_USE_UNICORN_HEADERS=1',
            *identity_defines(version, build),
            '-isystem', str(unicorn_inc),
            f'-I{sapd_dir}', f'-I{src_root / "anisetted"}',
            str(sapd_src),
            str(nac_obj),
            str(unicorn_lib),
            '-framework', 'Foundation',
            '-lpthread', '-lz',
            '-o', str(out),
        ])
        out.chmod(0o755)
        lipo = check_arm64_only(out, 'unixnu-sapd')
        cdhash = sign(out, 'org.unixnu.sapd', entitlements)
    return {'lipo': lipo, 'cdhash': cdhash}


def component(path: Path, cdhash, identifier: str) -> dict:
    return {
        'path': path.name,
        'cdhash': cdhash,
        'sha256': sha256(path),
        'identifier': identifier,
    }


def build(out: Path, source: Path | None = None, cache_dir: Path | None = None) -> dict:
    out = Path(out).resolve()
    out.mkdir(parents=True, exist_ok=True)
    cache_dir = Path(cache_dir).resolve() if cache_dir else (out.parent / 'cache')
    cache_dir.mkdir(parents=True, exist_ok=True)
    source = Path(os.environ.get('APPLE_AUTH_STORE_SOURCE') or source or DEFAULT_SOURCE)
    src_root = ensure_source(source, cache_dir)
    sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()

    unicorn_lib, unicorn_inc = ensure_unicorn_archive(cache_dir, sdk)
    ipa_lib = ensure_ipa_nac_lib(cache_dir, sdk, unicorn_inc)

    components = {}
    blockers = {}
    sizes = {
        'libunicorn_all.a': {'raw': unicorn_lib.stat().st_size, 'zlib': zlib_size(unicorn_lib)},
        'libipa_nac_ios.a': {'raw': ipa_lib.stat().st_size, 'zlib': zlib_size(ipa_lib)},
    }

    nacd_out = out / 'unixnu-nacd'
    info = build_nacd(src_root, cache_dir, sdk, unicorn_lib, unicorn_inc, nacd_out)
    components['unixnu-nacd'] = component(nacd_out, info['cdhash'], 'org.unixnu.nacd')
    sizes['unixnu-nacd'] = {'raw': nacd_out.stat().st_size, 'zlib': zlib_size(nacd_out)}

    sapd_out = out / 'unixnu-sapd'
    try:
        info = build_sapd(src_root, sdk, unicorn_lib, unicorn_inc, sapd_out)
        components['unixnu-sapd'] = component(sapd_out, info['cdhash'], 'org.unixnu.sapd')
        sizes['unixnu-sapd'] = {'raw': sapd_out.stat().st_size, 'zlib': zlib_size(sapd_out)}
    except (subprocess.CalledProcessError, SystemExit) as exc:
        blockers['unixnu-sapd'] = str(exc)
        if sapd_out.exists():
            sapd_out.unlink()

    plists = [('org.unixnu.nacd.plist', 'nacd/org.unixnu.nacd.plist')]
    if 'unixnu-sapd' in components:
        plists.append(('org.unixnu.sapd.plist', 'sapd/org.unixnu.sapd.plist'))
    for label, rel in plists:
        src = src_root / rel
        dest = out / label
        shutil.copyfile(src, dest)
        components[label] = component(dest, None, label.removesuffix('.plist'))

    manifest = {
        'pin': PIN,
        'components': components,
        'sizes': sizes,
        'features': manifest_features(components),
    }
    if blockers:
        manifest['blockers'] = blockers
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path, required=True, help='Output staging directory')
    parser.add_argument('--source', type=Path, default=None, help='AppleAuthStore source checkout')
    parser.add_argument('--cache-dir', type=Path, default=None, help='Download/build cache directory')
    args = parser.parse_args()
    manifest = build(args.out, args.source, args.cache_dir)
    print(json.dumps(manifest, indent=2))
    if 'blockers' in manifest:
        sys.exit(2)


if __name__ == '__main__':
    main()
