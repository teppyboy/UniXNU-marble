/* SPDX-License-Identifier: BSD-2-Clause-Patent */
/* Freestanding parser/validator for the NOVRLY01 composable overlay registry.
 * Mirrors NGPUADD2 validation discipline: full bounds check before use, no
 * dynamic allocation, no path traversal, and exact total byte length check. */
#ifndef MARBLE_OVERLAY_REGISTRY_H
#define MARBLE_OVERLAY_REGISTRY_H

#include <stdbool.h>
#include <stdint.h>
#include <string.h>

#define MARBLE_OVERLAY_MAGIC        "NOVRLY01"
#define MARBLE_OVERLAY_VERSION      1u
#define MARBLE_OVERLAY_MAX_FEATURES 32u
#define MARBLE_OVERLAY_MAX_MOUNTS   8u
#define MARBLE_OVERLAY_MAX_PROBES   4u
#define MARBLE_OVERLAY_MAX_REQUIRES 8u
#define MARBLE_OVERLAY_MAX_STR      160u

#define MARBLE_OVERLAY_FLAG_DEFAULT_ON    (1u << 0)
#define MARBLE_OVERLAY_FLAG_REPLACE_OWNER (1u << 1)
#define MARBLE_OVERLAY_MOUNT_UNION        (1u << 0)

struct MarbleOverlayMount {
	const char *source;
	uint16_t source_len;
	const char *target;
	uint16_t target_len;
	uint32_t flags;
	uint32_t probe_count;
	const char *probes[MARBLE_OVERLAY_MAX_PROBES];
	uint16_t probe_lens[MARBLE_OVERLAY_MAX_PROBES];
};

struct MarbleOverlayFeature {
	const char *id;
	uint16_t id_len;
	uint16_t priority;
	uint32_t flags;
	const char *arg_name;
	uint16_t arg_name_len;
	uint32_t arg_value;
	uint64_t budget_bytes;
	uint32_t mount_count;
	struct MarbleOverlayMount mounts[MARBLE_OVERLAY_MAX_MOUNTS];
	uint32_t require_count;
	const char *requires[MARBLE_OVERLAY_MAX_REQUIRES];
	uint16_t require_lens[MARBLE_OVERLAY_MAX_REQUIRES];
};

struct MarbleOverlayRegistry {
	uint32_t count;
	struct MarbleOverlayFeature features[MARBLE_OVERLAY_MAX_FEATURES];
};

static inline uint16_t marble_ov_u16(const uint8_t *p)
{
	uint16_t v = 0;
	memcpy(&v, p, sizeof(v));
	return v;
}

static inline uint32_t marble_ov_u32(const uint8_t *p)
{
	uint32_t v = 0;
	memcpy(&v, p, sizeof(v));
	return v;
}

static inline uint64_t marble_ov_u64(const uint8_t *p)
{
	uint64_t v = 0;
	memcpy(&v, p, sizeof(v));
	return v;
}

static inline bool marble_ov_read_str(const uint8_t *buf, uint64_t total, uint64_t *pos,
                                      uint16_t min_len, uint16_t max_len,
                                      const char **out, uint16_t *out_len)
{
	if (total - *pos < 2u) return false;
	uint16_t len = marble_ov_u16(buf + *pos);
	*pos += 2u;
	if (len < min_len || len > max_len || total - *pos < len) return false;
	const char *s = (const char *)(buf + *pos);
	for (uint16_t i = 0; i < len; ++i) {
		if (s[i] == '\0') return false;
	}
	*out = s;
	*out_len = len;
	*pos += len;
	return true;
}

static inline bool marble_ov_has_dotdot(const char *s, uint16_t len)
{
	for (uint16_t i = 0; i + 1u < len; ++i) {
		if (s[i] == '.' && s[i + 1u] == '.') {
			bool left_ok = (i == 0) || (s[i - 1u] == '/');
			bool right_ok = (i + 2u == len) || (s[i + 2u] == '/');
			if (left_ok && right_ok) return true;
		}
	}
	return false;
}

