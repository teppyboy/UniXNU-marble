#!/usr/bin/env python3
"""Build and stage AppleAuthStore compat dylib + unixnu-anisetted (pinned upstream)."""
import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PIN = '5dcd67fc9cec7cc8d71fd520f40c898de4a4c53d'
UPSTREAM_URL = 'https://github.com/UniXNU/AppleAuthStore.git'
LOCAL_CLONE = Path('outputs/UniXNU_marble/build/first-boot/orch-appleauth-research/slice1/scratch/AppleAuthStore')
ROOT = Path(__file__).resolve().parents[1]
SLOT_DIR = ROOT / 'outputs/UniXNU_marble/build/swarm-boot'
COMPILE_SLOT = SLOT_DIR / 'compile-slot'

APPLE_AUTH_REPO = 'https://github.com/apple-auth/apple-auth.git'
APPLE_AUTH_TAG = 'v0.1.6'
APPLE_AUTH_COMMIT = 'e8d4002c6eb51944d5aa05b0f45d035205939e0b'
MBEDTLS_URL = 'https://github.com/Mbed-TLS/mbedtls/releases/download/mbedtls-3.6.2/mbedtls-3.6.2.tar.bz2'
MBEDTLS_SHA256 = '8b54fb9bcf4d5a7078028e0520acddefb7900b3e66fec7f7175bb5b7d85ccdca'

APPLE_AUTH_CORE_SOURCES = [
    'src/adi/core.cpp',
    'src/adi/key_derivation.cpp',
    'src/adi/file_key/mutation.cpp',
    'src/adi/state.cpp',
    'src/adi/otp.cpp',
    'src/adi/mac.cpp',
    'src/adi/android.cpp',
    'src/adi/ios.cpp',
    'src/adi/parameters.cpp',
    'src/adi/provisioning.cpp',
    'src/adi/provisioning/mixer.cpp',
    'src/adi/provisioning/seed.cpp',
    'src/crypto/crypto.cpp',
    'src/sap/certificate.cpp',
    'src/sap/session.cpp',
    'src/store/core.cpp',
]

STATIC_EXPORT_H = """#ifndef APPLE_AUTH_EXPORT_H
#define APPLE_AUTH_EXPORT_H
#define APPLE_AUTH_EXPORT
#define APPLE_AUTH_NO_EXPORT
#define APPLE_AUTH_DEPRECATED
#define APPLE_AUTH_DEPRECATED_EXPORT
#define APPLE_AUTH_DEPRECATED_NO_EXPORT
#endif
"""


def target_triple():
    profile = ROOT / 'profiles/os/kernel/profile.toml'
    version = '27.2'
    if profile.is_file():
        for line in profile.read_text().splitlines():
            m = re.match(r'\s*version\s*=\s*"([^"]+)"', line)
            if m:
                version = m.group(1)
                break
    return f'arm64e-apple-ios{version}'


def inside_slot():
    """True if an inherited fd is one of compile-slot's lock files."""
    for fd in range(3, 64):
        try:
            path = fcntl.fcntl(fd, 50, b'\0' * 1024).split(b'\0', 1)[0].decode(errors='replace')
        except OSError:
            continue
        if '.compile-slot-' in path:
            return True
    return False


