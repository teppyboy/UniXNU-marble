// Standalone iOS software-keychain round-trip probe.
// Uses only public Security.framework APIs; requires no entitlements.
#import <Foundation/Foundation.h>
#import <Security/Security.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <time.h>

static int g_pass = 0;
static int g_fail = 0;
static BOOL g_verbose = NO;

static NSString *status_text(OSStatus status) {
    CFStringRef msg = SecCopyErrorMessageString(status, NULL);
    NSString *text = msg ? [(__bridge NSString *)msg copy] : @"unknown";
    if (msg) {
        CFRelease(msg);
    }
    return [NSString stringWithFormat:@"%d %@", (int)status, text];
}

static void report(const char *step, BOOL ok, NSString *detail) {
    printf("KEYCHAIN %s %s %s\n", step, ok ? "PASS" : "FAIL", detail.UTF8String);
    fflush(stdout);
    if (ok) {
        g_pass++;
    } else {
        g_fail++;
    }
}

static NSDictionary *base_query(NSString *service, NSString *account) {
    return @{
        (__bridge id)kSecClass: (__bridge id)kSecClassGenericPassword,
        (__bridge id)kSecAttrService: service,
        (__bridge id)kSecAttrAccount: account,
    };
}

static OSStatus delete_item(NSString *service, NSString *account) {
    NSDictionary *query = base_query(service, account);
    return SecItemDelete((__bridge CFDictionaryRef)query);
}

static void print_usage(FILE *out) {
    fprintf(out,
            "usage: marble-keychain-probe [--service NAME] [--account NAME] [--verbose] [--help]\n"
            "  --service NAME  keychain service (default org.unixnu.marble.keychainprobe)\n"
            "  --account NAME  keychain account (default probe-<pid>-<epoch>)\n"
            "  --verbose       print extra detail\n"
            "  --help          show this help and exit\n");
}

int main(int argc, char *argv[]) {
    @autoreleasepool {
        NSString *service = @"org.unixnu.marble.keychainprobe";
        NSString *account = nil;

        for (int i = 1; i < argc; i++) {
            if (strcmp(argv[i], "--help") == 0) {
                print_usage(stdout);
                return 0;
            } else if (strcmp(argv[i], "--verbose") == 0) {
                g_verbose = YES;
            } else if (strcmp(argv[i], "--service") == 0) {
                if (i + 1 >= argc) {
                    fprintf(stderr, "error: --service requires a value\n");
                    return 2;
                }
                service = [NSString stringWithUTF8String:argv[++i]];
            } else if (strcmp(argv[i], "--account") == 0) {
                if (i + 1 >= argc) {
                    fprintf(stderr, "error: --account requires a value\n");
                    return 2;
                }
                account = [NSString stringWithUTF8String:argv[++i]];
            } else {
                fprintf(stderr, "error: unknown argument: %s\n", argv[i]);
                print_usage(stderr);
                return 2;
            }
        }

        if (account == nil) {
            account = [NSString stringWithFormat:@"probe-%d-%ld", (int)getpid(), (long)time(NULL)];
        }

        NSString *payload = [NSString stringWithFormat:@"marble-keychain-roundtrip-%d", (int)getpid()];
        NSData *payload_data = [payload dataUsingEncoding:NSUTF8StringEncoding];

        if (g_verbose) {
            printf("KEYCHAIN info service=%s account=%s bytes=%lu\n",
                   service.UTF8String, account.UTF8String, (unsigned long)payload_data.length);
            fflush(stdout);
        }

        // Step 1: add.
        NSMutableDictionary *add_query = [base_query(service, account) mutableCopy];
        add_query[(__bridge id)kSecValueData] = payload_data;
        add_query[(__bridge id)kSecAttrAccessible] = (__bridge id)kSecAttrAccessibleAfterFirstUnlock;
        add_query[(__bridge id)kSecAttrLabel] = @"Marble Keychain Probe";
        add_query[(__bridge id)kSecAttrDescription] = @"Marble standalone keychain round-trip probe";

        OSStatus status = SecItemAdd((__bridge CFDictionaryRef)add_query, NULL);
        if (status == errSecDuplicateItem) {
            if (g_verbose) {
                printf("KEYCHAIN info add duplicate, deleting existing item\n");
                fflush(stdout);
            }
            delete_item(service, account);
            status = SecItemAdd((__bridge CFDictionaryRef)add_query, NULL);
        }
        BOOL added = (status == errSecSuccess);
        report("add", added, status_text(status));
        if (!added) {
            delete_item(service, account);
            printf("KEYCHAIN_SUMMARY pass=%d fail=%d\n", g_pass, g_fail);
            return 1;
        }

        // Step 2: copy and compare.
        NSMutableDictionary *copy_query = [base_query(service, account) mutableCopy];
        copy_query[(__bridge id)kSecReturnData] = @YES;
        copy_query[(__bridge id)kSecMatchLimit] = (__bridge id)kSecMatchLimitOne;

        CFTypeRef result = NULL;
        status = SecItemCopyMatching((__bridge CFDictionaryRef)copy_query, &result);
        BOOL copied = NO;
        NSString *copy_detail = nil;
        if (status != errSecSuccess) {
            copy_detail = status_text(status);
        } else if (result == NULL || CFGetTypeID(result) != CFDataGetTypeID()) {
            copy_detail = @"unexpected result type";
        } else {
            CFDataRef returned = (CFDataRef)result;
            CFIndex len = CFDataGetLength(returned);
            const UInt8 *bytes = CFDataGetBytePtr(returned);
            BOOL same = (len == (CFIndex)payload_data.length &&
                         memcmp(bytes, payload_data.bytes, payload_data.length) == 0);
            copied = same;
            copy_detail = [NSString stringWithFormat:@"status=0 len=%ld match=%s",
                           (long)len, same ? "yes" : "no"];
            if (!same) {
                copy_detail = [NSString stringWithFormat:@"%@ %@", status_text(status), copy_detail];
            }
        }
        if (result != NULL) {
            CFRelease(result);
            result = NULL;
        }
        report("copy", copied, copy_detail);
        if (!copied) {
            delete_item(service, account);
            printf("KEYCHAIN_SUMMARY pass=%d fail=%d\n", g_pass, g_fail);
            return 1;
        }

        // Step 3: delete.
        status = delete_item(service, account);
        BOOL deleted = (status == errSecSuccess);
        report("delete", deleted, status_text(status));
        if (!deleted) {
            printf("KEYCHAIN_SUMMARY pass=%d fail=%d\n", g_pass, g_fail);
            return 1;
        }

        // Step 4: absent.
        CFTypeRef absent_result = NULL;
        status = SecItemCopyMatching((__bridge CFDictionaryRef)copy_query, &absent_result);
        if (absent_result != NULL) {
            CFRelease(absent_result);
            absent_result = NULL;
        }
        BOOL absent = (status == errSecItemNotFound);
        report("absent", absent, status_text(status));
        if (!absent) {
            delete_item(service, account);
        }

        printf("KEYCHAIN_SUMMARY pass=%d fail=%d\n", g_pass, g_fail);
        return g_fail == 0 ? 0 : 1;
    }
}
