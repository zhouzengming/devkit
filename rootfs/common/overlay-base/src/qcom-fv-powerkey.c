// SPDX-License-Identifier: GPL-2.0-only
/*
 * Power Button Short-Press Screen Toggle & Double-Press GDM Toggle Daemon (FV01 / FV04)
 *
 * Listens on `pmic_pwrkey` (KEY_POWER = 116):
 *   - Holds exclusive input grab (EVIOCGRAB) ONLY while GNOME
 *     `org.gnome.settings-daemon.plugins.power` `power-button-action` is
 *     `'nothing'`, preventing both kernel VT `kbd` (`do_unblank_screen`) and
 *     Wayland `libinput` idle-monitor from auto-waking the panel on raw
 *     KEY_POWER press. Automatically releases EVIOCGRAB within <=1 s whenever
 *     any non-`'nothing'` action (`'interactive'`, `'suspend'`, `'hibernate'`)
 *     is configured so GNOME handles the power button natively.
 *   - Acts only on short-press release (< 800 ms), never interfering with
 *     long-press PMIC S2 hardware reset (handled in SPMI hardware).
 *   - Orthogonal single-press vs double-press (360 ms window):
 *       * Single short press -> ONLY toggles screen on/off (Mutter
 *         `PowerSaveMode` 0 <-> 1 when GDM is active, or `fb0` blank + `tty1`
 *         getty when GDM is stopped).
 *       * Double short press -> ONLY starts/stops `gdm.service` desktop stack
 *         via `qcom-fv-display-ondemand.sh`, preserving the pre-double-press
 *         screen on/off state.
 */

#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <grp.h>
#include <limits.h>
#include <linux/fb.h>
#include <linux/input.h>
#include <poll.h>
#include <pwd.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#define LOCK_FILE            "/run/qcom-fv-powerkey.lock"
#define SHORT_PRESS_MAX_MS   800LL
#define MIN_CLICK_GAP_MS     35LL
#define DOUBLE_CLICK_MS      360LL
#define DEBOUNCE_MS          250LL
#define POST_RELEASE_SETTLE  50LL
#define GRAB_POLL_MS         1000
#define CMD_TIMEOUT_MS       1500
#define GDM_CMD_TIMEOUT_MS   15000
#define GDM_BLANK_WAIT_MS    6000LL

struct seat_session {
	bool found;
	char id[32];
	uid_t uid;
	char user[64];
	char type[32];
	char sclass[32];
	char state[32];
};

static int g_sig_pipe_w = -1;

static void log_msg(const char *fmt, ...)
	__attribute__((format(printf, 1, 2)));

static void log_msg(const char *fmt, ...)
{
	va_list ap;

	fputs("qcom-fv-powerkey: ", stdout);
	va_start(ap, fmt);
	vfprintf(stdout, fmt, ap);
	va_end(ap);
	fputc('\n', stdout);
	fflush(stdout);
}

static int64_t monotonic_ms(void)
{
	struct timespec ts;

	if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0)
		return 0;
	return (int64_t)ts.tv_sec * 1000LL + (int64_t)(ts.tv_nsec / 1000000L);
}

static void sleep_ms(int64_t ms)
{
	struct timespec ts;

	if (ms <= 0)
		return;
	ts.tv_sec = (time_t)(ms / 1000LL);
	ts.tv_nsec = (long)((ms % 1000LL) * 1000000LL);
	while (nanosleep(&ts, &ts) == -1 && errno == EINTR)
		;
}

static char *trim_inplace(char *s)
{
	char *end;

	while (*s && isspace((unsigned char)*s))
		s++;
	if (*s == '\0')
		return s;
	end = s + strlen(s) - 1;
	while (end > s && isspace((unsigned char)*end))
		*end-- = '\0';
	return s;
}

static int read_small_file(const char *path, char *buf, size_t bufsz)
{
	int fd;
	ssize_t n;

	if (bufsz == 0)
		return -1;
	buf[0] = '\0';
	fd = open(path, O_RDONLY | O_CLOEXEC);
	if (fd < 0)
		return -1;
	n = read(fd, buf, bufsz - 1);
	close(fd);
	if (n < 0) {
		buf[0] = '\0';
		return -1;
	}
	buf[n] = '\0';
	return (int)n;
}

static bool read_trimmed(const char *path, char *out, size_t outsz)
{
	char tmp[256];
	char *t;

	if (read_small_file(path, tmp, sizeof(tmp)) < 0) {
		if (outsz > 0)
			out[0] = '\0';
		return false;
	}
	t = trim_inplace(tmp);
	snprintf(out, outsz, "%s", t);
	return true;
}

static int write_small_file(const char *path, const char *val)
{
	int fd;
	size_t len = strlen(val);
	ssize_t n;

	fd = open(path, O_WRONLY | O_CLOEXEC);
	if (fd < 0)
		return -1;
	n = write(fd, val, len);
	close(fd);
	return (n == (ssize_t)len) ? 0 : -1;
}

static bool device_has_key_power(int ev_fd)
{
	unsigned long key_bits[(KEY_MAX + 1 + sizeof(unsigned long) * 8 - 1) /
			       (sizeof(unsigned long) * 8)];

	memset(key_bits, 0, sizeof(key_bits));
	if (ioctl(ev_fd, EVIOCGBIT(EV_KEY, sizeof(key_bits)), key_bits) < 0)
		return false;
	return (key_bits[KEY_POWER / (sizeof(unsigned long) * 8)] >>
		(KEY_POWER % (sizeof(unsigned long) * 8))) & 1UL;
}