def run(cmd, cwd=None, env=None, slot=True):
    cmd = [str(c) for c in cmd]
    if slot and COMPILE_SLOT.is_file() and not inside_slot():
        cmd = [str(COMPILE_SLOT), *cmd]
    print('+', ' '.join(cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True)


def sha256_of(path: Path):
    h = hashlib.sha256()
    with path.open('rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def codesign_detail(path: Path):
    return subprocess.run(
        ['codesign', '--display', '--verbose=4', str(path)],
        check=True, capture_output=True, text=True,
    ).stderr


def sign(path: Path, identifier: str, entitlements: Path | None = None, pagesize: int = 16384):
    cmd = ['codesign', '--force', '--sign', '-', '--pagesize', str(pagesize),
           '--digest-algorithm', 'sha256', '--identifier', identifier]
    if entitlements is not None:
        cmd += ['--entitlements', str(entitlements)]
    cmd.append(str(path))
    run(cmd, slot=False)
    run(['codesign', '--verify', '--strict', str(path)], slot=False)
    detail = codesign_detail(path)
    if not re.search(rf'^Page size={pagesize}$', detail, re.MULTILINE):
        raise RuntimeError(f'{path}: signature page size is not {pagesize}')
    m = re.search(r'^CDHash=([0-9a-f]{40})$', detail, re.MULTILINE)
    if not m:
        raise RuntimeError(f'{path}: missing CDHash')
    return m.group(1)


def acquire_source(work: Path) -> Path:
    local = ROOT / LOCAL_CLONE
    if (local / '.git').exists():
        head = subprocess.check_output(['git', '-C', str(local), 'rev-parse', 'HEAD'], text=True).strip()
        if head == PIN:
            print(f'Using local clone {local} @ {head}', flush=True)
            return local
        print(f'Local clone at {head} != {PIN}; cloning pinned upstream', flush=True)
    dest = work / 'AppleAuthStore'
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    run(['git', 'clone', '--no-checkout', UPSTREAM_URL, str(dest)], slot=False)
    run(['git', '-C', str(dest), 'checkout', '--detach', PIN], slot=False)
    head = subprocess.check_output(['git', '-C', str(dest), 'rev-parse', 'HEAD'], text=True).strip()
    if head != PIN:
        raise SystemExit(f'AppleAuthStore HEAD {head} != pinned {PIN}')
    return dest


def download(url: str, dest: Path, expected_sha256: str):
    if dest.is_file() and sha256_of(dest) == expected_sha256:
        return
    if not url.startswith(('https://', 'http://')):
        raise SystemExit(f'Refusing non-HTTP URL: {url}')
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={'User-Agent': 'UniXNU-marble/1.0'})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, dest.open('wb') as out:
            shutil.copyfileobj(resp, out)
    except (OSError, urllib.error.URLError):
        dest.unlink(missing_ok=True)
        subprocess.run(['curl', '-fsSL', '--retry', '3', '-o', str(dest), url], check=True)
    actual = sha256_of(dest)
    if actual != expected_sha256:
        raise SystemExit(f'SHA-256 mismatch for {url}: got {actual}, expected {expected_sha256}')


def _replace_anchor(text: str, old: str, new: str, label: str) -> str:
    count = text.count(old)
    if count != 1:
        raise SystemExit(f'AppleAuthStore patch anchor mismatch ({label}): found {count}, expected 1')
    return text.replace(old, new, 1)


def patch_anisetted_source(src: Path, dest: Path) -> Path:
    """Apply AppleAuthStore security patches (B1/B2) before compiling unixnu-anisetted."""
    text = src.read_text(encoding='utf-8')
    text = _replace_anchor(
        text,
        """static void
fuxi_set_socket_flags(int fd)
{
    if (fd < 0) return;
    (void)fcntl(fd, F_SETFD, FD_CLOEXEC);
#ifdef SO_NOSIGPIPE
    int one = 1;
    (void)setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#endif
}""",
        """static void
fuxi_set_socket_flags(int fd)
{
    if (fd < 0) return;
    (void)fcntl(fd, F_SETFD, FD_CLOEXEC);
#ifdef SO_NOSIGPIPE
    int one = 1;
    (void)setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
#endif
}

static char g_import_token[65];
static char g_enroll_token[65];

static bool
fuxi_write_token_file(const char *path, char *out, size_t cap)
{
    uint8_t raw[32];
    static const char hex[] = "0123456789abcdef";
    if (!path || !out || cap < 65u) return false;
    arc4random_buf(raw, sizeof(raw));
    for (size_t i = 0; i < sizeof(raw); ++i) {
        out[i * 2u] = hex[raw[i] >> 4];
        out[i * 2u + 1u] = hex[raw[i] & 0x0fu];
    }
    out[64] = '\\0';
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0600);
    if (fd < 0) return false;
    (void)fchmod(fd, 0600);
    bool ok = write(fd, out, 64) == 64;
    (void)fsync(fd);
    close(fd);
    if (!ok) {
        (void)unlink(path);
        out[0] = '\\0';
    }
    return ok;
}

static bool
fuxi_query_token(const char *path, char *out, size_t cap)
{
    if (!path || !out || cap == 0u) return false;
    out[0] = '\\0';
    const char *q = strchr(path, '?');
    if (!q) return false;
    q++;
    while (*q) {
        const char *amp = strchr(q, '&');
        size_t seg = amp ? (size_t)(amp - q) : strlen(q);
        if (seg > 6u && strncmp(q, "token=", 6u) == 0) {
            size_t n = seg - 6u;
            if (n == 0u || n >= cap) return false;
            memcpy(out, q + 6u, n);
            out[n] = '\\0';
            return true;
        }
        if (!amp) break;
        q = amp + 1;
    }
    return false;
}

static bool
fuxi_token_matches(const char *provided, const char *expected)
{
    if (!provided || !expected || expected[0] == '\\0') return false;
    size_t a = strlen(provided);
    size_t b = strlen(expected);
    if (a != b) return false;
    unsigned char diff = 0u;
    for (size_t i = 0; i < a; ++i) {
        diff |= (unsigned char)(provided[i] ^ expected[i]);
    }
    return diff == 0u;
}""",
        'token auth helpers',
    )
    text = _replace_anchor(
        text,
        """        if (fuxi_ani_path_is_endpoint(path, "/v1/fairplay/import")) {
            if (strcmp(method, "POST") != 0 || req_body.empty()) {""",
        """        if (fuxi_ani_path_is_endpoint(path, "/v1/fairplay/import")) {
            char req_token[65] = "";
            if (!fuxi_query_token(path, req_token, sizeof(req_token)) ||
                !fuxi_token_matches(req_token, g_import_token)) {
                send_http_json(cfd, 403, "Forbidden", "{\\"error\\":\\"root_token_required\\"}");
                close(cfd);
                return;
            }
            if (strcmp(method, "POST") != 0 || req_body.empty()) {""",
        'fairplay import root token',
    )
    text = _replace_anchor(
        text,
        """        std::string method = req_line.substr(0, sp1);
        std::string path_str = req_line.substr(sp1 + 1u, sp2 - sp1 - 1u);
        const char *path = path_str.c_str();

        size_t content_len = 0u;""",
        """        std::string method = req_line.substr(0, sp1);
        std::string path_str = req_line.substr(sp1 + 1u, sp2 - sp1 - 1u);
        const char *path = path_str.c_str();

        char enroll_token[65] = "";
        if (!fuxi_query_token(path, enroll_token, sizeof(enroll_token)) ||
            !fuxi_token_matches(enroll_token, g_enroll_token)) {
            send_http_json(cfd, 403, "Forbidden", "{\\"error\\":\\"root_token_required\\"}");
            close(cfd);
            return;
        }

        size_t content_len = 0u;""",
        'enroll root token',
    )
    text = _replace_anchor(
        text,
        """    sa.sin_family = AF_INET;
    sa.sin_port = htons(FUXI_ENROLL_PORT);
    sa.sin_addr.s_addr = htonl(INADDR_ANY);""",
        """    sa.sin_family = AF_INET;
    sa.sin_port = htons(FUXI_ENROLL_PORT);
    sa.sin_addr.s_addr = htonl(INADDR_LOOPBACK);""",
        'enroll bind loopback',
    )
    text = _replace_anchor(
        text,
        """        os_log_error(g_log, "unixnu-anisetted: usb_debug enroll bind(0.0.0.0:%u) failed errno=%d",
                     (unsigned)FUXI_ENROLL_PORT, errno);""",
        """        os_log_error(g_log, "unixnu-anisetted: usb_debug enroll bind(127.0.0.1:%u) failed errno=%d",
                     (unsigned)FUXI_ENROLL_PORT, errno);""",
        'enroll bind log',
    )
    text = _replace_anchor(
        text,
        """    os_log_error(g_log, "unixnu-anisetted: usb_debug FairPlay enrollment listener active on 0.0.0.0:%u",
                 (unsigned)FUXI_ENROLL_PORT);""",
        """    os_log_error(g_log, "unixnu-anisetted: usb_debug FairPlay enrollment listener active on 127.0.0.1:%u (token file " FUXI_ENROLL_DIR ".token)",
                 (unsigned)FUXI_ENROLL_PORT);""",
        'enroll active log',
    )
    text = _replace_anchor(
        text,
        """    if (fuxi_is_usb_debug_boot()) {
        pthread_t etid;
        pthread_attr_t eattr;
        pthread_attr_init(&eattr);
        pthread_attr_setdetachstate(&eattr, PTHREAD_CREATE_DETACHED);
        (void)pthread_create(&etid, &eattr, fuxi_enroll_server_thread, NULL);
        pthread_attr_destroy(&eattr);
    }""",
        """    fuxi_mkdir_p("/private/var/db/unixnu-auth", 0700);
    if (!fuxi_write_token_file("/private/var/db/unixnu-auth/.fairplay-import.token",
                               g_import_token, sizeof(g_import_token))) {
        g_import_token[0] = '\\0';
        os_log_error(g_log, "unixnu-anisetted: failed to create fairplay import token; /v1/fairplay/import disabled");
    }
    if (fuxi_is_usb_debug_boot()) {
        if (!fuxi_write_token_file(FUXI_ENROLL_DIR ".token",
                                   g_enroll_token, sizeof(g_enroll_token))) {
            g_enroll_token[0] = '\\0';
            os_log_error(g_log, "unixnu-anisetted: failed to create enroll token; enrollment listener disabled");
        } else {
            pthread_t etid;
            pthread_attr_t eattr;
            pthread_attr_init(&eattr);
            pthread_attr_setdetachstate(&eattr, PTHREAD_CREATE_DETACHED);
            (void)pthread_create(&etid, &eattr, fuxi_enroll_server_thread, NULL);
            pthread_attr_destroy(&eattr);
        }
    }""",
        'token init in main',
    )
    text = _replace_anchor(
        text,
        """            int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0755);""",
        """            int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);""",
        'enroll upload mode',
    )
    text = _replace_anchor(
        text,
        """            (void)fchmod(fd, 0755);""",
        """            (void)fchmod(fd, 0644);""",
        'enroll upload fchmod',
    )
    text = _replace_anchor(
        text,
        """            char *argv_c[] = { (char *)(FUXI_ENROLL_DIR "/e2e_arm64e_wait"), NULL };""",
        """            if (chmod(FUXI_ENROLL_DIR "/e2e_arm64e_wait", 0755) != 0 ||
                access(FUXI_ENROLL_DIR "/libinproc_fpd.dylib", R_OK) != 0) {
                send_http_json(cfd, 409, "Conflict", "{\\"error\\":\\"enroll_payload_missing\\"}");
                close(cfd);
                return;
            }
            char *argv_c[] = { (char *)(FUXI_ENROLL_DIR "/e2e_arm64e_wait"), NULL };""",
        'enroll spawn payload gate',
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding='utf-8')
    return dest


def patch_anisetted_sap_and_guard(src: Path, dest: Path) -> Path:
    """Add loopback cross-origin guard and native apple-auth SAP-200 signing."""
    text = src.read_text(encoding='utf-8')
    text = _replace_anchor(
        text,
        """struct AnisetteState {""",
        """static bool marble_sap_ready(void);
static void marble_sap_last_error(char *out, size_t cap);

struct AnisetteState {""",
        'native SAP ready forward decl',
    )
    text = _replace_anchor(
        text,
        """    case 400: return "Bad Request";""",
        """    case 400: return "Bad Request";
    case 403: return "Forbidden";""",
        'http_reason 403',
    )
    text = _replace_anchor(
        text,
        """static NSData *
https_apple_request(NSString *method, NSString *urlStr, NSDictionary<NSString *, NSString *> *hdrs,
                    NSData *body, long *statusOut)
{
    if (statusOut) *statusOut = 0;
    NSURL *u = [NSURL URLWithString:urlStr];
    NSString *host = u.host;
    if (!u || !host.length) return nil;
    NSString *lh = host.lowercaseString;
    if (![lh hasSuffix:@".apple.com"] && ![lh isEqualToString:@"apple.com"]) {""",
        """static bool
marble_apple_https_host_ok(NSString *host)
{
    if (![host isKindOfClass:[NSString class]] || !host.length) return false;
    NSString *lh = host.lowercaseString;
    return [lh isEqualToString:@"apple.com"] || [lh hasSuffix:@".apple.com"] ||
           [lh isEqualToString:@"mzstatic.com"] || [lh hasSuffix:@".mzstatic.com"];
}

static NSData *
https_apple_request(NSString *method, NSString *urlStr, NSDictionary<NSString *, NSString *> *hdrs,
                    NSData *body, long *statusOut)
{
    if (statusOut) *statusOut = 0;
    NSURL *u = [NSURL URLWithString:urlStr];
    NSString *host = u.host;
    if (!u || !host.length) return nil;
    NSString *lh = host.lowercaseString;
    if (!marble_apple_https_host_ok(lh)) {""",
        'apple host allowlist includes mzstatic',
    )
    text = _replace_anchor(
        text,
        """static bool
recv_http_request(int cfd, std::string &method_out, std::string &path_out,""",
        """static bool
marble_ascii_ieq(const char *a, size_t alen, const char *b)
{
    size_t blen = strlen(b);
    if (alen != blen) return false;
    for (size_t i = 0; i < alen; ++i) {
        unsigned char x = (unsigned char)a[i];
        unsigned char y = (unsigned char)b[i];
        if (x >= 'A' && x <= 'Z') x = (unsigned char)(x - 'A' + 'a');
        if (y >= 'A' && y <= 'Z') y = (unsigned char)(y - 'A' + 'a');
        if (x != y) return false;
    }
    return true;
}

static bool
marble_is_loopback_host(const char *val, size_t len)
{
    size_t host_len = len;
    if (len > 0u && val[0] == '[') {
        const char *rb = (const char *)memchr(val, ']', len);
        if (!rb) return false;
        size_t inner = (size_t)(rb - val - 1);
        return inner == 3u && memcmp(val + 1, "::1", 3u) == 0;
    }
    for (size_t i = len; i > 0u; --i) {
        if (val[i - 1u] == ':') {
            host_len = i - 1u;
            break;
        }
    }
    return (host_len == 9u && memcmp(val, "127.0.0.1", 9u) == 0) ||
           marble_ascii_ieq(val, host_len, "localhost");
}

static bool
marble_local_client_request_ok(const char *raw, size_t hdr_end)
{
    const char *p = (const char *)memmem(raw, hdr_end, "\\r\\n", 2u);
    while (p && (size_t)(p - raw) + 2u < hdr_end) {
        p += 2u;
        size_t rem = hdr_end - (size_t)(p - raw);
        const char *eol = (const char *)memmem(p, rem, "\\r\\n", 2u);
        size_t llen = eol ? (size_t)(eol - p) : rem;
        if (llen == 0u) break;
        const char *colon = (const char *)memchr(p, ':', llen);
        if (colon) {
            size_t nlen = (size_t)(colon - p);
            const char *v = colon + 1;
            size_t vlen = llen - nlen - 1u;
            while (vlen > 0u && (*v == ' ' || *v == '\\t')) { ++v; --vlen; }
            while (vlen > 0u && (v[vlen - 1u] == ' ' || v[vlen - 1u] == '\\t')) { --vlen; }
            if (marble_ascii_ieq(p, nlen, "origin")) return false;
            if (marble_ascii_ieq(p, nlen, "sec-fetch-site") &&
                !marble_ascii_ieq(v, vlen, "none")) return false;
            if (marble_ascii_ieq(p, nlen, "host") &&
                !marble_is_loopback_host(v, vlen)) return false;
        }
        p = eol;
    }
    return true;
}

static bool
recv_http_request(int cfd, std::string &method_out, std::string &path_out,""",
        'local request guard helper',
    )
    text = _replace_anchor(
        text,
        """    size_t content_len = 0u;
    if (!fuxi_ani_parse_content_length((const char *)raw.data(), hdr_end, &content_len, &err_status_out)) {""",
        """    if (!marble_local_client_request_ok((const char *)raw.data(), hdr_end)) {
        err_status_out = 403;
        return false;
    }

    size_t content_len = 0u;
    if (!fuxi_ani_parse_content_length((const char *)raw.data(), hdr_end, &content_len, &err_status_out)) {""",
        'local request guard call',
    )
    text = _replace_anchor(
        text,
        """                send_http_json(cfd, err_st, http_reason(err_st),
                               err_st == 413 ? "{\\"error\\":\\"payload_too_large\\"}" : "{\\"error\\":\\"bad_request\\"}");""",
        """                send_http_json(cfd, err_st, http_reason(err_st),
                               err_st == 403 ? "{\\"error\\":\\"forbidden\\"}" :
                               err_st == 413 ? "{\\"error\\":\\"payload_too_large\\"}" : "{\\"error\\":\\"bad_request\\"}");""",
        'local request guard 403 body',
    )
    text = _replace_anchor(
        text,
        """static FairPlayAutoEnroll g_fpenroll;""",
        """struct NativeSapSigner {
    pthread_mutex_t mu = PTHREAD_MUTEX_INITIALIZER;
    std::unique_ptr<apple_auth::SapSession> session;
    uint64_t signs = 0;
    char last_error[96] = "";

    static NSDictionary *parse_plist(NSData *data) {
        if (!data.length) return nil;
        id obj = [NSPropertyListSerialization propertyListWithData:data options:0 format:NULL error:nil];
        return [obj isKindOfClass:[NSDictionary class]] ? (NSDictionary *)obj : nil;
    }

    static NSData *plist_data_field(NSDictionary *dict, NSString *key) {
        id val = dict[key];
        if ([val isKindOfClass:[NSData class]]) return (NSData *)val;
        if ([val isKindOfClass:[NSString class]]) {
            return [[NSData alloc] initWithBase64EncodedString:(NSString *)val options:NSDataBase64DecodingIgnoreUnknownCharacters];
        }
        return nil;
    }

    void set_error_locked(const char *stage, long status = 0) {
        if (status > 0) {
            snprintf(last_error, sizeof(last_error), "%s_http_%ld", stage, status);
        } else {
            snprintf(last_error, sizeof(last_error), "%s", stage);
        }
    }

    void copy_error(char *out, size_t cap) {
        if (!out || cap == 0) return;
        pthread_mutex_lock(&mu);
        snprintf(out, cap, "%s", last_error);
        pthread_mutex_unlock(&mu);
    }

    bool ready(void) {
        pthread_mutex_lock(&mu);
        bool ok = (session != nullptr && session->ready());
        pthread_mutex_unlock(&mu);
        return ok;
    }

    bool ensure_locked(void) {
        if (session && session->ready()) return true;
        long st = 0;
        NSDictionary *hdrs = @{@"User-Agent": @FUXI_ANI_STORE_USER_AGENT};
        NSData *bag_data = https_apple_request(@"GET", @"https://init.itunes.apple.com/bag.xml?ix=6", hdrs, nil, &st);
        if (!bag_data || st != 200) { set_error_locked("bag", st); return false; }
        NSDictionary *bag = parse_plist(bag_data);
        if (!bag) { set_error_locked("bag_parse"); return false; }
        if ([bag[@"urlBag"] isKindOfClass:[NSDictionary class]]) bag = (NSDictionary *)bag[@"urlBag"];
        NSString *cert_url = [bag[@"sign-sap-setup-cert"] isKindOfClass:[NSString class]] ? bag[@"sign-sap-setup-cert"] : nil;
        NSString *setup_url = [bag[@"sign-sap-setup"] isKindOfClass:[NSString class]] ? bag[@"sign-sap-setup"] : nil;
        if (!cert_url.length || !setup_url.length) { set_error_locked("bag_missing_urls"); return false; }
        NSData *cert_resp = https_apple_request(@"GET", cert_url, hdrs, nil, &st);
        if (!cert_resp || st != 200) { set_error_locked("cert", st); return false; }
        NSData *cert = plist_data_field(parse_plist(cert_resp), @"sign-sap-setup-cert");
        if (!cert.length) { set_error_locked("cert_parse"); return false; }
        try {
            auto pending = std::make_unique<apple_auth::SapSession>(
                apple_auth::ByteView((const uint8_t *)cert.bytes, cert.length),
                apple_auth::SapPlatform::macos);
            auto req = pending->request();
            NSData *req_data = [NSData dataWithBytes:req.data() length:req.size()];
            NSData *body = [NSPropertyListSerialization dataWithPropertyList:@{@"sign-sap-setup-buffer": req_data}
                                                                      format:NSPropertyListXMLFormat_v1_0
                                                                     options:0 error:nil];
            if (!body.length) { set_error_locked("setup_encode"); return false; }
            NSDictionary *shdrs = @{
                @"User-Agent": @FUXI_ANI_STORE_USER_AGENT,
                @"Content-Type": @"application/x-plist",
            };
            NSData *reply_resp = https_apple_request(@"POST", setup_url, shdrs, body, &st);
            if (!reply_resp || st != 200) { set_error_locked("setup", st); return false; }
            NSData *reply = plist_data_field(parse_plist(reply_resp), @"sign-sap-setup-buffer");
            if (!reply.length) { set_error_locked("setup_reply_parse"); return false; }
            pending->finish(apple_auth::ByteView((const uint8_t *)reply.bytes, reply.length));
            if (!pending->ready()) { set_error_locked("setup_not_ready"); return false; }
            session = std::move(pending);
            last_error[0] = '\\0';
            os_log_error(g_log, "unixnu-anisetted: native apple-auth SAP-200 session ready");
            return true;
        } catch (const std::exception &e) {
            set_error_locked("setup_exception");
            os_log_error(g_log, "unixnu-anisetted: native SAP setup failed: %{public}s", e.what());
            session.reset();
            return false;
        }
    }

    bool sign(const std::vector<uint8_t> &input, std::vector<uint8_t> &out) {
        out.clear();
        pthread_mutex_lock(&mu);
        bool ok = false;
        for (int attempt = 0; attempt < 2 && !ok; ++attempt) {
            if (!ensure_locked()) break;
            try {
                auto sig = session->sign(apple_auth::ByteView(input.data(), input.size()));
                if (!sig.empty()) {
                    out.assign(sig.begin(), sig.end());
                    ++signs;
                    ok = true;
                }
            } catch (const std::exception &e) {
                set_error_locked("sign_exception");
                os_log_error(g_log, "unixnu-anisetted: native SAP sign reset: %{public}s", e.what());
                session.reset();
            }
        }
        pthread_mutex_unlock(&mu);
        return ok;
    }
};

static NativeSapSigner g_marble_sap;
static bool marble_sap_ready(void) { return g_marble_sap.ready(); }
static void marble_sap_last_error(char *out, size_t cap) { g_marble_sap.copy_error(out, cap); }
static FairPlayAutoEnroll g_fpenroll;""",
        'native SAP signer struct',
    )
    text = _replace_anchor(
        text,
        """            if (sig.empty()) {
                if (absinthe_forward_http("POST", "/mescal-sign", req_body.data(), req_body.size(),
                                          3000, 15, true, sig, &err)) {
                    src = "relay";
                }
            }""",
        """            if (sig.empty() && g_marble_sap.sign(req_body, sig)) {
                src = "apple-auth-sap";
            }
            if (sig.empty()) {
                if (absinthe_forward_http("POST", "/mescal-sign", req_body.data(), req_body.size(),
                                          3000, 15, true, sig, &err)) {
                    src = "relay";
                }
            }""",
        'mescal-sign native SAP fallback',
    )
    text = _replace_anchor(
        text,
        """                 "\\"gsa_hits\\":%llu,\\"store_hits\\":%llu,\\"kbsync_hits\\":%llu,""",
        """                 "\\"sap_ready\\":%s,\\"sap_last_error\\":\\"%s\\",\\"gsa_hits\\":%llu,\\"store_hits\\":%llu,\\"kbsync_hits\\":%llu,""",
        'health sap_ready format',
    )
    text = _replace_anchor(
        text,
        """        std::string ver = json_escape(apple_auth::version() ? apple_auth::version() : "unknown");
        char buf[640];
        snprintf(buf, sizeof(buf),""",
        """        std::string ver = json_escape(apple_auth::version() ? apple_auth::version() : "unknown");
        char sap_err[96];
        marble_sap_last_error(sap_err, sizeof(sap_err));
        char buf[640];
        snprintf(buf, sizeof(buf),""",
        'health sap_last_error declaration',
    )
    text = _replace_anchor(
        text,
        """                 (unsigned long long)gh, (unsigned long long)sh, (unsigned long long)kh,""",
        """                 marble_sap_ready() ? "true" : "false", sap_err,
                 (unsigned long long)gh, (unsigned long long)sh, (unsigned long long)kh,""",
        'health sap_ready arg',
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding='utf-8')
    return dest


def _patch_compat_passd_store(src: Path, work_src: Path) -> Path:
    """Fix FinanceKit CoreData redirect so currentQueryGeneration works on a real SQLite store."""
    text = src.read_text(encoding='utf-8')
    old_async = '''\t\t\t\tif ([copyDesc respondsToSelector:setURLSel]) {
\t\t\t\t\t((void (*)(id, SEL, id))objc_msgSend)(copyDesc, setURLSel,
\t\t\t\t\t    [NSURL fileURLWithPath:@"/dev/null"]);
\t\t\t\t}
\t\t\t\tif ([copyDesc respondsToSelector:setOptSel]) {
\t\t\t\t\t((void (*)(id, SEL, id, id))objc_msgSend)(
\t\t\t\t\t    copyDesc, setOptSel, nil, @"NSXPCStoreServiceName");
\t\t\t\t\t((void (*)(id, SEL, id, id))objc_msgSend)(
\t\t\t\t\t    copyDesc, setOptSel, nil, @"NSXPCStoreDaemonize");
\t\t\t\t\t((void (*)(id, SEL, id, id))objc_msgSend)(
\t\t\t\t\t    copyDesc, setOptSel, nil,
\t\t\t\t\t    @"NSPersistentStoreRemoteChangeNotificationOptionKey");
\t\t\t\t}'''
    new_async = '''\t\t\t\tNSString *storeDir = @"/private/var/mobile/Library/Caches/com.apple.passd";
\t\t\t\t[[NSFileManager defaultManager] createDirectoryAtPath:storeDir
\t\t\t\t    withIntermediateDirectories:YES attributes:nil error:nil];
\t\t\t\tNSString *storePath = [storeDir stringByAppendingPathComponent:@"financed-store.sqlite"];
\t\t\t\tif ([copyDesc respondsToSelector:setURLSel]) {
\t\t\t\t\t((void (*)(id, SEL, id))objc_msgSend)(copyDesc, setURLSel,
\t\t\t\t\t    [NSURL fileURLWithPath:storePath]);
\t\t\t\t}
\t\t\t\tif ([copyDesc respondsToSelector:setOptSel]) {
\t\t\t\t\t((void (*)(id, SEL, id, id))objc_msgSend)(
\t\t\t\t\t    copyDesc, setOptSel, nil, @"NSXPCStoreServiceName");
\t\t\t\t\t((void (*)(id, SEL, id, id))objc_msgSend)(
\t\t\t\t\t    copyDesc, setOptSel, nil, @"NSXPCStoreDaemonize");
\t\t\t\t\t((void (*)(id, SEL, id, id))objc_msgSend)(
\t\t\t\t\t    copyDesc, setOptSel, nil,
\t\t\t\t\t    @"NSPersistentStoreRemoteChangeNotificationOptionKey");
\t\t\t\t\t((void (*)(id, SEL, id, id))objc_msgSend)(
\t\t\t\t\t    copyDesc, setOptSel, @YES, @"NSPersistentHistoryTrackingKey");
\t\t\t\t\t((void (*)(id, SEL, id, id))objc_msgSend)(
\t\t\t\t\t    copyDesc, setOptSel, @YES, @"NSMigratePersistentStoresAutomaticallyOption");
\t\t\t\t\t((void (*)(id, SEL, id, id))objc_msgSend)(
\t\t\t\t\t    copyDesc, setOptSel, @YES, @"NSInferMappingModelAutomaticallyOption");
\t\t\t\t}'''
    old_sync = '''\t\t\t[cleanOpts removeObjectForKey:@"NSXPCStoreServiceName"];
\t\t\t[cleanOpts removeObjectForKey:@"NSXPCStoreDaemonize"];
\t\t\t[cleanOpts removeObjectForKey:@"NSPersistentStoreRemoteChangeNotificationOptionKey"];
\t\t\tstatic int type_redirect_logged = 0;
\t\t\tif (__atomic_fetch_add(&type_redirect_logged, 1, __ATOMIC_RELAXED) < 4) {
\t\t\t\trw_log("unixnu_auth[passd]: redirected CoreData sync NSXPCStore(%s) -> SQLite(/dev/null)\\n",
\t\t\t\t    svcStr.UTF8String);
\t\t\t}
\t\t\tid (*psc_type_orig)(id, SEL, id, id, id, id, NSError *__autoreleasing *) =
\t\t\t    __atomic_load_n(&orig_passd_psc_add_type, __ATOMIC_ACQUIRE);
\t\t\tif (psc_type_orig != NULL) {
\t\t\t\treturn psc_type_orig(self, _cmd, @"SQLite", configuration,
\t\t\t\t    [NSURL fileURLWithPath:@"/dev/null"], cleanOpts, error);
\t\t\t}'''
    new_sync = '''\t\t\tNSString *storeDir = @"/private/var/mobile/Library/Caches/com.apple.passd";
\t\t\t[[NSFileManager defaultManager] createDirectoryAtPath:storeDir
\t\t\t    withIntermediateDirectories:YES attributes:nil error:nil];
\t\t\tNSString *storePath = [storeDir stringByAppendingPathComponent:@"financed-store.sqlite"];
\t\t\t[cleanOpts removeObjectForKey:@"NSXPCStoreServiceName"];
\t\t\t[cleanOpts removeObjectForKey:@"NSXPCStoreDaemonize"];
\t\t\t[cleanOpts removeObjectForKey:@"NSPersistentStoreRemoteChangeNotificationOptionKey"];
\t\t\tcleanOpts[@"NSPersistentHistoryTrackingKey"] = @YES;
\t\t\tcleanOpts[@"NSMigratePersistentStoresAutomaticallyOption"] = @YES;
\t\t\tcleanOpts[@"NSInferMappingModelAutomaticallyOption"] = @YES;
\t\t\tstatic int type_redirect_logged = 0;
\t\t\tif (__atomic_fetch_add(&type_redirect_logged, 1, __ATOMIC_RELAXED) < 4) {
\t\t\t\trw_log("unixnu_auth[passd]: redirected CoreData sync NSXPCStore(%s) -> SQLite(%s)\\n",
\t\t\t\t    svcStr.UTF8String, storePath.UTF8String);
\t\t\t}
\t\t\tid (*psc_type_orig)(id, SEL, id, id, id, id, NSError *__autoreleasing *) =
\t\t\t    __atomic_load_n(&orig_passd_psc_add_type, __ATOMIC_ACQUIRE);
\t\t\tif (psc_type_orig != NULL) {
\t\t\t\treturn psc_type_orig(self, _cmd, @"SQLite", configuration,
\t\t\t\t    [NSURL fileURLWithPath:storePath], cleanOpts, error);
\t\t\t}'''
    if old_async not in text or old_sync not in text:
        raise SystemExit('AppleAuthStoreCompat.mm passd redirect anchor missing')
    work_src.write_text(text.replace(old_async, new_async, 1).replace(old_sync, new_sync, 1), encoding='utf-8')
    return work_src


def _patch_compat_mescal_fallback(work_src: Path) -> Path:
    """Fall back from stubbed unixnu-sapd (:8099/sign) to unixnu-anisetted (:6969/mescal-sign)."""
    text = work_src.read_text(encoding='utf-8')
    old_fn = '''static NSData *
rw_sapd_sign(NSData *data)
{
\tif (t_in_sapd_sign > 0 || data == nil || ![data isKindOfClass:[NSData class]] ||
\t    data.length == 0 || data.length > 4 * 1024 * 1024) {
\t\treturn nil;
\t}
\tif (rw_is_main_thread()) {
\t\treturn nil;
\t}
\tif (rw_cb_is_open(&g_sapd_cb_mu, &g_sapd_cb) || !rw_sapd_probe_ready()) {
\t\treturn nil;
\t}
\tt_in_sapd_sign++;
\tlong status = 0;
\tint conn_err = 0;
\tNSData *body = rw_loopback_http_request(8099u, "/sign", @"POST",
\t    @{ @"Content-Type": @"application/octet-stream" }, data,
\t    250, 8000, 65536u, &status, &conn_err);
\tt_in_sapd_sign--;
\tif (status > 0) {
\t\trw_cb_ok(&g_sapd_cb_mu, &g_sapd_cb);
\t\t__atomic_store_n(&g_sapd_alive_until_ms, rw_monotonic_ms() + 5000LL, __ATOMIC_RELEASE);
\t} else {
\t\tint64_t base_ms = 3000LL, max_ms = 30000LL;
\t\trw_sapd_backoff_bounds_ms(conn_err, &base_ms, &max_ms);
\t\trw_cb_fail(&g_sapd_cb_mu, &g_sapd_cb, base_ms, max_ms);
\t\tif (conn_err != 0) {
\t\t\trw_cb_fail(&g_sapd_port_mu, &g_sapd_port_cb, base_ms, max_ms);
\t\t\t__atomic_store_n(&g_sapd_alive_until_ms, 0LL, __ATOMIC_RELEASE);
\t\t}
\t}
\treturn (status == 200 && body.length > 0) ? body : nil;
}'''
    new_fn = '''static pthread_mutex_t g_mescal_cb_mu = PTHREAD_MUTEX_INITIALIZER;
static rw_backoff_state_t g_mescal_cb = { 0u, 0LL };

static NSData *
rw_sapd_sign(NSData *data)
{
\tif (t_in_sapd_sign > 0 || data == nil || ![data isKindOfClass:[NSData class]] ||
\t    data.length == 0 || data.length > 4 * 1024 * 1024) {
\t\treturn nil;
\t}
\tif (rw_is_main_thread()) {
\t\treturn nil;
\t}
\tif (!rw_cb_is_open(&g_sapd_cb_mu, &g_sapd_cb) && rw_sapd_probe_ready()) {
\t\tt_in_sapd_sign++;
\t\tlong status = 0;
\t\tint conn_err = 0;
\t\tNSData *body = rw_loopback_http_request(8099u, "/sign", @"POST",
\t\t    @{ @"Content-Type": @"application/octet-stream" }, data,
\t\t    250, 8000, 65536u, &status, &conn_err);
\t\tt_in_sapd_sign--;
\t\tif (status > 0) {
\t\t\trw_cb_ok(&g_sapd_cb_mu, &g_sapd_cb);
\t\t\t__atomic_store_n(&g_sapd_alive_until_ms, rw_monotonic_ms() + 5000LL, __ATOMIC_RELEASE);
\t\t} else {
\t\t\tint64_t base_ms = 3000LL, max_ms = 30000LL;
\t\t\trw_sapd_backoff_bounds_ms(conn_err, &base_ms, &max_ms);
\t\t\trw_cb_fail(&g_sapd_cb_mu, &g_sapd_cb, base_ms, max_ms);
\t\t\tif (conn_err != 0) {
\t\t\t\trw_cb_fail(&g_sapd_port_mu, &g_sapd_port_cb, base_ms, max_ms);
\t\t\t\t__atomic_store_n(&g_sapd_alive_until_ms, 0LL, __ATOMIC_RELEASE);
\t\t\t}
\t\t}
\t\tif (status == 200 && body.length > 0) {
\t\t\treturn body;
\t\t}
\t}
\tif (rw_cb_is_open(&g_mescal_cb_mu, &g_mescal_cb)) {
\t\treturn nil;
\t}
\tt_in_sapd_sign++;
\tlong mstatus = 0;
\tint merr = 0;
\tNSData *mbody = rw_loopback_http_request(6969u, "/mescal-sign", @"POST",
\t    @{ @"Content-Type": @"application/octet-stream" }, data,
\t    250, 8000, 65536u, &mstatus, &merr);
\tt_in_sapd_sign--;
\tif (mstatus == 200 && mbody.length > 0) {
\t\trw_cb_ok(&g_mescal_cb_mu, &g_mescal_cb);
\t\treturn mbody;
\t}
\tint64_t base_ms = 3000LL, max_ms = 30000LL;
\trw_sapd_backoff_bounds_ms(merr, &base_ms, &max_ms);
\trw_cb_fail(&g_mescal_cb_mu, &g_mescal_cb, base_ms, max_ms);
\treturn nil;
}'''
    if old_fn not in text:
        raise SystemExit('AppleAuthStoreCompat.mm rw_sapd_sign anchor missing')
    work_src.write_text(text.replace(old_fn, new_fn, 1), encoding='utf-8')
    return work_src


def _patch_compat_music_http3(work_src: Path) -> Path:
    """Disable HTTP/3 on Apple Music/iTunes/App Store hosts alongside amp-api/mzstatic."""
    text = work_src.read_text(encoding='utf-8')
    old = 'if (host != nil && ([host containsString:@"amp-api"] || [host containsString:@"mzstatic.com"])) {'
    new = (
        'if (host != nil && ([host containsString:@"amp-api"] || [host containsString:@"mzstatic.com"] || '
        '[host containsString:@"music.apple.com"] || [host containsString:@"itunes.apple.com"] || '
        '[host containsString:@"apps.apple.com"])) {'
    )
    if old not in text:
        raise SystemExit('AppleAuthStoreCompat.mm HTTP/3 host filter anchor missing')
    work_src.write_text(text.replace(old, new, 1), encoding='utf-8')
    return work_src


def _patch_compat_music_store_role(src_header: Path, out_header: Path) -> Path:
    """Move Music and musicd from fp_guard_only to store_proc (keeps fp_guard active)."""
    text = src_header.read_text(encoding='utf-8')
    old_fp = '\t\t"Music",\n'
    old_md = '\t\t"musicd",\n'
    old_store = '\t\t"itunesstored",\n'
    if old_fp not in text or old_md not in text or old_store not in text:
        raise SystemExit('compat_policy.h Music/musicd store-role anchors missing')
    text = text.replace(old_fp, '', 1).replace(old_md, '', 1)
    text = text.replace(old_store, old_store + '\t\t"Music",\n\t\t"musicd",\n', 1)
    out_header.write_text(text, encoding='utf-8')
    return out_header


def _patch_compat_store_session_http3(work_src: Path) -> Path:
    """Disable HTTP/3/QUIC on NSURLSessionConfiguration created by store procs (AppStore/Music)."""
    text = work_src.read_text(encoding='utf-8')
    anchor_fn = '\tstatic bool done_req = false;\n'
    anchor_hook = (
        '\tif (!done_req) {\n'
        '\t\tif (rw_hook_method("NSMutableURLRequest", "initWithURL:cachePolicy:timeoutInterval:", false,\n'
        '\t\t        (IMP)hook_mreq_initURL, (IMP *)&orig_mreq_initURL)) {\n'
        '\t\t\trw_hook_method("NSMutableURLRequest", "setURL:", false,\n'
        '\t\t\t    (IMP)hook_mreq_setURL, (IMP *)&orig_mreq_setURL);\n'
        '\t\t\tdone_req = true;\n'
        '\t\t\t__atomic_store_n(&g_store_req_done, 1, __ATOMIC_RELEASE);\n'
        '\t\t}\n'
        '\t}\n'
    )
    anchor_helper = 'static void (*orig_mreq_setURL)(id, SEL, NSURL *);\n'
    if anchor_fn not in text or anchor_hook not in text or anchor_helper not in text:
        raise SystemExit('AppleAuthStoreCompat.mm store NSURLSessionConfiguration anchor missing')
    helper_code = '''static id (*orig_store_cfg_default)(id, SEL);
static id (*orig_store_cfg_ephemeral)(id, SEL);

static void
rw_store_disable_cfg_http3(id cfg)
{
\tif (!g_is_store_proc || cfg == nil) {
\t\treturn;
\t}
\tSEL setAllowsH3 = sel_registerName("set_allowsHTTP3:");
\tif ([cfg respondsToSelector:setAllowsH3]) {
\t\t((void (*)(id, SEL, BOOL))objc_msgSend)(cfg, setAllowsH3, NO);
\t}
}

static id
hook_store_cfg_default(id self, SEL _cmd)
{
\tid (*orig_fn)(id, SEL) = __atomic_load_n(&orig_store_cfg_default, __ATOMIC_ACQUIRE);
\tid cfg = orig_fn != NULL ? orig_fn(self, _cmd) : nil;
\trw_store_disable_cfg_http3(cfg);
\treturn cfg;
}

static id
hook_store_cfg_ephemeral(id self, SEL _cmd)
{
\tid (*orig_fn)(id, SEL) = __atomic_load_n(&orig_store_cfg_ephemeral, __ATOMIC_ACQUIRE);
\tid cfg = orig_fn != NULL ? orig_fn(self, _cmd) : nil;
\trw_store_disable_cfg_http3(cfg);
\treturn cfg;
}

'''
    hook_code = '''\tstatic bool done_cfg_h3 = false;
\tif (!done_cfg_h3 && objc_getClass("NSURLSessionConfiguration") != Nil) {
\t\tint h3_cnt = 0;
\t\th3_cnt += rw_hook_method("NSURLSessionConfiguration", "defaultSessionConfiguration", true,
\t\t    (IMP)hook_store_cfg_default, (IMP *)&orig_store_cfg_default) ? 1 : 0;
\t\th3_cnt += rw_hook_method("NSURLSessionConfiguration", "ephemeralSessionConfiguration", true,
\t\t    (IMP)hook_store_cfg_ephemeral, (IMP *)&orig_store_cfg_ephemeral) ? 1 : 0;
\t\tif (h3_cnt > 0) {
\t\t\tdone_cfg_h3 = true;
\t\t}
\t}
'''
    text = text.replace(anchor_helper, helper_code + anchor_helper, 1)
    text = text.replace(anchor_hook, anchor_hook + hook_code, 1)
    work_src.write_text(text, encoding='utf-8')
    return work_src


def build_compat(src_root: Path, sdk: str, target: str, out: Path) -> Path:
    _patch_compat_music_store_role(
        src_root / 'compat/compat_policy.h',
        out / 'compat_policy.h',
    )
    src = _patch_compat_passd_store(
        src_root / 'compat/AppleAuthStoreCompat.mm',
        out / 'AppleAuthStoreCompat.patched.mm',
    )
    src = _patch_compat_mescal_fallback(src)
    src = _patch_compat_music_http3(src)
    src = _patch_compat_store_session_http3(src)
    dylib = out / 'libunixnu_apple_auth_store.dylib'
    run([
        'xcrun', 'clang++',
        '-target', target,
        '-isysroot', sdk,
        '-std=c++17', '-dynamiclib', '-O2', '-g0',
        '-Wall', '-Wextra', '-Wno-unused-function', '-Wno-unused-variable',
        '-Wno-unused-parameter', '-Wno-deprecated-declarations',
        '-fobjc-arc',
        '-Wl,-not_for_dyld_shared_cache',
        '-install_name', '/usr/lib/libunixnu_apple_auth_store.dylib',
        f'-I{out}',
        f'-I{src_root / "compat"}',
        f'-I{src_root / "anisetted"}',
        str(src),
        '-lMobileGestalt',
        '-framework', 'Foundation',
        '-framework', 'Security',
        '-o', str(dylib),
    ])
    dylib.chmod(0o755)
    return dylib


def build_mbedcrypto(work: Path, sdk: str, target: str, out_lib: Path, out_inc: Path):
    tarball = work / 'mbedtls-3.6.2.tar.bz2'
    download(MBEDTLS_URL, tarball, MBEDTLS_SHA256)
    src_root = work / 'mbedtls-src'
    if not src_root.exists() or not any(src_root.iterdir()):
        src_root.mkdir(parents=True, exist_ok=True)
        with tarfile.open(tarball, 'r:bz2') as tf:
            tf.extractall(src_root, filter='data')
    subdirs = [p for p in src_root.iterdir() if p.is_dir()]
    if len(subdirs) != 1:
        raise SystemExit(f'Unexpected mbedtls tarball layout in {src_root}')
    mbed_dir = subdirs[0]
    clang = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--find', 'clang'], text=True).strip()
    ar = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--find', 'ar'], text=True).strip()
    ranlib = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--find', 'ranlib'], text=True).strip()
    build_dir = work / 'mbedtls-build'
    gen = ['-G', 'Ninja'] if shutil.which('ninja') else []
    c_flags = f'-target {target} -isysroot {sdk} -Os -fstack-protector-strong'
    run([
        'cmake', '-S', str(mbed_dir), '-B', str(build_dir), *gen,
        '-DCMAKE_BUILD_TYPE=Release',
        '-DCMAKE_SYSTEM_NAME=Darwin',
        '-DCMAKE_TRY_COMPILE_TARGET_TYPE=STATIC_LIBRARY',
        f'-DCMAKE_C_COMPILER={clang}',
        f'-DCMAKE_AR={ar}',
        f'-DCMAKE_RANLIB={ranlib}',
        f'-DCMAKE_OSX_SYSROOT={sdk}',
        '-DCMAKE_OSX_ARCHITECTURES=arm64e',
        '-DCMAKE_OSX_DEPLOYMENT_TARGET=',
        f'-DCMAKE_C_FLAGS={c_flags}',
        '-DENABLE_TESTING=OFF',
        '-DENABLE_PROGRAMS=OFF',
        '-DUSE_SHARED_MBEDTLS_LIBRARY=OFF',
        '-DUSE_STATIC_MBEDTLS_LIBRARY=ON',
        '-DMBEDTLS_FATAL_WARNINGS=OFF',
    ])
    env = dict(os.environ, CMAKE_BUILD_PARALLEL_LEVEL='1')
    run(['cmake', '--build', str(build_dir), '--target', 'mbedcrypto', 'mbedx509', '--parallel', '1'], env=env)
    built_lib = build_dir / 'library/libmbedcrypto.a'
    built_x509 = build_dir / 'library/libmbedx509.a'
    if not built_lib.is_file() or not built_x509.is_file():
        raise SystemExit(f'Missing built mbedtls libs at {built_lib} / {built_x509}')
    shutil.copy2(built_lib, out_lib)
    shutil.copy2(built_x509, out_lib.with_name('libmbedx509.a'))
    if out_inc.exists():
        shutil.rmtree(out_inc, ignore_errors=True)
    shutil.copytree(mbed_dir / 'include', out_inc)


def build_apple_auth(src_root: Path, work: Path, sdk: str, target: str, mbed_inc: Path,
                     out_lib: Path, out_inc: Path):
    src_dir = work / 'apple-auth-src'
    if not (src_dir / '.git').exists():
        if src_dir.exists():
            shutil.rmtree(src_dir, ignore_errors=True)
        run(['git', 'clone', '--depth', '1', '--branch', APPLE_AUTH_TAG,
             APPLE_AUTH_REPO, str(src_dir)], slot=False)
    head = subprocess.check_output(['git', '-C', str(src_dir), 'rev-parse', 'HEAD'], text=True).strip()
    if head != APPLE_AUTH_COMMIT:
        raise SystemExit(f'apple-auth {APPLE_AUTH_TAG} commit mismatch: got {head}, expected {APPLE_AUTH_COMMIT}')
    patch = src_root / 'anisetted/apple-auth-store-v1-md.patch'
    check = subprocess.run(['git', '-C', str(src_dir), 'apply', '--reverse', '--check', str(patch)],
                           check=False, capture_output=True)
    if check.returncode != 0:
        run(['git', '-C', str(src_dir), 'apply', str(patch)], slot=False)
    gen_inc = work / 'apple-auth-gen-inc'
    (gen_inc / 'apple_auth').mkdir(parents=True, exist_ok=True)
    (gen_inc / 'apple_auth/export.h').write_text(STATIC_EXPORT_H, encoding='utf-8')
    obj_dir = work / 'apple-auth-obj'
    obj_dir.mkdir(parents=True, exist_ok=True)
    objs = []
    for rel in APPLE_AUTH_CORE_SOURCES:
        src = src_dir / rel
        if not src.is_file():
            raise SystemExit(f'Missing apple-auth source: {src}')
        obj = obj_dir / (rel.replace('/', '_') + '.o')
        run([
            'xcrun', 'clang++',
            '-target', target,
            '-isysroot', sdk,
            '-std=c++20', '-O2', '-g0',
            '-DAPPLE_AUTH_STATIC_DEFINE',
            f'-I{src_dir / "include"}',
            f'-I{gen_inc}',
            f'-I{src_dir / "src"}',
            f'-I{mbed_inc}',
            '-c', str(src),
            '-o', str(obj),
        ])
        objs.append(obj)
    tmp_lib = obj_dir / 'libapple_auth_adi.a'
    run(['xcrun', 'libtool', '-static', '-o', str(tmp_lib), *[str(o) for o in objs]])
    shutil.copy2(tmp_lib, out_lib)
    if out_inc.exists():
        shutil.rmtree(out_inc, ignore_errors=True)
    shutil.copytree(src_dir / 'include/apple_auth', out_inc / 'apple_auth')
    shutil.copy2(gen_inc / 'apple_auth/export.h', out_inc / 'apple_auth/export.h')


def build_anisetted(src_root: Path, work: Path, sdk: str, target: str, out: Path):
    ani_dir = src_root / 'anisetted'
    mbed_lib = work / 'libmbedcrypto.a'
    mbedx509_lib = work / 'libmbedx509.a'
    aa_lib = work / 'libapple_auth_adi.a'
    mbed_inc = work / 'mbed-include'
    aa_inc = work / 'aa-include'
    sap_stamp = work / 'apple-auth-sap.stamp'
    if not (mbed_lib.is_file() and mbedx509_lib.is_file() and aa_lib.is_file() and sap_stamp.is_file()
            and (mbed_inc / 'mbedtls/md.h').is_file()
            and (aa_inc / 'apple_auth/core.hpp').is_file()):
        build_mbedcrypto(work, sdk, target, mbed_lib, mbed_inc)
        build_apple_auth(src_root, work, sdk, target, mbed_inc, aa_lib, aa_inc)
        sap_stamp.write_text('sap\n', encoding='utf-8')
    ani_src = patch_anisetted_source(
        ani_dir / 'unixnu_anisetted.mm',
        work / 'patched' / 'unixnu_anisetted.step1.mm',
    )
    ani_src = patch_anisetted_sap_and_guard(
        ani_src,
        work / 'patched' / 'unixnu_anisetted.mm',
    )
    fpdec_obj = work / 'fpdec.o'
    enroll_obj = work / 'redwood_fp_enroll.o'
    exe = out / 'unixnu-anisetted'
    run([
        'xcrun', 'clang',
        '-target', target,
        '-isysroot', sdk,
        '-std=c11', '-O2', '-g0',
        '-Wall', '-Wextra', '-Wno-unused-function',
        '-DUNIXNU_FPDEC_LIBRARY_ONLY',
        f'-I{ani_dir}',
        '-c', str(ani_dir / 'fpdec.c'),
        '-o', str(fpdec_obj),
    ])
    run([
        'xcrun', 'clang++',
        '-target', target,
        '-isysroot', sdk,
        '-std=c++20', '-O2', '-g0',
        '-Wall', '-Wextra', '-Wno-unused-function',
        f'-I{ani_dir}',
        f'-I{mbed_inc}',
        '-c', str(ani_dir / 'redwood_fp_enroll.cpp'),
        '-o', str(enroll_obj),
    ])
    run([
        'xcrun', 'clang++',
        '-target', target,
        '-isysroot', sdk,
        '-std=c++20', '-O2', '-g0', '-fobjc-arc',
        '-Wall', '-Wextra', '-Wno-unused-function', '-Wno-deprecated-declarations',
        '-DAPPLE_AUTH_STATIC_DEFINE',
        f'-I{ani_dir}',
        f'-I{aa_inc}',
        f'-I{mbed_inc}',
        str(ani_src), str(fpdec_obj), str(enroll_obj),
        str(aa_lib), str(mbedx509_lib), str(mbed_lib),
        '-framework', 'Foundation',
        '-framework', 'Security',
        '-o', str(exe),
    ])
    exe.chmod(0o755)
    return exe


def verify_macho(path: Path, expected_arch: str = 'arm64e'):
    info = subprocess.check_output(['lipo', '-archs', str(path)], text=True).strip()
    if info != expected_arch:
        raise SystemExit(f'{path}: lipo archs = {info!r}, expected {expected_arch!r}')
    return info


def build_ldid(out: Path, target: str) -> Path:
    import sys
    appsync_dir = ROOT / 'shared/source/scripts/appsync'
    if str(appsync_dir) not in sys.path:
        sys.path.insert(0, str(appsync_dir))
    import signer
    ldid = out / 'libunixnu-ldid.dylib'
    signer.build(ldid, host=False, target=target)
    exported = subprocess.check_output(['xcrun', 'nm', '-gU', '-j', str(ldid)], text=True).split()
    if exported != ['_unixnu_ldid_sign_bundle']:
        raise SystemExit(f'{ldid}: unexpected exports {exported}')
    ldid.chmod(0o755)
    return ldid


def build(out: Path) -> dict:
    out = Path(out).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    work = out / '.cache'
    work.mkdir(parents=True, exist_ok=True)

    src_root = acquire_source(work)
    head = subprocess.check_output(['git', '-C', str(src_root), 'rev-parse', 'HEAD'], text=True).strip()
    if head != PIN:
        raise SystemExit(f'AppleAuthStore HEAD {head} != pinned {PIN}')

    sdk = subprocess.check_output(['xcrun', '--sdk', 'iphoneos', '--show-sdk-path'], text=True).strip()
    target = target_triple()
    print(f'Target {target}, SDK {sdk}', flush=True)

    timings = {}
    t0 = time.time()
    dylib = build_compat(src_root, sdk, target, out)
    timings['compat_s'] = round(time.time() - t0, 1)
    dylib_cdhash = sign(dylib, 'org.unixnu.apple-auth-store')
    verify_macho(dylib)

    t0 = time.time()
    exe = build_anisetted(src_root, work, sdk, target, out)
    timings['anisetted_s'] = round(time.time() - t0, 1)
    exe_cdhash = sign(exe, 'org.unixnu.anisetted', src_root / 'anisetted/entitlements.plist')
    verify_macho(exe)

    t0 = time.time()
    ldid = build_ldid(out, target)
    timings['ldid_s'] = round(time.time() - t0, 1)
    ldid_cdhash = sign(ldid, 'org.unixnu.ldid')
    verify_macho(ldid)

    plist = out / 'org.unixnu.anisetted.plist'
    shutil.copy2(src_root / 'anisetted/org.unixnu.anisetted.plist', plist)

    manifest = {
        'pin': PIN,
        'target': target,
        'pagesize': 16384,
        'timings': timings,
        'downloads': [
            {'url': MBEDTLS_URL, 'sha256': MBEDTLS_SHA256},
            {'url': APPLE_AUTH_REPO, 'tag': APPLE_AUTH_TAG, 'commit': APPLE_AUTH_COMMIT},
        ],
        'components': {
            'libunixnu_apple_auth_store.dylib': {
                'path': dylib.name,
                'size': dylib.stat().st_size,
                'cdhash': dylib_cdhash,
                'sha256': sha256_of(dylib),
                'identifier': 'org.unixnu.apple-auth-store',
            },
            'libunixnu-ldid.dylib': {
                'path': ldid.name,
                'size': ldid.stat().st_size,
                'cdhash': ldid_cdhash,
                'sha256': sha256_of(ldid),
                'identifier': 'org.unixnu.ldid',
            },
            'unixnu-anisetted': {
                'path': exe.name,
                'size': exe.stat().st_size,
                'cdhash': exe_cdhash,
                'sha256': sha256_of(exe),
                'identifier': 'org.unixnu.anisetted',
            },
            'org.unixnu.anisetted.plist': {
                'path': plist.name,
                'size': plist.stat().st_size,
                'sha256': sha256_of(plist),
            },
        },
    }
    (out / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return manifest


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', type=Path, required=True)
    args = ap.parse_args()
    manifest = build(args.out)
    print(json.dumps(manifest, indent=2))


if __name__ == '__main__':
    main()
