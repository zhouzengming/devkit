// SPDX-License-Identifier: GPL-2.0-only
/*
 * qcom-fv-hdmi-in-bridge.c
 *
 * Dual-board (FV01 / FV04) zero-polling event-driven HDMI-IN auto-sync and
 * on-demand v4l2loopback bridge for Lontium LT6911C/LT6911UXC + Qualcomm CAMSS.
 *
 * Features:
 *   1. Automatically discovers LT6911UXC -> CSIPHY{2,3} -> CSID0 -> VFE0_RDI0
 *      -> /dev/video0 topology at boot (FV01 & FV04 compatible).
 *   2. Watches V4L2_EVENT_SOURCE_CHANGE, V4L2_EVENT_CTRL (pixel_rate/link_freq),
 *      and /dev/kmsg in a single poll() loop (0.0% idle CPU) to automatically
 *      re-sync media0 pads and /dev/video0 on every HDMI-IN hotplug or
 *      resolution change (720p / 1080p60 / 4K30, etc.).
 *   3. Exposes a standard single-plane YUYV V4L2 capture device via in-tree
 *      v4l2loopback (/dev/video20, card_label="FV01 HDMI-IN" or "FV04 HDMI-IN",
 *      exclusive_caps=1) so OBS ("Video Capture Device (V4L2)"), Chrome,
 *      Firefox, Zoom, and PipeWire can select HDMI-IN directly.
 *   4. On-demand streaming via V4L2_EVENT_PRI_CLIENT_USAGE: while no reader is
 *      streaming /dev/video20, /dev/video0 stays closed (free for direct
 *      ffmpeg/v4l2-ctl/VA-API use) and the daemon sleeps at 0.0% CPU. The
 *      instant a reader calls STREAMON on /dev/video20, it opens /dev/video0
 *      and forwards frames using ARM64 NEON UYVY->YUYV conversion; when the
 *      reader disconnects, /dev/video0 is immediately released.
 *
 * SPDX-License-Identifier: GPL-2.0-only
 */

#define _GNU_SOURCE

#include <errno.h>
#include <fcntl.h>
#include <linux/media-bus-format.h>
#include <linux/v4l2-controls.h>
#include <linux/v4l2-subdev.h>
#include <linux/videodev2.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/signalfd.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

#if defined(__aarch64__)
#include <arm_neon.h>
#endif

#ifndef V4L2_CID_LINK_FREQ
#define V4L2_CID_LINK_FREQ 0x009f0901U
#endif
#ifndef V4L2_CID_PIXEL_RATE
#define V4L2_CID_PIXEL_RATE 0x009f0902U
#endif

#define V4L2LOOPBACK_EVENT_BASE    (V4L2_EVENT_PRIVATE_START)
#define V4L2LOOPBACK_EVENT_OFFSET  0x08E00000U
#define V4L2_EVENT_PRI_CLIENT_USAGE \
	(V4L2LOOPBACK_EVENT_BASE + V4L2LOOPBACK_EVENT_OFFSET + 1U)

struct v4l2_event_client_usage {
	__u32 count;
};

#define MEDIA_DEV_PATH    "/dev/media0"
#define LOOPBACK_VIDEO_NR 20
#define LOOPBACK_DEV_PATH "/dev/video20"
#define LOOPBACK_BUFS     4
#define MAX_LOOPBACK_BUFS 8
#define CAPTURE_BUFS      3
#define MAX_COMPETING     8

struct mmap_buf {
	void *start;
	size_t length;
};

struct copy_worker {
	pthread_t tid;
	pthread_mutex_t mu;
	pthread_cond_t cv_start;
	pthread_cond_t cv_done;
	bool started;
	bool stop;
	bool busy;
	uint8_t *dst;
	const uint8_t *src;
	size_t len;
};

struct topology {
	char lt_entity[64];
	char lt_subdev[64];
	char i2c_addr[64];
	char csiphy_entity[64];
	char csid_entity[64];
	char rdi_entity[64];
	char video_dev[64];
	char competing_csiphy[MAX_COMPETING][64];
	int num_competing;
};

struct hdmi_mode {
	uint32_t width;
	uint32_t height;
	uint32_t fps;
	bool cable_connected;
};

struct bridge_ctx {
	struct topology topo;
	char card_label[32];
	struct hdmi_mode live;

	int subdev_fd;
	int kmsg_fd;
	int sig_fd;

	/* v4l2loopback OUTPUT state */
	int lb_fd;
	bool lb_streaming;
	uint32_t lb_w;
	uint32_t lb_h;
	uint32_t lb_fps;
	uint32_t lb_sizeimage;
	struct mmap_buf lb_bufs[MAX_LOOPBACK_BUFS];
	unsigned int lb_nbufs;
	bool lb_has_clients;
	bool lb_no_signal_active;

	/* Per-session telemetry (logged once on disconnect) */
	uint64_t sess_frames;
	uint64_t sess_stale_dropped;
	uint64_t sess_copy_us;

	/* Helper thread for parallel 2-slice NEON copy (active only while streaming) */
	struct copy_worker worker;

	/* CAMSS /dev/video0 MPLANE CAPTURE state (only open when lb_has_clients) */
	int cap_fd;
	bool cap_streaming;
	uint32_t cap_w;
	uint32_t cap_h;
	uint32_t cap_sizeimage;
	struct mmap_buf cap_bufs[CAPTURE_BUFS];
	unsigned int cap_nbufs;

	bool pending_resync;
	uint64_t resync_due_ms;
	uint64_t last_frame_ms;
	uint64_t last_cap_retry_ms;
	uint64_t last_nosig_ms;
};

static uint64_t now_us(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000000ULL + (uint64_t)ts.tv_nsec / 1000ULL;
}

static uint64_t now_ms(void)
{
	struct timespec ts;

	clock_gettime(CLOCK_MONOTONIC, &ts);
	return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)ts.tv_nsec / 1000000ULL;
}

static int xioctl(int fd, unsigned long req, void *arg)
{
	int r;

	do {
		r = ioctl(fd, req, arg);
	} while (r < 0 && errno == EINTR);
	return r;
}

static int run_argv_quiet(const char *const argv[])
{
	pid_t pid = fork();

	if (pid < 0)
		return -1;
	if (pid == 0) {
		int devnull = open("/dev/null", O_RDWR);

		if (devnull >= 0) {
			dup2(devnull, STDIN_FILENO);
			dup2(devnull, STDOUT_FILENO);
			dup2(devnull, STDERR_FILENO);
			if (devnull > STDERR_FILENO)
				close(devnull);
		}
		execvp(argv[0], (char *const *)argv);
		_exit(127);
	}

	int status = 0;

	while (waitpid(pid, &status, 0) < 0) {
		if (errno != EINTR)
			return -1;
	}
	return (WIFEXITED(status) && WEXITSTATUS(status) == 0) ? 0 : -1;
}