static bool find_powerkey_node(char *out, size_t outsz, char *name_out, size_t namesz)
{
	DIR *d;
	struct dirent *de;
	char best_node[PATH_MAX] = "";
	char best_name[128] = "";
	int best_prio = 0;

	if (outsz > 0)
		out[0] = '\0';
	if (namesz > 0)
		name_out[0] = '\0';

	d = opendir("/sys/class/input");
	if (!d)
		return false;

	while ((de = readdir(d)) != NULL) {
		char name_path[PATH_MAX];
		char dev_node[PATH_MAX];
		char dname[128];
		int fd;
		int prio = 0;

		if (strncmp(de->d_name, "event", 5) != 0 ||
		    !isdigit((unsigned char)de->d_name[5]))
			continue;

		snprintf(name_path, sizeof(name_path),
			 "/sys/class/input/%s/device/name", de->d_name);
		if (!read_trimmed(name_path, dname, sizeof(dname)))
			continue;

		snprintf(dev_node, sizeof(dev_node), "/dev/input/%s", de->d_name);
		fd = open(dev_node, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
		if (fd < 0)
			continue;
		bool has_pwr = device_has_key_power(fd);
		close(fd);
		if (!has_pwr)
			continue;

		if (strcmp(dname, "pmic_pwrkey") == 0)
			prio = 3;
		else if (strstr(dname, "pwrkey") != NULL ||
			 strstr(dname, "power-button") != NULL)
			prio = 2;
		else
			continue;

		if (prio > best_prio) {
			best_prio = prio;
			snprintf(best_node, sizeof(best_node), "%s", dev_node);
			snprintf(best_name, sizeof(best_name), "%s", dname);
			if (prio == 3)
				break;
		}
	}
	closedir(d);

	if (best_prio == 0)
		return false;

	snprintf(out, outsz, "%s", best_node);
	if (namesz > 0)
		snprintf(name_out, namesz, "%s", best_name);
	return true;
}

/*
 * Fast (<50 us) direct kernel DRM connector check at KEY_POWER press time.
 * Returns true if connected physical displays exist and ALL of them are blanked
 * (dpms != "On" or enabled != "enabled").
 */
static bool inspect_drm_blank_state(bool *has_connected_out)
{
	DIR *d;
	struct dirent *de;
	int connected = 0;
	int lit = 0;

	if (has_connected_out)
		*has_connected_out = false;

	d = opendir("/sys/class/drm");
	if (!d)
		return false;

	while ((de = readdir(d)) != NULL) {
		char st_path[PATH_MAX], dpms_path[PATH_MAX], en_path[PATH_MAX];
		char st[32], dpms[32], en[32];

		if (strncmp(de->d_name, "card", 4) != 0 ||
		    strchr(de->d_name, '-') == NULL)
			continue;
		if (strstr(de->d_name, "Writeback") != NULL)
			continue;

		snprintf(st_path, sizeof(st_path), "/sys/class/drm/%s/status", de->d_name);
		if (!read_trimmed(st_path, st, sizeof(st)) ||
		    strcmp(st, "connected") != 0)
			continue;

		connected++;
		snprintf(dpms_path, sizeof(dpms_path), "/sys/class/drm/%s/dpms", de->d_name);
		snprintf(en_path, sizeof(en_path), "/sys/class/drm/%s/enabled", de->d_name);

		bool is_on = read_trimmed(dpms_path, dpms, sizeof(dpms)) &&
			     strcmp(dpms, "On") == 0;
		bool is_en = read_trimmed(en_path, en, sizeof(en)) &&
			     strcmp(en, "enabled") == 0;
		if (is_on && is_en)
			lit++;
	}
	closedir(d);

	if (has_connected_out)
		*has_connected_out = (connected > 0);
	if (connected > 0)
		return (lit == 0);

	{
		char fb_blank[32];
		if (read_trimmed("/sys/class/graphics/fb0/blank",
				 fb_blank, sizeof(fb_blank)))
			return atoi(fb_blank) > 0;
	}
	return false;
}

static bool parse_session_file(const char *sid, struct seat_session *out)
{
	char path[PATH_MAX];
	FILE *fp;
	char line[256];
	bool is_seat0 = false;
	bool has_uid = false;

	memset(out, 0, sizeof(*out));
	snprintf(out->id, sizeof(out->id), "%s", sid);
	snprintf(path, sizeof(path), "/run/systemd/sessions/%s", sid);

	fp = fopen(path, "re");
	if (!fp)
		return false;

	while (fgets(line, sizeof(line), fp) != NULL) {
		char *s = trim_inplace(line);
		char *eq;

		if (!*s || *s == '#')
			continue;
		eq = strchr(s, '=');
		if (!eq)
			continue;
		*eq = '\0';
		const char *k = s;
		const char *v = eq + 1;

		if (strcmp(k, "UID") == 0) {
			out->uid = (uid_t)strtoul(v, NULL, 10);
			has_uid = true;
		} else if (strcmp(k, "USER") == 0) {
			snprintf(out->user, sizeof(out->user), "%s", v);
		} else if (strcmp(k, "TYPE") == 0) {
			snprintf(out->type, sizeof(out->type), "%s", v);
		} else if (strcmp(k, "CLASS") == 0) {
			snprintf(out->sclass, sizeof(out->sclass), "%s", v);
		} else if (strcmp(k, "STATE") == 0) {
			snprintf(out->state, sizeof(out->state), "%s", v);
		} else if (strcmp(k, "SEAT") == 0) {
			if (strcmp(v, "seat0") == 0)
				is_seat0 = true;
		}
	}
	fclose(fp);

	if (!has_uid || !out->user[0] || !is_seat0)
		return false;
	out->found = true;
	return true;
}

static bool find_active_seat0_session(struct seat_session *out)
{
	FILE *fp;
	char line[256];
	char active_id[32] = "";

	memset(out, 0, sizeof(*out));
	fp = fopen("/run/systemd/seats/seat0", "re");
	if (fp) {
		while (fgets(line, sizeof(line), fp) != NULL) {
			char *s = trim_inplace(line);
			if (strncmp(s, "ACTIVE=", 7) == 0) {
				snprintf(active_id, sizeof(active_id), "%s", s + 7);
				break;
			}
		}
		fclose(fp);
	}

	if (active_id[0] && parse_session_file(active_id, out))
		return true;

	DIR *d = opendir("/run/systemd/sessions");
	if (!d)
		return false;

	struct dirent *de;
	while ((de = readdir(d)) != NULL) {
		struct seat_session cand;

		if (de->d_name[0] == '.' || strchr(de->d_name, '.') != NULL)
			continue;
		if (!parse_session_file(de->d_name, &cand))
			continue;
		if (strcmp(cand.state, "active") == 0 &&
		    (strcmp(cand.type, "wayland") == 0 ||
		     strcmp(cand.type, "x11") == 0)) {
			*out = cand;
			closedir(d);
			return true;
		}
	}
	closedir(d);
	return false;
}

static int run_uid_cmd(uid_t uid,
		       const char *dconf_profile,
		       bool require_bus,
		       char *const argv[],
		       char *out_buf,
		       size_t out_sz,
		       int timeout_ms)
{
	struct passwd pw_storage, *pw = NULL;
	char pw_buf[1024];
	char bus_path[128];
	bool has_bus;
	int out_pipe[2] = { -1, -1 };
	pid_t pid;

	if (out_buf && out_sz > 0)
		out_buf[0] = '\0';

	if (getpwuid_r(uid, &pw_storage, pw_buf, sizeof(pw_buf), &pw) != 0 || !pw)
		return -1;

	snprintf(bus_path, sizeof(bus_path), "/run/user/%u/bus", (unsigned int)uid);
	has_bus = (access(bus_path, F_OK) == 0);
	if (require_bus && !has_bus)
		return -1;

	if (pipe2(out_pipe, O_CLOEXEC) != 0)
		return -1;

	pid = fork();
	if (pid < 0) {
		close(out_pipe[0]);
		close(out_pipe[1]);
		return -1;
	}

	if (pid == 0) {
		char env_home[256], env_user[128], env_logname[128];
		char env_xdg[128], env_dbus[192], env_dconf[64], env_xdg_cfg[128];
		char *envp[10];
		int ei = 0;
		int devnull;

		close(out_pipe[0]);
		devnull = open("/dev/null", O_RDWR);
		if (devnull >= 0) {
			dup2(devnull, STDIN_FILENO);
			dup2(devnull, STDERR_FILENO);
			if (devnull > STDERR_FILENO)
				close(devnull);
		}
		dup2(out_pipe[1], STDOUT_FILENO);
		if (out_pipe[1] > STDERR_FILENO)
			close(out_pipe[1]);

		if (initgroups(pw->pw_name, pw->pw_gid) != 0 ||
		    setgid(pw->pw_gid) != 0 ||
		    setuid(pw->pw_uid) != 0)
			_exit(126);

		snprintf(env_home, sizeof(env_home), "HOME=%s", pw->pw_dir);
		snprintf(env_user, sizeof(env_user), "USER=%s", pw->pw_name);
		snprintf(env_logname, sizeof(env_logname), "LOGNAME=%s", pw->pw_name);

		envp[ei++] = (char *)"PATH=/usr/local/bin:/usr/bin:/bin";
		envp[ei++] = env_home;
		envp[ei++] = env_user;
		envp[ei++] = env_logname;
		if (has_bus) {
			snprintf(env_xdg, sizeof(env_xdg), "XDG_RUNTIME_DIR=/run/user/%u",
				 (unsigned int)pw->pw_uid);
			snprintf(env_dbus, sizeof(env_dbus),
				 "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/%u/bus",
				 (unsigned int)pw->pw_uid);
			envp[ei++] = env_xdg;
			envp[ei++] = env_dbus;
		}
		if (dconf_profile && dconf_profile[0]) {
			snprintf(env_dconf, sizeof(env_dconf), "DCONF_PROFILE=%s",
				 dconf_profile);
			envp[ei++] = env_dconf;
			if (strcmp(dconf_profile, "gdm") == 0 &&
			    access("/var/lib/gdm3/seat0/config", R_OK) == 0) {
				snprintf(env_xdg_cfg, sizeof(env_xdg_cfg),
					 "XDG_CONFIG_HOME=/var/lib/gdm3/seat0/config");
				envp[ei++] = env_xdg_cfg;
			}
		}
		envp[ei] = NULL;

		execve(argv[0], argv, envp);
		_exit(127);
	}

	close(out_pipe[1]);
	int flags = fcntl(out_pipe[0], F_GETFL, 0);
	if (flags >= 0)
		fcntl(out_pipe[0], F_SETFL, flags | O_NONBLOCK);

	size_t used = 0;
	int64_t deadline = monotonic_ms() + (int64_t)timeout_ms;
	bool eof = false;

	while (!eof) {
		int64_t rem = deadline - monotonic_ms();
		if (rem <= 0) {
			kill(pid, SIGKILL);
			close(out_pipe[0]);
			waitpid(pid, NULL, 0);
			return -ETIMEDOUT;
		}
		struct pollfd pfd = {
			.fd = out_pipe[0],
			.events = POLLIN | POLLHUP,
			.revents = 0,
		};
		int pr = poll(&pfd, 1, (int)rem);
		if (pr < 0) {
			if (errno == EINTR)
				continue;
			break;
		}
		if (pr == 0) {
			kill(pid, SIGKILL);
			close(out_pipe[0]);
			waitpid(pid, NULL, 0);
			return -ETIMEDOUT;
		}
		char chunk[256];
		ssize_t rn = read(out_pipe[0], chunk, sizeof(chunk));
		if (rn > 0) {
			if (out_buf && out_sz > 1 && used < out_sz - 1) {
				size_t copy = (size_t)rn;
				if (copy > out_sz - 1 - used)
					copy = out_sz - 1 - used;
				memcpy(out_buf + used, chunk, copy);
				used += copy;
				out_buf[used] = '\0';
			}
		} else if (rn == 0) {
			eof = true;
		} else if (errno != EAGAIN && errno != EINTR) {
			eof = true;
		}
	}
	close(out_pipe[0]);

	int wstatus = 0;
	while (waitpid(pid, &wstatus, 0) < 0) {
		if (errno != EINTR)
			return -1;
	}
	if (!WIFEXITED(wstatus))
		return -1;
	return WEXITSTATUS(wstatus);
}

static int run_user_cmd(const struct seat_session *sess,
			char *const argv[],
			char *out_buf,
			size_t out_sz,
			int timeout_ms)
{
	const char *dconf_prof = NULL;

	if (strcmp(sess->sclass, "greeter") == 0 ||
	    strcmp(sess->user, "gdm") == 0 ||
	    strcmp(sess->user, "gdm-greeter") == 0)
		dconf_prof = "gdm";

	return run_uid_cmd(sess->uid, dconf_prof, true,
			   argv, out_buf, out_sz, timeout_ms);
}

static bool query_uid_power_button_action(uid_t uid,
					  const char *dconf_profile,
					  bool require_bus,
					  char *action_out,
					  size_t action_sz)
{
	char raw[128];
	char *argv[] = {
		(char *)"/usr/bin/gsettings",
		(char *)"get",
		(char *)"org.gnome.settings-daemon.plugins.power",
		(char *)"power-button-action",
		NULL,
	};

	if (action_sz > 0)
		action_out[0] = '\0';

	if (run_uid_cmd(uid, dconf_profile, require_bus,
			argv, raw, sizeof(raw), CMD_TIMEOUT_MS) != 0)
		return false;

	snprintf(action_out, action_sz, "%s", trim_inplace(raw));
	return action_out[0] != '\0';
}

static bool is_action_nothing(const char *action)
{
	return strcmp(action, "'nothing'") == 0 ||
	       strcmp(action, "nothing") == 0;
}

static bool query_local_users_non_nothing_action(char *action_out, size_t action_sz)
{
	FILE *fp = fopen("/etc/passwd", "re");
	bool found = false;

	if (!fp)
		return false;

	char line[512];
	while (fgets(line, sizeof(line), fp) != NULL) {
		char *cursor = line;
		char *uname = strsep(&cursor, ":");
		char *pw_x = strsep(&cursor, ":");
		char *uid_s = strsep(&cursor, ":");
		char *gid_s = strsep(&cursor, ":");
		char *gecos = strsep(&cursor, ":");
		char *dir = strsep(&cursor, ":");
		unsigned long uid_ul;
		char dconf_user_db[PATH_MAX];
		char u_act[64];

		(void)uname;
		(void)pw_x;
		(void)gid_s;
		(void)gecos;
		if (!uid_s || !dir || !dir[0])
			continue;
		uid_ul = strtoul(uid_s, NULL, 10);
		if (uid_ul < 1000 || uid_ul >= 60000)
			continue;
		snprintf(dconf_user_db, sizeof(dconf_user_db),
			 "%s/.config/dconf/user", dir);
		if (access(dconf_user_db, R_OK) != 0)
			continue;
		if (query_uid_power_button_action((uid_t)uid_ul, NULL,
						  false, u_act,
						  sizeof(u_act)) &&
		    !is_action_nothing(u_act)) {
			snprintf(action_out, action_sz, "%s", u_act);
			found = true;
			break;
		}
	}
	fclose(fp);
	return found;
}

static bool query_gnome_power_button_action(const struct seat_session *sess,
					    char *action_out,
					    size_t action_sz)
{
	const char *dconf_prof = NULL;
	bool is_greeter = (strcmp(sess->sclass, "greeter") == 0 ||
			   strcmp(sess->user, "gdm") == 0 ||
			   strcmp(sess->user, "gdm-greeter") == 0);

	if (is_greeter)
		dconf_prof = "gdm";

	if (!query_uid_power_button_action(sess->uid, dconf_prof, true,
					   action_out, action_sz))
		return false;

	/*
	 * On the GDM login greeter (before login or after logout), gdm-greeter
	 * has no writable ~/.config/dconf/user. Also inspect local desktop user
	 * dconf databases (UID 1000..59999) so a non-'nothing' setting chosen
	 * in GNOME Settings disables short-press screen toggle consistently on
	 * the login screen as well.
	 */
	if (is_greeter && is_action_nothing(action_out))
		query_local_users_non_nothing_action(action_out, action_sz);

	return true;
}

static int run_root_cmd_ex(char *const argv[], int timeout_ms, bool keep_fb_blanked)
{
	pid_t pid = fork();

	if (pid < 0)
		return -1;
	if (pid == 0) {
		char *envp[] = {
			(char *)"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
			NULL,
		};
		int devnull = open("/dev/null", O_RDWR);
		if (devnull >= 0) {
			dup2(devnull, STDIN_FILENO);
			dup2(devnull, STDOUT_FILENO);
			dup2(devnull, STDERR_FILENO);
			if (devnull > STDERR_FILENO)
				close(devnull);
		}
		execve(argv[0], argv, envp);
		_exit(127);
	}

	int64_t deadline = monotonic_ms() + (int64_t)timeout_ms;
	for (;;) {
		int wstatus = 0;
		pid_t wr = waitpid(pid, &wstatus, WNOHANG);
		if (keep_fb_blanked && !inspect_drm_blank_state(NULL))
			write_small_file("/sys/class/graphics/fb0/blank", "1\n");
		if (wr == pid) {
			if (!WIFEXITED(wstatus))
				return -1;
			return WEXITSTATUS(wstatus);
		}
		if (wr < 0 && errno != EINTR)
			return -1;
		if (monotonic_ms() >= deadline) {
			kill(pid, SIGKILL);
			waitpid(pid, NULL, 0);
			return -ETIMEDOUT;
		}
		sleep_ms(20);
	}
}

static int run_root_cmd(char *const argv[], int timeout_ms)
{
	return run_root_cmd_ex(argv, timeout_ms, false);
}

static bool is_gdm_active(void)
{
	char *argv[] = {
		(char *)"/usr/bin/systemctl",
		(char *)"is-active",
		(char *)"--quiet",
		(char *)"gdm.service",
		NULL,
	};

	return run_root_cmd(argv, CMD_TIMEOUT_MS) == 0;
}

static bool is_tty1_getty_active(void)
{
	char *argv[] = {
		(char *)"/usr/bin/systemctl",
		(char *)"is-active",
		(char *)"--quiet",
		(char *)"getty@tty1.service",
		NULL,
	};

	return run_root_cmd(argv, CMD_TIMEOUT_MS) == 0;
}

static void set_bridge_output_mute_ms(unsigned int mute_ms)
{
	DIR *d = opendir("/sys/bus/i2c/drivers/lt9611");
	struct dirent *de;
	char val[32];

	if (!d)
		return;

	snprintf(val, sizeof(val), "%u\n", mute_ms);
	while ((de = readdir(d)) != NULL) {
		char path[PATH_MAX];

		if (de->d_name[0] == '.' || !isdigit((unsigned char)de->d_name[0]))
			continue;
		snprintf(path, sizeof(path),
			 "/sys/bus/i2c/drivers/lt9611/%s/output_mute_ms",
			 de->d_name);
		if (access(path, W_OK) == 0)
			write_small_file(path, val);
	}
	closedir(d);
}

static void sync_fb0_resolution_to_drm(void)
{
	DIR *d;
	struct dirent *de;
	unsigned int mode_w = 0, mode_h = 0;

	d = opendir("/sys/class/drm");
	if (!d)
		return;

	while ((de = readdir(d)) != NULL) {
		char st_path[PATH_MAX], modes_path[PATH_MAX];
		char st[32], modes_buf[128];

		if (strncmp(de->d_name, "card", 4) != 0 ||
		    strchr(de->d_name, '-') == NULL ||
		    strstr(de->d_name, "Writeback") != NULL)
			continue;

		snprintf(st_path, sizeof(st_path), "/sys/class/drm/%s/status", de->d_name);
		if (!read_trimmed(st_path, st, sizeof(st)) ||
		    strcmp(st, "connected") != 0)
			continue;

		snprintf(modes_path, sizeof(modes_path), "/sys/class/drm/%s/modes", de->d_name);
		if (read_small_file(modes_path, modes_buf, sizeof(modes_buf)) > 0) {
			if (sscanf(modes_buf, "%ux%u", &mode_w, &mode_h) == 2 &&
			    mode_w >= 64 && mode_h >= 64)
				break;
		}
	}
	closedir(d);

	if (mode_w < 64 || mode_h < 64)
		return;

	int fb_fd = open("/dev/fb0", O_RDWR | O_CLOEXEC);
	if (fb_fd < 0)
		return;

	struct fb_var_screeninfo var;
	if (ioctl(fb_fd, FBIOGET_VSCREENINFO, &var) == 0) {
		if ((var.xres != mode_w || var.yres != mode_h) &&
		    mode_w <= var.xres_virtual &&
		    mode_h <= var.yres_virtual) {
			var.xres = mode_w;
			var.yres = mode_h;
			var.xoffset = 0;
			var.yoffset = 0;
			var.activate = FB_ACTIVATE_NOW | FB_ACTIVATE_ALL;
			ioctl(fb_fd, FBIOPUT_VSCREENINFO, &var);
		}
	}
	close(fb_fd);
}

static void ensure_tty1_console_ready(bool allow_fb_resize)
{
	char active_vt[32] = "";

	if (access("/dev/fb0", F_OK) != 0)
		return;

	if (allow_fb_resize)
		sync_fb0_resolution_to_drm();

	if (read_trimmed("/sys/class/tty/tty0/active", active_vt, sizeof(active_vt)) &&
	    strcmp(active_vt, "tty1") != 0) {
		char *chvt_argv[] = {
			(char *)"/usr/bin/chvt",
			(char *)"1",
			NULL,
		};
		run_root_cmd(chvt_argv, CMD_TIMEOUT_MS);
	}

	if (!is_tty1_getty_active()) {
		char *getty_argv[] = {
			(char *)"/usr/bin/systemctl",
			(char *)"start",
			(char *)"--no-block",
			(char *)"getty@tty1.service",
			NULL,
		};
		run_root_cmd(getty_argv, CMD_TIMEOUT_MS);
	}
}

static uint64_t fnv1a_mix(uint64_t h, const void *data, size_t len)
{
	const unsigned char *p = (const unsigned char *)data;

	for (size_t i = 0; i < len; i++) {
		h ^= (uint64_t)p[i];
		h *= 1099511628211ULL;
	}
	return h;
}

static uint64_t hash_path_stat(uint64_t h, const char *path)
{
	struct stat st;

	h = fnv1a_mix(h, path, strlen(path) + 1);
	if (stat(path, &st) == 0) {
		h = fnv1a_mix(h, &st.st_ino, sizeof(st.st_ino));
		h = fnv1a_mix(h, &st.st_size, sizeof(st.st_size));
		h = fnv1a_mix(h, &st.st_mtim, sizeof(st.st_mtim));
	} else {
		uint64_t missing = 0;
		h = fnv1a_mix(h, &missing, sizeof(missing));
	}
	return h;
}

static uint64_t compute_config_fingerprint(void)
{
	uint64_t h = 14695981039346656037ULL;
	DIR *d;

	h = hash_path_stat(h, "/run/systemd/seats/seat0");
	h = hash_path_stat(h, "/run/systemd/sessions");
	h = hash_path_stat(h, "/etc/dconf/db");
	h = hash_path_stat(h, "/var/lib/gdm3/seat0/config/dconf/user");

	d = opendir("/home");
	if (d) {
		struct dirent *de;
		while ((de = readdir(d)) != NULL) {
			char p[PATH_MAX];
			if (de->d_name[0] == '.')
				continue;
			snprintf(p, sizeof(p), "/home/%s/.config/dconf/user",
				 de->d_name);
			h = hash_path_stat(h, p);
		}
		closedir(d);
	}
	return h;
}

static bool is_custom_powerkey_enabled(char *action_out, size_t action_sz)
{
	struct seat_session sess;
	char act[64] = "'nothing'";

	if (find_active_seat0_session(&sess) &&
	    (strcmp(sess.type, "wayland") == 0 || strcmp(sess.type, "x11") == 0)) {
		if (!query_gnome_power_button_action(&sess, act, sizeof(act))) {
			if (action_out && action_sz > 0)
				snprintf(action_out, action_sz, "unknown");
			return false;
		}
	} else {
		query_local_users_non_nothing_action(act, sizeof(act));
	}

	if (action_out && action_sz > 0)
		snprintf(action_out, action_sz, "%s", act);
	return is_action_nothing(act);
}

static void sync_powerkey_grab(int ev_fd, bool *grabbed,
			       bool *fp_valid, uint64_t *last_fp,
			       bool force_recheck)
{
	uint64_t fp;
	char act[64] = "";
	bool want_grab;

	if (ev_fd < 0)
		return;

	fp = compute_config_fingerprint();
	if (!force_recheck && *fp_valid && fp == *last_fp)
		return;

	*last_fp = fp;
	*fp_valid = true;
	want_grab = is_custom_powerkey_enabled(act, sizeof(act));

	if (want_grab && !*grabbed) {
		if (ioctl(ev_fd, EVIOCGRAB, 1) == 0) {
			*grabbed = true;
			log_msg("[GRAB_ON] exclusive powerkey grab enabled (power-button-action=%s)",
				act);
		}
	} else if (!want_grab && *grabbed) {
		ioctl(ev_fd, EVIOCGRAB, 0);
		*grabbed = false;
		log_msg("[GRAB_OFF] exclusive powerkey grab released (power-button-action=%s; delegated to GNOME)",
			act);
	}
}

static bool query_mutter_powersave_mode(const struct seat_session *sess, int *mode_out)
{
	char raw[128];
	char *argv[] = {
		(char *)"/usr/bin/busctl",
		(char *)"--user",
		(char *)"get-property",
		(char *)"org.gnome.Mutter.DisplayConfig",
		(char *)"/org/gnome/Mutter/DisplayConfig",
		(char *)"org.gnome.Mutter.DisplayConfig",
		(char *)"PowerSaveMode",
		NULL,
	};

	if (run_user_cmd(sess, argv, raw, sizeof(raw), CMD_TIMEOUT_MS) != 0)
		return false;

	char *s = trim_inplace(raw);
	if (strncmp(s, "i ", 2) == 0) {
		*mode_out = atoi(s + 2);
		return true;
	}
	return false;
}

static bool set_mutter_powersave_mode(const struct seat_session *sess, int target_mode)
{
	char mode_str[16];
	char *argv[] = {
		(char *)"/usr/bin/busctl",
		(char *)"--user",
		(char *)"set-property",
		(char *)"org.gnome.Mutter.DisplayConfig",
		(char *)"/org/gnome/Mutter/DisplayConfig",
		(char *)"org.gnome.Mutter.DisplayConfig",
		(char *)"PowerSaveMode",
		(char *)"i",
		mode_str,
		NULL,
	};

	snprintf(mode_str, sizeof(mode_str), "%d", target_mode);
	return run_user_cmd(sess, argv, NULL, 0, CMD_TIMEOUT_MS) == 0;
}

static int perform_powerkey_toggle(bool have_press_snapshot,
				   bool was_blanked_at_press,
				   bool had_connected_drm,
				   bool wait_post_release)
{
	struct seat_session sess;

	if (find_active_seat0_session(&sess) &&
	    (strcmp(sess.type, "wayland") == 0 || strcmp(sess.type, "x11") == 0)) {
		char action[64] = "";

		if (!query_gnome_power_button_action(&sess, action, sizeof(action))) {
			log_msg("[SKIP] session=%s(%s) failed reading power-button-action",
				sess.id, sess.user);
			return 1;
		}

		if (strcmp(action, "'nothing'") != 0 && strcmp(action, "nothing") != 0) {
			log_msg("[SKIP] session=%s(%s) power-button-action=%s (!= 'nothing'); short-press screen toggle disabled",
				sess.id, sess.user, action);
			return 0;
		}

		bool currently_blanked = was_blanked_at_press;
		if (!have_press_snapshot || !had_connected_drm) {
			int cur_mode = 0;
			if (!have_press_snapshot && had_connected_drm) {
				currently_blanked = was_blanked_at_press;
			} else if (query_mutter_powersave_mode(&sess, &cur_mode)) {
				currently_blanked = (cur_mode != 0);
			}
		}

		if (wait_post_release && !currently_blanked)
			sleep_ms(POST_RELEASE_SETTLE);

		int target_mode = currently_blanked ? 0 : 1;
		if (target_mode == 0)
			set_bridge_output_mute_ms(0);
		if (set_mutter_powersave_mode(&sess, target_mode)) {
			log_msg("[SCREEN_%s] session=%s(%s) PowerSaveMode -> %d",
				(target_mode == 0) ? "ON" : "OFF",
				sess.id, sess.user, target_mode);
			return 0;
		}
		log_msg("[WARN] session=%s(%s) failed setting Mutter PowerSaveMode=%d",
			sess.id, sess.user, target_mode);
		return 1;
	}

	/* Fallback for pure console / non-graphical VT when fb0 blanking is available */
	{
		char action[64] = "'nothing'";
		if (query_local_users_non_nothing_action(action, sizeof(action))) {
			log_msg("[SKIP] local user power-button-action=%s (!= 'nothing'); short-press screen toggle disabled",
				action);
			return 0;
		}

		bool blanked = have_press_snapshot ? was_blanked_at_press :
						     inspect_drm_blank_state(NULL);
		const char *target = blanked ? "0\n" : "1\n";

		if (blanked) {
			set_bridge_output_mute_ms(0);
			if (!is_gdm_active())
				ensure_tty1_console_ready(true);
		}

		if (write_small_file("/sys/class/graphics/fb0/blank", target) == 0) {
			log_msg("[FBCON_%s] /sys/class/graphics/fb0/blank -> %d",
				blanked ? "ON" : "OFF", blanked ? 0 : 1);
			return 0;
		}
	}
	return 0;
}

static bool wait_and_reblank_mutter(int ev_fd, int sig_r_fd, bool *aborted_by_input)
{
	int64_t deadline = monotonic_ms() + GDM_BLANK_WAIT_MS;
	int stable_blank_ticks = 0;
	bool applied_once = false;

	if (aborted_by_input)
		*aborted_by_input = false;

	while (monotonic_ms() < deadline) {
		struct seat_session sess;
		if (find_active_seat0_session(&sess) &&
		    (strcmp(sess.type, "wayland") == 0 || strcmp(sess.type, "x11") == 0)) {
			int pmode = -1;
			if (!applied_once || !inspect_drm_blank_state(NULL) ||
			    (query_mutter_powersave_mode(&sess, &pmode) && pmode != 1)) {
				if (set_mutter_powersave_mode(&sess, 1)) {
					applied_once = true;
					stable_blank_ticks = 0;
				}
			} else if (applied_once && inspect_drm_blank_state(NULL) &&
				   query_mutter_powersave_mode(&sess, &pmode) && pmode == 1) {
				stable_blank_ticks++;
				if (stable_blank_ticks >= 4)
					return true;
			}
		}

		struct pollfd pfds[2];
		nfds_t nfds = 0;
		if (sig_r_fd >= 0) {
			pfds[nfds].fd = sig_r_fd;
			pfds[nfds].events = POLLIN;
			pfds[nfds].revents = 0;
			nfds++;
		}
		if (ev_fd >= 0) {
			pfds[nfds].fd = ev_fd;
			pfds[nfds].events = POLLIN;
			pfds[nfds].revents = 0;
			nfds++;
		}
		if (nfds > 0) {
			int pr = poll(pfds, nfds, 100);
			if (pr > 0) {
				if (aborted_by_input)
					*aborted_by_input = true;
				return false;
			}
		} else {
			sleep_ms(100);
		}
	}
	return false;
}

static int perform_gdm_toggle(bool have_press_snapshot,
			      bool was_blanked_at_press,
			      int ev_fd,
			      int sig_r_fd,
			      bool *aborted_by_input)
{
	struct seat_session sess;
	char action[64] = "'nothing'";
	bool preserve_blanked = have_press_snapshot ? was_blanked_at_press :
						      inspect_drm_blank_state(NULL);

	if (aborted_by_input)
		*aborted_by_input = false;

	if (find_active_seat0_session(&sess) &&
	    (strcmp(sess.type, "wayland") == 0 || strcmp(sess.type, "x11") == 0)) {
		if (!query_gnome_power_button_action(&sess, action, sizeof(action))) {
			log_msg("[SKIP] session=%s(%s) failed reading power-button-action",
				sess.id, sess.user);
			return 1;
		}
		if (!is_action_nothing(action)) {
			log_msg("[SKIP] session=%s(%s) power-button-action=%s (!= 'nothing'); double-press GDM toggle disabled",
				sess.id, sess.user, action);
			return 0;
		}
	} else if (query_local_users_non_nothing_action(action, sizeof(action))) {
		log_msg("[SKIP] local user power-button-action=%s (!= 'nothing'); double-press GDM toggle disabled",
			action);
		return 0;
	}

	if (is_gdm_active()) {
		char *stop_argv[] = {
			(char *)"/usr/local/sbin/qcom-fv-display-ondemand.sh",
			(char *)"manual-stop",
			NULL,
		};
		if (preserve_blanked)
			set_bridge_output_mute_ms(5000);

		int rc = run_root_cmd_ex(stop_argv, GDM_CMD_TIMEOUT_MS, preserve_blanked);
		if (rc != 0) {
			if (preserve_blanked)
				set_bridge_output_mute_ms(0);
			log_msg("[WARN] failed stopping gdm.service (rc=%d)", rc);
			return 1;
		}

		ensure_tty1_console_ready(!preserve_blanked);
		sleep_ms(180);

		if (preserve_blanked) {
			/*
			 * DRM master release restores active fbdev CRTC; re-apply
			 * fb0 blank while bridge output_mute_ms kept physical panel
			 * and HDMI TMDS dark, then release mute once DPMS is Off.
			 */
			if (write_small_file("/sys/class/graphics/fb0/blank", "1\n") == 0) {
				sleep_ms(120);
				if (!inspect_drm_blank_state(NULL))
					write_small_file("/sys/class/graphics/fb0/blank", "1\n");
			}
			set_bridge_output_mute_ms(0);
			log_msg("[GDM_OFF] double-press stopped gdm.service (screen kept OFF)");
		} else {
			/*
			 * Always unblank fb0/fbcon unconditionally so kernel VT
			 * `console_blanked` is cleared (`do_unblank_screen(0)`)
			 * even if fb0 had been blanked prior to the previous GDM
			 * session; atomic DRM treats DPMS_ON on an already-active
			 * CRTC as a zero-modeset no-op (no panel reset flash).
			 */
			set_bridge_output_mute_ms(0);
			write_small_file("/sys/class/graphics/fb0/blank", "0\n");
			log_msg("[GDM_OFF] double-press stopped gdm.service (screen kept ON -> tty1)");
		}
		return 0;
	}

	if (preserve_blanked) {
		set_bridge_output_mute_ms(7500);
	} else {
		set_bridge_output_mute_ms(0);
		write_small_file("/sys/class/graphics/fb0/blank", "0\n");
	}

	{
		char *start_argv[] = {
			(char *)"/usr/local/sbin/qcom-fv-display-ondemand.sh",
			(char *)"manual-start",
			NULL,
		};
		int rc = run_root_cmd(start_argv, GDM_CMD_TIMEOUT_MS);
		if (rc != 0) {
			if (preserve_blanked)
				set_bridge_output_mute_ms(0);
			log_msg("[WARN] failed starting gdm.service (rc=%d)", rc);
			return 1;
		}
	}

	if (preserve_blanked) {
		bool reblanked = wait_and_reblank_mutter(ev_fd, sig_r_fd, aborted_by_input);
		set_bridge_output_mute_ms(0);
		log_msg("[GDM_ON] double-press started gdm.service (screen kept OFF%s)",
			reblanked ? "" : ", pending session");
	} else {
		log_msg("[GDM_ON] double-press started gdm.service (screen kept ON)");
	}
	return 0;
}

static void on_sig_stop(int sig)
{
	char c = 'Q';

	(void)sig;
	if (g_sig_pipe_w >= 0) {
		if (write(g_sig_pipe_w, &c, 1) < 0) {
			/* async-signal-safe best effort */
		}
	}
}

static int print_status(void)
{
	char node[PATH_MAX], dname[128];
	bool has_drm = false;
	bool blanked = inspect_drm_blank_state(&has_drm);
	struct seat_session sess;

	if (find_powerkey_node(node, sizeof(node), dname, sizeof(dname)))
		printf("input_device        : %s (%s)\n", node, dname);
	else
		printf("input_device        : not found\n");

	printf("drm_display_present : %s\n", has_drm ? "yes" : "no");
	printf("screen_state        : %s\n", blanked ? "off (blanked)" : "on");
	printf("gdm_service         : %s%s\n",
	       is_gdm_active() ? "active" : "inactive",
	       (access("/run/qcom-fv-gdm-manual-stop", F_OK) == 0) ? " (manual-stop)" : "");
	printf("tty1_getty          : %s\n",
	       is_tty1_getty_active() ? "active" : "inactive");

	if (find_active_seat0_session(&sess)) {
		char action[64] = "n/a";
		int pmode = -1;

		printf("active_session      : %s (user=%s uid=%u type=%s class=%s)\n",
		       sess.id, sess.user, (unsigned int)sess.uid,
		       sess.type, sess.sclass);
		if (strcmp(sess.type, "wayland") == 0 || strcmp(sess.type, "x11") == 0) {
			query_gnome_power_button_action(&sess, action, sizeof(action));
			query_mutter_powersave_mode(&sess, &pmode);
			printf("power_button_action : %s\n", action);
			printf("short_press_toggle  : %s\n",
			       is_action_nothing(action) ?
			       "enabled (single=screen on/off, double=gdm on/off)" :
			       "disabled (delegated to GNOME)");
			if (pmode >= 0)
				printf("mutter_powersave    : %d\n", pmode);
		} else {
			query_local_users_non_nothing_action(action, sizeof(action));
			if (strcmp(action, "n/a") == 0)
				snprintf(action, sizeof(action), "'nothing'");
			printf("power_button_action : %s\n", action);
			printf("short_press_toggle  : %s\n",
			       is_action_nothing(action) ?
			       "enabled (single=tty screen on/off, double=gdm on/off)" :
			       "disabled (delegated to GNOME)");
		}
	} else {
		char action[64] = "'nothing'";
		query_local_users_non_nothing_action(action, sizeof(action));
		printf("active_session      : none\n");
		printf("power_button_action : %s\n", action);
		printf("short_press_toggle  : %s\n",
		       is_action_nothing(action) ?
		       "enabled (single=tty screen on/off, double=gdm on/off)" :
		       "disabled (delegated to GNOME)");
	}
	return 0;
}

static void drain_input_events(int ev_fd)
{
	struct input_event evs[16];

	if (ev_fd < 0)
		return;
	while (read(ev_fd, evs, sizeof(evs)) > 0)
		;
}

static int run_daemon(void)
{
	int lock_fd;
	int pipe_fds[2] = { -1, -1 };
	int ev_fd = -1;
	char ev_node[PATH_MAX] = "";
	char ev_name[128] = "";
	bool running = true;
	bool ev_grabbed = false;
	bool cfg_fp_valid = false;
	uint64_t cfg_fp = 0;
	bool key_down = false;
	bool press_was_blanked = false;
	bool press_had_drm = false;
	bool pending_single = false;
	bool click1_was_blanked = false;
	bool click1_had_drm = false;
	int64_t press_ts_ms = 0;
	int64_t click1_release_ms = 0;
	int64_t last_action_ms = -DEBOUNCE_MS;

	lock_fd = open(LOCK_FILE, O_CREAT | O_RDWR | O_CLOEXEC, 0644);
	if (lock_fd < 0) {
		fprintf(stderr, "qcom-fv-powerkey: failed opening %s: %s\n",
			LOCK_FILE, strerror(errno));
		return 1;
	}
	if (flock(lock_fd, LOCK_EX | LOCK_NB) != 0) {
		fprintf(stderr, "qcom-fv-powerkey: daemon is already running\n");
		close(lock_fd);
		return 1;
	}

	if (pipe2(pipe_fds, O_NONBLOCK | O_CLOEXEC) != 0) {
		fprintf(stderr, "qcom-fv-powerkey: pipe2 failed: %s\n", strerror(errno));
		close(lock_fd);
		return 1;
	}
	g_sig_pipe_w = pipe_fds[1];

	{
		struct sigaction sa;
		memset(&sa, 0, sizeof(sa));
		sigemptyset(&sa.sa_mask);
		sa.sa_flags = SA_RESTART;
		sa.sa_handler = on_sig_stop;
		sigaction(SIGTERM, &sa, NULL);
		sigaction(SIGINT, &sa, NULL);
	}

	while (running) {
		if (ev_fd < 0) {
			if (find_powerkey_node(ev_node, sizeof(ev_node),
					       ev_name, sizeof(ev_name))) {
				ev_fd = open(ev_node, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
				if (ev_fd >= 0) {
					key_down = false;
					ev_grabbed = false;
					cfg_fp_valid = false;
					log_msg("listening on %s (%s)", ev_node, ev_name);
					sync_powerkey_grab(ev_fd, &ev_grabbed,
							   &cfg_fp_valid, &cfg_fp, true);
				}
			}
			if (ev_fd < 0) {
				struct pollfd spfd = {
					.fd = pipe_fds[0],
					.events = POLLIN,
					.revents = 0,
				};
				if (poll(&spfd, 1, 1000) > 0 && (spfd.revents & POLLIN))
					break;
				continue;
			}
		}

		if (!key_down && !pending_single)
			sync_powerkey_grab(ev_fd, &ev_grabbed,
					   &cfg_fp_valid, &cfg_fp, false);

		struct pollfd pfds[2] = {
			{ .fd = pipe_fds[0], .events = POLLIN, .revents = 0 },
			{ .fd = ev_fd, .events = POLLIN, .revents = 0 },
		};
		int poll_timeout = GRAB_POLL_MS;
		if (pending_single) {
			int64_t now_ms = monotonic_ms();
			if (!key_down) {
				int64_t rem = (click1_release_ms + DOUBLE_CLICK_MS) - now_ms;
				poll_timeout = (rem > 0) ? (int)rem : 0;
			} else {
				int64_t rem = (press_ts_ms + SHORT_PRESS_MAX_MS) - now_ms;
				poll_timeout = (rem > 0) ? (int)rem : 50;
			}
		}

		int pr = poll(pfds, 2, poll_timeout);
		if (pr < 0) {
			if (errno == EINTR)
				continue;
			break;
		}

		if (pr == 0) {
			if (pending_single && !key_down) {
				pending_single = false;
				last_action_ms = monotonic_ms();
				perform_powerkey_toggle(true,
							click1_was_blanked,
							click1_had_drm,
							!ev_grabbed);
				drain_input_events(ev_fd);
				sync_powerkey_grab(ev_fd, &ev_grabbed,
						   &cfg_fp_valid, &cfg_fp, true);
			}
			continue;
		}

		if (pfds[0].revents & POLLIN) {
			char sbuf[32];
			ssize_t sn = read(pipe_fds[0], sbuf, sizeof(sbuf));
			for (ssize_t i = 0; i < sn; i++) {
				if (sbuf[i] == 'Q')
					running = false;
			}
			if (!running)
				break;
		}

		if (pfds[1].revents & (POLLERR | POLLHUP | POLLNVAL)) {
			log_msg("input node %s closed; rediscovering", ev_node);
			close(ev_fd);
			ev_fd = -1;
			ev_grabbed = false;
			cfg_fp_valid = false;
			key_down = false;
			pending_single = false;
			continue;
		}

		if (!(pfds[1].revents & POLLIN))
			continue;

		for (;;) {
			struct input_event evs[16];
			ssize_t rn = read(ev_fd, evs, sizeof(evs));

			if (rn < 0) {
				if (errno == EAGAIN || errno == EINTR)
					break;
				close(ev_fd);
				ev_fd = -1;
				ev_grabbed = false;
				cfg_fp_valid = false;
				key_down = false;
				break;
			}
			if (rn < (ssize_t)sizeof(struct input_event))
				break;

			size_t cnt = (size_t)rn / sizeof(struct input_event);
			for (size_t i = 0; i < cnt; i++) {
				if (evs[i].type != EV_KEY || evs[i].code != KEY_POWER)
					continue;

				if (evs[i].value == 1) {
					int64_t now_ms = monotonic_ms();
					if (pending_single &&
					    (now_ms - click1_release_ms) > DOUBLE_CLICK_MS) {
						pending_single = false;
						last_action_ms = now_ms;
						perform_powerkey_toggle(true,
									click1_was_blanked,
									click1_had_drm,
									false);
					}
					press_ts_ms = monotonic_ms();
					press_was_blanked =
						inspect_drm_blank_state(&press_had_drm);
					key_down = true;
				} else if (evs[i].value == 0 && key_down) {
					int64_t now_ms = monotonic_ms();
					int64_t dur_ms = now_ms - press_ts_ms;

					key_down = false;
					if (dur_ms < 0 || dur_ms >= SHORT_PRESS_MAX_MS) {
						pending_single = false;
						log_msg("[LONG_PRESS_IGNORE] duration=%lldms",
							(long long)dur_ms);
						continue;
					}

					if (pending_single) {
						bool aborted_by_input = false;
						int64_t gap_ms = press_ts_ms - click1_release_ms;
						if (gap_ms < MIN_CLICK_GAP_MS)
							continue;
						pending_single = false;
						last_action_ms = monotonic_ms();
						perform_gdm_toggle(click1_had_drm,
								   click1_was_blanked,
								   ev_fd,
								   pipe_fds[0],
								   &aborted_by_input);
						if (!aborted_by_input)
							drain_input_events(ev_fd);
						sync_powerkey_grab(ev_fd, &ev_grabbed,
								   &cfg_fp_valid, &cfg_fp, true);
						break;
					}

					if (now_ms - last_action_ms < DEBOUNCE_MS)
						continue;

					pending_single = true;
					click1_release_ms = now_ms;
					click1_was_blanked = press_was_blanked;
					click1_had_drm = press_had_drm;
				}
			}
		}
	}

	g_sig_pipe_w = -1;
	if (ev_fd >= 0) {
		if (ev_grabbed)
			ioctl(ev_fd, EVIOCGRAB, 0);
		close(ev_fd);
	}
	close(pipe_fds[0]);
	close(pipe_fds[1]);
	close(lock_fd);
	return 0;
}

int main(int argc, char **argv)
{
	const char *cmd = (argc >= 2) ? argv[1] : "daemon";

	if (strcmp(cmd, "daemon") == 0)
		return run_daemon();
	if (strcmp(cmd, "status") == 0)
		return print_status();
	if (strcmp(cmd, "toggle") == 0) {
		bool has_drm = false;
		bool blanked = inspect_drm_blank_state(&has_drm);
		return perform_powerkey_toggle(false, blanked, has_drm, false);
	}
	if (strcmp(cmd, "toggle-gdm") == 0) {
		bool has_drm = false;
		bool blanked = inspect_drm_blank_state(&has_drm);
		return perform_gdm_toggle(has_drm, blanked, -1, -1, NULL);
	}

	fprintf(stderr, "Usage: %s [daemon|status|toggle|toggle-gdm]\n", argv[0]);
	return 2;
}
