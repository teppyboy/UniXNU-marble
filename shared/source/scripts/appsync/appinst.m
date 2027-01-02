// SPDX-License-Identifier: GPL-3.0-or-later
// Installs an IPA through MobileInstallation/InstallCoordination (iOS 27).
#import <Foundation/Foundation.h>
#import <dispatch/dispatch.h>
#import <dlfcn.h>

@interface MIInstallOptions : NSObject
- (instancetype)initWithLegacyOptionsDictionary:(NSDictionary *)options;
@end

@interface IXAppInstallCoordinator : NSObject
+ (void)installApplication:(NSURL *)url consumeSource:(BOOL)consume
                   options:(MIInstallOptions *)options
       legacyProgressBlock:(void (^)(NSDictionary *))progress
                completion:(void (^)(NSString *, NSError *))completion;
@end

static void print_error(NSError *error) {
    for (NSUInteger i = 0; error && i < 5; ++i) {
        fprintf(stderr, "unixnu-appinst: %s\n", error.localizedDescription.UTF8String);
        fprintf(stderr, "unixnu-appinst:   %s code=%ld\n",
                error.domain.UTF8String, (long)error.code);
        error = error.userInfo[NSUnderlyingErrorKey];
    }
}

int main(int argc, const char **argv) {
    @autoreleasepool {
        if (argc != 2 && argc != 3) {
            fprintf(stderr, "usage: unixnu-appinst [BUNDLE_ID] FILE.ipa\n");
            return 2;
        }
        NSString *bundleID = argc == 3 ? @(argv[1]) : nil;
        NSString *ipaPath = @(argv[argc - 1]);
        dlopen("/System/Library/PrivateFrameworks/MobileInstallation.framework/MobileInstallation", RTLD_NOW);
        dlopen("/System/Library/PrivateFrameworks/InstallCoordination.framework/InstallCoordination", RTLD_NOW);
        Class coordinator = NSClassFromString(@"IXAppInstallCoordinator");
        Class optionClass = NSClassFromString(@"MIInstallOptions");
        if (![coordinator respondsToSelector:@selector(installApplication:consumeSource:options:legacyProgressBlock:completion:)] ||
            ![optionClass instancesRespondToSelector:@selector(initWithLegacyOptionsDictionary:)]) {
            fprintf(stderr, "unixnu-appinst: InstallCoordination SPI unavailable\n");
            return 3;
        }
        NSFileManager *files = NSFileManager.defaultManager;
        NSString *directory = [NSTemporaryDirectory() stringByAppendingPathComponent:NSUUID.UUID.UUIDString];
        NSError *error = nil;
        if (![files createDirectoryAtPath:directory withIntermediateDirectories:NO
            attributes:@{NSFilePosixPermissions: @0755} error:&error]) {
            print_error(error);
            return 4;
        }
        NSString *copy = [directory stringByAppendingPathComponent:@"install.ipa"];
        __block NSString *installedID = nil;
        __block NSError *installError = nil;
        __block BOOL finished = NO;
        // MobileInstallation consumes the input; keep the caller's IPA intact.
        if (![files copyItemAtPath:ipaPath toPath:copy error:&error]) {
            print_error(error);
            [files removeItemAtPath:directory error:NULL];
            return 4;
        }
        NSMutableDictionary *legacy = [NSMutableDictionary dictionaryWithObject:@"User"
                                                                          forKey:@"ApplicationType"];
        if (bundleID.length) legacy[@"CFBundleIdentifier"] = bundleID;
        id options = [[optionClass alloc] initWithLegacyOptionsDictionary:legacy];
        dispatch_semaphore_t sem = dispatch_semaphore_create(0);
        @try {
            [coordinator installApplication:[NSURL fileURLWithPath:copy]
                              consumeSource:NO
                                    options:options
                        legacyProgressBlock:nil
                                 completion:^(NSString *identifier, NSError *completionError) {
                installedID = [identifier copy];
                installError = completionError;
                finished = YES;
                dispatch_semaphore_signal(sem);
            }];
            if (dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, 300LL * NSEC_PER_SEC)) != 0) {
                fprintf(stderr, "unixnu-appinst: installation timed out\n");
            }
        } @catch (NSException *exception) {
            fprintf(stderr, "unixnu-appinst: install exception: %s\n",
                    exception.reason ? exception.reason.UTF8String : exception.name.UTF8String);
            installError = [NSError errorWithDomain:@"org.unixnu.appinst" code:1
                                           userInfo:@{NSLocalizedDescriptionKey: exception.reason ?: exception.name}];
            finished = YES;
        } @finally {
            [files removeItemAtPath:directory error:NULL];
        }
        if (!finished) return 1;
        if (installError) {
            print_error(installError);
            return 1;
        }
        if (!installedID.length) {
            fprintf(stderr, "unixnu-appinst: installation returned no bundle identifier\n");
            return 1;
        }
        if (bundleID.length && ![installedID isEqualToString:bundleID]) {
            fprintf(stderr, "unixnu-appinst: installed %s, expected %s\n",
                    installedID.UTF8String, bundleID.UTF8String);
            return 1;
        }
        fprintf(stdout, "Installed %s\n", installedID.UTF8String);
        return 0;
    }
}