static char *run_capture_stdout(const char *const argv[], size_t *out_len)
{
	int pipefd[2];

	if (pipe(pipefd) < 0)
		return NULL;

	pid_t pid = fork();

	if (pid < 0) {
		close(pipefd[0]);
		close(pipefd[1]);
		return NULL;
	}
	if (pid == 0) {
		int devnull = open("/dev/null", O_RDWR);

		close(pipefd[0]);
		dup2(pipefd[1], STDOUT_FILENO);
		if (devnull >= 0) {
			dup2(devnull, STDIN_FILENO);
			dup2(devnull, STDERR_FILENO);
			if (devnull > STDERR_FILENO)
				close(devnull);
		}
		close(pipefd[1]);
		execvp(argv[0], (char *const *)argv);
		_exit(127);
	}

	close(pipefd[1]);

	size_t cap = 16384;
	size_t len = 0;
	char *buf = malloc(cap);

	if (!buf) {
		close(pipefd[0]);
		waitpid(pid, NULL, 0);
		return NULL;
	}

	for (;;) {
		if (len + 4096 >= cap) {
			cap *= 2;
			if (cap > 2 * 1024 * 1024)
				break;
			char *nb = realloc(buf, cap);

			if (!nb) {
				free(buf);
				close(pipefd[0]);
				waitpid(pid, NULL, 0);
				return NULL;
			}
			buf = nb;
		}
		ssize_t n = read(pipefd[0], buf + len, cap - len - 1);

		if (n < 0) {
			if (errno == EINTR)
				continue;
			break;
		}
		if (n == 0)
			break;
		len += (size_t)n;
	}
	close(pipefd[0]);
	buf[len] = '\0';

	int status = 0;

	while (waitpid(pid, &status, 0) < 0) {
		if (errno != EINTR)
			break;
	}
	if (!WIFEXITED(status) || WEXITSTATUS(status) != 0) {
		free(buf);
		return NULL;
	}
	if (out_len)
		*out_len = len;
	return buf;
}

static void detect_card_label(char out[32])
{
	int fd = open("/proc/device-tree/compatible", O_RDONLY);

	snprintf(out, 32, "QCOM HDMI-IN");
	if (fd < 0)
		return;

	char buf[512];
	ssize_t n = read(fd, buf, sizeof(buf) - 1);

	close(fd);
	if (n <= 0)
		return;
	for (ssize_t i = 0; i < n; i++) {
		if (buf[i] == '\0')
			buf[i] = ' ';
	}
	buf[n] = '\0';

	if (strstr(buf, "fv01") != NULL)
		snprintf(out, 32, "FV01 HDMI-IN");
	else if (strstr(buf, "fv04") != NULL)
		snprintf(out, 32, "FV04 HDMI-IN");
}

static void add_competing_csiphy(struct topology *t, const char *name)
{
	if (strcmp(name, t->csiphy_entity) == 0)
		return;
	for (int i = 0; i < t->num_competing; i++) {
		if (strcmp(t->competing_csiphy[i], name) == 0)
			return;
	}
	if (t->num_competing < MAX_COMPETING) {
		snprintf(t->competing_csiphy[t->num_competing],
			 sizeof(t->competing_csiphy[0]), "%s", name);
		t->num_competing++;
	}
}

static bool discover_topology(struct topology *t)
{
	const char *const argv[] = { "media-ctl", "-d", MEDIA_DEV_PATH, "-p", NULL };
	size_t len = 0;
	char *text = run_capture_stdout(argv, &len);

	if (!text)
		return false;

	memset(t, 0, sizeof(*t));
	snprintf(t->csid_entity, sizeof(t->csid_entity), "msm_csid0");
	snprintf(t->rdi_entity, sizeof(t->rdi_entity), "msm_vfe0_rdi0");

	char cur_entity[64] = { 0 };
	char *saveptr = NULL;
	char *line = strtok_r(text, "\n", &saveptr);

	while (line) {
		if (strncmp(line, "- entity ", 9) == 0) {
			const char *colon = strchr(line, ':');

			cur_entity[0] = '\0';
			if (colon) {
				const char *p = colon + 1;

				while (*p == ' ')
					p++;
				const char *paren = strstr(p, " (");

				if (paren && paren > p) {
					size_t elen = (size_t)(paren - p);

					if (elen >= sizeof(cur_entity))
						elen = sizeof(cur_entity) - 1;
					memcpy(cur_entity, p, elen);
					cur_entity[elen] = '\0';
				}
			}
			if (strncmp(cur_entity, "fv01-lt6911c ", 13) == 0) {
				snprintf(t->lt_entity, sizeof(t->lt_entity), "%s", cur_entity);
				snprintf(t->i2c_addr, sizeof(t->i2c_addr), "%s", cur_entity + 13);
			}
		} else if (cur_entity[0] != '\0') {
			const char *dn = strstr(line, "device node name ");

			if (dn) {
				dn += strlen("device node name ");
				while (*dn == ' ')
					dn++;
				char node[64] = { 0 };
				size_t i = 0;

				while (dn[i] && dn[i] != ' ' && dn[i] != '\t' &&
				       dn[i] != '\r' && i + 1 < sizeof(node)) {
					node[i] = dn[i];
					i++;
				}
				if (strcmp(cur_entity, t->lt_entity) == 0)
					snprintf(t->lt_subdev, sizeof(t->lt_subdev), "%s", node);
				else if (strcmp(cur_entity, "msm_vfe0_video0") == 0)
					snprintf(t->video_dev, sizeof(t->video_dev), "%s", node);
			}

			if (strcmp(cur_entity, t->lt_entity) == 0) {
				const char *arrow = strstr(line, "-> \"msm_csiphy");

				if (arrow) {
					const char *start = arrow + 4;
					const char *end = strchr(start, '"');

					if (end && end > start) {
						size_t clen = (size_t)(end - start);

						if (clen >= sizeof(t->csiphy_entity))
							clen = sizeof(t->csiphy_entity) - 1;
						memcpy(t->csiphy_entity, start, clen);
						t->csiphy_entity[clen] = '\0';
					}
				}
			} else if (strncmp(cur_entity, "msm_csiphy", 10) == 0) {
				if (strstr(line, "-> \"msm_csid0\":0 [ENABLED") != NULL)
					add_competing_csiphy(t, cur_entity);
			}
		}
		line = strtok_r(NULL, "\n", &saveptr);
	}

	free(text);

	/* Re-filter competing list in case csiphy_entity was discovered after a csiphy block */
	if (t->csiphy_entity[0] != '\0') {
		int w = 0;

		for (int i = 0; i < t->num_competing; i++) {
			if (strcmp(t->competing_csiphy[i], t->csiphy_entity) != 0) {
				if (w != i)
					snprintf(t->competing_csiphy[w],
						 sizeof(t->competing_csiphy[w]),
						 "%s", t->competing_csiphy[i]);
				w++;
			}
		}
		t->num_competing = w;
	}

	return t->lt_entity[0] && t->lt_subdev[0] && t->csiphy_entity[0] && t->video_dev[0];
}

static bool read_cable_connected(const struct topology *t)
{
	char path[160];

	snprintf(path, sizeof(path), "/sys/bus/i2c/devices/%s/cable_connected", t->i2c_addr);
	int fd = open(path, O_RDONLY);

	if (fd < 0)
		return false;
	char buf[16] = { 0 };
	ssize_t n = read(fd, buf, sizeof(buf) - 1);

	close(fd);
	return (n > 0 && buf[0] == '1');
}