static inline bool marble_ov_parse(const uint8_t *buf, uint64_t bytes,
                                   struct MarbleOverlayRegistry *reg)
{
	if (!buf || !reg || bytes < 24u) return false;
	memset(reg, 0, sizeof(*reg));
	if (memcmp(buf, MARBLE_OVERLAY_MAGIC, 8) != 0) return false;
	uint32_t version = marble_ov_u32(buf + 8);
	uint32_t count = marble_ov_u32(buf + 12);
	uint64_t total = marble_ov_u64(buf + 16);
	if (version != MARBLE_OVERLAY_VERSION || total != bytes ||
	    count == 0u || count > MARBLE_OVERLAY_MAX_FEATURES) {
		return false;
	}
	uint64_t pos = 24u;
	for (uint32_t i = 0; i < count; ++i) {
		struct MarbleOverlayFeature *f = &reg->features[i];
		if (!marble_ov_read_str(buf, total, &pos, 1u, 32u, &f->id, &f->id_len)) return false;
		if (total - pos < 6u) return false;
		f->priority = marble_ov_u16(buf + pos);
		pos += 2u;
		f->flags = marble_ov_u32(buf + pos);
		pos += 4u;
		if (!marble_ov_read_str(buf, total, &pos, 0u, 63u, &f->arg_name, &f->arg_name_len)) return false;
		if (total - pos < 16u) return false;
		f->arg_value = marble_ov_u32(buf + pos);
		pos += 4u;
		f->budget_bytes = marble_ov_u64(buf + pos);
		pos += 8u;
		f->mount_count = marble_ov_u32(buf + pos);
		pos += 4u;
		if (f->mount_count > MARBLE_OVERLAY_MAX_MOUNTS) return false;
		for (uint32_t m = 0; m < f->mount_count; ++m) {
			struct MarbleOverlayMount *mt = &f->mounts[m];
			if (!marble_ov_read_str(buf, total, &pos, 1u, MARBLE_OVERLAY_MAX_STR,
			                        &mt->source, &mt->source_len)) return false;
			if (mt->source[0] == '/' || marble_ov_has_dotdot(mt->source, mt->source_len)) return false;
			if (!marble_ov_read_str(buf, total, &pos, 1u, MARBLE_OVERLAY_MAX_STR,
			                        &mt->target, &mt->target_len)) return false;
			if (mt->target[0] != '/' || marble_ov_has_dotdot(mt->target, mt->target_len)) return false;
			if (total - pos < 8u) return false;
			mt->flags = marble_ov_u32(buf + pos);
			pos += 4u;
			mt->probe_count = marble_ov_u32(buf + pos);
			pos += 4u;
			if (mt->probe_count > MARBLE_OVERLAY_MAX_PROBES) return false;
			for (uint32_t p = 0; p < mt->probe_count; ++p) {
				if (!marble_ov_read_str(buf, total, &pos, 1u, MARBLE_OVERLAY_MAX_STR,
				                        &mt->probes[p], &mt->probe_lens[p])) return false;
				if (mt->probes[p][0] != '/' || marble_ov_has_dotdot(mt->probes[p], mt->probe_lens[p]))
					return false;
			}
		}
		if (total - pos < 4u) return false;
		f->require_count = marble_ov_u32(buf + pos);
		pos += 4u;
		if (f->require_count > MARBLE_OVERLAY_MAX_REQUIRES) return false;
		for (uint32_t r = 0; r < f->require_count; ++r) {
			if (!marble_ov_read_str(buf, total, &pos, 1u, 32u,
			                        &f->requires[r], &f->require_lens[r])) return false;
		}
	}
	if (pos != total) return false;
	reg->count = count;
	return true;
}

static inline bool marble_ov_str_eq(const char *a, uint16_t alen, const char *b)
{
	size_t blen = strlen(b);
	return alen == blen && memcmp(a, b, alen) == 0;
}

#endif /* MARBLE_OVERLAY_REGISTRY_H */
