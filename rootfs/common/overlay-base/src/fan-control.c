// SPDX-License-Identifier: GPL-2.0-only
/*
 * Generic Linux PWM Fan Thermal Curve Controller & Simultaneous Vol+/Vol- Toggle
 *
 * Zero-dependency single-file C daemon & CLI for FV01 (QCS6490, faiot-fan) and
 * FV04 (QCS8550, pwm-fan hwmon, with automatic legacy 5.15.* delegation):
 *   - Editable runtime configuration at /etc/fan-control.conf (hot-reloadable via
 *     `fan-control reload` / SIGHUP without recompiling Device Tree or rebooting).
 *   - Arbitrary multi-point temperature-to-PWM curves (0..255 or 0%..100%),
 *     `step` or `linear` interpolation, configurable cooling & stop hysteresis,
 *     configurable PWM frequency, and multi-sensor max-temperature aggregation.
 *   - Ultra-low runtime overhead: resolves matching thermal_zone* / hwmon sensors
 *     only on startup/reload (never triggering SPMI ADC conversions on unrelated
 *     PMIC NTC thermal zones), caches open sensor FDs for single-syscall pread(),
 *     sleeps in poll(), and skips redundant sysfs writes when target PWM is unchanged.
 *   - Hardware fail-safe: releases fan control back to the kernel Device Tree
 *     `step_wise` thermal governor upon daemon stop, while always keeping thermal
 *     zones `enabled` (preventing Qualcomm TSENS v2 disabled-zone IRQ storms).
 *   - Simultaneous Volume+ & Volume- press (0.6s debounce, unlocked only after
 *     both keys are released) toggles between `off` (0% PWM + 5V fan power cut)
 *     and `auto` (persisted atomically in /var/lib/fan-control/state).
 */

#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <fnmatch.h>
#include <limits.h>
#include <linux/input.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/utsname.h>
#include <time.h>
#include <unistd.h>

#define DEFAULT_CONF_PATH  "/etc/fan-control.conf"
#define STATE_FILE         "/var/lib/fan-control/state"
#define LEGACY_STATE_FV04  "/var/lib/fv04-fan/state"
#define LEGACY_STATE_FV01  "/var/lib/fv01-fan/state"
#define PID_FILE           "/run/fan-control.pid"
#define LOCK_FILE          "/run/fan-control.lock"
#define STATUS_FILE        "/run/fan-control.status"
#define FAIOT_FAN_DIR      "/sys/devices/platform/faiot-fan/fan"
#define FACTORY_515_BIN    "/usr/local/sbin/fv04-fan-key-toggle"

#define DEBOUNCE_MS        600LL
#define MAX_CURVE_POINTS   32
#define MAX_SENSORS        32
#define MAX_CACHED_FDS     64
#define SELF_HEAL_TICKS    30

enum control_mode {
	CTRL_USERSPACE = 0,
	CTRL_KERNEL    = 1,
};

enum curve_interp {
	INTERP_STEP   = 0,
	INTERP_LINEAR = 1,
};

enum fan_mode {
	MODE_AUTO = 0,
	MODE_OFF  = 1,
};

enum hw_backend {
	BACKEND_NONE      = 0,
	BACKEND_PWM_FAN   = 1,
	BACKEND_FAIOT_FAN = 2,
};

struct curve_point {
	double temp_c;
	int pwm; /* 0..255 */
};

struct fan_config {
	enum control_mode control;
	enum curve_interp curve_mode;
	double hysteresis_c;
	double stop_hysteresis_c;
	double poll_interval_sec;
	bool has_pwm_freq;
	int pwm_freq_hz;
	int num_sensors;
	char sensors[MAX_SENSORS][64];
	int num_points;
	struct curve_point curve[MAX_CURVE_POINTS];
};

struct curve_evaluator {
	int step_idx;
	bool has_linear_anchor;
	double linear_anchor_c;
};

struct cached_sensor_fd {
	int fd;
	char label[160];
};

struct sensor_cache {
	int count;
	struct cached_sensor_fd items[MAX_CACHED_FDS];
};

struct fan_hardware {
	enum hw_backend backend;
	char hwmon_dir[512];
	char tz_dir[512];
	char cdev_dir[512];
	char fallback_zone[64];
	int last_written_pwm;
	int poll_tick_count;
};

struct daemon_status {
	bool valid;
	pid_t pid;
	int reload_seq;
	enum fan_mode mode;
	struct fan_config cfg;
	char last_error[256];
};

static int g_sig_pipe_w = -1;

static void log_msg(const char *fmt, ...)
	__attribute__((format(printf, 1, 2)));