static bool query_live_mode(struct bridge_ctx *ctx, struct hdmi_mode *out)
{
	struct v4l2_subdev_format sfmt;
	struct v4l2_subdev_frame_interval fi;

	memset(&sfmt, 0, sizeof(sfmt));
	sfmt.which = V4L2_SUBDEV_FORMAT_ACTIVE;
	sfmt.pad = 0;
	if (xioctl(ctx->subdev_fd, VIDIOC_SUBDEV_G_FMT, &sfmt) < 0)
		return false;

	uint32_t w = sfmt.format.width;
	uint32_t h = sfmt.format.height;

	if (w < 160 || w > 3840 || h < 120 || h > 2160) {
		w = 1920;
		h = 1080;
	}
	w &= ~1U;
	h &= ~1U;

	uint32_t fps = 60;

	memset(&fi, 0, sizeof(fi));
	fi.pad = 0;
	if (xioctl(ctx->subdev_fd, VIDIOC_SUBDEV_G_FRAME_INTERVAL, &fi) == 0 &&
	    fi.interval.numerator > 0 && fi.interval.denominator > 0) {
		fps = (fi.interval.denominator + fi.interval.numerator / 2) /
		      fi.interval.numerator;
		if (fps < 1 || fps > 120)
			fps = 60;
	}

	out->width = w;
	out->height = h;
	out->fps = fps;
	out->cable_connected = read_cable_connected(&ctx->topo);
	return true;
}

static int sync_media_and_video0(struct bridge_ctx *ctx, uint32_t w, uint32_t h,
				 bool touch_video0)
{
	/* Disable any competing CSIPHY -> msm_csid0 links without touching other CSIDs */
	for (int i = 0; i < ctx->topo.num_competing; i++) {
		char link_spec[160];

		snprintf(link_spec, sizeof(link_spec), "\"%s\":1->\"%s\":0[0]",
			 ctx->topo.competing_csiphy[i], ctx->topo.csid_entity);
		const char *const argv[] = {
			"media-ctl", "-d", MEDIA_DEV_PATH, "-l", link_spec, NULL
		};
		(void)run_argv_quiet(argv);
	}

	char link1[160], link2[160];

	snprintf(link1, sizeof(link1), "\"%s\":1->\"%s\":0[1]",
		 ctx->topo.csiphy_entity, ctx->topo.csid_entity);
	snprintf(link2, sizeof(link2), "\"%s\":1->\"%s\":0[1]",
		 ctx->topo.csid_entity, ctx->topo.rdi_entity);

	const char *const l1_argv[] = { "media-ctl", "-d", MEDIA_DEV_PATH, "-l", link1, NULL };
	const char *const l2_argv[] = { "media-ctl", "-d", MEDIA_DEV_PATH, "-l", link2, NULL };

	if (run_argv_quiet(l1_argv) != 0 || run_argv_quiet(l2_argv) != 0)
		return -EIO;

	char fmt1[160], fmt2[160], fmt3[160];

	snprintf(fmt1, sizeof(fmt1), "\"%s\":0[fmt:UYVY8_1X16/%ux%u field:none]",
		 ctx->topo.csiphy_entity, w, h);
	snprintf(fmt2, sizeof(fmt2), "\"%s\":0[fmt:UYVY8_1X16/%ux%u field:none]",
		 ctx->topo.csid_entity, w, h);
	snprintf(fmt3, sizeof(fmt3), "\"%s\":0[fmt:UYVY8_1X16/%ux%u field:none]",
		 ctx->topo.rdi_entity, w, h);

	const char *const f1_argv[] = { "media-ctl", "-d", MEDIA_DEV_PATH, "-V", fmt1, NULL };
	const char *const f2_argv[] = { "media-ctl", "-d", MEDIA_DEV_PATH, "-V", fmt2, NULL };
	const char *const f3_argv[] = { "media-ctl", "-d", MEDIA_DEV_PATH, "-V", fmt3, NULL };

	if (run_argv_quiet(f1_argv) != 0 ||
	    run_argv_quiet(f2_argv) != 0 ||
	    run_argv_quiet(f3_argv) != 0)
		return -EIO;

	if (!touch_video0)
		return 0;

	int vfd = open(ctx->topo.video_dev, O_RDWR | O_NONBLOCK);

	if (vfd < 0)
		return -errno;

	struct v4l2_format vfmt;

	memset(&vfmt, 0, sizeof(vfmt));
	vfmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
	vfmt.fmt.pix_mp.width = w;
	vfmt.fmt.pix_mp.height = h;
	vfmt.fmt.pix_mp.pixelformat = V4L2_PIX_FMT_UYVY;
	vfmt.fmt.pix_mp.field = V4L2_FIELD_NONE;
	vfmt.fmt.pix_mp.num_planes = 1;

	int rc = 0;

	if (xioctl(vfd, VIDIOC_S_FMT, &vfmt) < 0)
		rc = -errno;
	close(vfd);
	return rc;
}

static bool is_our_loopback(const char *path)
{
	int fd = open(path, O_RDWR | O_NONBLOCK);

	if (fd < 0)
		return false;

	struct v4l2_capability cap;
	bool ok = false;

	memset(&cap, 0, sizeof(cap));
	if (xioctl(fd, VIDIOC_QUERYCAP, &cap) == 0 &&
	    strcmp((const char *)cap.driver, "v4l2 loopback") == 0) {
		ok = true;
	}
	close(fd);
	return ok;
}

static int ensure_loopback_fd(struct bridge_ctx *ctx)
{
	if (!is_our_loopback(LOOPBACK_DEV_PATH)) {
		char opt_nr[32];
		char opt_label[64];

		snprintf(opt_nr, sizeof(opt_nr), "video_nr=%d", LOOPBACK_VIDEO_NR);
		snprintf(opt_label, sizeof(opt_label), "card_label=%s", ctx->card_label);

		const char *const mp_argv[] = {
			"modprobe", "v4l2loopback",
			opt_nr, opt_label,
			"exclusive_caps=1", "max_buffers=4",
			"latest_frame=1", NULL
		};
		if (run_argv_quiet(mp_argv) != 0) {
			fprintf(stderr,
				"[hdmi-in-bridge] v4l2loopback unavailable; running media-ctl auto-sync only\n");
			return -1;
		}
		for (int i = 0; i < 30; i++) {
			if (is_our_loopback(LOOPBACK_DEV_PATH))
				break;
			usleep(100000);
		}
	}

	if (!is_our_loopback(LOOPBACK_DEV_PATH))
		return -1;

	int fd = open(LOOPBACK_DEV_PATH, O_RDWR | O_NONBLOCK);

	if (fd < 0) {
		fprintf(stderr, "[hdmi-in-bridge] failed to open %s: %s\n",
			LOOPBACK_DEV_PATH, strerror(errno));
		return -1;
	}

	struct v4l2_event_subscription sub;

	memset(&sub, 0, sizeof(sub));
	sub.type = V4L2_EVENT_PRI_CLIENT_USAGE;
	sub.flags = V4L2_EVENT_SUB_FL_SEND_INITIAL;
	if (xioctl(fd, VIDIOC_SUBSCRIBE_EVENT, &sub) < 0) {
		fprintf(stderr,
			"[hdmi-in-bridge] VIDIOC_SUBSCRIBE_EVENT(CLIENT_USAGE) failed: %s\n",
			strerror(errno));
		close(fd);
		return -1;
	}

	return fd;
}

