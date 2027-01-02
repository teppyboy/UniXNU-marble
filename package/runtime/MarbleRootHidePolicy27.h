// SPDX-License-Identifier: BSD-2-Clause-Patent
#ifndef MARBLE_ROOTHIDE_POLICY27_H
#define MARBLE_ROOTHIDE_POLICY27_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#ifdef MARBLE_ROOTHIDE_HOST_TEST
typedef int boolean_t;
#endif

#define MARBLE_JBROOT_NAME_LEN 24u

bool marble_roothide_valid_name(const char *name, uint64_t *out_brand);
boolean_t native_marble_roothide_enabled(void);
boolean_t native_marble_roothide_process_marked(boolean_t injected, boolean_t root);
boolean_t native_marble_roothide_hidden_name(const char *name, size_t len, boolean_t marked);
boolean_t native_marble_roothide_hidden_entry(const char *dirpath, const char *name,
                                              size_t len, boolean_t marked);
boolean_t native_marble_roothide_hidden_path(const char *path, boolean_t marked);
boolean_t native_marble_roothide_hidden_proc_path(const char *path, boolean_t marked);
boolean_t native_marble_roothide_exec_allowlisted(const char *path, const char *progname);
boolean_t native_marble_roothide_env_injected(const char *env, size_t len);
size_t native_marble_roothide_filter_bootargs(const char *in, char *out, size_t cap);
boolean_t native_marble_roothide_inject_denied(const char *progname);
boolean_t native_marble_roothide_should_inject(const char *path, const char *progname);
boolean_t native_marble_roothide_marker_path_valid(const char *jbroot);
boolean_t native_marble_roothide_allow_path(const char *path, boolean_t write_ok);
bool marble_roothide_parse_jbrand(const char *text, size_t len, uint64_t *out_brand);
size_t marble_roothide_format_jbroot(uint64_t brand, char *out, size_t cap);

#endif
