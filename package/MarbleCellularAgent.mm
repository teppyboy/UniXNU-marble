// SPDX-License-Identifier: BSD-2-Clause-Patent
// Board network service for the temporary iOS 27 system. SCDynamicStore is
// a system SPI on this target. Only this session's service keys are written.
#import <Foundation/Foundation.h>
#import <Network/Network.h>
#import <CoreTelephony/CTTelephonyNetworkInfo.h>
#import <CoreTelephony/CTSubscriberInfo.h>
#include <arpa/inet.h>
#include <dirent.h>
#include <fcntl.h>
#include <ifaddrs.h>
#include <net/if.h>
#include <netdb.h>
#include <signal.h>
#include <spawn.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/sysctl.h>
#include <sys/wait.h>
#include <unistd.h>
#include <grp.h>
#include "MarbleCellularService.h"
#include "MarbleCellularProbe.h"
extern "C" {
typedef const struct __SCDynamicStore *Store;
Store SCDynamicStoreCreateWithOptions(CFAllocatorRef,CFStringRef,CFDictionaryRef,void *,void *);
Boolean SCDynamicStoreSetMultiple(Store,CFDictionaryRef,CFArrayRef,CFArrayRef);
CFPropertyListRef SCDynamicStoreCopyValue(Store,CFStringRef);
int SCError(void);
extern const CFStringRef kSCDynamicStoreUseSessionKeys;
extern const CFStringRef kSCEntNetService;
extern const CFStringRef kSCPropNetServicePrimaryRank;
extern const CFStringRef kSCValNetServicePrimaryRankLast;
}
static NSString *const serviceID=@"60130F87-05D3-4D77-B852-E65898B33A18";
static NSString *const iface=@"pdp_ip0";
static NSString *serviceKey(NSString *entity) {
    return [NSString stringWithFormat:@"State:/Network/Service/%@/%@",serviceID,entity];
}
static NSString *ip(uint32_t value) {
    struct in_addr addr={htonl(value)};char buf[INET_ADDRSTRLEN];
    return inet_ntop(AF_INET,&addr,buf,sizeof buf)?[NSString stringWithUTF8String:buf]:nil;
}
static id copyValue(Store s,NSString *key) {
    return CFBridgingRelease(SCDynamicStoreCopyValue(s,(__bridge CFStringRef)key));
}
static uint32_t localAddress() {
    struct ifaddrs *items=nullptr;
    if (getifaddrs(&items)) return 0;
    uint32_t found=0;
    for (auto *i=items;i;i=i->ifa_next) {
        if (!i->ifa_addr || i->ifa_addr->sa_family!=AF_INET || strcmp(i->ifa_name,"pdp_ip0") ||
            (i->ifa_flags&(IFF_RUNNING|IFF_UP))!=(IFF_RUNNING|IFF_UP)) continue;
        auto *v=reinterpret_cast<const sockaddr_in *>(i->ifa_addr);
        found=ntohl(v->sin_addr.s_addr);break;
    }
    freeifaddrs(items);return found;
}
static bool matchingInterface(const MarbleCellConfig &c) {
    return c.active==1 && c.address && c.index &&
        c.mtu>=1280 && c.mtu<=1500 && if_nametoindex("pdp_ip0")==c.index && localAddress()==c.address;
}
static NSDictionary *serviceValues(const MarbleCellConfig &c) {
    NSMutableDictionary *ipv4=[NSMutableDictionary dictionaryWithDictionary:@{
        @"InterfaceName":iface,
        @"Addresses":@[ip(c.address)]
    }];
    if (c.mask) ipv4[@"SubnetMasks"]=@[ip(c.mask)];
    if (c.gateway) {
        NSString *gw=ip(c.gateway);
        ipv4[@"DestAddresses"]=@[gw];
        ipv4[@"Router"]=gw;
    }
    NSMutableDictionary *values=[NSMutableDictionary dictionaryWithDictionary:@{
        serviceKey((__bridge NSString *)kSCEntNetService):
            @{(__bridge NSString *)kSCPropNetServicePrimaryRank:(__bridge NSString *)kSCValNetServicePrimaryRankLast},
        serviceKey(@"IPv4"):ipv4
    }];
    NSMutableArray *dns=[NSMutableArray array];
    if (c.dns1) [dns addObject:ip(c.dns1)];
    if (c.dns2 && c.dns2!=c.dns1) [dns addObject:ip(c.dns2)];
    if (dns.count) values[serviceKey(@"DNS")]=@{@"InterfaceName":iface,@"ServerAddresses":dns};
    return values;
}
static int readConfig(MarbleCellConfig &c) {
    size_t n=sizeof c;c={};
    if (sysctlbyname(MARBLE_NET_CONFIG,&c,&n,nullptr,0)) return errno;
    return n==sizeof c && c.version==MARBLE_NET_VERSION?0:EPROTO;
}
static void report(MarbleCellReport &r) {
    if (sysctlbyname(MARBLE_NET_REPORT,nullptr,nullptr,&r,sizeof r)) {
        static bool seen=false;
        if (!seen) {fprintf(stderr,"cellular report error %d\n",errno);seen=true;}
    }
}
static int primaryInterface(id dict) {
    if (![dict isKindOfClass:NSDictionary.class]) return 0;
    NSString *name=dict[@"PrimaryInterface"];
    return [name isEqual:iface]?1:([name isEqual:@"en0"]?2:(name?3:0));
}
static void observe(Store s,NSDictionary *values,MarbleCellReport &r) {
    bool exact=true;
    for (NSString *key in values) {
        if (![copyValue(s,key) isEqual:values[key]]) exact=false;
    }
    r.readback=exact;
    id global=copyValue(s,@"State:/Network/Global/IPv4");
    r.primary=primaryInterface(global);
    r.service_primary=r.primary && [global[@"PrimaryService"] isEqual:serviceID];
    NSDictionary *dnsEntry=values[serviceKey(@"DNS")];
    if (dnsEntry) {
        id dns=copyValue(s,@"State:/Network/Global/DNS");
        r.dns_match=[dns isKindOfClass:NSDictionary.class] &&
            [dns[@"ServerAddresses"] isEqual:dnsEntry[@"ServerAddresses"]];
    } else {
        r.dns_match=0;
    }
}
// Read the public interface from a separate, unprivileged process. Only
// publish aggregate service counts and the standardized RAT, never keys.
static int radioReport(bool asStatus=false,bool countSubscribers=false) {
    alarm(12);
    if (setgroups(0,nullptr) || setgid(501) || setuid(501) || geteuid()!=501 || getuid()!=501) return 10;
    @autoreleasepool {
        CTTelephonyNetworkInfo *info=[CTTelephonyNetworkInfo new];
        for (int i=0;i<3;++i) {
            [[NSRunLoop currentRunLoop] runUntilDate:[NSDate dateWithTimeIntervalSinceNow:1.0]];
            NSDictionary<NSString *,NSString *> *services=info.serviceCurrentRadioAccessTechnology;
            NSString *active=info.dataServiceIdentifier;
            NSString *rat=active.length ? services[active] : nil;
            if (countSubscribers) {
                // This is separate from the per-RAT dictionary. Never ask a
                // subscriber for its identifier, carrier token or phone number.
                if (i<2) continue;
                NSArray<CTSubscriber *> *lines=[CTSubscriberInfo subscribers];
                printf("CoreTelephony subscribers=%ld services=%ld selected=%d matched=%d\n",
                       lines?(long)lines.count:-1L,services?(long)services.count:-1L,
                       active.length>0,rat.length>0);
                return lines?0:2;
            }
            if (asStatus) {
                if (!rat.length && i<2) continue;
                const int code=[rat isEqual:CTRadioAccessTechnologyLTE]?1:
                    [rat isEqual:CTRadioAccessTechnologyNRNSA]?2:
                    [rat isEqual:CTRadioAccessTechnologyNR]?3:(rat.length?4:0);
                // Only aggregate public values cross the child boundary.
                return 0x80 | int(MIN(services.count,7UL)) | (active.length?8:0) | (code<<4);
            }
            const char *name=[rat isEqual:CTRadioAccessTechnologyNR]?"NR":
                [rat isEqual:CTRadioAccessTechnologyNRNSA]?"NRNSA":
                [rat isEqual:CTRadioAccessTechnologyLTE]?"LTE":(rat.length?"other":"none");
            printf("CoreTelephony services=%lu selected=%d rat=%s\n",
                   (unsigned long)services.count,active.length>0,name);
            if (rat.length) return 0;
        }
    }
    return 2;
}
// Sampling is read-only and can never alter
// routing. Reject a completed observation from a previous session or wake.
static void observeRadio(const MarbleCellConfig &c, MarbleCellReport &r) {
    static pid_t child=0;
    static uint32_t wake=0, generation=0, rat=0;
    static bool sampled=false;
    static int next=10;
    if (child) {
        int status=0;
        const pid_t rc=waitpid(child,&status,WNOHANG);
        if (!rc || (rc<0 && errno==EINTR)) return;
        child=0;
        if (!r.config_error && wake==c.wake && generation==c.generation && rat==c.rat) {
            const int code=(rc>0 && WIFEXITED(status))?WEXITSTATUS(status):-1;
            r.ct_services=r.ct_selected=r.ct_rat=-1;
            r.ct_status=EPROTO;
            if (code>=128 && code<208) {
                r.ct_services=code&7; r.ct_selected=(code>>3)&1; r.ct_rat=(code>>4)&7;
                r.ct_status=0;
                sampled=true;
            }
            ++r.ct_samples;
            r.ct_at_read=r.reads; r.ct_wake=int(wake); r.ct_generation=int(generation);
            next=r.reads+25;
        } else next=r.reads+2;
    }
    if (r.config_error || r.reads<next) return;
    if (sampled && wake==c.wake && generation==c.generation && rat==c.rat) return;
    char path[]="/usr/libexec/marble-cellular",arg[]="--radio-status";
    char *args[]={path,arg,nullptr},*env[]={nullptr};
    wake=c.wake; generation=c.generation; rat=c.rat; sampled=false;
    pid_t pid=0;
    const int error=posix_spawn(&pid,path,nullptr,nullptr,args,env);
    if (!error) child=pid;
    else { r.ct_status=error; next=r.reads+25; }
}
static bool isIconCacheName(NSString *name) {
    NSString *low = name.lowercaseString;
    return [low containsString:@"iconscache"] ||
           [low containsString:@"iconcache"] ||
           [low containsString:@"iconservices"] ||
           [low hasSuffix:@".isdata"] ||
           [low hasSuffix:@".iconscache"];
}
static void clearDirTree(NSFileManager *fm, NSString *dir, unsigned long &removed, unsigned long &failed) {
    BOOL isDir = NO;
    if (![fm fileExistsAtPath:dir isDirectory:&isDir] || !isDir) return;
    NSArray<NSString *> *items = [fm contentsOfDirectoryAtPath:dir error:nil];
    for (NSString *name in items) {
        NSString *path = [dir stringByAppendingPathComponent:name];
        if ([fm removeItemAtPath:path error:nil]) {
            ++removed;
        } else {
            ++failed;
        }
    }
}
static void scanForIconCaches(NSFileManager *fm, NSString *root, int depth,
                              unsigned long &removed, unsigned long &failed,
                              NSMutableArray<NSString *> *hits) {
    if (depth < 0) return;
    BOOL isDir = NO;
    if (![fm fileExistsAtPath:root isDirectory:&isDir] || !isDir) return;
    NSArray<NSString *> *items = [fm contentsOfDirectoryAtPath:root error:nil];
    for (NSString *name in items) {
        NSString *path = [root stringByAppendingPathComponent:name];
        if (isIconCacheName(name)) {
            [hits addObject:path];
            BOOL subDir = NO;
            if ([fm fileExistsAtPath:path isDirectory:&subDir] && subDir) {
                clearDirTree(fm, path, removed, failed);
            } else {
                if ([fm removeItemAtPath:path error:nil]) ++removed;
                else ++failed;
            }
            continue;
        }
        if (depth > 0) {
            NSDictionary *attrs = [fm attributesOfItemAtPath:path error:nil];
            if ([attrs[NSFileType] isEqual:NSFileTypeDirectory]) {
                scanForIconCaches(fm, path, depth - 1, removed, failed, hits);
            }
        }
    }
}
static unsigned long signalProcessByName(const char *target) {
    int mib[4] = {CTL_KERN, KERN_PROC, KERN_PROC_ALL, 0};
    size_t len = 0;
    if (sysctl(mib, 4, nullptr, &len, nullptr, 0) != 0 || len == 0) return 0;
    size_t cap = len + 4096;
    char *buf = static_cast<char *>(malloc(cap));
    if (!buf) return 0;
    len = cap;
    unsigned long signaled = 0;
    if (sysctl(mib, 4, buf, &len, nullptr, 0) == 0) {
        size_t count = len / sizeof(struct kinfo_proc);
        auto *procs = reinterpret_cast<struct kinfo_proc *>(buf);
        size_t tlen = strlen(target);
        if (tlen > MAXCOMLEN) tlen = MAXCOMLEN;
        for (size_t i = 0; i < count; ++i) {
            if (procs[i].kp_proc.p_pid > 1 &&
                strncmp(procs[i].kp_proc.p_comm, target, tlen) == 0 &&
                (tlen == MAXCOMLEN || procs[i].kp_proc.p_comm[tlen] == '\0')) {
                if (kill(procs[i].kp_proc.p_pid, SIGTERM) == 0) ++signaled;
            }
        }
    }
    free(buf);
    return signaled;
}
static void rebuildIconCacheOnce() {
    const char *stamp = "/private/var/root/.iconcache-rebuilt-v2";
    int fd = open(stamp, O_WRONLY | O_CREAT | O_EXCL, 0644);
    if (fd < 0) return;
    unsigned long removed = 0, failed = 0, containers = 0;
    NSMutableArray<NSString *> *hits = [NSMutableArray new];
    @autoreleasepool {
        NSFileManager *fm = [NSFileManager defaultManager];
        NSArray<NSString *> *containerRoots = @[
            @"/private/var/containers/Shared/SystemGroup",
            @"/private/var/containers/Data/System",
        ];
        for (NSString *croot in containerRoots) {
            NSArray<NSString *> *uuids = [fm contentsOfDirectoryAtPath:croot error:nil];
            for (NSString *u in uuids) {
                NSString *cdir = [croot stringByAppendingPathComponent:u];
                NSString *metaPath = [cdir stringByAppendingPathComponent:
                    @".com.apple.mobile_container_manager.metadata.plist"];
                NSDictionary *meta = [NSDictionary dictionaryWithContentsOfFile:metaPath];
                NSString *ident = [meta[@"MCMMetadataIdentifier"] isKindOfClass:NSString.class]
                    ? meta[@"MCMMetadataIdentifier"] : @"";
                if ([ident.lowercaseString containsString:@"icon"] ||
                    [u.lowercaseString containsString:@"icon"]) {
                    ++containers;
                    [hits addObject:[NSString stringWithFormat:@"container:%@(%@)", u, ident]];
                    clearDirTree(fm, [cdir stringByAppendingPathComponent:@"Library/Caches"], removed, failed);
                    clearDirTree(fm, [cdir stringByAppendingPathComponent:@"tmp"], removed, failed);
                }
            }
        }
        NSArray<NSString *> *directDirs = @[
            @"/private/var/containers/Shared/SystemGroup/systemgroup.com.apple.lsd.iconscache/Library/Caches/com.apple.IconsCache",
            @"/private/var/mobile/Library/Caches/com.apple.IconsCache",
            @"/private/var/mobile/Library/Caches/com.apple.iconservices",
            @"/private/var/mobile/Library/Caches/com.apple.iconservices.store",
            @"/private/var/mobile/Library/Caches/com.apple.SpringBoard/IconCache",
            @"/private/var/db/com.apple.iconservices",
            @"/private/var/tmp/com.apple.iconservices",
        ];
        for (NSString *d in directDirs) {
            BOOL isDir = NO;
            if ([fm fileExistsAtPath:d isDirectory:&isDir] && isDir) {
                [hits addObject:d];
                clearDirTree(fm, d, removed, failed);
            }
        }
        scanForIconCaches(fm, @"/private/var/mobile/Library/Caches", 3, removed, failed, hits);
        scanForIconCaches(fm, @"/private/var/containers/Shared/SystemGroup", 4, removed, failed, hits);
        scanForIconCaches(fm, @"/private/var/containers/Data/System", 4, removed, failed, hits);
        scanForIconCaches(fm, @"/private/var/db", 2, removed, failed, hits);
    }
    unsigned long sigIs = signalProcessByName("iconservicesagent");
    unsigned long sigLsd = signalProcessByName("lsd");
    unsigned long sigSb = signalProcessByName("SpringBoard");
    NSMutableString *msg = [NSMutableString stringWithFormat:
        @"marble-iconcache-rebuild containers=%lu removed=%lu failed=%lu sig_is=%lu sig_lsd=%lu sig_sb=%lu\n",
        containers, removed, failed, sigIs, sigLsd, sigSb];
    for (NSString *h in hits) {
        if (msg.length > 3800) break;
        [msg appendFormat:@"  hit=%@\n", h];
    }
    const char *utf8 = msg.UTF8String;
    if (utf8) {
        size_t n = strlen(utf8);
        (void)write(fd, utf8, n);
        int cfd = open("/dev/console", O_WRONLY | O_NOCTTY);
        if (cfd >= 0) { (void)write(cfd, utf8, n); close(cfd); }
        fprintf(stderr, "%s", utf8);
    }
    close(fd);
}
// Explicit, size-bounded cellular probe even when Wi-Fi owns the default route.
static void readCellularResponse(nw_connection_t connection, NSMutableData *buffer,
                                 dispatch_semaphore_t done) {
    nw_connection_receive(connection,1,65536,^(dispatch_data_t chunk,
        nw_content_context_t, bool complete, nw_error_t error) {
        if (chunk) dispatch_data_apply(chunk, ^bool(dispatch_data_t,size_t,const void *data,size_t size) {
            [buffer appendBytes:data length:size]; return true;
        });
        if (error || complete || buffer.length>6065536) dispatch_semaphore_signal(done);
        else readCellularResponse(connection,buffer,done);
    });
}
static int boundCellularDownload(bool alternate) {
    @autoreleasepool {
        MarbleCellConfig c{};
        if (readConfig(c) || !matchingInterface(c)) return 2;
        auto params=nw_parameters_create_secure_tcp(NW_PARAMETERS_DEFAULT_CONFIGURATION,
                                                     NW_PARAMETERS_DEFAULT_CONFIGURATION);
        nw_parameters_set_required_interface_type(params,nw_interface_type_cellular);
        const char *host=alternate ? "devtools.qiniu.com" : "mirrors.aliyun.com";
        auto endpoint=nw_endpoint_create_host(host,"443");
        auto conn=nw_connection_create(endpoint,params);
        auto queue=dispatch_queue_create("marble.cellular.probe",DISPATCH_QUEUE_SERIAL);
        nw_connection_set_queue(conn,queue);
        auto done=dispatch_semaphore_create(0);
        NSMutableData *buffer=[NSMutableData data];
        const char *path=alternate ? "/linux/amd64/qrsctl" :
            "/ubuntu/dists/noble/universe/binary-amd64/Packages.xz";
        char request[512];
        int len=snprintf(request,sizeof(request),"GET %s HTTP/1.1\r\nHost: %s\r\n"
            "User-Agent: marble-cellular/1.0\r\nAccept: */*\r\nRange: bytes=0-5999999\r\n"
            "Connection: close\r\n\r\n",path,host);
        if (len<=0 || size_t(len)>=sizeof(request)) return 2;
        auto payload=dispatch_data_create(request,size_t(len),queue,DISPATCH_DATA_DESTRUCTOR_DEFAULT);
        double start=NSProcessInfo.processInfo.systemUptime;
        nw_connection_start(conn);
        nw_connection_send(conn,payload,NW_CONNECTION_DEFAULT_MESSAGE_CONTEXT,true,^(nw_error_t err) {
            if (err) dispatch_semaphore_signal(done);
            else readCellularResponse(conn,buffer,done);
        });
        long expired=dispatch_semaphore_wait(done,dispatch_time(DISPATCH_TIME_NOW,30*NSEC_PER_SEC));
        nw_connection_cancel(conn);
        if (expired) return 3;
        double elapsed=NSProcessInfo.processInfo.systemUptime-start;
        NSData *sep=[NSData dataWithBytes:"\r\n\r\n" length:4];
        NSRange pos=[buffer rangeOfData:sep options:0 range:NSMakeRange(0,buffer.length)];
        if (pos.location==NSNotFound || pos.location<12 || memcmp(buffer.bytes,"HTTP/1.1 206",12)) {
            printf("cellular response bytes=%lu status=%.12s\n",(unsigned long)buffer.length,
                   buffer.length>=12 ? (const char *)buffer.bytes : "unavailable");
            return 4;
        }
        size_t bytes=buffer.length-NSMaxRange(pos);
        printf("cellular HTTP=206 bytes=%zu seconds=%.3f Mbps=%.2f\n",bytes,elapsed,bytes*8e-6/elapsed);
        return bytes==6000000 ? 0 : 5;
    }
}
// Opt-in five-stream test. Discard payloads as they arrive and count only
// successful partial responses. No background traffic or local downloads.
struct CellSource { const char *host, *path; };
static const CellSource cellSources[] = {
    {"mirrors.aliyun.com","/ubuntu/dists/noble/universe/binary-amd64/Packages.xz"},
    {"devtools.qiniu.com","/linux/amd64/qrsctl"},
    {"cdn.aixifan.com","/downloads/AcfunLive-Setup-1.9.0.200-ReleaseX64_6d5c40.exe"},
    {"gw.alipayobjects.com","/os/volans-demo/93211a67-0eed-40ff-8a48-f6c137a88781/MiniProgramStudio-3.1.3.exe"},
    {"devtools.qiniu.com","/qdoractl-darwin-amd64-0.4.6"}
};
static void cellReceive(nw_connection_t conn, NSMutableData *header, uint64_t *bytes,
                        dispatch_group_t pending, unsigned limit) {
    nw_connection_receive(conn,1,65536,^(dispatch_data_t data,nw_content_context_t,
                                         bool complete,nw_error_t error) {
        __block bool failed=false;
        if (data) dispatch_data_apply(data,^bool(dispatch_data_t,size_t,const void *ptr,size_t len){
            if (!header.length || *bytes==UINT64_MAX) {
                [header appendBytes:ptr length:len];
                NSData *sep=[NSData dataWithBytes:"\r\n\r\n" length:4];
                NSRange pos=[header rangeOfData:sep options:0 range:NSMakeRange(0,header.length)];
                if (pos.location==NSNotFound) {
                    failed=header.length>16384;
                    return !failed;
                }
                if (pos.location<12 || memcmp(header.bytes,"HTTP/1.1 206",12)) {
                    failed=true;
                    return false;
                }
                *bytes=header.length-NSMaxRange(pos);
            } else *bytes+=len;
            return true;
        });
        if (failed || complete || error || (*bytes!=UINT64_MAX && *bytes>=limit)) {
            nw_connection_cancel(conn);
            dispatch_group_leave(pending);
        } else cellReceive(conn,header,bytes,pending,limit);
    });
}
static int cellParallel() {
    @autoreleasepool {
        MarbleCellConfig c{};
        if (readConfig(c) || !matchingInterface(c)) return 2;
        auto queue=dispatch_queue_create("marble.cellular.streams",DISPATCH_QUEUE_SERIAL);
        auto pending=dispatch_group_create();
        constexpr unsigned streams=5, limit=24000000;
        // State outlives cancellation callbacks on timeout.
        NSMutableData *state=[NSMutableData dataWithLength:streams*sizeof(uint64_t)];
        auto counters=static_cast<uint64_t *>(state.mutableBytes);
        memset(counters,0xff,state.length);
        nw_connection_t conns[streams]={};
        char requests[streams][512];
        size_t requestLens[streams]={};
        for (unsigned i=0;i<streams;++i) {
            const auto &src=cellSources[i];
            int n=snprintf(requests[i],sizeof requests[i],"GET %s HTTP/1.1\r\nHost: %s\r\n"
                "Range: bytes=0-%u\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n",
                src.path,src.host,limit-1);
            if (n<=0 || size_t(n)>=sizeof requests[i]) return 2;
            requestLens[i]=size_t(n);
        }
        double start=NSProcessInfo.processInfo.systemUptime;
        for (unsigned i=0;i<streams;++i) {
            const auto &src=cellSources[i];
            auto params=nw_parameters_create_secure_tcp(NW_PARAMETERS_DEFAULT_CONFIGURATION,
                                                         NW_PARAMETERS_DEFAULT_CONFIGURATION);
            nw_parameters_set_required_interface_type(params,nw_interface_type_cellular);
            auto conn=nw_connection_create(nw_endpoint_create_host(src.host,"443"),params);
            conns[i]=conn;
            nw_connection_set_queue(conn,queue);
            auto payload=dispatch_data_create(requests[i],requestLens[i],queue,DISPATCH_DATA_DESTRUCTOR_DEFAULT);
            dispatch_group_enter(pending);
            nw_connection_start(conn);
            nw_connection_send(conn,payload,NW_CONNECTION_DEFAULT_MESSAGE_CONTEXT,true,^(nw_error_t err){
                if (err) dispatch_group_leave(pending);
                else cellReceive(conn,[NSMutableData data],static_cast<uint64_t *>(state.mutableBytes)+i,pending,limit);
            });
        }
        double t[64]={},peak=0,elapsed=0;
        uint64_t values[64]={};
        unsigned idx=0,first=0,warm=0;
        for (idx=1;idx<64;++idx) {
            bool complete=!dispatch_group_wait(pending,dispatch_time(DISPATCH_TIME_NOW,200*NSEC_PER_MSEC));
            __block uint64_t sum=0;
            dispatch_sync(queue,^{
                for (unsigned i=0;i<streams;++i)
                    if (counters[i]!=UINT64_MAX) sum+=counters[i];
            });
            values[idx]=sum;
            elapsed=t[idx]=NSProcessInfo.processInfo.systemUptime-start;
            if (elapsed>=2 && !warm) warm=first=idx;
            if (warm) {
                while (first+1<idx && elapsed-t[first+1]>=1) ++first;
                if (elapsed-t[first]>=1) {
                    double speed=8e-6*(sum-values[first])/(elapsed-t[first]);
                    if (speed>peak) peak=speed;
                }
            }
            if (complete || elapsed>=12) break;
        }
        if (idx==64) --idx;
        for (auto conn:conns) nw_connection_cancel(conn);
        if (dispatch_group_wait(pending,dispatch_time(DISPATCH_TIME_NOW,5*NSEC_PER_SEC))) {
            fprintf(stderr,"cellular parallel cancel wait timed out\n");
        }
        unsigned ok=0;
        for (unsigned i=0;i<streams;++i) {
            if (counters[i]!=UINT64_MAX && counters[i]) ++ok;
            printf("%s bytes=%llu\n",cellSources[i].host,counters[i]==UINT64_MAX ? 0ull : counters[i]);
        }
        printf("streams=%u bytes=%llu elapsed=%.3f overall_Mbps=%.2f ",ok,values[idx],elapsed,
               values[idx]*8e-6/elapsed);
        if (peak>0) printf("steady_Mbps=%.2f peak_1s_Mbps=%.2f\n",
            (values[idx]-values[warm])*8e-6/(elapsed-t[warm]),peak);
        else printf("window=short\n");
        return ok>=2 ? 0 : 4;
    }
}
// Explicit diagnostic only. The launchd service never initiates a transfer.
static int cellularDownload(bool domestic) {
    @autoreleasepool {
        MarbleCellConfig c{};
        if (readConfig(c) || !matchingInterface(c)) return 2;
        struct ifaddrs *list=nullptr;
        if (getifaddrs(&list)) return 2;
        bool wifi=false;
        for (auto *p=list;p;p=p->ifa_next)
            if (!strcmp(p->ifa_name,"en0") && (p->ifa_flags & IFF_RUNNING)) wifi=true;
        freeifaddrs(list);
        if (wifi) return 2;
        auto config=[NSURLSessionConfiguration ephemeralSessionConfiguration];
        config.timeoutIntervalForResource=30;
        config.URLCache=nil;
        config.HTTPShouldSetCookies=NO;
        auto session=[NSURLSession sessionWithConfiguration:config];
        auto url=[NSURL URLWithString:domestic
            ? @"https://mirrors.aliyun.com/ubuntu/dists/noble/universe/binary-amd64/Packages.xz"
            : @"https://speed.cloudflare.com/__down?bytes=6000000"];
        auto request=[NSMutableURLRequest requestWithURL:url];
        if (domestic) [request setValue:@"bytes=0-5999999" forHTTPHeaderField:@"Range"];
        auto done=dispatch_semaphore_create(0);
        __block int result=1;
        const double start=NSProcessInfo.processInfo.systemUptime;
        auto task=[session dataTaskWithRequest:request completionHandler:^(NSData *data,NSURLResponse *response,NSError *error) {
            const double elapsed=NSProcessInfo.processInfo.systemUptime-start;
            NSInteger status=[(NSHTTPURLResponse *)response statusCode];
            printf("HTTP=%ld error=%ld bytes=%lu seconds=%.3f Mbps=%.2f\n",(long)status,(long)error.code,
                   (unsigned long)data.length,elapsed,data.length*8e-6/elapsed);
            result=(!error && status==(domestic?206:200) && data.length==6000000)?0:1;
            dispatch_semaphore_signal(done);
        }];
        [task resume];
        long expired=dispatch_semaphore_wait(done,dispatch_time(DISPATCH_TIME_NOW,35*NSEC_PER_SEC));
        [session invalidateAndCancel];
        return expired?3:result;
    }
}
int main(int argc,char **argv) {
    if (argc==2 && !strcmp(argv[1],"--download-parallel")) return cellParallel();
    if (argc==2 && !strcmp(argv[1],"--download-bound")) return boundCellularDownload(false);
    if (argc==2 && !strcmp(argv[1],"--download-qiniu")) return boundCellularDownload(true);
    if (argc==2 && !strcmp(argv[1],"--download-test")) return cellularDownload(false);
    if (argc==2 && !strcmp(argv[1],"--download-test-cn")) return cellularDownload(true);
    signal(SIGPIPE,SIG_IGN);
    if (argc==2 && !strcmp(argv[1],"--radio")) return radioReport();
    if (argc==2 && !strcmp(argv[1],"--subscriptions")) return radioReport(false,true);
    if (argc==2 && !strcmp(argv[1],"--radio-status")) return radioReport(true);
    const bool networkOnly = argc == 2 && !strcmp(argv[1], "--network-only");
    if ((!networkOnly && argc != 1) || geteuid() != 0) return 1;
    if (!networkOnly) rebuildIconCacheOnce();
    MarbleCellReport r={};r.version=MARBLE_NET_VERSION;
    Store s=nullptr;NSDictionary *values=nil;
    int retry=0;
    for (;;) {
        @autoreleasepool {
            MarbleCellConfig c={};
            r.config_error=readConfig(c);++r.reads;
            r.active=!r.config_error && c.active;
            r.interface_ok=r.active && matchingInterface(c);
            if (s && (!r.interface_ok || uint32_t(r.generation)!=c.generation)) {
                // Per-session keys vanish with the store even on exit.
                CFRelease(s);s=nullptr;values=nil;
                ++r.withdrawals;r.store=r.posted=r.readback=0;
                r.primary=r.service_primary=r.dns_match=r.verified=0;retry=0;
            }
            r.generation=int(c.generation);
            if (!s && r.interface_ok && retry<=0) {
                NSDictionary *options=@{(__bridge NSString *)kSCDynamicStoreUseSessionKeys:@YES};
                s=SCDynamicStoreCreateWithOptions(nullptr,CFSTR("org.unixnu.marble.cellular"),
                      (__bridge CFDictionaryRef)options,nullptr,nullptr);
                r.store=s!=nullptr;
                if (s) {
                    values=serviceValues(c);
                    bool freeKeys=true;
                    for (NSString *key in values) if (copyValue(s,key)) freeKeys=false;
                    r.posted=freeKeys && SCDynamicStoreSetMultiple(s,(__bridge CFDictionaryRef)values,nullptr,nullptr);
                    r.post_error=r.posted?0:(freeKeys?SCError():EEXIST);
                    if (!r.posted) {CFRelease(s);s=nullptr;values=nil;}
                } else r.post_error=SCError();
                retry=10;
            }
            if (retry>0) --retry;
            if (s && r.posted) {
                observe(s,values,r);
                if (!r.readback && !retry) {
                    CFRelease(s);s=nullptr;values=nil;r.posted=0;r.store=0;retry=3;
                }
            }
            observeRadio(c,r);
            report(r);
        }
        sleep(1);
    }
}