static void lb_teardown_stream(struct bridge_ctx *ctx)
{
	if (ctx->lb_fd < 0)
		return;

	if (ctx->lb_streaming) {
		enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_OUTPUT;

		(void)xioctl(ctx->lb_fd, VIDIOC_STREAMOFF, &type);
		ctx->lb_streaming = false;
	}
	for (unsigned int i = 0; i < ctx->lb_nbufs; i++) {
		if (ctx->lb_bufs[i].start && ctx->lb_bufs[i].start != MAP_FAILED) {
			munmap(ctx->lb_bufs[i].start, ctx->lb_bufs[i].length);
			ctx->lb_bufs[i].start = NULL;
			ctx->lb_bufs[i].length = 0;
		}
	}
	ctx->lb_nbufs = 0;

	struct v4l2_requestbuffers req;

	memset(&req, 0, sizeof(req));
	req.count = 0;
	req.type = V4L2_BUF_TYPE_VIDEO_OUTPUT;
	req.memory = V4L2_MEMORY_MMAP;
	(void)xioctl(ctx->lb_fd, VIDIOC_REQBUFS, &req);
}

static bool lb_configure_standby(struct bridge_ctx *ctx, uint32_t w, uint32_t h,
				 uint32_t fps)
{
	if (ctx->lb_fd < 0)
		return false;
	if (ctx->lb_has_clients)
		return true;
	if (ctx->lb_streaming && ctx->lb_w == w && ctx->lb_h == h &&
	    ctx->lb_fps == fps && ctx->lb_nbufs == LOOPBACK_BUFS)
		return true;

	lb_teardown_stream(ctx);

	struct v4l2_format fmt;

	memset(&fmt, 0, sizeof(fmt));
	fmt.type = V4L2_BUF_TYPE_VIDEO_OUTPUT;
	fmt.fmt.pix.width = w;
	fmt.fmt.pix.height = h;
	fmt.fmt.pix.pixelformat = V4L2_PIX_FMT_YUYV;
	fmt.fmt.pix.field = V4L2_FIELD_NONE;
	fmt.fmt.pix.bytesperline = w * 2U;
	fmt.fmt.pix.sizeimage = w * h * 2U;
	fmt.fmt.pix.colorspace =
		(h >= 720) ? V4L2_COLORSPACE_REC709 : V4L2_COLORSPACE_SMPTE170M;

	if (xioctl(ctx->lb_fd, VIDIOC_S_FMT, &fmt) < 0) {
		fprintf(stderr, "[hdmi-in-bridge] loopback S_FMT(%ux%u YUYV) failed: %s\n",
			w, h, strerror(errno));
		return false;
	}

	struct v4l2_streamparm parm;

	memset(&parm, 0, sizeof(parm));
	parm.type = V4L2_BUF_TYPE_VIDEO_OUTPUT;
	parm.parm.output.timeperframe.numerator = 1;
	parm.parm.output.timeperframe.denominator = fps ? fps : 60;
	(void)xioctl(ctx->lb_fd, VIDIOC_S_PARM, &parm);

	struct v4l2_requestbuffers req;

	memset(&req, 0, sizeof(req));
	req.count = LOOPBACK_BUFS;
	req.type = V4L2_BUF_TYPE_VIDEO_OUTPUT;
	req.memory = V4L2_MEMORY_MMAP;
	if (xioctl(ctx->lb_fd, VIDIOC_REQBUFS, &req) < 0 || req.count == 0) {
		fprintf(stderr, "[hdmi-in-bridge] loopback REQBUFS failed: %s\n",
			strerror(errno));
		return false;
	}
	if (req.count > MAX_LOOPBACK_BUFS)
		req.count = MAX_LOOPBACK_BUFS;

	for (unsigned int i = 0; i < req.count; i++) {
		struct v4l2_buffer buf;

		memset(&buf, 0, sizeof(buf));
		buf.type = V4L2_BUF_TYPE_VIDEO_OUTPUT;
		buf.memory = V4L2_MEMORY_MMAP;
		buf.index = i;
		if (xioctl(ctx->lb_fd, VIDIOC_QUERYBUF, &buf) < 0) {
			lb_teardown_stream(ctx);
			return false;
		}
		void *ptr = mmap(NULL, buf.length, PROT_READ | PROT_WRITE,
				 MAP_SHARED, ctx->lb_fd, buf.m.offset);
		if (ptr == MAP_FAILED) {
			lb_teardown_stream(ctx);
			return false;
		}
		ctx->lb_bufs[i].start = ptr;
		ctx->lb_bufs[i].length = buf.length;
		ctx->lb_nbufs = i + 1;
	}

	enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_OUTPUT;

	if (xioctl(ctx->lb_fd, VIDIOC_STREAMON, &type) < 0) {
		fprintf(stderr, "[hdmi-in-bridge] loopback STREAMON failed: %s\n",
			strerror(errno));
		lb_teardown_stream(ctx);
		return false;
	}

	ctx->lb_streaming = true;
	ctx->lb_w = fmt.fmt.pix.width;
	ctx->lb_h = fmt.fmt.pix.height;
	ctx->lb_fps = fps ? fps : 60;
	ctx->lb_sizeimage = fmt.fmt.pix.sizeimage;

	{
		const char *const udev_argv[] = {
			"udevadm", "trigger", "--action=change",
			"/sys/class/video4linux/video20", NULL
		};
		(void)run_argv_quiet(udev_argv);
	}

	fprintf(stderr,
		"[hdmi-in-bridge] %s (%s) ready in standby: %ux%u@%u YUYV (%u bufs)\n",
		LOOPBACK_DEV_PATH, ctx->card_label, ctx->lb_w, ctx->lb_h,
		ctx->lb_fps, ctx->lb_nbufs);
	return true;
}

static void uyvy_to_yuyv_copy(uint8_t *dst, const uint8_t *src, size_t nbytes);

static void *copy_worker_fn(void *arg)
{
	struct copy_worker *w = (struct copy_worker *)arg;

	pthread_mutex_lock(&w->mu);
	for (;;) {
		while (!w->busy && !w->stop)
			pthread_cond_wait(&w->cv_start, &w->mu);
		if (w->stop)
			break;
		uint8_t *dst = w->dst;
		const uint8_t *src = w->src;
		size_t len = w->len;

		pthread_mutex_unlock(&w->mu);
		uyvy_to_yuyv_copy(dst, src, len);
		pthread_mutex_lock(&w->mu);
		w->busy = false;
		pthread_cond_signal(&w->cv_done);
	}
	pthread_mutex_unlock(&w->mu);
	return NULL;
}

static void copy_worker_start(struct copy_worker *w)
{
	if (w->started)
		return;
	pthread_mutex_init(&w->mu, NULL);
	pthread_cond_init(&w->cv_start, NULL);
	pthread_cond_init(&w->cv_done, NULL);
	w->stop = false;
	w->busy = false;
	if (pthread_create(&w->tid, NULL, copy_worker_fn, w) == 0) {
		w->started = true;
	} else {
		pthread_cond_destroy(&w->cv_done);
		pthread_cond_destroy(&w->cv_start);
		pthread_mutex_destroy(&w->mu);
	}
}

static void copy_worker_stop(struct copy_worker *w)
{
	if (!w->started)
		return;
	pthread_mutex_lock(&w->mu);
	w->stop = true;
	pthread_cond_signal(&w->cv_start);
	pthread_mutex_unlock(&w->mu);
	pthread_join(w->tid, NULL);
	pthread_cond_destroy(&w->cv_done);
	pthread_cond_destroy(&w->cv_start);
	pthread_mutex_destroy(&w->mu);
	w->started = false;
}

