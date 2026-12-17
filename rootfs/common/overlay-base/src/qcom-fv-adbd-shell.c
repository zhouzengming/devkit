// SPDX-License-Identifier: GPL-2.0-only
#define _GNU_SOURCE
#include <ctype.h>
#include <dlfcn.h>
#include <fcntl.h>
#include <linux/reboot.h>
#include <stdbool.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>

static __thread int tls_reboot_pending;
static __thread char tls_reboot_arg[64];
static pid_t g_adbd_pid;

__attribute__((constructor))
static void init_adbd_shim(void)
{
	g_adbd_pid = getpid();
}

static void spawn_detached_reboot(const char *arg)
{
	char arg_copy[64];
	size_t i = 0;

	while (arg[i] != '\0' && i < sizeof(arg_copy) - 1) {
		unsigned char c = (unsigned char)arg[i];

		if (!(isalnum(c) || c == '-' || c == '_' || c == '.'))
			break;
		arg_copy[i] = (char)c;
		i++;
	}
	arg_copy[i] = '\0';

	pid_t pid = fork();
	if (pid < 0)
		return;
	if (pid == 0) {
		if (fork() == 0) {
			char opt[88];

			setsid();
			unsetenv("LD_PRELOAD");
			for (int fd = 3; fd < 256; fd++)
				close(fd);
			/* Allow adbd to complete A_OKAY + A_CLSE over USB before teardown */
			usleep(250000);
			sync();
			if (arg_copy[0] != '\0') {
				snprintf(opt, sizeof(opt), "--reboot-argument=%s", arg_copy);
				execl("/bin/systemctl", "systemctl", "--no-block",
				      opt, "reboot", (char *)NULL);
				syscall(SYS_reboot, LINUX_REBOOT_MAGIC1,
					LINUX_REBOOT_MAGIC2,
					LINUX_REBOOT_CMD_RESTART2, arg_copy);
			} else {
				execl("/bin/systemctl", "systemctl", "--no-block",
				      "reboot", (char *)NULL);
				syscall(SYS_reboot, LINUX_REBOOT_MAGIC1,
					LINUX_REBOOT_MAGIC2,
					LINUX_REBOOT_CMD_RESTART, NULL);
			}
		}
		_exit(0);
	}
	waitpid(pid, NULL, 0);
}

static int create_eof_pipe_fd(void)
{
	int pfd[2];

	if (pipe2(pfd, O_CLOEXEC | O_NONBLOCK) == 0) {
		close(pfd[1]);
		return pfd[0];
	}
	return -1;
}

/*
 * Upstream AOSP ~UsbFfsConnection() calls exit(0) under #if defined(__ANDROID__)
 * right after logging "UsbFfsConnection being destroyed" so init/systemd restarts
 * a fresh FunctionFS session immediately on USB disconnect/reset. Debian/Ubuntu
 * builds adbd without __ANDROID__, causing ~UsbFfsConnection() to deadlock while
 * joining UsbFfs-monitor and leaving adbd without a UsbFfs-worker.
 */
void _ZN7android4base12StderrLoggerENS0_5LogIdENS0_11LogSeverityEPKcS4_jS4_(
	int log_id, int severity, const char *tag, const char *file,
	unsigned int line, const char *message)
{
	static void (*real_stderr_logger)(int, int, const char *, const char *,
					  unsigned int, const char *);

	if (!real_stderr_logger) {
		real_stderr_logger = dlsym(
			RTLD_NEXT,
			"_ZN7android4base12StderrLoggerENS0_5LogIdENS0_11LogSeverityEPKcS4_jS4_");
	}
	if (real_stderr_logger)
		real_stderr_logger(log_id, severity, tag, file, line, message);

	if (message && getpid() == g_adbd_pid &&
	    strstr(message, "UsbFfsConnection being destroyed") != NULL) {
		_exit(0);
	}
}

/*
 * Debian/Ubuntu builds /usr/lib/android-sdk/platform-tools/adbd without
 * __ANDROID__, omitting the "reboot:<target>" service in daemon_service_to_fd.
 * Intercept StartsWith(name, "dev:") + the immediate __open_2/open call so
 * `adb reboot`, `adb reboot bootloader`, and `adb reboot edl` return A_OKAY +
 * EOF cleanly via a pollable pipe FD and trigger systemd reboot with the
 * requested argument.
 */
bool _ZN7android4base10StartsWithESt17basic_string_viewIcSt11char_traitsIcEES4_(
	size_t s_len, const char *s_ptr, size_t p_len, const char *p_ptr)
{
	if (p_len == 4 && p_ptr && memcmp(p_ptr, "dev:", 4) == 0 &&
	    s_len >= 7 && s_ptr && memcmp(s_ptr, "reboot:", 7) == 0) {
		size_t arg_len = s_len - 7;

		if (arg_len >= sizeof(tls_reboot_arg))
			arg_len = sizeof(tls_reboot_arg) - 1;
		if (arg_len > 0)
			memcpy(tls_reboot_arg, s_ptr + 7, arg_len);
		tls_reboot_arg[arg_len] = '\0';
		tls_reboot_pending = 1;
		return true;
	}

	if (s_len < p_len)
		return false;
	return p_len == 0 || memcmp(s_ptr, p_ptr, p_len) == 0;
}

int __open_2(const char *path, int oflag)
{
	static int (*real_open2)(const char *, int);

	if (!real_open2)
		real_open2 = dlsym(RTLD_NEXT, "__open_2");

	if (tls_reboot_pending) {
		tls_reboot_pending = 0;
		spawn_detached_reboot(tls_reboot_arg);
		return create_eof_pipe_fd();
	}
	return real_open2(path, oflag);
}

int open(const char *path, int oflag, ...)
{
	static int (*real_open)(const char *, int, ...);
	mode_t mode = 0;

	if (!real_open)
		real_open = dlsym(RTLD_NEXT, "open");

	if (oflag & (O_CREAT | O_TMPFILE)) {
		va_list ap;

		va_start(ap, oflag);
		mode = va_arg(ap, mode_t);
		va_end(ap);
	}

	if (tls_reboot_pending) {
		tls_reboot_pending = 0;
		spawn_detached_reboot(tls_reboot_arg);
		return create_eof_pipe_fd();
	}
	return real_open(path, oflag, mode);
}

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
		if (strncmp(e, "TMPDIR=/data/local/tmp", 22) == 0 &&
		    access("/data/local/tmp", W_OK) != 0)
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