static void log_msg(const char *fmt, ...)
{
	va_list ap;

	fputs("fan-control: ", stdout);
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

static bool file_exists(const char *path)
{
	struct stat st;

	return stat(path, &st) == 0 && S_ISREG(st.st_mode);
}

static bool path_exists(const char *path)
{
	struct stat st;

	return stat(path, &st) == 0;
}

static bool dir_exists(const char *path)
{
	struct stat st;

	return stat(path, &st) == 0 && S_ISDIR(st.st_mode);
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
	char tmp[512];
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

	fd = open(path, O_WRONLY | O_TRUNC | O_CLOEXEC);
	if (fd < 0)
		return -1;
	n = write(fd, val, len);
	close(fd);
	return (n == (ssize_t)len) ? 0 : -1;
}

static int mkdir_p(const char *dir, mode_t mode)
{
	char tmp[PATH_MAX];
	size_t len;

	if (snprintf(tmp, sizeof(tmp), "%s", dir) >= (int)sizeof(tmp))
		return -1;
	len = strlen(tmp);
	if (len == 0)
		return 0;
	if (tmp[len - 1] == '/' && len > 1)
		tmp[len - 1] = '\0';
	for (char *p = tmp + 1; *p; p++) {
		if (*p == '/') {
			*p = '\0';
			if (mkdir(tmp, mode) != 0 && errno != EEXIST)
				return -1;
			*p = '/';
		}
	}
	if (mkdir(tmp, mode) != 0 && errno != EEXIST)
		return -1;
	return 0;
}

static void maybe_delegate_legacy_515(char **argv)
{
	struct utsname uts;
	struct stat st_self, st_fac;

	if (uname(&uts) != 0)
		return;
	if (strncmp(uts.release, "5.15.", 5) != 0)
		return;
	if (access(FACTORY_515_BIN, X_OK) != 0)
		return;
	if (stat("/proc/self/exe", &st_self) == 0 &&
	    stat(FACTORY_515_BIN, &st_fac) == 0 &&
	    st_self.st_dev == st_fac.st_dev &&
	    st_self.st_ino == st_fac.st_ino)
		return;
	argv[0] = (char *)FACTORY_515_BIN;
	execv(FACTORY_515_BIN, argv);
}

static bool str_is_digits_signed(const char *s)
{
	if (!s || !*s)
		return false;
	if (*s == '-' || *s == '+')
		s++;
	if (!*s)
		return false;
	while (*s) {
		if (!isdigit((unsigned char)*s))
			return false;
		s++;
	}
	return true;
}

static bool parse_strict_double(const char *s, double *out)
{
	char *end = NULL;
	double v;

	if (!s || !*s)
		return false;
	errno = 0;
	v = strtod(s, &end);
	if (errno != 0 || end == s || *end != '\0' || !isfinite(v))
		return false;
	*out = v;
	return true;
}

static bool parse_strict_int(const char *s, int *out)
{
	char *end = NULL;
	long v;

	if (!s || !*s)
		return false;
	errno = 0;
	v = strtol(s, &end, 10);
	if (errno != 0 || end == s || *end != '\0' || v < INT_MIN || v > INT_MAX)
		return false;
	*out = (int)v;
	return true;
}

static void detect_default_sensor(char *out, size_t outsz)
{
	DIR *d;
	struct dirent *de;

	d = opendir("/sys/class/thermal");
	if (d) {
		while ((de = readdir(d)) != NULL) {
			char tz_path[512];
			DIR *zd;
			struct dirent *zde;

			if (strncmp(de->d_name, "thermal_zone", 12) != 0)
				continue;
			snprintf(tz_path, sizeof(tz_path), "/sys/class/thermal/%s", de->d_name);
			zd = opendir(tz_path);
			if (!zd)
				continue;
			while ((zde = readdir(zd)) != NULL) {
				char ctype_p[PATH_MAX];
				char ctype[64];

				if (strncmp(zde->d_name, "cdev", 4) != 0 ||
				    !isdigit((unsigned char)zde->d_name[4]))
					continue;
				if (strchr(zde->d_name, '_') != NULL)
					continue;
				snprintf(ctype_p, sizeof(ctype_p), "%s/%s/type", tz_path, zde->d_name);
				if (read_trimmed(ctype_p, ctype, sizeof(ctype)) &&
				    (strcmp(ctype, "pwm-fan") == 0 || strcmp(ctype, "fv01-fan") == 0)) {
					char ztype_p[PATH_MAX];
					char ztype[64];

					snprintf(ztype_p, sizeof(ztype_p), "%s/type", tz_path);
					if (read_trimmed(ztype_p, ztype, sizeof(ztype)) && ztype[0]) {
						snprintf(out, outsz, "%s", ztype);
						closedir(zd);
						closedir(d);
						return;
					}
				}
			}
			closedir(zd);
		}
		closedir(d);
	}

	static const char *const candidates[] = {
		"cpuss1-thermal", "cpu1-thermal", "cpu-thermal"
	};
	for (size_t i = 0; i < sizeof(candidates) / sizeof(candidates[0]); i++) {
		d = opendir("/sys/class/thermal");
		if (!d)
			break;
		while ((de = readdir(d)) != NULL) {
			char ztype_p[PATH_MAX];
			char ztype[64];

			if (strncmp(de->d_name, "thermal_zone", 12) != 0)
				continue;
			snprintf(ztype_p, sizeof(ztype_p), "/sys/class/thermal/%s/type", de->d_name);
			if (read_trimmed(ztype_p, ztype, sizeof(ztype)) &&
			    strcmp(ztype, candidates[i]) == 0) {
				snprintf(out, outsz, "%s", candidates[i]);
				closedir(d);
				return;
			}
		}
		closedir(d);
	}

	{
		char compat[256];
		int n = read_small_file("/proc/device-tree/compatible", compat, sizeof(compat));

		if (n > 0) {
			for (int i = 0; i < n; i++) {
				if (compat[i] == '\0')
					compat[i] = ' ';
				else
					compat[i] = (char)tolower((unsigned char)compat[i]);
			}
			if (strstr(compat, "qcs6490") || strstr(compat, "sc7280") || strstr(compat, "kodiak")) {
				snprintf(out, outsz, "cpu1-thermal");
				return;
			}
		}
	}
	snprintf(out, outsz, "cpuss1-thermal");
}

static void init_default_config(struct fan_config *cfg, const char *default_sensor)
{
	char sensor[64];

	memset(cfg, 0, sizeof(*cfg));
	if (default_sensor && default_sensor[0])
		snprintf(sensor, sizeof(sensor), "%s", default_sensor);
	else
		detect_default_sensor(sensor, sizeof(sensor));

	cfg->control = CTRL_USERSPACE;
	cfg->curve_mode = INTERP_STEP;
	cfg->hysteresis_c = 2.0;
	cfg->stop_hysteresis_c = 5.0;
	cfg->poll_interval_sec = 1.0;
	cfg->has_pwm_freq = true;
	cfg->pwm_freq_hz = 25000;
	cfg->num_sensors = 1;
	snprintf(cfg->sensors[0], sizeof(cfg->sensors[0]), "%s", sensor);

	cfg->num_points = 4;
	cfg->curve[0].temp_c = 35.0;
	cfg->curve[0].pwm = (strcmp(sensor, "cpu1-thermal") == 0) ? 77 : 90;
	cfg->curve[1].temp_c = 50.0;
	cfg->curve[1].pwm = 128;
	cfg->curve[2].temp_c = 70.0;
	cfg->curve[2].pwm = 192;
	cfg->curve[3].temp_c = 80.0;
	cfg->curve[3].pwm = 255;
}

static bool parse_duty_token(const char *raw_duty, int *pwm_out, char *err, size_t errsz)
{
	char buf[64];
	char *s;
	size_t len;

	snprintf(buf, sizeof(buf), "%s", raw_duty);
	s = trim_inplace(buf);
	len = strlen(s);
	if (len == 0) {
		snprintf(err, errsz, "empty duty value");
		return false;
	}
	if (s[len - 1] == '%') {
		double pct;

		s[len - 1] = '\0';
		s = trim_inplace(s);
		if (!parse_strict_double(s, &pct) || pct < 0.0 || pct > 100.0) {
			snprintf(err, errsz, "duty percentage out of range 0%%..100%%: '%s'", raw_duty);
			return false;
		}
		if (pct == 0.0) {
			*pwm_out = 0;
		} else {
			int v = (int)ceil(pct * 255.0 / 100.0 - 1e-9);
			if (v < 1)
				v = 1;
			if (v > 255)
				v = 255;
			*pwm_out = v;
		}
		return true;
	}

	{
		int val;

		if (!parse_strict_int(s, &val) || val < 0 || val > 255) {
			snprintf(err, errsz, "raw PWM duty out of range 0..255: '%s'", raw_duty);
			return false;
		}
		*pwm_out = val;
		return true;
	}
}

static int cmp_curve_pt(const void *a, const void *b)
{
	const struct curve_point *pa = (const struct curve_point *)a;
	const struct curve_point *pb = (const struct curve_point *)b;

	if (pa->temp_c < pb->temp_c)
		return -1;
	if (pa->temp_c > pb->temp_c)
		return 1;
	return 0;
}

static bool parse_curve_spec(const char *spec, struct curve_point *pts, int *count_out,
			     char *err, size_t errsz)
{
	char buf[1024];
	int n = 0;
	char *p;

	if (snprintf(buf, sizeof(buf), "%s", spec) >= (int)sizeof(buf)) {
		snprintf(err, errsz, "curve specification too long");
		return false;
	}
	for (p = buf; *p; p++) {
		if (*p == ',')
			*p = ' ';
	}

	p = buf;
	while (*p) {
		char *tok;
		char *colon;
		double temp_c;
		int pwm;

		while (*p && isspace((unsigned char)*p))
			p++;
		if (!*p)
			break;
		tok = p;
		while (*p && !isspace((unsigned char)*p))
			p++;
		if (*p)
			*p++ = '\0';

		if (n >= MAX_CURVE_POINTS) {
			snprintf(err, errsz, "too many curve points (max %d)", MAX_CURVE_POINTS);
			return false;
		}
		colon = strchr(tok, ':');
		if (!colon) {
			snprintf(err, errsz, "invalid curve point '%.80s' (expected '<temp_c>:<duty>')", tok);
			return false;
		}
		*colon = '\0';
		if (!parse_strict_double(tok, &temp_c) || temp_c < -20.0 || temp_c > 120.0) {
			snprintf(err, errsz, "curve temperature out of range -20..120 C: '%.80s'", tok);
			return false;
		}
		if (!parse_duty_token(colon + 1, &pwm, err, errsz))
			return false;
		pts[n].temp_c = temp_c;
		pts[n].pwm = pwm;
		n++;
	}

	if (n == 0) {
		snprintf(err, errsz, "curve cannot be empty");
		return false;
	}
	qsort(pts, (size_t)n, sizeof(pts[0]), cmp_curve_pt);
	for (int i = 1; i < n; i++) {
		if (fabs(pts[i].temp_c - pts[i - 1].temp_c) < 1e-6) {
			snprintf(err, errsz, "duplicate temperature %g C in curve", pts[i].temp_c);
			return false;
		}
	}
	*count_out = n;
	return true;
}

static void strip_inline_comment(char *line)
{
	bool in_quote = false;
	char quote_ch = 0;

	for (char *p = line; *p; p++) {
		if ((*p == '"' || *p == '\'') && (p == line || p[-1] != '\\')) {
			if (!in_quote) {
				in_quote = true;
				quote_ch = *p;
			} else if (*p == quote_ch) {
				in_quote = false;
			}
			continue;
		}
		if (!in_quote && (*p == '#' || *p == ';')) {
			if (p == line || isspace((unsigned char)p[-1])) {
				*p = '\0';
				return;
			}
		}
	}
}

static void str_tolower_inplace(char *s)
{
	for (; *s; s++)
		*s = (char)tolower((unsigned char)*s);
}

static bool load_fan_config(const char *conf_path, const char *default_sensor,
			    struct fan_config *out_cfg, char *err, size_t errsz)
{
	struct fan_config cfg;
	FILE *fp;
	char line[1024];
	char cur_section[64] = "";
	bool saw_fan_section = false;
	bool saw_hyst = false;
	bool saw_stop_hyst = false;

	if (err && errsz > 0)
		err[0] = '\0';
	init_default_config(&cfg, default_sensor);

	if (!file_exists(conf_path)) {
		*out_cfg = cfg;
		return true;
	}

	fp = fopen(conf_path, "re");
	if (!fp) {
		snprintf(err, errsz, "cannot open %s: %s", conf_path, strerror(errno));
		return false;
	}

	/* First check if [fan] exists so we mirror configparser section precedence */
	while (fgets(line, sizeof(line), fp) != NULL) {
		char *s;

		strip_inline_comment(line);
		s = trim_inplace(line);
		if (s[0] == '[') {
			char *rb = strchr(s, ']');
			if (rb) {
				*rb = '\0';
				char *sec = trim_inplace(s + 1);
				str_tolower_inplace(sec);
				if (strcmp(sec, "fan") == 0)
					saw_fan_section = true;
			}
		}
	}
	rewind(fp);

	bool active_section = !saw_fan_section;
	bool locked_first_sec = false;

	while (fgets(line, sizeof(line), fp) != NULL) {
		char *s;
		char *eq;
		char *key;
		char *val;

		strip_inline_comment(line);
		s = trim_inplace(line);
		if (!*s || *s == '#' || *s == ';')
			continue;

		if (s[0] == '[') {
			char *rb = strchr(s, ']');
			if (!rb) {
				fclose(fp);
				snprintf(err, errsz, "malformed section header in %s", conf_path);
				return false;
			}
			*rb = '\0';
			snprintf(cur_section, sizeof(cur_section), "%s", trim_inplace(s + 1));
			str_tolower_inplace(cur_section);
			if (saw_fan_section) {
				active_section = (strcmp(cur_section, "fan") == 0);
			} else {
				if (!locked_first_sec) {
					locked_first_sec = true;
					active_section = true;
				} else {
					active_section = false;
				}
			}
			continue;
		}

		if (!active_section)
			continue;

		eq = strchr(s, '=');
		if (!eq) {
			fclose(fp);
			snprintf(err, errsz, "malformed line in %s: '%s'", conf_path, s);
			return false;
		}
		*eq = '\0';
		key = trim_inplace(s);
		val = trim_inplace(eq + 1);
		str_tolower_inplace(key);

		if (strcmp(key, "control") == 0) {
			char vlow[32];
			snprintf(vlow, sizeof(vlow), "%s", val);
			str_tolower_inplace(vlow);
			if (strcmp(vlow, "userspace") == 0) {
				cfg.control = CTRL_USERSPACE;
			} else if (strcmp(vlow, "kernel") == 0) {
				cfg.control = CTRL_KERNEL;
			} else {
				fclose(fp);
				snprintf(err, errsz, "invalid control='%s' (expected 'userspace' or 'kernel')", val);
				return false;
			}
		} else if (strcmp(key, "curve_mode") == 0) {
			char vlow[32];
			snprintf(vlow, sizeof(vlow), "%s", val);
			str_tolower_inplace(vlow);
			if (strcmp(vlow, "step") == 0) {
				cfg.curve_mode = INTERP_STEP;
			} else if (strcmp(vlow, "linear") == 0) {
				cfg.curve_mode = INTERP_LINEAR;
			} else {
				fclose(fp);
				snprintf(err, errsz, "invalid curve_mode='%s' (expected 'step' or 'linear')", val);
				return false;
			}
		} else if (strcmp(key, "hysteresis_c") == 0) {
			double v;
			if (!parse_strict_double(val, &v) || v < 0.0 || v > 30.0) {
				fclose(fp);
				snprintf(err, errsz, "hysteresis_c out of range 0..30: '%s'", val);
				return false;
			}
			cfg.hysteresis_c = v;
			saw_hyst = true;
		} else if (strcmp(key, "stop_hysteresis_c") == 0) {
			if (val[0] != '\0') {
				double v;
				if (!parse_strict_double(val, &v) || v < 0.0 || v > 40.0) {
					fclose(fp);
					snprintf(err, errsz, "stop_hysteresis_c out of range 0..40: '%s'", val);
					return false;
				}
				cfg.stop_hysteresis_c = v;
				saw_stop_hyst = true;
			}
		} else if (strcmp(key, "poll_interval_sec") == 0) {
			double v;
			if (!parse_strict_double(val, &v) || v < 0.2 || v > 10.0) {
				fclose(fp);
				snprintf(err, errsz, "poll_interval_sec out of range 0.2..10.0: '%s'", val);
				return false;
			}
			cfg.poll_interval_sec = v;
		} else if (strcmp(key, "pwm_freq_hz") == 0) {
			char vlow[32];
			snprintf(vlow, sizeof(vlow), "%s", val);
			str_tolower_inplace(vlow);
			if (!vlow[0] || strcmp(vlow, "default") == 0 ||
			    strcmp(vlow, "keep") == 0 || strcmp(vlow, "dt") == 0) {
				cfg.has_pwm_freq = false;
				cfg.pwm_freq_hz = 0;
			} else {
				int f;
				if (!parse_strict_int(val, &f) || f < 100 || f > 100000) {
					fclose(fp);
					snprintf(err, errsz, "pwm_freq_hz out of range 100..100000: '%s'", val);
					return false;
				}
				cfg.has_pwm_freq = true;
				cfg.pwm_freq_hz = f;
			}
		} else if (strcmp(key, "sensors") == 0) {
			char sbuf[512];
			int cnt = 0;
			char *saveptr = NULL;

			snprintf(sbuf, sizeof(sbuf), "%s", val);
			for (char *tok = strtok_r(sbuf, ",", &saveptr);
			     tok != NULL;
			     tok = strtok_r(NULL, ",", &saveptr)) {
				char *t = trim_inplace(tok);
				if (!*t)
					continue;
				if (cnt < MAX_SENSORS) {
					snprintf(cfg.sensors[cnt], sizeof(cfg.sensors[cnt]), "%s", t);
					cnt++;
				}
			}
			if (cnt == 0 ||
			    (cnt == 1 && (strcasecmp(cfg.sensors[0], "auto") == 0 ||
					  strcasecmp(cfg.sensors[0], "default") == 0))) {
				struct fan_config def;
				init_default_config(&def, default_sensor);
				cfg.num_sensors = 1;
				snprintf(cfg.sensors[0], sizeof(cfg.sensors[0]), "%s", def.sensors[0]);
			} else {
				cfg.num_sensors = cnt;
			}
		} else if (strcmp(key, "curve") == 0) {
			if (val[0] != '\0') {
				if (!parse_curve_spec(val, cfg.curve, &cfg.num_points, err, errsz)) {
					fclose(fp);
					return false;
				}
			}
		}
	}
	fclose(fp);

	if (saw_hyst && !saw_stop_hyst)
		cfg.stop_hysteresis_c = cfg.hysteresis_c;

	*out_cfg = cfg;
	return true;
}

static void evaluator_reset(struct curve_evaluator *ev)
{
	ev->step_idx = -1;
	ev->has_linear_anchor = false;
	ev->linear_anchor_c = 0.0;
}

static int evaluator_evaluate(struct curve_evaluator *ev, const struct fan_config *cfg, double temp_c)
{
	const struct curve_point *pts = cfg->curve;
	int n = cfg->num_points;

	if (n <= 0)
		return 0;

	if (cfg->curve_mode == INTERP_LINEAR) {
		const struct curve_point *first = &pts[0];
		double t;

		if (!ev->has_linear_anchor) {
			if (first->temp_c > 0.0 && temp_c < first->temp_c)
				return 0;
			ev->has_linear_anchor = true;
			ev->linear_anchor_c = temp_c;
		} else {
			if (temp_c >= ev->linear_anchor_c)
				ev->linear_anchor_c = temp_c;
			else if ((ev->linear_anchor_c - temp_c) >= cfg->hysteresis_c)
				ev->linear_anchor_c = temp_c;
		}

		if (first->temp_c > 0.0 && temp_c < (first->temp_c - cfg->stop_hysteresis_c)) {
			ev->has_linear_anchor = false;
			return 0;
		}

		t = ev->linear_anchor_c;
		if (t <= first->temp_c)
			return first->pwm;
		if (t >= pts[n - 1].temp_c)
			return pts[n - 1].pwm;
		for (int i = 0; i < n - 1; i++) {
			double t0 = pts[i].temp_c, t1 = pts[i + 1].temp_c;
			int p0 = pts[i].pwm, p1 = pts[i + 1].pwm;

			if (t >= t0 && t <= t1) {
				if (t1 <= t0)
					return p1;
				double ratio = (t - t0) / (t1 - t0);
				int v = (int)(p0 + (p1 - p0) * ratio + 0.5);
				if (v < 0)
					v = 0;
				if (v > 255)
					v = 255;
				return v;
			}
		}
		return pts[n - 1].pwm;
	}

	/* step mode */
	for (int idx = n - 1; idx > ev->step_idx; idx--) {
		if (temp_c >= pts[idx].temp_c) {
			ev->step_idx = idx;
			return pts[idx].pwm;
		}
	}
	while (ev->step_idx >= 0) {
		const struct curve_point *cur_pt = &pts[ev->step_idx];
		double hyst = (ev->step_idx == 0) ? cfg->stop_hysteresis_c : cfg->hysteresis_c;

		if (cur_pt->temp_c <= 0.0 && ev->step_idx == 0)
			break;
		if (temp_c < (cur_pt->temp_c - hyst))
			ev->step_idx--;
		else
			break;
	}
	return (ev->step_idx >= 0) ? pts[ev->step_idx].pwm : 0;
}

static enum fan_mode load_saved_state(void)
{
	static const char *const files[] = {
		STATE_FILE, LEGACY_STATE_FV04, LEGACY_STATE_FV01
	};
	char buf[32];

	for (size_t i = 0; i < sizeof(files) / sizeof(files[0]); i++) {
		if (read_trimmed(files[i], buf, sizeof(buf))) {
			if (strcasecmp(buf, "off") == 0)
				return MODE_OFF;
			if (strcasecmp(buf, "auto") == 0)
				return MODE_AUTO;
		}
	}
	return MODE_AUTO;
}

static int save_state_atomic(enum fan_mode mode)
{
	char tmp_path[PATH_MAX];
	int fd;
	const char *s = (mode == MODE_OFF) ? "off\n" : "auto\n";

	if (mkdir_p("/var/lib/fan-control", 0755) != 0)
		return -1;
	snprintf(tmp_path, sizeof(tmp_path), "%s.tmp.%d", STATE_FILE, (int)getpid());
	fd = open(tmp_path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
	if (fd < 0)
		return -1;
	if (write(fd, s, strlen(s)) != (ssize_t)strlen(s) || fsync(fd) != 0) {
		close(fd);
		unlink(tmp_path);
		return -1;
	}
	close(fd);
	if (rename(tmp_path, STATE_FILE) != 0) {
		unlink(tmp_path);
		return -1;
	}
	return 0;
}

static void sensor_cache_close(struct sensor_cache *sc)
{
	for (int i = 0; i < sc->count; i++) {
		if (sc->items[i].fd >= 0)
			close(sc->items[i].fd);
		sc->items[i].fd = -1;
	}
	sc->count = 0;
}

static void sensor_cache_build(struct sensor_cache *sc, const struct fan_config *cfg,
			       const char *fallback_zone)
{
	DIR *d;
	struct dirent *de;
	char fallback_temp_path[PATH_MAX] = "";
	bool want_hwmon = false;

	sensor_cache_close(sc);

	for (int i = 0; i < cfg->num_sensors; i++) {
		if (strcmp(cfg->sensors[i], "nvme") == 0 ||
		    strncmp(cfg->sensors[i], "hwmon:", 6) == 0)
			want_hwmon = true;
	}

	/* Scan thermal_zone*: read ONLY `type` first so unmatched SPMI ADC zones are never touched! */
	d = opendir("/sys/class/thermal");
	if (d) {
		while ((de = readdir(d)) != NULL) {
			char ztype_p[PATH_MAX];
			char temp_p[PATH_MAX];
			char ztype[64];
			bool matched = false;

			if (strncmp(de->d_name, "thermal_zone", 12) != 0)
				continue;
			snprintf(ztype_p, sizeof(ztype_p), "/sys/class/thermal/%s/type", de->d_name);
			if (!read_trimmed(ztype_p, ztype, sizeof(ztype)) || !ztype[0])
				continue;
			snprintf(temp_p, sizeof(temp_p), "/sys/class/thermal/%s/temp", de->d_name);

			if (fallback_zone && strcmp(ztype, fallback_zone) == 0 && !fallback_temp_path[0])
				snprintf(fallback_temp_path, sizeof(fallback_temp_path), "%s", temp_p);

			for (int i = 0; i < cfg->num_sensors; i++) {
				const char *pat = cfg->sensors[i];
				if (strcmp(pat, "nvme") == 0 || strncmp(pat, "hwmon:", 6) == 0)
					continue;
				if (fnmatch(pat, ztype, 0) == 0) {
					matched = true;
					break;
				}
			}
			if (matched && sc->count < MAX_CACHED_FDS) {
				int fd = open(temp_p, O_RDONLY | O_CLOEXEC);
				if (fd >= 0) {
					sc->items[sc->count].fd = fd;
					snprintf(sc->items[sc->count].label,
						 sizeof(sc->items[sc->count].label), "%s", ztype);
					sc->count++;
				}
			}
		}
		closedir(d);
	}

	if (want_hwmon) {
		d = opendir("/sys/class/hwmon");
		if (d) {
			while ((de = readdir(d)) != NULL) {
				char hname_p[600];
				char hdir_p[512];
				char hname[64];
				bool hmatch = false;
				DIR *hd;
				struct dirent *hde;

				if (strncmp(de->d_name, "hwmon", 5) != 0)
					continue;
				snprintf(hdir_p, sizeof(hdir_p), "/sys/class/hwmon/%s", de->d_name);
				snprintf(hname_p, sizeof(hname_p), "%s/name", hdir_p);
				if (!read_trimmed(hname_p, hname, sizeof(hname)) || !hname[0])
					continue;

				for (int i = 0; i < cfg->num_sensors; i++) {
					const char *pat = cfg->sensors[i];
					const char *hpat = NULL;
					if (strcmp(pat, "nvme") == 0)
						hpat = "nvme";
					else if (strncmp(pat, "hwmon:", 6) == 0)
						hpat = pat + 6;
					if (hpat && fnmatch(hpat, hname, 0) == 0) {
						hmatch = true;
						break;
					}
				}
				if (!hmatch)
					continue;

				hd = opendir(hdir_p);
				if (!hd)
					continue;
				while ((hde = readdir(hd)) != NULL) {
					size_t nl = strlen(hde->d_name);
					char tin_p[PATH_MAX];
					char lbl_p[PATH_MAX];
					char prefix[32];
					char lbl[64];
					int fd;

					if (nl <= 10 || strncmp(hde->d_name, "temp", 4) != 0 ||
					    strcmp(hde->d_name + nl - 6, "_input") != 0)
						continue;
					if (sc->count >= MAX_CACHED_FDS)
						break;
					snprintf(prefix, sizeof(prefix), "%.31s", hde->d_name);
					if (strlen(prefix) > 6)
						prefix[strlen(prefix) - 6] = '\0';
					snprintf(tin_p, sizeof(tin_p), "%s/%s", hdir_p, hde->d_name);
					snprintf(lbl_p, sizeof(lbl_p), "%s/%s_label", hdir_p, prefix);
					fd = open(tin_p, O_RDONLY | O_CLOEXEC);
					if (fd < 0)
						continue;
					sc->items[sc->count].fd = fd;
					if (!read_trimmed(lbl_p, lbl, sizeof(lbl)) || !lbl[0])
						snprintf(lbl, sizeof(lbl), "%s", prefix);
					if (strcmp(lbl, "temp1") == 0)
						snprintf(sc->items[sc->count].label,
							 sizeof(sc->items[sc->count].label), "%s", hname);
					else
						snprintf(sc->items[sc->count].label,
							 sizeof(sc->items[sc->count].label), "%s:%s", hname, lbl);
					sc->count++;
				}
				closedir(hd);
			}
			closedir(d);
		}
	}

	if (sc->count == 0 && fallback_temp_path[0] && fallback_zone && fallback_zone[0]) {
		int fd = open(fallback_temp_path, O_RDONLY | O_CLOEXEC);
		if (fd >= 0) {
			sc->items[0].fd = fd;
			snprintf(sc->items[0].label, sizeof(sc->items[0].label), "%s", fallback_zone);
			sc->count = 1;
		}
	}
}

static bool sensor_cache_sample(struct sensor_cache *sc, double *max_temp_out,
				char *hot_name_out, size_t namesz)
{
	bool got_any = false;
	double best_t = -999.0;
	const char *best_name = "fallback-default";

	for (int i = 0; i < sc->count; i++) {
		char buf[64];
		ssize_t n;
		char *s;
		long raw_mc;
		double tc;

		if (sc->items[i].fd < 0)
			return false;
		n = pread(sc->items[i].fd, buf, sizeof(buf) - 1, 0);
		if (n <= 0)
			return false;
		buf[n] = '\0';
		s = trim_inplace(buf);
		if (!str_is_digits_signed(s))
			continue;
		raw_mc = strtol(s, NULL, 10);
		tc = (double)raw_mc / 1000.0;
		if (tc <= -40.0 || tc >= 150.0)
			continue;
		if (!got_any || tc > best_t) {
			got_any = true;
			best_t = tc;
			best_name = sc->items[i].label;
		}
	}

	if (!got_any) {
		*max_temp_out = 45.0;
		snprintf(hot_name_out, namesz, "fallback-default");
		return sc->count == 0;
	}
	*max_temp_out = best_t;
	snprintf(hot_name_out, namesz, "%s", best_name);
	return true;
}

static double read_sensors_oneshot(const struct fan_config *cfg, const char *fallback_zone,
				   char *hot_name_out, size_t namesz)
{
	struct sensor_cache sc;
	double t = 45.0;

	memset(&sc, 0, sizeof(sc));
	sensor_cache_build(&sc, cfg, fallback_zone);
	sensor_cache_sample(&sc, &t, hot_name_out, namesz);
	sensor_cache_close(&sc);
	return t;
}

static bool find_pwmfan_hwmon(char *out, size_t outsz)
{
	DIR *d = opendir("/sys/class/hwmon");
	struct dirent *de;

	if (!d)
		return false;
	while ((de = readdir(d)) != NULL) {
		char np[PATH_MAX];
		char name[64];

		if (strncmp(de->d_name, "hwmon", 5) != 0)
			continue;
		snprintf(np, sizeof(np), "/sys/class/hwmon/%s/name", de->d_name);
		if (read_trimmed(np, name, sizeof(name)) && strcmp(name, "pwmfan") == 0) {
			snprintf(out, outsz, "/sys/class/hwmon/%s", de->d_name);
			closedir(d);
			return true;
		}
	}
	closedir(d);
	return false;
}

static void find_cooling_dev(const char *const *types, size_t ntypes, char *out, size_t outsz)
{
	DIR *d = opendir("/sys/class/thermal");
	struct dirent *de;

	out[0] = '\0';
	if (!d)
		return;
	while ((de = readdir(d)) != NULL) {
		char tp[PATH_MAX];
		char tval[64];

		if (strncmp(de->d_name, "cooling_device", 14) != 0)
			continue;
		snprintf(tp, sizeof(tp), "/sys/class/thermal/%s/type", de->d_name);
		if (!read_trimmed(tp, tval, sizeof(tval)))
			continue;
		for (size_t i = 0; i < ntypes; i++) {
			if (strcmp(tval, types[i]) == 0) {
				snprintf(out, outsz, "/sys/class/thermal/%s", de->d_name);
				closedir(d);
				return;
			}
		}
	}
	closedir(d);
}

static void find_thermal_zone(const char *const *cdev_types, size_t ncdev,
			      const char *const *fallbacks, size_t nfb,
			      char *out, size_t outsz)
{
	DIR *d;
	struct dirent *de;

	out[0] = '\0';
	d = opendir("/sys/class/thermal");
	if (d) {
		while ((de = readdir(d)) != NULL) {
			char tz_p[512];
			DIR *zd;
			struct dirent *zde;

			if (strncmp(de->d_name, "thermal_zone", 12) != 0)
				continue;
			snprintf(tz_p, sizeof(tz_p), "/sys/class/thermal/%s", de->d_name);
			zd = opendir(tz_p);
			if (!zd)
				continue;
			while ((zde = readdir(zd)) != NULL) {
				char cp[PATH_MAX];
				char ct[64];

				if (strncmp(zde->d_name, "cdev", 4) != 0 ||
				    !isdigit((unsigned char)zde->d_name[4]) ||
				    strchr(zde->d_name, '_') != NULL)
					continue;
				snprintf(cp, sizeof(cp), "%s/%s/type", tz_p, zde->d_name);
				if (!read_trimmed(cp, ct, sizeof(ct)))
					continue;
				for (size_t i = 0; i < ncdev; i++) {
					if (strcmp(ct, cdev_types[i]) == 0) {
						snprintf(out, outsz, "%s", tz_p);
						closedir(zd);
						closedir(d);
						return;
					}
				}
			}
			closedir(zd);
		}
		closedir(d);
	}

	for (size_t i = 0; i < nfb; i++) {
		d = opendir("/sys/class/thermal");
		if (!d)
			break;
		while ((de = readdir(d)) != NULL) {
			char tp[PATH_MAX];
			char zt[64];

			if (strncmp(de->d_name, "thermal_zone", 12) != 0)
				continue;
			snprintf(tp, sizeof(tp), "/sys/class/thermal/%s/type", de->d_name);
			if (read_trimmed(tp, zt, sizeof(zt)) && strcmp(zt, fallbacks[i]) == 0) {
				snprintf(out, outsz, "/sys/class/thermal/%s", de->d_name);
				closedir(d);
				return;
			}
		}
		closedir(d);
	}
}

static bool hw_discover(struct fan_hardware *hw, double timeout_sec)
{
	int64_t deadline = monotonic_ms() + (int64_t)(timeout_sec * 1000.0);

	memset(hw, 0, sizeof(*hw));
	hw->last_written_pwm = -1;

	do {
		if (find_pwmfan_hwmon(hw->hwmon_dir, sizeof(hw->hwmon_dir))) {
			static const char *const cdevs[] = { "pwm-fan" };
			static const char *const fbs[] = { "cpuss1-thermal", "cpuss-1", "cpu-thermal" };

			hw->backend = BACKEND_PWM_FAN;
			find_cooling_dev(cdevs, 1, hw->cdev_dir, sizeof(hw->cdev_dir));
			find_thermal_zone(cdevs, 1, fbs, 3, hw->tz_dir, sizeof(hw->tz_dir));
			if (hw->tz_dir[0]) {
				char tp[PATH_MAX];
				snprintf(tp, sizeof(tp), "%s/type", hw->tz_dir);
				if (!read_trimmed(tp, hw->fallback_zone, sizeof(hw->fallback_zone)) ||
				    !hw->fallback_zone[0])
					snprintf(hw->fallback_zone, sizeof(hw->fallback_zone), "cpuss1-thermal");
				return true;
			}
		} else if (dir_exists(FAIOT_FAN_DIR)) {
			static const char *const cdevs[] = { "fv01-fan", "faiot-fan" };
			static const char *const fbs[] = { "cpu1-thermal", "cpu-thermal" };

			hw->backend = BACKEND_FAIOT_FAN;
			find_cooling_dev(cdevs, 2, hw->cdev_dir, sizeof(hw->cdev_dir));
			find_thermal_zone(cdevs, 2, fbs, 2, hw->tz_dir, sizeof(hw->tz_dir));
			if (hw->tz_dir[0]) {
				char tp[PATH_MAX];
				snprintf(tp, sizeof(tp), "%s/type", hw->tz_dir);
				if (!read_trimmed(tp, hw->fallback_zone, sizeof(hw->fallback_zone)) ||
				    !hw->fallback_zone[0])
					snprintf(hw->fallback_zone, sizeof(hw->fallback_zone), "cpu1-thermal");
				return true;
			}
		}
		sleep_ms(500);
	} while (monotonic_ms() < deadline);

	fprintf(stderr, "fan-control: timed out waiting for fan sysfs\n");
	return false;
}

static bool hw_supports_user_control(const struct fan_hardware *hw)
{
	char p1[PATH_MAX], p2[PATH_MAX];

	if (hw->backend == BACKEND_FAIOT_FAN) {
		snprintf(p1, sizeof(p1), "%s/user_control", FAIOT_FAN_DIR);
		snprintf(p2, sizeof(p2), "%s/pwm_raw", FAIOT_FAN_DIR);
		return path_exists(p1) && path_exists(p2);
	}
	if (hw->backend == BACKEND_PWM_FAN && hw->hwmon_dir[0]) {
		snprintf(p1, sizeof(p1), "%s/pwm1_user_control", hw->hwmon_dir);
		return path_exists(p1);
	}
	return false;
}

static void hw_ensure_tz_enabled(const struct fan_hardware *hw)
{
	char mp[PATH_MAX];
	char cur[32];

	if (!hw->tz_dir[0])
		return;
	snprintf(mp, sizeof(mp), "%s/mode", hw->tz_dir);
	if (read_trimmed(mp, cur, sizeof(cur)) && strcmp(cur, "enabled") != 0)
		write_small_file(mp, "enabled\n");
}

static void hw_apply_frequency(const struct fan_hardware *hw, const struct fan_config *cfg)
{
	char fp[PATH_MAX];
	char cur[32];
	char want[32];

	if (!cfg->has_pwm_freq)
		return;
	if (hw->backend == BACKEND_FAIOT_FAN)
		snprintf(fp, sizeof(fp), "%s/pwm_freq", FAIOT_FAN_DIR);
	else
		snprintf(fp, sizeof(fp), "%s/pwm1_freq", hw->hwmon_dir);

	if (!path_exists(fp))
		return;
	snprintf(want, sizeof(want), "%d", cfg->pwm_freq_hz);
	if (!read_trimmed(fp, cur, sizeof(cur)) || strcmp(cur, want) != 0) {
		char wbuf[32];
		snprintf(wbuf, sizeof(wbuf), "%d\n", cfg->pwm_freq_hz);
		if (write_small_file(fp, wbuf) != 0)
			log_msg("warning: failed setting %s=%d: %s", fp, cfg->pwm_freq_hz, strerror(errno));
	}
}

static void hw_apply_off(struct fan_hardware *hw)
{
	char uc_p[PATH_MAX], pwr_p[PATH_MAX], cur[32];

	hw_ensure_tz_enabled(hw);
	hw->last_written_pwm = -1;

	if (hw->backend == BACKEND_FAIOT_FAN) {
		snprintf(uc_p, sizeof(uc_p), "%s/user_control", FAIOT_FAN_DIR);
		snprintf(pwr_p, sizeof(pwr_p), "%s/fan_power", FAIOT_FAN_DIR);
		if (read_trimmed(uc_p, cur, sizeof(cur)) && strcmp(cur, "0") != 0)
			write_small_file(uc_p, "0\n");
		write_small_file(pwr_p, "0\n");
	} else {
		char en_p[PATH_MAX], pwm_p[PATH_MAX];

		snprintf(uc_p, sizeof(uc_p), "%s/pwm1_user_control", hw->hwmon_dir);
		snprintf(en_p, sizeof(en_p), "%s/pwm1_enable", hw->hwmon_dir);
		snprintf(pwm_p, sizeof(pwm_p), "%s/pwm1", hw->hwmon_dir);
		if (read_trimmed(uc_p, cur, sizeof(cur)) && strcmp(cur, "0") != 0)
			write_small_file(uc_p, "0\n");
		if (path_exists(en_p))
			write_small_file(en_p, "0\n");
		else
			write_small_file(pwm_p, "0\n");
	}
}

static int cmp_int_asc(const void *a, const void *b)
{
	int ia = *(const int *)a;
	int ib = *(const int *)b;

	return (ia > ib) - (ia < ib);
}

static void hw_resync_cdev_state(const struct fan_hardware *hw)
{
	char temp_p[PATH_MAX], max_p[PATH_MAX], cur_p[PATH_MAX], buf[64];
	int cur_temp = 0, max_st = 0, target_st = 0;
	int trips[32];
	int ntrips = 0;

	if (!hw->tz_dir[0] || !hw->cdev_dir[0])
		return;
	snprintf(temp_p, sizeof(temp_p), "%s/temp", hw->tz_dir);
	if (!read_trimmed(temp_p, buf, sizeof(buf)) || !parse_strict_int(buf, &cur_temp))
		return;

	for (int idx = 0; idx < 32; idx++) {
		char ttype_p[PATH_MAX], ttemp_p[PATH_MAX], ttype[32];
		int tv;

		snprintf(ttype_p, sizeof(ttype_p), "%s/trip_point_%d_type", hw->tz_dir, idx);
		if (!read_trimmed(ttype_p, ttype, sizeof(ttype)))
			continue;
		if (strcmp(ttype, "active") != 0)
			continue;
		snprintf(ttemp_p, sizeof(ttemp_p), "%s/trip_point_%d_temp", hw->tz_dir, idx);
		if (read_trimmed(ttemp_p, buf, sizeof(buf)) && parse_strict_int(buf, &tv))
			trips[ntrips++] = tv;
	}
	qsort(trips, (size_t)ntrips, sizeof(trips[0]), cmp_int_asc);
	for (int i = 0; i < ntrips; i++) {
		if (cur_temp >= trips[i])
			target_st++;
	}

	snprintf(max_p, sizeof(max_p), "%s/max_state", hw->cdev_dir);
	if (read_trimmed(max_p, buf, sizeof(buf)) && parse_strict_int(buf, &max_st) && max_st > 0) {
		if (target_st > max_st)
			target_st = max_st;
		snprintf(cur_p, sizeof(cur_p), "%s/cur_state", hw->cdev_dir);
		snprintf(buf, sizeof(buf), "%d\n", target_st);
		write_small_file(cur_p, buf);
	}
}

static void hw_apply_kernel_auto(struct fan_hardware *hw, const struct fan_config *cfg)
{
	char uc_p[PATH_MAX], cur[32];

	hw_ensure_tz_enabled(hw);
	hw->last_written_pwm = -1;
	hw_apply_frequency(hw, cfg);

	if (hw->tz_dir[0]) {
		char tp_files[MAX_CURVE_POINTS][PATH_MAX];
		int n_tp = 0;

		for (int idx = 0; idx < 32 && n_tp < MAX_CURVE_POINTS; idx++) {
			char ttype_p[PATH_MAX], ttemp_p[PATH_MAX], ttype[32];

			snprintf(ttype_p, sizeof(ttype_p), "%s/trip_point_%d_type", hw->tz_dir, idx);
			if (!read_trimmed(ttype_p, ttype, sizeof(ttype)))
				continue;
			if (strcmp(ttype, "active") != 0)
				continue;
			snprintf(ttemp_p, sizeof(ttemp_p), "%s/trip_point_%d_temp", hw->tz_dir, idx);
			if (path_exists(ttemp_p)) {
				snprintf(tp_files[n_tp], sizeof(tp_files[n_tp]), "%s", ttemp_p);
				n_tp++;
			}
		}
		if (n_tp == cfg->num_points) {
			for (int i = 0; i < n_tp; i++) {
				int target_mc = (int)llround(cfg->curve[i].temp_c * 1000.0);
				char want[32], wbuf[32];

				snprintf(want, sizeof(want), "%d", target_mc);
				if (!read_trimmed(tp_files[i], cur, sizeof(cur)) || strcmp(cur, want) != 0) {
					snprintf(wbuf, sizeof(wbuf), "%d\n", target_mc);
					write_small_file(tp_files[i], wbuf);
				}
			}
		}
	}

	if (hw->backend == BACKEND_FAIOT_FAN) {
		char pwr_p[PATH_MAX];

		snprintf(uc_p, sizeof(uc_p), "%s/user_control", FAIOT_FAN_DIR);
		snprintf(pwr_p, sizeof(pwr_p), "%s/fan_power", FAIOT_FAN_DIR);
		if (read_trimmed(uc_p, cur, sizeof(cur)) && strcmp(cur, "0") != 0)
			write_small_file(uc_p, "0\n");
		write_small_file(pwr_p, "1\n");
		hw_resync_cdev_state(hw);
	} else {
		char en_p[PATH_MAX];

		snprintf(en_p, sizeof(en_p), "%s/pwm1_enable", hw->hwmon_dir);
		snprintf(uc_p, sizeof(uc_p), "%s/pwm1_user_control", hw->hwmon_dir);
		if (read_trimmed(en_p, cur, sizeof(cur)) && strcmp(cur, "2") != 0)
			write_small_file(en_p, "2\n");
		if (read_trimmed(uc_p, cur, sizeof(cur)) && strcmp(cur, "0") != 0)
			write_small_file(uc_p, "0\n");
		hw_resync_cdev_state(hw);
	}
}

static void hw_apply_userspace_pwm(struct fan_hardware *hw, int target_pwm,
				   const struct fan_config *cfg, bool force)
{
	int clamped = target_pwm < 0 ? 0 : (target_pwm > 255 ? 255 : target_pwm);
	char uc_p[PATH_MAX], cur[32], wbuf[32];

	hw->poll_tick_count++;
	if (!force && hw->last_written_pwm == clamped &&
	    (hw->poll_tick_count % SELF_HEAL_TICKS) != 0)
		return;

	if (force || (hw->poll_tick_count % SELF_HEAL_TICKS) == 0) {
		hw_ensure_tz_enabled(hw);
		hw_apply_frequency(hw, cfg);
	}

	if (hw->backend == BACKEND_FAIOT_FAN) {
		char raw_p[PATH_MAX], pwr_p[PATH_MAX], want[16];

		snprintf(uc_p, sizeof(uc_p), "%s/user_control", FAIOT_FAN_DIR);
		snprintf(raw_p, sizeof(raw_p), "%s/pwm_raw", FAIOT_FAN_DIR);
		snprintf(pwr_p, sizeof(pwr_p), "%s/fan_power", FAIOT_FAN_DIR);

		if (!read_trimmed(uc_p, cur, sizeof(cur)) || strcmp(cur, "1") != 0)
			write_small_file(uc_p, "1\n");

		if (clamped == 0) {
			if (force || hw->last_written_pwm != 0 ||
			    !read_trimmed(raw_p, cur, sizeof(cur)) || strcmp(cur, "0") != 0)
				write_small_file(raw_p, "0\n");
		} else {
			if (force || hw->last_written_pwm <= 0 ||
			    !read_trimmed(pwr_p, cur, sizeof(cur)) || strcmp(cur, "1") != 0)
				write_small_file(pwr_p, "1\n");
			snprintf(want, sizeof(want), "%d", clamped);
			if (force || hw->last_written_pwm != clamped ||
			    !read_trimmed(raw_p, cur, sizeof(cur)) || strcmp(cur, want) != 0) {
				snprintf(wbuf, sizeof(wbuf), "%d\n", clamped);
				write_small_file(raw_p, wbuf);
			}
		}
		hw->last_written_pwm = clamped;
	} else {
		char en_p[PATH_MAX], pwm_p[PATH_MAX], want[16];

		snprintf(uc_p, sizeof(uc_p), "%s/pwm1_user_control", hw->hwmon_dir);
		snprintf(en_p, sizeof(en_p), "%s/pwm1_enable", hw->hwmon_dir);
		snprintf(pwm_p, sizeof(pwm_p), "%s/pwm1", hw->hwmon_dir);

		if (!read_trimmed(uc_p, cur, sizeof(cur)) || strcmp(cur, "1") != 0)
			write_small_file(uc_p, "1\n");
		if (clamped > 0 && read_trimmed(en_p, cur, sizeof(cur)) && strcmp(cur, "0") == 0)
			write_small_file(en_p, "1\n");
		snprintf(want, sizeof(want), "%d", clamped);
		if (force || hw->last_written_pwm != clamped ||
		    !read_trimmed(pwm_p, cur, sizeof(cur)) || strcmp(cur, want) != 0) {
			snprintf(wbuf, sizeof(wbuf), "%d\n", clamped);
			write_small_file(pwm_p, wbuf);
		}
		hw->last_written_pwm = clamped;
	}
}

static enum fan_mode hw_current_mode(const struct fan_hardware *hw)
{
	char p[PATH_MAX], buf[32];

	if (hw->backend == BACKEND_FAIOT_FAN) {
		snprintf(p, sizeof(p), "%s/user_control", FAIOT_FAN_DIR);
		if (read_trimmed(p, buf, sizeof(buf)) && strcmp(buf, "1") == 0)
			return MODE_AUTO;
		snprintf(p, sizeof(p), "%s/fan_power", FAIOT_FAN_DIR);
		if (read_trimmed(p, buf, sizeof(buf)) && strcmp(buf, "0") == 0)
			return MODE_OFF;
		return MODE_AUTO;
	}
	snprintf(p, sizeof(p), "%s/pwm1_user_control", hw->hwmon_dir);
	if (read_trimmed(p, buf, sizeof(buf)) && strcmp(buf, "1") == 0)
		return MODE_AUTO;
	snprintf(p, sizeof(p), "%s/pwm1_enable", hw->hwmon_dir);
	if (read_trimmed(p, buf, sizeof(buf)) && strcmp(buf, "0") == 0)
		return MODE_OFF;
	return MODE_AUTO;
}

static void format_curve(const struct fan_config *cfg, char *out, size_t outsz)
{
	size_t off = 0;

	if (outsz == 0)
		return;
	out[0] = '\0';
	for (int i = 0; i < cfg->num_points; i++) {
		int pct = (int)llround((double)cfg->curve[i].pwm * 100.0 / 255.0);
		int n = snprintf(out + off, outsz - off, "%s%gC->%d(%d%%)",
				 (i == 0) ? "" : ", ",
				 cfg->curve[i].temp_c, cfg->curve[i].pwm, pct);
		if (n < 0 || (size_t)n >= outsz - off)
			break;
		off += (size_t)n;
	}
}

static void format_sensors_csv(const struct fan_config *cfg, char *out, size_t outsz)
{
	size_t off = 0;

	if (outsz == 0)
		return;
	out[0] = '\0';
	for (int i = 0; i < cfg->num_sensors; i++) {
		int n = snprintf(out + off, outsz - off, "%s%s",
				 (i == 0) ? "" : ", ", cfg->sensors[i]);
		if (n < 0 || (size_t)n >= outsz - off)
			break;
		off += (size_t)n;
	}
}

static void find_input_pair(char *up_out, size_t upsz, char *dn_out, size_t dnsz)
{
	DIR *d;
	struct dirent *de;

	up_out[0] = '\0';
	dn_out[0] = '\0';
	d = opendir("/sys/class/input");
	if (!d)
		return;

	/* Sort event numbers deterministically (event0..event31) */
	for (int ev = 0; ev < 32 && (!up_out[0] || !dn_out[0]); ev++) {
		char np[PATH_MAX], dev_p[PATH_MAX], name[128];

		snprintf(np, sizeof(np), "/sys/class/input/event%d/device/name", ev);
		snprintf(dev_p, sizeof(dev_p), "/dev/input/event%d", ev);
		if (!path_exists(dev_p) || !read_trimmed(np, name, sizeof(name)))
			continue;
		if (!up_out[0] && strcmp(name, "gpio-keys") == 0)
			snprintf(up_out, upsz, "%s", dev_p);
		else if (!dn_out[0] &&
			 (strcmp(name, "pm8941_resin") == 0 || strcmp(name, "pmic_resin") == 0))
			snprintf(dn_out, dnsz, "%s", dev_p);
	}

	if (!up_out[0] || !dn_out[0]) {
		while ((de = readdir(d)) != NULL) {
			char np[PATH_MAX], dev_p[PATH_MAX], name[128];

			if (strncmp(de->d_name, "event", 5) != 0)
				continue;
			snprintf(np, sizeof(np), "/sys/class/input/%s/device/name", de->d_name);
			snprintf(dev_p, sizeof(dev_p), "/dev/input/%s", de->d_name);
			if (!path_exists(dev_p) || !read_trimmed(np, name, sizeof(name)))
				continue;
			if (!up_out[0] && strcmp(name, "gpio-keys") == 0)
				snprintf(up_out, upsz, "%s", dev_p);
			else if (!dn_out[0] &&
				 (strcmp(name, "pm8941_resin") == 0 || strcmp(name, "pmic_resin") == 0))
				snprintf(dn_out, dnsz, "%s", dev_p);
		}
	}
	closedir(d);
}

static bool pid_is_fan_daemon(pid_t pid)
{
	char cp[64], buf[1024];
	int fd;
	ssize_t n;
	bool saw_prog = false, saw_daemon = false;
	int arg_idx = 0;

	if (pid <= 1 || pid == getpid())
		return false;
	snprintf(cp, sizeof(cp), "/proc/%d/cmdline", (int)pid);
	fd = open(cp, O_RDONLY | O_CLOEXEC);
	if (fd < 0)
		return false;
	n = read(fd, buf, sizeof(buf) - 1);
	close(fd);
	if (n <= 0)
		return false;
	buf[n] = '\0';

	for (ssize_t off = 0; off < n; ) {
		const char *arg = buf + off;
		size_t alen = strlen(arg);
		const char *base = strrchr(arg, '/');

		base = base ? (base + 1) : arg;
		if (arg_idx < 3 && strcmp(base, "fan-control") == 0)
			saw_prog = true;
		if (arg_idx >= 1 && strcmp(arg, "daemon") == 0)
			saw_daemon = true;
		arg_idx++;
		off += (ssize_t)alen + 1;
	}
	return saw_prog && saw_daemon;
}

static pid_t read_daemon_pid(void)
{
	char buf[32];
	int p;
	DIR *d;
	struct dirent *de;

	if (read_trimmed(PID_FILE, buf, sizeof(buf)) && parse_strict_int(buf, &p)) {
		if (pid_is_fan_daemon((pid_t)p))
			return (pid_t)p;
	}

	d = opendir("/proc");
	if (!d)
		return 0;
	while ((de = readdir(d)) != NULL) {
		if (!isdigit((unsigned char)de->d_name[0]))
			continue;
		if (parse_strict_int(de->d_name, &p) && pid_is_fan_daemon((pid_t)p)) {
			closedir(d);
			return (pid_t)p;
		}
	}
	closedir(d);
	return 0;
}

static void write_daemon_status_atomic(const struct fan_config *cfg, enum fan_mode mode,
				       int reload_seq, const char *last_error)
{
	char tmp_path[PATH_MAX];
	FILE *fp;

	mkdir_p("/run", 0755);
	snprintf(tmp_path, sizeof(tmp_path), "%s.tmp.%d", STATUS_FILE, (int)getpid());
	fp = fopen(tmp_path, "we");
	if (!fp)
		return;

	fprintf(fp, "pid=%d\n", (int)getpid());
	fprintf(fp, "reload_seq=%d\n", reload_seq);
	fprintf(fp, "mode=%s\n", (mode == MODE_OFF) ? "off" : "auto");
	fprintf(fp, "control=%s\n", (cfg->control == CTRL_KERNEL) ? "kernel" : "userspace");
	fprintf(fp, "curve_mode=%s\n", (cfg->curve_mode == INTERP_LINEAR) ? "linear" : "step");
	fprintf(fp, "hysteresis_c=%.6g\n", cfg->hysteresis_c);
	fprintf(fp, "stop_hysteresis_c=%.6g\n", cfg->stop_hysteresis_c);
	fprintf(fp, "poll_interval_sec=%.6g\n", cfg->poll_interval_sec);
	if (cfg->has_pwm_freq)
		fprintf(fp, "pwm_freq_hz=%d\n", cfg->pwm_freq_hz);
	else
		fprintf(fp, "pwm_freq_hz=default\n");

	fputs("sensors=", fp);
	for (int i = 0; i < cfg->num_sensors; i++)
		fprintf(fp, "%s%s", (i == 0) ? "" : ",", cfg->sensors[i]);
	fputc('\n', fp);

	fputs("curve=", fp);
	for (int i = 0; i < cfg->num_points; i++)
		fprintf(fp, "%s%.6g:%d", (i == 0) ? "" : ",",
			cfg->curve[i].temp_c, cfg->curve[i].pwm);
	fputc('\n', fp);

	fprintf(fp, "last_error=%s\n", last_error ? last_error : "");
	fclose(fp);
	chmod(tmp_path, 0644);
	if (rename(tmp_path, STATUS_FILE) != 0)
		unlink(tmp_path);
}

static bool read_daemon_status(pid_t expected_pid, const struct fan_config *fallback,
			       struct daemon_status *out)
{
	FILE *fp;
	char line[1024];

	memset(out, 0, sizeof(*out));
	if (fallback)
		out->cfg = *fallback;

	fp = fopen(STATUS_FILE, "re");
	if (!fp)
		return false;

	while (fgets(line, sizeof(line), fp) != NULL) {
		char *s = trim_inplace(line);
		char *eq = strchr(s, '=');
		char *k, *v;

		if (!eq)
			continue;
		*eq = '\0';
		k = trim_inplace(s);
		v = trim_inplace(eq + 1);

		if (strcmp(k, "pid") == 0) {
			int p;
			if (parse_strict_int(v, &p))
				out->pid = (pid_t)p;
		} else if (strcmp(k, "reload_seq") == 0) {
			parse_strict_int(v, &out->reload_seq);
		} else if (strcmp(k, "mode") == 0) {
			out->mode = (strcmp(v, "off") == 0) ? MODE_OFF : MODE_AUTO;
		} else if (strcmp(k, "control") == 0) {
			out->cfg.control = (strcmp(v, "kernel") == 0) ? CTRL_KERNEL : CTRL_USERSPACE;
		} else if (strcmp(k, "curve_mode") == 0) {
			out->cfg.curve_mode = (strcmp(v, "linear") == 0) ? INTERP_LINEAR : INTERP_STEP;
		} else if (strcmp(k, "hysteresis_c") == 0) {
			parse_strict_double(v, &out->cfg.hysteresis_c);
		} else if (strcmp(k, "stop_hysteresis_c") == 0) {
			parse_strict_double(v, &out->cfg.stop_hysteresis_c);
		} else if (strcmp(k, "poll_interval_sec") == 0) {
			parse_strict_double(v, &out->cfg.poll_interval_sec);
		} else if (strcmp(k, "pwm_freq_hz") == 0) {
			int f;
			if (strcmp(v, "default") == 0 || !v[0]) {
				out->cfg.has_pwm_freq = false;
				out->cfg.pwm_freq_hz = 0;
			} else if (parse_strict_int(v, &f)) {
				out->cfg.has_pwm_freq = true;
				out->cfg.pwm_freq_hz = f;
			}
		} else if (strcmp(k, "sensors") == 0 && v[0]) {
			char sbuf[512];
			char *saveptr = NULL;
			int cnt = 0;

			snprintf(sbuf, sizeof(sbuf), "%s", v);
			for (char *tok = strtok_r(sbuf, ",", &saveptr);
			     tok && cnt < MAX_SENSORS;
			     tok = strtok_r(NULL, ",", &saveptr)) {
				char *t = trim_inplace(tok);
				if (*t)
					snprintf(out->cfg.sensors[cnt++], sizeof(out->cfg.sensors[0]), "%s", t);
			}
			if (cnt > 0)
				out->cfg.num_sensors = cnt;
		} else if (strcmp(k, "curve") == 0 && v[0]) {
			char err[128];
			struct curve_point pts[MAX_CURVE_POINTS];
			int npts = 0;

			if (parse_curve_spec(v, pts, &npts, err, sizeof(err))) {
				memcpy(out->cfg.curve, pts, sizeof(pts[0]) * (size_t)npts);
				out->cfg.num_points = npts;
			}
		} else if (strcmp(k, "last_error") == 0) {
			snprintf(out->last_error, sizeof(out->last_error), "%s", v);
		}
	}
	fclose(fp);

	if (out->pid <= 1)
		return false;
	if (expected_pid > 0 && out->pid != expected_pid)
		return false;
	out->valid = true;
	return true;
}

static bool signal_running_daemon(bool wait_reload)
{
	pid_t pid = read_daemon_pid();
	struct daemon_status prev_st;
	int prev_seq = -1;
	char pid_buf[32], cur_pid[32];

	if (pid <= 0)
		return false;
	if (read_daemon_status(pid, NULL, &prev_st))
		prev_seq = prev_st.reload_seq;

	if (kill(pid, SIGHUP) != 0)
		return false;

	snprintf(pid_buf, sizeof(pid_buf), "%d", (int)pid);
	if (!read_trimmed(PID_FILE, cur_pid, sizeof(cur_pid)) || strcmp(cur_pid, pid_buf) != 0) {
		char wbuf[32];
		int fd = open(PID_FILE, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
		if (fd >= 0) {
			int n = snprintf(wbuf, sizeof(wbuf), "%d\n", (int)pid);
			if (n > 0 && write(fd, wbuf, (size_t)n) < 0) {
				/* best effort */
			}
			close(fd);
		}
	}

	if (wait_reload) {
		int64_t deadline = monotonic_ms() + 2000LL;
		bool synced = false;

		while (monotonic_ms() < deadline) {
			struct daemon_status cur_st;
			if (read_daemon_status(pid, NULL, &cur_st)) {
				if (prev_seq < 0 || cur_st.reload_seq > prev_seq) {
					synced = true;
					break;
				}
			}
			sleep_ms(25);
		}
		if (!synced)
			sleep_ms(100);
	}
	return true;
}

static void apply_oneshot(struct fan_hardware *hw, const struct fan_config *cfg, enum fan_mode mode)
{
	if (mode == MODE_OFF) {
		hw_apply_off(hw);
		return;
	}
	if (cfg->control == CTRL_USERSPACE && hw_supports_user_control(hw)) {
		struct curve_evaluator ev;
		char hot_name[96];
		double hot_t;

		evaluator_reset(&ev);
		hot_t = read_sensors_oneshot(cfg, hw->fallback_zone, hot_name, sizeof(hot_name));
		hw_apply_userspace_pwm(hw, evaluator_evaluate(&ev, cfg, hot_t), cfg, true);
	} else {
		hw_apply_kernel_auto(hw, cfg);
	}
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

static void on_sig_hup(int sig)
{
	char c = 'R';
	(void)sig;
	if (g_sig_pipe_w >= 0) {
		if (write(g_sig_pipe_w, &c, 1) < 0) {
			/* async-signal-safe best effort */
		}
	}
}

static int run_daemon(const char *conf_path)
{
	int lock_fd;
	struct fan_hardware hw;
	struct fan_config cfg;
	struct curve_evaluator ev;
	struct sensor_cache sc;
	char err[256] = "";
	char last_reload_err[256] = "";
	enum fan_mode mode;
	int reload_seq = 0;
	char up_node[PATH_MAX], dn_node[PATH_MAX];
	int up_fd = -1, dn_fd = -1;
	int pipe_fds[2] = { -1, -1 };
	bool running = true;
	bool reload_pending = true;
	bool up_pressed = false, dn_pressed = false, combo_latched = false;
	int64_t last_toggle_ms = -DEBOUNCE_MS;
	int64_t next_poll_ms = 0;

	memset(&sc, 0, sizeof(sc));
	mkdir_p("/run", 0755);
	lock_fd = open(LOCK_FILE, O_CREAT | O_RDWR | O_CLOEXEC, 0644);
	if (lock_fd < 0) {
		fprintf(stderr, "fan-control: failed opening %s: %s\n", LOCK_FILE, strerror(errno));
		return 1;
	}
	if (flock(lock_fd, LOCK_EX | LOCK_NB) != 0) {
		pid_t existing = read_daemon_pid();
		close(lock_fd);
		if (existing > 0)
			fprintf(stderr,
				"fan-control: daemon is already running (pid=%d); "
				"use 'sudo fan-control reload' to apply config changes or 'sudo systemctl restart fan-control'\n",
				(int)existing);
		else
			fprintf(stderr,
				"fan-control: daemon is already running; "
				"use 'sudo fan-control reload' to apply config changes or 'sudo systemctl restart fan-control'\n");
		return 1;
	}

	if (!hw_discover(&hw, 15.0)) {
		close(lock_fd);
		return 1;
	}

	if (!load_fan_config(conf_path, hw.fallback_zone, &cfg, err, sizeof(err))) {
		log_msg("error in %s (%s); falling back to built-in safe curve", conf_path, err);
		init_default_config(&cfg, hw.fallback_zone);
	}
	evaluator_reset(&ev);
	mode = load_saved_state();

	{
		int pfd = open(PID_FILE, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
		if (pfd >= 0) {
			char pbuf[32];
			int n = snprintf(pbuf, sizeof(pbuf), "%d\n", (int)getpid());
			if (n > 0 && write(pfd, pbuf, (size_t)n) < 0) {
				/* best effort */
			}
			close(pfd);
		}
	}

	for (int attempt = 0; attempt < 30; attempt++) {
		find_input_pair(up_node, sizeof(up_node), dn_node, sizeof(dn_node));
		if (up_node[0] && dn_node[0])
			break;
		sleep_ms(500);
	}
	if (up_node[0] && dn_node[0]) {
		up_fd = open(up_node, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
		dn_fd = open(dn_node, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
		if (up_fd >= 0 && dn_fd >= 0) {
			log_msg("listening on up=%s dn=%s (%s)",
				up_node, dn_node,
				(hw.backend == BACKEND_FAIOT_FAN) ? "faiot-fan" : "pwm-fan");
		} else {
			if (up_fd >= 0)
				close(up_fd);
			if (dn_fd >= 0)
				close(dn_fd);
			up_fd = dn_fd = -1;
			log_msg("warning: failed opening volume input nodes; running thermal loop only");
		}
	} else {
		log_msg("warning: volume input pair incomplete (up='%s' dn='%s'); running thermal loop only",
			up_node, dn_node);
	}

	if (pipe2(pipe_fds, O_NONBLOCK | O_CLOEXEC) != 0) {
		fprintf(stderr, "fan-control: pipe2 failed: %s\n", strerror(errno));
		if (up_fd >= 0)
			close(up_fd);
		if (dn_fd >= 0)
			close(dn_fd);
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
		sa.sa_handler = on_sig_hup;
		sigaction(SIGHUP, &sa, NULL);
	}

	while (running) {
		if (reload_pending) {
			struct fan_config new_cfg;
			const char *sync_reason = "RELOAD";

			reload_pending = false;
			reload_seq++;
			mode = load_saved_state();

			if (load_fan_config(conf_path, hw.fallback_zone, &new_cfg, err, sizeof(err))) {
				cfg = new_cfg;
				last_reload_err[0] = '\0';
				evaluator_reset(&ev);
			} else {
				snprintf(last_reload_err, sizeof(last_reload_err), "%s", err);
				log_msg("reload rejected (%s): %s; keeping active config", conf_path, err);
				sync_reason = "STATE_SYNC";
			}

			sensor_cache_build(&sc, &cfg, hw.fallback_zone);

			if (mode == MODE_OFF) {
				hw_apply_off(&hw);
				log_msg("[%s] mode=off (0%% PWM, fan power cut)", sync_reason);
			} else if (cfg.control == CTRL_USERSPACE && hw_supports_user_control(&hw)) {
				double hot_t = 45.0;
				char hot_name[96] = "fallback-default";
				int target_pwm;
				char cstr[256], fstr[32];

				if (!sensor_cache_sample(&sc, &hot_t, hot_name, sizeof(hot_name))) {
					sensor_cache_build(&sc, &cfg, hw.fallback_zone);
					sensor_cache_sample(&sc, &hot_t, hot_name, sizeof(hot_name));
				}
				target_pwm = evaluator_evaluate(&ev, &cfg, hot_t);
				hw_apply_userspace_pwm(&hw, target_pwm, &cfg, true);
				format_curve(&cfg, cstr, sizeof(cstr));
				if (cfg.has_pwm_freq)
					snprintf(fstr, sizeof(fstr), "%d", cfg.pwm_freq_hz);
				else
					snprintf(fstr, sizeof(fstr), "default");
				log_msg("[%s] mode=auto control=userspace(%s) temp=%.1fC(%s) pwm=%d/255 freq=%s curve=[%s]",
					sync_reason,
					(cfg.curve_mode == INTERP_LINEAR) ? "linear" : "step",
					hot_t, hot_name, target_pwm, fstr, cstr);
			} else {
				char fstr[32];
				hw_apply_kernel_auto(&hw, &cfg);
				if (cfg.has_pwm_freq)
					snprintf(fstr, sizeof(fstr), "%d", cfg.pwm_freq_hz);
				else
					snprintf(fstr, sizeof(fstr), "default");
				log_msg("[%s] mode=auto control=kernel-dt freq=%s", sync_reason, fstr);
			}

			{
				int pfd = open(PID_FILE, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
				if (pfd >= 0) {
					char pbuf[32];
					int n = snprintf(pbuf, sizeof(pbuf), "%d\n", (int)getpid());
					if (n > 0 && write(pfd, pbuf, (size_t)n) < 0) {
						/* best effort */
					}
					close(pfd);
				}
			}
			write_daemon_status_atomic(&cfg, mode, reload_seq, last_reload_err);
			next_poll_ms = monotonic_ms() + (int64_t)(cfg.poll_interval_sec * 1000.0);
		}

		int64_t now_ms = monotonic_ms();
		if (now_ms >= next_poll_ms) {
			if (mode == MODE_AUTO && cfg.control == CTRL_USERSPACE &&
			    hw_supports_user_control(&hw)) {
				double hot_t = 45.0;
				char hot_name[96];
				int target_pwm;

				if (!sensor_cache_sample(&sc, &hot_t, hot_name, sizeof(hot_name))) {
					sensor_cache_build(&sc, &cfg, hw.fallback_zone);
					sensor_cache_sample(&sc, &hot_t, hot_name, sizeof(hot_name));
				}
				target_pwm = evaluator_evaluate(&ev, &cfg, hot_t);
				hw_apply_userspace_pwm(&hw, target_pwm, &cfg, false);
			}
			next_poll_ms = now_ms + (int64_t)(cfg.poll_interval_sec * 1000.0);
		}

		int64_t rem_ms = next_poll_ms - monotonic_ms();
		int64_t cap_ms = (int64_t)(cfg.poll_interval_sec * 1000.0);
		if (rem_ms > cap_ms)
			rem_ms = cap_ms;
		if (rem_ms < 50)
			rem_ms = 50;

		struct pollfd pfds[3];
		nfds_t nfds = 0;

		pfds[nfds].fd = pipe_fds[0];
		pfds[nfds].events = POLLIN;
		pfds[nfds].revents = 0;
		nfds++;

		if (up_fd >= 0 && dn_fd >= 0) {
			pfds[nfds].fd = up_fd;
			pfds[nfds].events = POLLIN;
			pfds[nfds].revents = 0;
			nfds++;

			pfds[nfds].fd = dn_fd;
			pfds[nfds].events = POLLIN;
			pfds[nfds].revents = 0;
			nfds++;
		}

		int pr = poll(pfds, nfds, (int)rem_ms);
		if (pr <= 0)
			continue;

		if (pfds[0].revents & POLLIN) {
			char sbuf[64];
			ssize_t sn = read(pipe_fds[0], sbuf, sizeof(sbuf));
			for (ssize_t i = 0; i < sn; i++) {
				if (sbuf[i] == 'Q')
					running = false;
				else if (sbuf[i] == 'R')
					reload_pending = true;
			}
		}

		for (nfds_t k = 1; k < nfds; k++) {
			if (!(pfds[k].revents & POLLIN))
				continue;
			for (;;) {
				struct input_event evs[16];
				ssize_t rn = read(pfds[k].fd, evs, sizeof(evs));
				if (rn < (ssize_t)sizeof(struct input_event))
					break;
				size_t cnt = (size_t)rn / sizeof(struct input_event);
				for (size_t e = 0; e < cnt; e++) {
					if (evs[e].type != EV_KEY ||
					    (evs[e].value != 0 && evs[e].value != 1 && evs[e].value != 2))
						continue;
					if (evs[e].code == KEY_VOLUMEUP)
						up_pressed = (evs[e].value == 1 || evs[e].value == 2);
					else if (evs[e].code == KEY_VOLUMEDOWN)
						dn_pressed = (evs[e].value == 1 || evs[e].value == 2);

					if (!up_pressed && !dn_pressed) {
						combo_latched = false;
					} else if (up_pressed && dn_pressed && !combo_latched) {
						int64_t ts = monotonic_ms();
						combo_latched = true;
						if (ts - last_toggle_ms >= DEBOUNCE_MS) {
							last_toggle_ms = ts;
							mode = (mode == MODE_AUTO) ? MODE_OFF : MODE_AUTO;
							save_state_atomic(mode);
							evaluator_reset(&ev);
							if (mode == MODE_OFF) {
								hw_apply_off(&hw);
								log_msg("[KEY_TOGGLE] mode=off (0%% PWM, fan power cut)");
							} else if (cfg.control == CTRL_USERSPACE &&
								   hw_supports_user_control(&hw)) {
								double hot_t = 45.0;
								char hot_name[96] = "fallback-default";
								int tpwm;
								char cstr[256], fstr[32];

								sensor_cache_sample(&sc, &hot_t, hot_name, sizeof(hot_name));
								tpwm = evaluator_evaluate(&ev, &cfg, hot_t);
								hw_apply_userspace_pwm(&hw, tpwm, &cfg, true);
								format_curve(&cfg, cstr, sizeof(cstr));
								if (cfg.has_pwm_freq)
									snprintf(fstr, sizeof(fstr), "%d", cfg.pwm_freq_hz);
								else
									snprintf(fstr, sizeof(fstr), "default");
								log_msg("[KEY_TOGGLE] mode=auto control=userspace(%s) temp=%.1fC(%s) pwm=%d/255 freq=%s curve=[%s]",
									(cfg.curve_mode == INTERP_LINEAR) ? "linear" : "step",
									hot_t, hot_name, tpwm, fstr, cstr);
							} else {
								hw_apply_kernel_auto(&hw, &cfg);
								log_msg("[KEY_TOGGLE] mode=auto control=kernel-dt");
							}
							write_daemon_status_atomic(&cfg, mode, reload_seq, last_reload_err);
						}
					}
				}
			}
		}
	}

	if (load_saved_state() == MODE_AUTO) {
		hw_apply_kernel_auto(&hw, &cfg);
		log_msg("daemon stopping: handed fan control back to kernel DT thermal governor");
	}

	g_sig_pipe_w = -1;
	sensor_cache_close(&sc);
	if (up_fd >= 0)
		close(up_fd);
	if (dn_fd >= 0)
		close(dn_fd);
	close(pipe_fds[0]);
	close(pipe_fds[1]);
	close(lock_fd);

	{
		char pbuf[32];
		int p;
		if (read_trimmed(PID_FILE, pbuf, sizeof(pbuf)) &&
		    parse_strict_int(pbuf, &p) && (pid_t)p == getpid())
			unlink(PID_FILE);
	}
	{
		struct daemon_status st;
		if (read_daemon_status(getpid(), NULL, &st))
			unlink(STATUS_FILE);
	}
	return 0;
}

static int print_status(const char *conf_path)
{
	struct fan_hardware hw;
	struct fan_config file_cfg, active_cfg;
	char file_err[256] = "";
	pid_t daemon_pid;
	struct daemon_status dst;
	bool has_dst = false;
	char hot_name[96] = "";
	double hot_t;
	char tz_mode[32] = "n/a";
	char cdev_st[64] = "n/a";
	char sensors_str[512], active_curve_str[256], file_curve_str[256];
	char p[PATH_MAX], buf[64];

	if (!hw_discover(&hw, 15.0))
		return 1;

	if (!load_fan_config(conf_path, hw.fallback_zone, &file_cfg, file_err, sizeof(file_err)))
		init_default_config(&file_cfg, hw.fallback_zone);

	daemon_pid = read_daemon_pid();
	if (daemon_pid > 0 && read_daemon_status(daemon_pid, &file_cfg, &dst))
		has_dst = true;
	active_cfg = has_dst ? dst.cfg : file_cfg;

	hot_t = read_sensors_oneshot(&active_cfg, hw.fallback_zone, hot_name, sizeof(hot_name));
	if (hw.tz_dir[0]) {
		snprintf(p, sizeof(p), "%s/mode", hw.tz_dir);
		if (!read_trimmed(p, tz_mode, sizeof(tz_mode)))
			snprintf(tz_mode, sizeof(tz_mode), "n/a");
	}
	if (hw.cdev_dir[0]) {
		char cur_s[32] = "?", max_s[32] = "?";
		snprintf(p, sizeof(p), "%s/cur_state", hw.cdev_dir);
		read_trimmed(p, cur_s, sizeof(cur_s));
		snprintf(p, sizeof(p), "%s/max_state", hw.cdev_dir);
		read_trimmed(p, max_s, sizeof(max_s));
		snprintf(cdev_st, sizeof(cdev_st), "%s/%s", cur_s, max_s);
	}

	if (hw.backend == BACKEND_FAIOT_FAN)
		printf("device:           faiot-fan (%s)\n", FAIOT_FAN_DIR);
	else
		printf("device:           pwm-fan (%s)\n", hw.hwmon_dir);

	printf("config_file:      %s (exists=%s)\n",
	       conf_path, file_exists(conf_path) ? "True" : "False");
	if (daemon_pid > 0)
		printf("daemon:           running (pid=%d)\n", (int)daemon_pid);
	else
		printf("daemon:           stopped\n");
	printf("saved_state:      %s\n", (load_saved_state() == MODE_OFF) ? "off" : "auto");
	printf("effective_mode:   %s\n", (hw_current_mode(&hw) == MODE_OFF) ? "off" : "auto");

	bool uc_active = false;
	if (hw.backend == BACKEND_FAIOT_FAN) {
		snprintf(p, sizeof(p), "%s/user_control", FAIOT_FAN_DIR);
		uc_active = read_trimmed(p, buf, sizeof(buf)) && strcmp(buf, "1") == 0;
	} else {
		snprintf(p, sizeof(p), "%s/pwm1_user_control", hw.hwmon_dir);
		uc_active = read_trimmed(p, buf, sizeof(buf)) && strcmp(buf, "1") == 0;
	}
	printf("control_source:   %s (configured=%s, mode=%s)\n",
	       uc_active ? "userspace" : "kernel-dt",
	       (active_cfg.control == CTRL_KERNEL) ? "kernel" : "userspace",
	       (active_cfg.curve_mode == INTERP_LINEAR) ? "linear" : "step");
	printf("hysteresis:       cool=%gC, stop=%gC, poll=%gs\n",
	       active_cfg.hysteresis_c, active_cfg.stop_hysteresis_c, active_cfg.poll_interval_sec);

	format_sensors_csv(&active_cfg, sensors_str, sizeof(sensors_str));
	printf("sensors:          %s -> peak=%.1fC (%s)\n", sensors_str, hot_t, hot_name);

	format_curve(&active_cfg, active_curve_str, sizeof(active_curve_str));
	format_curve(&file_cfg, file_curve_str, sizeof(file_curve_str));
	printf("curve:            %s\n", active_curve_str);
	if (file_err[0])
		printf("config_warning:   invalid %s (%s)\n", conf_path, file_err);
	else if (has_dst && strcmp(file_curve_str, active_curve_str) != 0)
		printf("pending_curve:    %s (run 'sudo fan-control reload' to apply)\n", file_curve_str);

	if (hw.backend == BACKEND_FAIOT_FAN) {
		int raw = 0;
		char pwr[16] = "?", duty3[16] = "?", freq[32] = "n/a";

		snprintf(p, sizeof(p), "%s/pwm_raw", FAIOT_FAN_DIR);
		if (!read_trimmed(p, buf, sizeof(buf)) || !parse_strict_int(buf, &raw)) {
			int d = 1;
			snprintf(p, sizeof(p), "%s/pwm_duty", FAIOT_FAN_DIR);
			if (read_trimmed(p, buf, sizeof(buf)))
				parse_strict_int(buf, &d);
			raw = (d * 85 > 255) ? 255 : (d * 85);
		}
		snprintf(p, sizeof(p), "%s/fan_power", FAIOT_FAN_DIR);
		read_trimmed(p, pwr, sizeof(pwr));
		snprintf(p, sizeof(p), "%s/pwm_duty", FAIOT_FAN_DIR);
		read_trimmed(p, duty3, sizeof(duty3));
		snprintf(p, sizeof(p), "%s/pwm_freq", FAIOT_FAN_DIR);
		read_trimmed(p, freq, sizeof(freq));

		printf("pwm_output:       %d/255 (%.1f%%, legacy_duty=%s/3, fan_power=%s)\n",
		       raw, (double)raw * 100.0 / 255.0, duty3, pwr);
		printf("pwm_freq_hz:      %s\n", freq);
	} else {
		int raw = 0;
		char en[16] = "n/a", freq[32] = "n/a";

		snprintf(p, sizeof(p), "%s/pwm1", hw.hwmon_dir);
		if (read_trimmed(p, buf, sizeof(buf)))
			parse_strict_int(buf, &raw);
		snprintf(p, sizeof(p), "%s/pwm1_enable", hw.hwmon_dir);
		read_trimmed(p, en, sizeof(en));
		snprintf(p, sizeof(p), "%s/pwm1_freq", hw.hwmon_dir);
		read_trimmed(p, freq, sizeof(freq));

		printf("pwm_output:       %d/255 (%.1f%%, pwm1_enable=%s)\n",
		       raw, (double)raw * 100.0 / 255.0, en);
		printf("pwm_freq_hz:      %s\n", freq);
	}
	printf("cooling_device:   %s (tz_mode=%s)\n", cdev_st, tz_mode);
	return 0;
}

static void print_usage(FILE *fp, const char *prog)
{
	fprintf(fp,
		"Usage: %s [--config /etc/fan-control.conf] "
		"[status|reload|check-config|off|auto|toggle|daemon|help]\n",
		prog);
}

static bool require_root(const char *cmd)
{
	if (geteuid() != 0) {
		fprintf(stderr, "fan-control: '%s' requires root privileges (try: sudo fan-control %s)\n",
			cmd, cmd);
		return false;
	}
	return true;
}

int main(int argc, char **argv)
{
	const char *conf_path = getenv("FAN_CONTROL_CONF");
	const char *cmd = "status";
	int cmd_count = 0;

	maybe_delegate_legacy_515(argv);

	if (!conf_path || !conf_path[0])
		conf_path = DEFAULT_CONF_PATH;

	for (int i = 1; i < argc; i++) {
		if (strcmp(argv[i], "--config") == 0 && i + 1 < argc) {
			conf_path = argv[++i];
		} else if (strcmp(argv[i], "-h") == 0 || strcmp(argv[i], "--help") == 0) {
			cmd = "help";
			cmd_count++;
		} else {
			cmd = argv[i];
			cmd_count++;
		}
	}

	if (cmd_count > 1) {
		print_usage(stderr, argv[0]);
		return 2;
	}

	if (strcasecmp(cmd, "help") == 0) {
		print_usage(stdout, argv[0]);
		return 0;
	}

	if (strcasecmp(cmd, "check-config") == 0) {
		struct fan_config cfg;
		char err[256], cstr[256], fstr[32];

		if (!load_fan_config(conf_path, NULL, &cfg, err, sizeof(err))) {
			fprintf(stderr, "CONFIG_ERROR (%s): %s\n", conf_path, err);
			return 1;
		}
		format_curve(&cfg, cstr, sizeof(cstr));
		if (cfg.has_pwm_freq)
			snprintf(fstr, sizeof(fstr), "%d", cfg.pwm_freq_hz);
		else
			snprintf(fstr, sizeof(fstr), "default");

		printf("CONFIG_OK: control=%s, mode=%s, hyst=%gC/%gC, freq=%s, sensors=[",
		       (cfg.control == CTRL_KERNEL) ? "kernel" : "userspace",
		       (cfg.curve_mode == INTERP_LINEAR) ? "linear" : "step",
		       cfg.hysteresis_c, cfg.stop_hysteresis_c, fstr);
		for (int i = 0; i < cfg.num_sensors; i++)
			printf("%s'%s'", (i == 0) ? "" : ", ", cfg.sensors[i]);
		printf("], curve=[%s]\n", cstr);
		return 0;
	}

	if (strcasecmp(cmd, "daemon") == 0) {
		if (!require_root("daemon"))
			return 1;
		return run_daemon(conf_path);
	}

	if (strcasecmp(cmd, "status") == 0)
		return print_status(conf_path);

	if (strcasecmp(cmd, "reload") == 0) {
		struct fan_config cfg;
		char err[256];

		if (!require_root("reload"))
			return 1;
		if (!load_fan_config(conf_path, NULL, &cfg, err, sizeof(err))) {
			fprintf(stderr, "fan-control: invalid %s: %s\n", conf_path, err);
			return 1;
		}
		if (!signal_running_daemon(true)) {
			struct fan_hardware hw;
			if (!hw_discover(&hw, 15.0))
				return 1;
			apply_oneshot(&hw, &cfg, load_saved_state());
		}
		return print_status(conf_path);
	}

	if (strcasecmp(cmd, "off") == 0 || strcasecmp(cmd, "auto") == 0 ||
	    strcasecmp(cmd, "toggle") == 0) {
		struct fan_hardware hw;
		struct fan_config cfg;
		char err[256];
		enum fan_mode target;

		if (!require_root(cmd))
			return 1;
		if (!hw_discover(&hw, 15.0))
			return 1;
		if (!load_fan_config(conf_path, hw.fallback_zone, &cfg, err, sizeof(err))) {
			fprintf(stderr, "fan-control: invalid %s: %s\n", conf_path, err);
			return 1;
		}
		if (strcasecmp(cmd, "toggle") == 0)
			target = (hw_current_mode(&hw) == MODE_AUTO) ? MODE_OFF : MODE_AUTO;
		else
			target = (strcasecmp(cmd, "off") == 0) ? MODE_OFF : MODE_AUTO;

		save_state_atomic(target);
		if (!signal_running_daemon(true))
			apply_oneshot(&hw, &cfg, target);
		return print_status(conf_path);
	}

	if (strcasecmp(cmd, "release-kernel-fallback") == 0) {
		if (!require_root("release-kernel-fallback"))
			return 1;
		if (load_saved_state() == MODE_AUTO) {
			struct fan_hardware hw;
			struct fan_config cfg;

			if (hw_discover(&hw, 3.0)) {
				init_default_config(&cfg, hw.fallback_zone);
				hw_apply_kernel_auto(&hw, &cfg);
			}
		}
		return 0;
	}

	print_usage(stderr, argv[0]);
	return 2;
}