static void uyvy_to_yuyv_copy_mt(struct copy_worker *w, uint8_t *dst,
				 const uint8_t *src, size_t nbytes)
{
	if (!w->started || nbytes < (2U * 1024U * 1024U)) {
		uyvy_to_yuyv_copy(dst, src, nbytes);
		return;
	}

	size_t mid = (nbytes / 2U) & ~(size_t)63U;

	pthread_mutex_lock(&w->mu);
	w->dst = dst + mid;
	w->src = src + mid;
	w->len = nbytes - mid;
	w->busy = true;
	pthread_cond_signal(&w->cv_start);
	pthread_mutex_unlock(&w->mu);

	uyvy_to_yuyv_copy(dst, src, mid);

	pthread_mutex_lock(&w->mu);
	while (w->busy)
		pthread_cond_wait(&w->cv_done, &w->mu);
	pthread_mutex_unlock(&w->mu);
}

static void cap_stop(struct bridge_ctx *ctx)
{
	copy_worker_stop(&ctx->worker);
	if (ctx->cap_fd < 0)
		return;

	if (ctx->cap_streaming) {
		enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;

		(void)xioctl(ctx->cap_fd, VIDIOC_STREAMOFF, &type);
		ctx->cap_streaming = false;
	}
	for (unsigned int i = 0; i < ctx->cap_nbufs; i++) {
		if (ctx->cap_bufs[i].start && ctx->cap_bufs[i].start != MAP_FAILED) {
			munmap(ctx->cap_bufs[i].start, ctx->cap_bufs[i].length);
			ctx->cap_bufs[i].start = NULL;
			ctx->cap_bufs[i].length = 0;
		}
	}
	ctx->cap_nbufs = 0;

	struct v4l2_requestbuffers req;

	memset(&req, 0, sizeof(req));
	req.count = 0;
	req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
	req.memory = V4L2_MEMORY_MMAP;
	(void)xioctl(ctx->cap_fd, VIDIOC_REQBUFS, &req);

	close(ctx->cap_fd);
	ctx->cap_fd = -1;
	fprintf(stderr, "[hdmi-in-bridge] released %s (idle)\n", ctx->topo.video_dev);
}

static bool cap_start(struct bridge_ctx *ctx)
{
	cap_stop(ctx);

	if (!query_live_mode(ctx, &ctx->live))
		return false;
	if (!ctx->live.cable_connected)
		return false;

	if (sync_media_and_video0(ctx, ctx->live.width, ctx->live.height, false) != 0)
		return false;

	int fd = open(ctx->topo.video_dev, O_RDWR | O_NONBLOCK);

	if (fd < 0) {
		fprintf(stderr, "[hdmi-in-bridge] open(%s) failed: %s\n",
			ctx->topo.video_dev, strerror(errno));
		return false;
	}
	ctx->cap_fd = fd;

	struct v4l2_format fmt;

	memset(&fmt, 0, sizeof(fmt));
	fmt.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
	fmt.fmt.pix_mp.width = ctx->live.width;
	fmt.fmt.pix_mp.height = ctx->live.height;
	fmt.fmt.pix_mp.pixelformat = V4L2_PIX_FMT_UYVY;
	fmt.fmt.pix_mp.field = V4L2_FIELD_NONE;
	fmt.fmt.pix_mp.num_planes = 1;

	if (xioctl(fd, VIDIOC_S_FMT, &fmt) < 0) {
		fprintf(stderr, "[hdmi-in-bridge] %s S_FMT failed: %s\n",
			ctx->topo.video_dev, strerror(errno));
		cap_stop(ctx);
		return false;
	}

	struct v4l2_requestbuffers req;

	memset(&req, 0, sizeof(req));
	req.count = CAPTURE_BUFS;
	req.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
	req.memory = V4L2_MEMORY_MMAP;
	if (xioctl(fd, VIDIOC_REQBUFS, &req) < 0 || req.count == 0) {
		fprintf(stderr, "[hdmi-in-bridge] %s REQBUFS failed: %s\n",
			ctx->topo.video_dev, strerror(errno));
		cap_stop(ctx);
		return false;
	}
	if (req.count > CAPTURE_BUFS)
		req.count = CAPTURE_BUFS;

	for (unsigned int i = 0; i < req.count; i++) {
		struct v4l2_buffer buf;
		struct v4l2_plane planes[1];

		memset(&buf, 0, sizeof(buf));
		memset(planes, 0, sizeof(planes));
		buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
		buf.memory = V4L2_MEMORY_MMAP;
		buf.index = i;
		buf.length = 1;
		buf.m.planes = planes;

		if (xioctl(fd, VIDIOC_QUERYBUF, &buf) < 0) {
			cap_stop(ctx);
			return false;
		}
		void *ptr = mmap(NULL, planes[0].length, PROT_READ | PROT_WRITE,
				 MAP_SHARED, fd, planes[0].m.mem_offset);
		if (ptr == MAP_FAILED) {
			cap_stop(ctx);
			return false;
		}
		ctx->cap_bufs[i].start = ptr;
		ctx->cap_bufs[i].length = planes[0].length;
		ctx->cap_nbufs = i + 1;
	}

	for (unsigned int i = 0; i < ctx->cap_nbufs; i++) {
		struct v4l2_buffer buf;
		struct v4l2_plane planes[1];

		memset(&buf, 0, sizeof(buf));
		memset(planes, 0, sizeof(planes));
		buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
		buf.memory = V4L2_MEMORY_MMAP;
		buf.index = i;
		buf.length = 1;
		buf.m.planes = planes;
		if (xioctl(fd, VIDIOC_QBUF, &buf) < 0) {
			cap_stop(ctx);
			return false;
		}
	}

	enum v4l2_buf_type type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;

	if (xioctl(fd, VIDIOC_STREAMON, &type) < 0) {
		fprintf(stderr, "[hdmi-in-bridge] %s STREAMON failed: %s\n",
			ctx->topo.video_dev, strerror(errno));
		cap_stop(ctx);
		return false;
	}

	ctx->cap_streaming = true;
	ctx->cap_w = fmt.fmt.pix_mp.width;
	ctx->cap_h = fmt.fmt.pix_mp.height;
	ctx->cap_sizeimage = fmt.fmt.pix_mp.plane_fmt[0].sizeimage;
	ctx->last_frame_ms = now_ms();
	ctx->lb_no_signal_active = false;
	ctx->sess_frames = 0;
	ctx->sess_stale_dropped = 0;
	ctx->sess_copy_us = 0;
	copy_worker_start(&ctx->worker);

	fprintf(stderr,
		"[hdmi-in-bridge] streaming %s (%ux%u UYVY, %u bufs) -> %s (%ux%u YUYV, %u bufs)\n",
		ctx->topo.video_dev, ctx->cap_w, ctx->cap_h, ctx->cap_nbufs,
		LOOPBACK_DEV_PATH, ctx->lb_w, ctx->lb_h, ctx->lb_nbufs);
	return true;
}

static void uyvy_to_yuyv_copy(uint8_t *dst, const uint8_t *src, size_t nbytes)
{
	size_t i = 0;

#if defined(__aarch64__)
	for (; i + 64 <= nbytes; i += 64) {
		uint8x16_t v0 = vrev16q_u8(vld1q_u8(src + i));
		uint8x16_t v1 = vrev16q_u8(vld1q_u8(src + i + 16));
		uint8x16_t v2 = vrev16q_u8(vld1q_u8(src + i + 32));
		uint8x16_t v3 = vrev16q_u8(vld1q_u8(src + i + 48));

		vst1q_u8(dst + i, v0);
		vst1q_u8(dst + i + 16, v1);
		vst1q_u8(dst + i + 32, v2);
		vst1q_u8(dst + i + 48, v3);
	}
	for (; i + 16 <= nbytes; i += 16) {
		uint8x16_t v = vrev16q_u8(vld1q_u8(src + i));

		vst1q_u8(dst + i, v);
	}
#endif
	for (; i + 1 < nbytes; i += 2) {
		dst[i] = src[i + 1];
		dst[i + 1] = src[i];
	}
}

