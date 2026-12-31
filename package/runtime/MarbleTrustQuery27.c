// SPDX-License-Identifier: BSD-2-Clause-Patent
#include <sys/param.h>
#include <sys/systm.h>
#include <sys/trust_caches.h>

// 24B119 AMFI passes the hash length. The output is written only on success.
__attribute__((used)) kern_return_t
native_ios27_query_trust_cache(TCQueryType_t type, const uint8_t *hash,
                              size_t length, TrustCacheQueryToken_t *output)
{
    TrustCacheQueryToken_t token = {0};
    kern_return_t result = query_trust_cache_with_length(type, hash, length, &token);
    if (result == KERN_SUCCESS && output) *output = token;
    return result;
}
