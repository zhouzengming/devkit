// SPDX-License-Identifier: GPL-2.0-only
#define _GNU_SOURCE
#include <stdarg.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int execle(const char *path, const char *arg, ...)
{
	const char *argv[64];
	va_list ap;
	size_t argc = 0;
	char *const *envp;
	int is_interactive_login = 0;

	argv[argc++] = arg;
	va_start(ap, arg);
	while (argc < 63) {
		const char *next = va_arg(ap, const char *);
		argv[argc++] = next;
		if (next == NULL)
			break;
	}
	envp = va_arg(ap, char *const *);
	va_end(ap);
	argv[63] = NULL;

	if (strcmp(path, "/bin/sh") == 0 &&
	    strcmp(argv[0], "-/bin/sh") == 0 &&
	    argv[1] == NULL && access("/bin/bash", X_OK) == 0) {
		path = "/bin/bash";
		argv[0] = "-/bin/bash";
		is_interactive_login = 1;
	}

	size_t env_cnt = 0;
	if (envp) {
		while (envp[env_cnt] != NULL)
			env_cnt++;
	}

	char **new_env = calloc(env_cnt + 4, sizeof(char *));
	if (!new_env)
		return execve(path, (char *const *)argv, envp);

	size_t out = 0;
	int has_good_term = 0;
	for (size_t i = 0; i < env_cnt; i++) {
		char *e = envp[i];
		if (strncmp(e, "LD_PRELOAD=", 11) == 0)
			continue;
		if (is_interactive_login) {
			if (strncmp(e, "SHELL=", 6) == 0)
				continue;
			if (strncmp(e, "TERM=", 5) == 0) {
				const char *tv = e + 5;
				if (tv[0] == '\0' || strcmp(tv, "dumb") == 0 || strcmp(tv, "unknown") == 0)
					continue;
				has_good_term = 1;
			}
		}
		new_env[out++] = e;
	}

	if (is_interactive_login) {
		new_env[out++] = "SHELL=/bin/bash";
		if (!has_good_term)
			new_env[out++] = "TERM=xterm-256color";
	}
	new_env[out] = NULL;

	return execve(path, (char *const *)argv, new_env);
}