static void uyvy_to_yuyv_scale(uint8_t *dst, uint32_t dw, uint32_t dh,
			       const uint8_t *src, uint32_t sw, uint32_t sh)
{
	uint32_t dmacro = dw / 2U;
	uint32_t smacro = sw / 2U;

	for (uint32_t y = 0; y < dh; y++) {
		uint32_t sy = (uint32_t)(((uint64_t)y * sh) / dh);
		const uint8_t *srow = src + (size_t)sy * sw * 2U;
		uint8_t *drow = dst + (size_t)y * dw * 2U;

		for (uint32_t mx = 0; mx < dmacro; mx++) {
			uint32_t smx = (uint32_t)(((uint64_t)mx * smacro) / dmacro);
			const uint8_t *sp = srow + (size_t)smx * 4U;
			uint8_t *dp = drow + (size_t)mx * 4U;

			dp[0] = sp[1];
			dp[1] = sp[0];
			dp[2] = sp[3];
			dp[3] = sp[2];
		}
	}
}

static void fill_no_signal_yuyv(uint8_t *dst, uint32_t w, uint32_t h)
{
	/* Clean dark slate background with subtle centered indicator bar */
	static const uint8_t bars[8][4] = {
		{ 180, 128, 180, 128 }, /* gray */
		{ 162,  44, 162, 142 }, /* yellow */
		{ 131, 156, 131,  44 }, /* cyan */
		{ 112,  72, 112,  58 }, /* green */
		{  84, 184,  84, 198 }, /* magenta */
		{  65, 100,  65, 212 }, /* red */
		{  35, 212,  35, 114 }, /* blue */
		{  24, 128,  24, 128 }, /* dark */
	};

	uint32_t bar_y0 = (h * 45U) / 100U;
	uint32_t bar_y1 = (h * 55U) / 100U;
	uint32_t bar_x0 = (w * 30U) / 100U;
	uint32_t bar_x1 = (w * 70U) / 100U;
	uint32_t bar_w = (bar_x1 > bar_x0) ? (bar_x1 - bar_x0) : 1U;

	for (uint32_t y = 0; y < h; y++) {
		uint8_t *row = dst + (size_t)y * w * 2U;
		bool in_bar = (y >= bar_y0 && y < bar_y1);

		for (uint32_t x = 0; x + 1 < w; x += 2) {
			uint8_t *p = row + (size_t)x * 2U;

			if (in_bar && x >= bar_x0 && x < bar_x1) {
				uint32_t idx = ((x - bar_x0) * 8U) / bar_w;

				if (idx > 7U)
					idx = 7U;
				p[0] = bars[idx][0];
				p[1] = bars[idx][1];
				p[2] = bars[idx][2];
				p[3] = bars[idx][3];
			} else {
				p[0] = 20;
				p[1] = 128;
				p[2] = 20;
				p[3] = 128;
			}
		}
	}
}

static void push_no_signal_frame(struct bridge_ctx *ctx)
{
	if (ctx->lb_fd < 0 || !ctx->lb_streaming || ctx->lb_nbufs == 0)
		return;

	struct v4l2_buffer obuf;

	memset(&obuf, 0, sizeof(obuf));
	obuf.type = V4L2_BUF_TYPE_VIDEO_OUTPUT;
	obuf.memory = V4L2_MEMORY_MMAP;
	if (xioctl(ctx->lb_fd, VIDIOC_DQBUF, &obuf) < 0)
		return;
	if (obuf.index >= ctx->lb_nbufs)
		return;

	fill_no_signal_yuyv((uint8_t *)ctx->lb_bufs[obuf.index].start,
			    ctx->lb_w, ctx->lb_h);
	obuf.bytesused = ctx->lb_sizeimage;
	obuf.timestamp.tv_sec = 0;
	obuf.timestamp.tv_usec = 0;
	(void)xioctl(ctx->lb_fd, VIDIOC_QBUF, &obuf);
	ctx->last_nosig_ms = now_ms();
}

static bool forward_one_frame(struct bridge_ctx *ctx)
{
	struct v4l2_buffer cbuf;
	struct v4l2_plane cplanes[1];

	memset(&cbuf, 0, sizeof(cbuf));
	memset(cplanes, 0, sizeof(cplanes));
	cbuf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
	cbuf.memory = V4L2_MEMORY_MMAP;
	cbuf.length = 1;
	cbuf.m.planes = cplanes;

	if (xioctl(ctx->cap_fd, VIDIOC_DQBUF, &cbuf) < 0) {
		if (errno == EAGAIN)
			return true;
		fprintf(stderr, "[hdmi-in-bridge] %s DQBUF error: %s\n",
			ctx->topo.video_dev, strerror(errno));
		return false;
	}

	/* Drain any stale queued hardware frames so we always forward the freshest frame */
	for (;;) {
		struct v4l2_buffer next_buf;
		struct v4l2_plane next_planes[1];

		memset(&next_buf, 0, sizeof(next_buf));
		memset(next_planes, 0, sizeof(next_planes));
		next_buf.type = V4L2_BUF_TYPE_VIDEO_CAPTURE_MPLANE;
		next_buf.memory = V4L2_MEMORY_MMAP;
		next_buf.length = 1;
		next_buf.m.planes = next_planes;

		if (xioctl(ctx->cap_fd, VIDIOC_DQBUF, &next_buf) < 0)
			break;

		/* Return the older frame immediately without copying */
		if (xioctl(ctx->cap_fd, VIDIOC_QBUF, &cbuf) < 0) {
			(void)xioctl(ctx->cap_fd, VIDIOC_QBUF, &next_buf);
			fprintf(stderr, "[hdmi-in-bridge] %s QBUF(stale) error: %s\n",
				ctx->topo.video_dev, strerror(errno));
			return false;
		}
		ctx->sess_stale_dropped++;
		cbuf = next_buf;
		cplanes[0] = next_planes[0];
		cbuf.m.planes = cplanes;
	}

	if (cbuf.index < ctx->cap_nbufs && ctx->lb_fd >= 0 && ctx->lb_streaming) {
		struct v4l2_buffer obuf;

		memset(&obuf, 0, sizeof(obuf));
		obuf.type = V4L2_BUF_TYPE_VIDEO_OUTPUT;
		obuf.memory = V4L2_MEMORY_MMAP;
		if (xioctl(ctx->lb_fd, VIDIOC_DQBUF, &obuf) == 0 &&
		    obuf.index < ctx->lb_nbufs) {
			uint8_t *dst = (uint8_t *)ctx->lb_bufs[obuf.index].start;
			const uint8_t *src = (const uint8_t *)ctx->cap_bufs[cbuf.index].start;
			size_t avail = cplanes[0].bytesused ? cplanes[0].bytesused
							    : ctx->cap_sizeimage;
			uint64_t t0 = now_us();

			if (ctx->cap_w == ctx->lb_w && ctx->cap_h == ctx->lb_h) {
				size_t n = ctx->lb_sizeimage;

				if (avail < n)
					n = avail;
				uyvy_to_yuyv_copy_mt(&ctx->worker, dst, src, n);
			} else if (avail >= (size_t)ctx->cap_w * ctx->cap_h * 2U) {
				uyvy_to_yuyv_scale(dst, ctx->lb_w, ctx->lb_h,
						   src, ctx->cap_w, ctx->cap_h);
			}
			ctx->sess_copy_us += (now_us() - t0);
			ctx->sess_frames++;
			obuf.bytesused = ctx->lb_sizeimage;
			obuf.timestamp.tv_sec = 0;
			obuf.timestamp.tv_usec = 0;
			(void)xioctl(ctx->lb_fd, VIDIOC_QBUF, &obuf);
			ctx->last_frame_ms = now_ms();
			ctx->lb_no_signal_active = false;
		}
	}

	if (xioctl(ctx->cap_fd, VIDIOC_QBUF, &cbuf) < 0) {
		fprintf(stderr, "[hdmi-in-bridge] %s QBUF error: %s\n",
			ctx->topo.video_dev, strerror(errno));
		return false;
	}
	return true;
}

static void subscribe_subdev_events(struct bridge_ctx *ctx)
{
	struct v4l2_event_subscription sub;

	memset(&sub, 0, sizeof(sub));
	sub.type = V4L2_EVENT_SOURCE_CHANGE;
	sub.id = 0;
	if (xioctl(ctx->subdev_fd, VIDIOC_SUBSCRIBE_EVENT, &sub) == 0)
		fprintf(stderr, "[hdmi-in-bridge] subscribed V4L2_EVENT_SOURCE_CHANGE on %s\n",
			ctx->topo.lt_subdev);

	const uint32_t cids[2] = { V4L2_CID_PIXEL_RATE, V4L2_CID_LINK_FREQ };

	for (int i = 0; i < 2; i++) {
		memset(&sub, 0, sizeof(sub));
		sub.type = V4L2_EVENT_CTRL;
		sub.id = cids[i];
		(void)xioctl(ctx->subdev_fd, VIDIOC_SUBSCRIBE_EVENT, &sub);
	}
}

static int open_kmsg_tail(void)
{
	int fd = open("/dev/kmsg", O_RDONLY | O_NONBLOCK);

	if (fd < 0)
		return -1;
	(void)lseek(fd, 0, SEEK_END);
	return fd;
}

static void schedule_resync(struct bridge_ctx *ctx, uint64_t delay_ms)
{
	uint64_t due = now_ms() + delay_ms;

	if (!ctx->pending_resync || due < ctx->resync_due_ms)
		ctx->resync_due_ms = due;
	ctx->pending_resync = true;
}

static void drain_subdev_events(struct bridge_ctx *ctx)
{
	struct v4l2_event ev;
	bool got = false;

	while (xioctl(ctx->subdev_fd, VIDIOC_DQEVENT, &ev) == 0)
		got = true;
	if (got)
		schedule_resync(ctx, 250);
}

static void drain_kmsg(struct bridge_ctx *ctx)
{
	char buf[1024];

	for (;;) {
		ssize_t n = read(ctx->kmsg_fd, buf, sizeof(buf) - 1);

		if (n < 0) {
			if (errno == EPIPE)
				continue; /* ring buffer overrun, keep reading */
			break;
		}
		if (n == 0)
			break;
		buf[n] = '\0';
		if (strstr(buf, "fv01-lt6911c") != NULL &&
		    (strstr(buf, "HDMI-IN locked") != NULL ||
		     strstr(buf, "standby") != NULL)) {
			schedule_resync(ctx, 250);
		}
	}
}

static void drain_loopback_events(struct bridge_ctx *ctx)
{
	struct v4l2_event ev;

	while (xioctl(ctx->lb_fd, VIDIOC_DQEVENT, &ev) == 0) {
		if (ev.type == V4L2_EVENT_PRI_CLIENT_USAGE) {
			struct v4l2_event_client_usage cu;

			memcpy(&cu, ev.u.data, sizeof(cu));
			bool active = (cu.count > 0);

			if (active != ctx->lb_has_clients) {
				ctx->lb_has_clients = active;
				fprintf(stderr,
					"[hdmi-in-bridge] loopback client %s (count=%u)\n",
					active ? "CONNECTED" : "DISCONNECTED", cu.count);
				if (active) {
					if (!cap_start(ctx)) {
						ctx->lb_no_signal_active = true;
						push_no_signal_frame(ctx);
						ctx->last_cap_retry_ms = now_ms();
					}
				} else {
					if (ctx->sess_frames > 0) {
						double avg_ms = (double)ctx->sess_copy_us /
								(double)ctx->sess_frames / 1000.0;

						fprintf(stderr,
							"[hdmi-in-bridge] session stats: frames=%llu stale_dropped=%llu avg_copy=%.2fms\n",
							(unsigned long long)ctx->sess_frames,
							(unsigned long long)ctx->sess_stale_dropped,
							avg_ms);
					}
					cap_stop(ctx);
					/* If HDMI mode changed while client was open, update standby now */
					if (query_live_mode(ctx, &ctx->live)) {
						(void)sync_media_and_video0(
							ctx, ctx->live.width,
							ctx->live.height, true);
						(void)lb_configure_standby(
							ctx, ctx->live.width,
							ctx->live.height,
							ctx->live.fps);
					}
				}
			}
		}
	}
}

static void perform_resync(struct bridge_ctx *ctx)
{
	ctx->pending_resync = false;

	struct hdmi_mode m;

	if (!query_live_mode(ctx, &m))
		return;
	ctx->live = m;

	fprintf(stderr,
		"[hdmi-in-bridge] syncing pipeline: %ux%u@%ufps (cable=%d, clients=%d)\n",
		m.width, m.height, m.fps, m.cable_connected ? 1 : 0,
		ctx->lb_has_clients ? 1 : 0);

	if (ctx->lb_has_clients) {
		uint64_t now = now_ms();

		if (ctx->cap_streaming && m.cable_connected &&
		    ctx->cap_w == m.width && ctx->cap_h == m.height &&
		    now <= ctx->last_frame_ms + 150ULL) {
			return;
		}
		cap_stop(ctx);
		if (m.cable_connected) {
			if (!cap_start(ctx)) {
				ctx->lb_no_signal_active = true;
				push_no_signal_frame(ctx);
				ctx->last_cap_retry_ms = now_ms();
			}
		} else {
			(void)sync_media_and_video0(ctx, m.width, m.height, true);
			ctx->lb_no_signal_active = true;
			push_no_signal_frame(ctx);
		}
		return;
	}

	int rc = sync_media_and_video0(ctx, m.width, m.height, true);

	if (rc == -EBUSY) {
		fprintf(stderr,
			"[hdmi-in-bridge] %s busy (external capture active); retrying in 2s\n",
			ctx->topo.video_dev);
		schedule_resync(ctx, 2000);
	} else if (rc < 0) {
		fprintf(stderr, "[hdmi-in-bridge] sync failed (%d); retrying in 2s\n", rc);
		schedule_resync(ctx, 2000);
	}

	if (ctx->lb_fd >= 0)
		(void)lb_configure_standby(ctx, m.width, m.height, m.fps);
}

int main(int argc, char **argv)
{
	bool sync_only = (argc > 1 && strcmp(argv[1], "--sync-only") == 0);
	struct bridge_ctx ctx;

	memset(&ctx, 0, sizeof(ctx));
	ctx.subdev_fd = -1;
	ctx.kmsg_fd = -1;
	ctx.sig_fd = -1;
	ctx.lb_fd = -1;
	ctx.cap_fd = -1;

	detect_card_label(ctx.card_label);

	/* Wait up to 15s at boot for /dev/media0 & LT6911UXC async subdev bind */
	bool found = false;

	for (int i = 0; i < 30; i++) {
		if (access(MEDIA_DEV_PATH, R_OK) == 0 && discover_topology(&ctx.topo)) {
			found = true;
			break;
		}
		if (sync_only)
			break;
		usleep(500000);
	}
	if (!found) {
		fprintf(stderr,
			"[hdmi-in-bridge] no LT6911UXC HDMI-IN bridge detected on %s; exiting cleanly\n",
			MEDIA_DEV_PATH);
		return 0;
	}

	fprintf(stderr,
		"[hdmi-in-bridge] discovered %s (%s) -> %s -> %s -> %s -> %s\n",
		ctx.topo.lt_entity, ctx.topo.lt_subdev, ctx.topo.csiphy_entity,
		ctx.topo.csid_entity, ctx.topo.rdi_entity, ctx.topo.video_dev);

	ctx.subdev_fd = open(ctx.topo.lt_subdev, O_RDWR | O_NONBLOCK);
	if (ctx.subdev_fd < 0) {
		fprintf(stderr, "[hdmi-in-bridge] failed to open %s: %s\n",
			ctx.topo.lt_subdev, strerror(errno));
		return 1;
	}

	if (!query_live_mode(&ctx, &ctx.live)) {
		ctx.live.width = 1920;
		ctx.live.height = 1080;
		ctx.live.fps = 60;
		ctx.live.cable_connected = false;
	}

	if (sync_only) {
		int rc = sync_media_and_video0(&ctx, ctx.live.width, ctx.live.height, true);

		fprintf(stderr, "[hdmi-in-bridge] --sync-only %ux%u@%ufps rc=%d\n",
			ctx.live.width, ctx.live.height, ctx.live.fps, rc);
		close(ctx.subdev_fd);
		return (rc == 0) ? 0 : 1;
	}

	sigset_t mask;

	sigemptyset(&mask);
	sigaddset(&mask, SIGINT);
	sigaddset(&mask, SIGTERM);
	sigprocmask(SIG_BLOCK, &mask, NULL);
	ctx.sig_fd = signalfd(-1, &mask, SFD_NONBLOCK | SFD_CLOEXEC);

	subscribe_subdev_events(&ctx);
	ctx.kmsg_fd = open_kmsg_tail();

	/* Initial pipeline sync */
	int rc = sync_media_and_video0(&ctx, ctx.live.width, ctx.live.height, true);

	if (rc != 0)
		schedule_resync(&ctx, 2000);

	/* Setup v4l2loopback standby virtual camera */
	ctx.lb_fd = ensure_loopback_fd(&ctx);
	if (ctx.lb_fd >= 0 &&
	    !lb_configure_standby(&ctx, ctx.live.width, ctx.live.height, ctx.live.fps)) {
		schedule_resync(&ctx, 2000);
	}

	bool running = true;

	while (running) {
		struct pollfd pfds[5];
		int nfds = 0;
		int idx_sig = -1, idx_sub = -1, idx_kmsg = -1, idx_lb = -1, idx_cap = -1;

		if (ctx.sig_fd >= 0) {
			idx_sig = nfds;
			pfds[nfds].fd = ctx.sig_fd;
			pfds[nfds].events = POLLIN;
			nfds++;
		}
		if (ctx.subdev_fd >= 0) {
			idx_sub = nfds;
			pfds[nfds].fd = ctx.subdev_fd;
			pfds[nfds].events = POLLPRI;
			nfds++;
		}
		if (ctx.kmsg_fd >= 0) {
			idx_kmsg = nfds;
			pfds[nfds].fd = ctx.kmsg_fd;
			pfds[nfds].events = POLLIN;
			nfds++;
		}
		if (ctx.lb_fd >= 0) {
			idx_lb = nfds;
			pfds[nfds].fd = ctx.lb_fd;
			pfds[nfds].events = POLLPRI;
			nfds++;
		}
		if (ctx.cap_fd >= 0 && ctx.cap_streaming) {
			idx_cap = nfds;
			pfds[nfds].fd = ctx.cap_fd;
			pfds[nfds].events = POLLIN;
			nfds++;
		}

		int timeout_ms = -1;
		uint64_t now = now_ms();

		if (ctx.pending_resync) {
			if (now >= ctx.resync_due_ms)
				timeout_ms = 0;
			else
				timeout_ms = (int)(ctx.resync_due_ms - now);
		}
		if (ctx.lb_has_clients) {
			if (timeout_ms < 0 || timeout_ms > 500)
				timeout_ms = 500;
		}

		int ret = poll(pfds, (nfds_t)nfds, timeout_ms);

		if (ret < 0) {
			if (errno == EINTR)
				continue;
			break;
		}

		if (idx_sig >= 0 && (pfds[idx_sig].revents & POLLIN)) {
			struct signalfd_siginfo si;
			ssize_t nr = read(ctx.sig_fd, &si, sizeof(si));

			(void)nr;
			running = false;
			break;
		}
		if (idx_lb >= 0 && (pfds[idx_lb].revents & POLLPRI))
			drain_loopback_events(&ctx);
		if (idx_sub >= 0 && (pfds[idx_sub].revents & POLLPRI))
			drain_subdev_events(&ctx);
		if (idx_kmsg >= 0 && (pfds[idx_kmsg].revents & POLLIN))
			drain_kmsg(&ctx);

		if (idx_cap >= 0 && (pfds[idx_cap].revents & (POLLIN | POLLERR))) {
			if (!forward_one_frame(&ctx)) {
				cap_stop(&ctx);
				ctx.lb_no_signal_active = true;
				push_no_signal_frame(&ctx);
				ctx.last_cap_retry_ms = now_ms();
				schedule_resync(&ctx, 500);
			}
		}

		now = now_ms();
		if (ctx.pending_resync && now >= ctx.resync_due_ms) {
			perform_resync(&ctx);
			now = now_ms();
		}

		if (ctx.lb_has_clients) {
			if (ctx.cap_streaming) {
				if (now > ctx.last_frame_ms &&
				    (now - ctx.last_frame_ms) >= 1500ULL) {
					fprintf(stderr,
						"[hdmi-in-bridge] capture frame timeout; entering no-signal standby\n");
					cap_stop(&ctx);
					ctx.lb_no_signal_active = true;
					push_no_signal_frame(&ctx);
					ctx.last_cap_retry_ms = now_ms();
				}
			} else {
				if (now >= ctx.last_nosig_ms &&
				    (now - ctx.last_nosig_ms) >= 500ULL)
					push_no_signal_frame(&ctx);
				if (now >= ctx.last_cap_retry_ms &&
				    (now - ctx.last_cap_retry_ms) >= 1500ULL) {
					ctx.last_cap_retry_ms = now;
					if (query_live_mode(&ctx, &ctx.live) &&
					    ctx.live.cable_connected) {
						(void)cap_start(&ctx);
					}
				}
			}
		}
	}

	cap_stop(&ctx);
	lb_teardown_stream(&ctx);
	if (ctx.lb_fd >= 0)
		close(ctx.lb_fd);
	if (ctx.kmsg_fd >= 0)
		close(ctx.kmsg_fd);
	if (ctx.subdev_fd >= 0)
		close(ctx.subdev_fd);
	if (ctx.sig_fd >= 0)
		close(ctx.sig_fd);
	return 0;
}
