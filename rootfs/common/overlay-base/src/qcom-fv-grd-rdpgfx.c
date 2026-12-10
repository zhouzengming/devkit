// SPDX-License-Identifier: GPL-2.0-only
/*
 * RDPGFX -> Fast-Path SurfaceBits (NSCodec / RemoteFX / Raw) bridge & smart
 * H.264/AVC capability router for GNOME Remote Desktop on Qualcomm boards
 * (FV01 QCS6490 Venus VPU 2.0 & FV04 QCS8550 Iris VPU 3.0 with VA-API H.264
 * hardware encode, with automatic fallback when VA-API encode is absent).
 *
 * Why this interposer is needed:
 *   1. If no VA-API H.264 encoder entrypoint is installed, GNOME Remote
 *      Desktop 50.x encodes frames with RemoteFX Progressive
 *      (RDPGFX_CODECID_CAPROGRESSIVE = 0x0009), yet still echoes H.264/AVC
 *      flags in RDPGFX CapsConfirm.
 *   2. On Windows 11 hosts with EnableHardwareMode=1 (default) and Qualcomm
 *      Adreno / IDD virtual display drivers (such as OrayIddDriver), opening
 *      the Microsoft::Windows::RDS::Graphics (RDPGFX) dynamic virtual channel
 *      forces mstsc.exe into its D3D11 OffscreenSurface presenter, which
 *      presents a solid black viewport (with only the GDI mouse cursor visible)
 *      even when valid hardware H.264 (AVC444v2/AVC420) or SolidFill is sent.
 *
 * How it works (zero external headers required at build time):
 *   - Probes /dev/dri/renderD128 via libva-drm/libva once per daemon process
 *     to detect whether VAProfileH264High + VAEntrypointEncSlice with GRD's
 *     required packed headers (0x17) is available (true on FV01 Venus VPU and
 *     FV04 Iris VPU when qcom-va-driver >= 1.2.0-1+fv01/+fv04 is installed).
 *   - Default mode (QCOM_FV_GRD_MODE unset or "auto"):
 *       * Boards with VA-API H.264 hardware encode (FV01 / FV04) use native
 *         RDPGFX with zero-copy Turnip Vulkan + Venus/Iris VPU H.264
 *         (AVC444v2 / AVC420) directly for all RDP clients (Windows mstsc.exe,
 *         Linux FreeRDP / Remmina / Connections, macOS / iOS Windows App).
 *         (On Windows 11 ARM64 + IDD virtual display hosts where mstsc.exe's
 *         local D3D11 presenter shows a black screen, set client registry
 *         HKCU\Software\Microsoft\Terminal Server Client\EnableHardwareMode=0
 *         or set server QCOM_FV_GRD_MODE=bridge.)
 *       * When VA-API H.264 encode is absent, automatically falls back to the
 *         Fast-Path SurfaceBits (NSCodec / RemoteFX / Raw) bridge (or
 *         sanitizes AVC flags when SurfaceCommands are unavailable).
 *   - QCOM_FV_GRD_MODE=rdpgfx forces native RDPGFX for all clients (preserving
 *     hardware H.264 AVC444v2/AVC420 when VA-API H.264 encode is available, or
 *     sanitizing AVC flags when unavailable).
 *   - QCOM_FV_GRD_MODE=bridge forces the SurfaceBits bridge for all clients
 *     that support Fast-Path SurfaceCommands.
 *   - QCOM_FV_GRD_ALLOW_AVC=1 bypasses all interception unconditionally.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <fcntl.h>
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define SELF_SONAME "qcom-fv-grd-rdpgfx.so"

/* FreeRDP pixel format constants (freerdp/codec/color.h) */
#define PIXEL_FORMAT_BGRX32                 0x20040888u

/* FreeRDP settings keys (freerdp/settings_keys.h, FreeRDP 3.x ABI) */
#define KEY_DESKTOP_WIDTH                   129
#define KEY_DESKTOP_HEIGHT                  130
#define KEY_SUPPORT_GRAPHICS_PIPELINE       142
#define KEY_OS_MAJOR_TYPE                   2304
#define KEY_FASTPATH_OUTPUT                 2308
#define KEY_SURFACE_COMMANDS_ENABLED        3520
#define KEY_FRAME_MARKER_COMMAND_ENABLED    3521
#define KEY_SURFACE_FRAME_MARKER_ENABLED    3522
#define KEY_REMOTEFX_CODEC                  3649
#define KEY_REMOTEFX_CODEC_ID               3650
#define KEY_NSCODEC                         3712
#define KEY_NSCODEC_ID                      3713

/* RDP General Capability OS major types ([MS-RDPBCGR] 2.2.7.1.1) */
#define OSMAJORTYPE_UNSPECIFIED             0x0000u
#define OSMAJORTYPE_WINDOWS                 0x0001u

/* VA-API constants (va/va.h) for runtime H.264 hardware encoder detection */
#define VA_PROFILE_H264_HIGH                7
#define VA_ENTRYPOINT_ENC_SLICE             6
#define VA_CONFIG_ATTRIB_ENC_PACKED_HEADERS 10
#define VA_ATTRIB_NOT_SUPPORTED             0x80000000u
#define GRD_REQUIRED_PACKED_HEADERS         0x17u

/* NSC_PARAMETER enum (freerdp/codec/nsc.h) */
#define NSC_COLOR_FORMAT                    3

/* RDPGFX protocol constants (freerdp/channels/rdpgfx.h) */
#define RDPGFX_CAPVERSION_81                0x00080105u
#define RDPGFX_CAPVERSION_10                0x000A0002u
#define RDPGFX_CAPVERSION_101               0x000A0100u
#define RDPGFX_CAPVERSION_106               0x000A0600u
#define RDPGFX_CAPS_FLAG_AVC420_ENABLED     0x00000010u
#define RDPGFX_CAPS_FLAG_AVC_DISABLED       0x00000020u

#define RDPGFX_CODECID_UNCOMPRESSED         0x0000u
#define RDPGFX_CODECID_CAPROGRESSIVE        0x0009u
#define RDPGFX_CODECID_CAPROGRESSIVE_V2     0x000Du

/* Surface Command constants (freerdp/update.h) */
#define CMDTYPE_SET_SURFACE_BITS            0x0001u
#define CMDTYPE_STREAM_SURFACE_BITS         0x0006u
#define SURFACECMD_FRAMEACTION_BEGIN        0x0000u
#define SURFACECMD_FRAMEACTION_END          0x0001u

/* FreeRDP 3.x LP64 byte offsets verified on Ubuntu 26.04 aarch64 */
#define RDPCTX_OFF_UPDATE                   312u
#define RDPCTX_OFF_SETTINGS                 320u
#define RDPUPD_OFF_SURFACE_BITS             352u
#define RDPUPD_OFF_SURFACE_FRAME_MARKER     360u

/* RdpgfxServerContext LP64 pointer-slot indices (8 bytes per slot) */
#define CTX_SLOT_VCM                        0
#define CTX_SLOT_OPEN                       2
#define CTX_SLOT_CLOSE                      3
#define CTX_SLOT_RESET_GRAPHICS             4
#define CTX_SLOT_START_FRAME                5
#define CTX_SLOT_END_FRAME                  6
#define CTX_SLOT_SURFACE_COMMAND            7
#define CTX_SLOT_SURFACE_FRAME_COMMAND      8
#define CTX_SLOT_DELETE_ENCODING_CONTEXT    9
#define CTX_SLOT_CREATE_SURFACE             10
#define CTX_SLOT_DELETE_SURFACE             11
#define CTX_SLOT_SOLID_FILL                 12
#define CTX_SLOT_SURFACE_TO_SURFACE         13
#define CTX_SLOT_MAP_SURFACE_TO_OUTPUT      19
#define CTX_SLOT_MAP_SURFACE_SCALED_OUTPUT  21
#define CTX_SLOT_CAPS_ADVERTISE             23
#define CTX_SLOT_CAPS_CONFIRM               24
#define CTX_SLOT_FRAME_ACKNOWLEDGE          25
#define CTX_SLOT_RDPCONTEXT                 28
#define CTX_SLOT_CHANNEL_ID_ASSIGNED        29

typedef struct {
	uint16_t left;
	uint16_t top;
	uint16_t right;
	uint16_t bottom;
} rect16_t;

typedef struct {
	uint16_t x;
	uint16_t y;
} point16_t;

typedef struct {
	uint16_t x;
	uint16_t y;
	uint16_t width;
	uint16_t height;
} rfx_rect_t;

typedef struct {
	rect16_t extents;
	void *data;
} region16_t;

typedef struct {
	uint8_t *buffer;
	uint8_t *pointer;
	size_t length;
	size_t capacity;
	int32_t count;
	void *pool;
	int32_t isAllocatedStream;
	int32_t isOwner;
} wstream_t;

typedef struct {
	uint32_t version;
	uint32_t length;
	uint32_t flags;
} rdpgfx_capset_t;

typedef struct {
	uint16_t capsSetCount;
	rdpgfx_capset_t *capsSets;
} rdpgfx_caps_advertise_pdu_t;

typedef struct {
	rdpgfx_capset_t *capsSet;
} rdpgfx_caps_confirm_pdu_t;

typedef struct {
	uint32_t width;
	uint32_t height;
	uint32_t monitorCount;
	void *monitorDefArray;
} rdpgfx_reset_graphics_pdu_t;

typedef struct {
	uint16_t surfaceId;
	uint16_t width;
	uint16_t height;
	uint8_t pixelFormat;
} rdpgfx_create_surface_pdu_t;

typedef struct {
	uint16_t surfaceId;
} rdpgfx_delete_surface_pdu_t;

typedef struct {
	uint8_t B;
	uint8_t G;
	uint8_t R;
	uint8_t XA;
} rdpgfx_color32_t;

typedef struct {
	uint16_t surfaceId;
	rdpgfx_color32_t fillPixel;
	uint16_t fillRectCount;
	rect16_t *fillRects;
} rdpgfx_solid_fill_pdu_t;

typedef struct {
	uint16_t surfaceIdSrc;
	uint16_t surfaceIdDest;
	rect16_t rectSrc;
	uint16_t destPtsCount;
	point16_t *destPts;
} rdpgfx_surface_to_surface_pdu_t;

typedef struct {
	uint16_t surfaceId;
	uint16_t reserved;
	uint32_t outputOriginX;
	uint32_t outputOriginY;
} rdpgfx_map_surface_to_output_pdu_t;

typedef struct {
	uint16_t surfaceId;
	uint16_t reserved;
	uint32_t outputOriginX;
	uint32_t outputOriginY;
	uint32_t targetWidth;
	uint32_t targetHeight;
} rdpgfx_map_surface_to_scaled_output_pdu_t;

typedef struct {
	uint32_t timestamp;
	uint32_t frameId;
} rdpgfx_start_frame_pdu_t;

typedef struct {
	uint32_t frameId;
} rdpgfx_end_frame_pdu_t;

typedef struct {
	uint32_t surfaceId;
	uint32_t codecId;
	uint32_t contextId;
	uint32_t format;
	uint32_t left;
	uint32_t top;
	uint32_t right;
	uint32_t bottom;
	uint32_t width;
	uint32_t height;
	uint32_t length;
	uint8_t *data;
	void *extra;
} rdpgfx_surface_command_t;

typedef struct {
	uint32_t queueDepth;
	uint32_t frameId;
	uint32_t totalFramesDecoded;
} rdpgfx_frame_acknowledge_pdu_t;

typedef struct {
	uint32_t highUniqueId;
	uint32_t lowUniqueId;
	uint64_t tmMilliseconds;
	uint64_t tmSeconds;
} ts_compressed_bitmap_header_ex_t;

typedef struct {
	uint8_t bpp;
	uint8_t flags;
	uint16_t codecID;
	uint16_t width;
	uint16_t height;
	uint32_t bitmapDataLength;
	ts_compressed_bitmap_header_ex_t exBitmapDataHeader;
	uint8_t *bitmapData;
} ts_bitmap_data_ex_t;

typedef struct {
	uint32_t cmdType;
	uint32_t destLeft;
	uint32_t destTop;
	uint32_t destRight;
	uint32_t destBottom;
	ts_bitmap_data_ex_t bmp;
	int32_t skipCompression;
} surface_bits_command_t;

typedef struct {
	uint32_t frameAction;
	uint32_t frameId;
} surface_frame_marker_t;

typedef struct {
	int32_t type;
	uint32_t value;
} va_config_attrib_t;

_Static_assert(sizeof(region16_t) == 16, "REGION16 ABI mismatch");
_Static_assert(sizeof(rfx_rect_t) == 8, "RFX_RECT ABI mismatch");
_Static_assert(sizeof(wstream_t) == 56, "wStream ABI mismatch");
_Static_assert(sizeof(ts_bitmap_data_ex_t) == 48, "TS_BITMAP_DATA_EX ABI mismatch");
_Static_assert(offsetof(ts_bitmap_data_ex_t, bitmapData) == 40, "bitmapData offset mismatch");
_Static_assert(sizeof(surface_bits_command_t) == 80, "SURFACE_BITS_COMMAND ABI mismatch");
_Static_assert(offsetof(surface_bits_command_t, bmp) == 24, "bmp offset mismatch");
_Static_assert(offsetof(surface_bits_command_t, skipCompression) == 72, "skipCompression offset mismatch");
_Static_assert(sizeof(surface_frame_marker_t) == 8, "SURFACE_FRAME_MARKER ABI mismatch");
_Static_assert(sizeof(va_config_attrib_t) == 8, "VAConfigAttrib ABI mismatch");

/* Runtime function pointer typedefs */
typedef int (*pfn_dvc_cb_t)(void *userdata, uint32_t channelId, int32_t status);
typedef int (*pfn_rdpgfx_open_t)(void *ctx);
typedef int (*pfn_rdpgfx_close_t)(void *ctx);
typedef int (*pfn_channel_id_assigned_t)(void *ctx, uint32_t channelId);
typedef uint32_t (*pfn_caps_advertise_t)(void *ctx, const rdpgfx_caps_advertise_pdu_t *pdu);
typedef uint32_t (*pfn_caps_confirm_t)(void *ctx, const rdpgfx_caps_confirm_pdu_t *pdu);
typedef uint32_t (*pfn_frame_ack_t)(void *ctx, const rdpgfx_frame_acknowledge_pdu_t *pdu);

typedef int (*pfn_surface_bits_t)(void *rctx, const surface_bits_command_t *cmd);
typedef int (*pfn_surface_frame_marker_t)(void *rctx, const surface_frame_marker_t *fm);

static struct {
	int ready;
	int has_vaapi_h264;
	int (*settings_get_bool)(const void *settings, size_t id);
	int (*settings_set_bool)(void *settings, size_t id, int val);
	uint16_t (*settings_get_u16)(const void *settings, size_t id);
	uint32_t (*settings_get_u32)(const void *settings, size_t id);
	void (*update_lock)(void *upd);
	void (*update_unlock)(void *upd);

	void *(*prog_new)(int compressor);
	void (*prog_free)(void *prog);
	int32_t (*prog_create_surf)(void *prog, uint16_t id, uint32_t w, uint32_t h);
	int (*prog_delete_surf)(void *prog, uint16_t id);
	int32_t (*prog_decompress)(void *prog, const uint8_t *src, uint32_t src_sz,
				   uint8_t *dst, uint32_t dst_fmt, uint32_t stride,
				   uint32_t x, uint32_t y, region16_t *invalid,
				   uint16_t surf_id, uint32_t frame_id);

	void (*reg16_init)(region16_t *reg);
	void (*reg16_uninit)(region16_t *reg);
	const rect16_t *(*reg16_rects)(const region16_t *reg, uint32_t *nb);

	void *(*rfx_new)(int encoder);
	void (*rfx_free)(void *rfx);
	void (*rfx_set_pf)(void *rfx, uint32_t pf);
	int (*rfx_reset)(void *rfx, uint32_t w, uint32_t h);
	void *(*rfx_encode_msgs)(void *rfx, const rfx_rect_t *rects, size_t nrects,
				 const uint8_t *data, uint32_t w, uint32_t h,
				 uint32_t scanline, size_t *nmsgs, size_t max_sz);
	const void *(*rfx_msg_get)(const void *mlist, size_t idx);
	int (*rfx_write_msg)(void *rfx, wstream_t *s, const void *msg);
	void (*rfx_mlist_free)(void *mlist);

	void *(*nsc_new)(void);
	void (*nsc_free)(void *nsc);
	int (*nsc_set_param)(void *nsc, int what, uint32_t val);
	int (*nsc_compose)(void *nsc, wstream_t *s, const uint8_t *bmp,
			   uint32_t w, uint32_t h, uint32_t scanline);

	wstream_t *(*stream_new)(uint8_t *buf, size_t sz);
	void (*stream_free)(wstream_t *s, int free_buf);
} g_api;

static pthread_once_t g_api_once = PTHREAD_ONCE_INIT;

static int probe_vaapi_h264_encoder(void)
{
	void *(*fn_get_dpy)(int fd);
	int (*fn_init)(void *dpy, int *maj, int *min);
	int (*fn_get_attr)(void *dpy, int profile, int entrypoint,
			   va_config_attrib_t *list, int num);
	int (*fn_term)(void *dpy);
	int drm_fd, maj = 0, min = 0, ok = 0;
	void *dpy;

	fn_get_dpy = dlsym(RTLD_DEFAULT, "vaGetDisplayDRM");
	fn_init = dlsym(RTLD_DEFAULT, "vaInitialize");
	fn_get_attr = dlsym(RTLD_DEFAULT, "vaGetConfigAttributes");
	fn_term = dlsym(RTLD_DEFAULT, "vaTerminate");
	if (!fn_get_dpy || !fn_init || !fn_get_attr || !fn_term)
		return 0;

	drm_fd = open("/dev/dri/renderD128", O_RDWR | O_CLOEXEC);
	if (drm_fd < 0)
		return 0;

	dpy = fn_get_dpy(drm_fd);
	if (dpy) {
		if (fn_init(dpy, &maj, &min) == 0) {
			va_config_attrib_t attr = {
				.type = VA_CONFIG_ATTRIB_ENC_PACKED_HEADERS,
				.value = 0,
			};
			if (fn_get_attr(dpy, VA_PROFILE_H264_HIGH,
					VA_ENTRYPOINT_ENC_SLICE, &attr, 1) == 0 &&
			    attr.value != VA_ATTRIB_NOT_SUPPORTED &&
			    (attr.value & GRD_REQUIRED_PACKED_HEADERS) ==
				    GRD_REQUIRED_PACKED_HEADERS)
				ok = 1;
			fn_term(dpy);
		}
	}
	close(drm_fd);
	return ok;
}

static void init_runtime_api(void)
{
	g_api.settings_get_bool = dlsym(RTLD_DEFAULT, "freerdp_settings_get_bool");
	g_api.settings_set_bool = dlsym(RTLD_DEFAULT, "freerdp_settings_set_bool");
	g_api.settings_get_u16 = dlsym(RTLD_DEFAULT, "freerdp_settings_get_uint16");
	g_api.settings_get_u32 = dlsym(RTLD_DEFAULT, "freerdp_settings_get_uint32");
	g_api.update_lock = dlsym(RTLD_DEFAULT, "rdp_update_lock");
	g_api.update_unlock = dlsym(RTLD_DEFAULT, "rdp_update_unlock");

	g_api.prog_new = dlsym(RTLD_DEFAULT, "progressive_context_new");
	g_api.prog_free = dlsym(RTLD_DEFAULT, "progressive_context_free");
	g_api.prog_create_surf = dlsym(RTLD_DEFAULT, "progressive_create_surface_context");
	g_api.prog_delete_surf = dlsym(RTLD_DEFAULT, "progressive_delete_surface_context");
	g_api.prog_decompress = dlsym(RTLD_DEFAULT, "progressive_decompress");

	g_api.reg16_init = dlsym(RTLD_DEFAULT, "region16_init");
	g_api.reg16_uninit = dlsym(RTLD_DEFAULT, "region16_uninit");
	g_api.reg16_rects = dlsym(RTLD_DEFAULT, "region16_rects");

	g_api.rfx_new = dlsym(RTLD_DEFAULT, "rfx_context_new");
	g_api.rfx_free = dlsym(RTLD_DEFAULT, "rfx_context_free");
	g_api.rfx_set_pf = dlsym(RTLD_DEFAULT, "rfx_context_set_pixel_format");
	g_api.rfx_reset = dlsym(RTLD_DEFAULT, "rfx_context_reset");
	g_api.rfx_encode_msgs = dlsym(RTLD_DEFAULT, "rfx_encode_messages");
	g_api.rfx_msg_get = dlsym(RTLD_DEFAULT, "rfx_message_list_get");
	g_api.rfx_write_msg = dlsym(RTLD_DEFAULT, "rfx_write_message");
	g_api.rfx_mlist_free = dlsym(RTLD_DEFAULT, "rfx_message_list_free");

	g_api.nsc_new = dlsym(RTLD_DEFAULT, "nsc_context_new");
	g_api.nsc_free = dlsym(RTLD_DEFAULT, "nsc_context_free");
	g_api.nsc_set_param = dlsym(RTLD_DEFAULT, "nsc_context_set_parameters");
	g_api.nsc_compose = dlsym(RTLD_DEFAULT, "nsc_compose_message");

	g_api.stream_new = dlsym(RTLD_DEFAULT, "Stream_New");
	g_api.stream_free = dlsym(RTLD_DEFAULT, "Stream_Free");

	g_api.has_vaapi_h264 = probe_vaapi_h264_encoder();

	g_api.ready = (g_api.settings_get_bool && g_api.settings_get_u16 &&
		       g_api.settings_get_u32 &&
		       g_api.update_lock && g_api.update_unlock &&
		       g_api.prog_new && g_api.prog_free &&
		       g_api.prog_create_surf && g_api.prog_delete_surf &&
		       g_api.prog_decompress && g_api.reg16_init &&
		       g_api.reg16_uninit && g_api.reg16_rects &&
		       g_api.nsc_new && g_api.nsc_free &&
		       g_api.nsc_set_param && g_api.nsc_compose &&
		       g_api.stream_new && g_api.stream_free);
}

static void scrub_self_from_ld_preload(void)
{
	const char *cur = getenv("LD_PRELOAD");
	char *buf, *out, *tok, *saveptr = NULL;
	size_t len;

	if (!cur || !strstr(cur, SELF_SONAME))
		return;

	len = strlen(cur);
	buf = malloc(len + 1);
	out = malloc(len + 1);
	if (!buf || !out) {
		free(buf);
		free(out);
		return;
	}
	memcpy(buf, cur, len + 1);
	out[0] = '\0';

	for (tok = strtok_r(buf, ": ", &saveptr); tok;
	     tok = strtok_r(NULL, ": ", &saveptr)) {
		if (strstr(tok, SELF_SONAME))
			continue;
		if (out[0] != '\0')
			strcat(out, ":");
		strcat(out, tok);
	}

	if (out[0] == '\0')
		unsetenv("LD_PRELOAD");
	else
		setenv("LD_PRELOAD", out, 1);

	free(buf);
	free(out);
}

__attribute__((constructor))
static void qcom_fv_grd_rdpgfx_init(void)
{
	scrub_self_from_ld_preload();
}

static int allow_avc_override(void)
{
	const char *v = getenv("QCOM_FV_GRD_ALLOW_AVC");

	return (v && v[0] == '1' && v[1] == '\0');
}

static int force_rdpgfx_mode(void)
{
	const char *v = getenv("QCOM_FV_GRD_MODE");

	return (v && strcmp(v, "rdpgfx") == 0);
}

static int force_bridge_mode(void)
{
	const char *v = getenv("QCOM_FV_GRD_MODE");

	return (v && strcmp(v, "bridge") == 0);
}

static int should_preserve_avc(void)
{
	return allow_avc_override() || g_api.has_vaapi_h264;
}

/*
 * Advertise Fast-Path SurfaceCommands + NSCodec + RemoteFX alongside
 * SupportGraphicsPipeline during peer capability initialization so Windows
 * mstsc.exe negotiates NSCodec/RemoteFX for the SurfaceBits bridge.
 */
int freerdp_settings_set_bool(void *settings, size_t id, int val)
{
	static int (*real_fn)(void *, size_t, int) = NULL;
	int rc;

	if (!real_fn)
		real_fn = dlsym(RTLD_NEXT, "freerdp_settings_set_bool");
	if (!real_fn)
		return 0;

	rc = real_fn(settings, id, val);
	if (id == KEY_SUPPORT_GRAPHICS_PIPELINE && val &&
	    !allow_avc_override() && !force_rdpgfx_mode()) {
		pthread_once(&g_api_once, init_runtime_api);
		if (force_bridge_mode() || !g_api.has_vaapi_h264) {
			real_fn(settings, KEY_FASTPATH_OUTPUT, 1);
			real_fn(settings, KEY_SURFACE_COMMANDS_ENABLED, 1);
			real_fn(settings, KEY_FRAME_MARKER_COMMAND_ENABLED, 1);
			real_fn(settings, KEY_SURFACE_FRAME_MARKER_ENABLED, 1);
			real_fn(settings, KEY_REMOTEFX_CODEC, 1);
			real_fn(settings, KEY_NSCODEC, 1);
		}
	}
	return rc;
}

/* Per-VCM DVC creation callback tracking */
#define MAX_VCM_SLOTS 32

struct vcm_entry {
	void *vcm;
	pfn_dvc_cb_t cb;
	void *userdata;
};

static pthread_mutex_t g_vcm_lock = PTHREAD_MUTEX_INITIALIZER;
static struct vcm_entry g_vcms[MAX_VCM_SLOTS];

void WTSVirtualChannelManagerSetDVCCreationCallback(void *hServer,
						    pfn_dvc_cb_t cb,
						    void *userdata)
{
	static void (*real_fn)(void *, pfn_dvc_cb_t, void *) = NULL;

	if (!real_fn)
		real_fn = dlsym(RTLD_NEXT,
				"WTSVirtualChannelManagerSetDVCCreationCallback");

	if (hServer) {
		pthread_mutex_lock(&g_vcm_lock);
		int free_idx = -1;

		for (int i = 0; i < MAX_VCM_SLOTS; i++) {
			if (g_vcms[i].vcm == hServer) {
				g_vcms[i].cb = cb;
				g_vcms[i].userdata = userdata;
				free_idx = -2;
				break;
			}
			if (free_idx < 0 && g_vcms[i].vcm == NULL)
				free_idx = i;
		}
		if (free_idx >= 0) {
			g_vcms[free_idx].vcm = hServer;
			g_vcms[free_idx].cb = cb;
			g_vcms[free_idx].userdata = userdata;
		}
		pthread_mutex_unlock(&g_vcm_lock);
	}

	if (real_fn)
		real_fn(hServer, cb, userdata);
}

static void lookup_vcm_cb(void *vcm, pfn_dvc_cb_t *out_cb, void **out_ud)
{
	*out_cb = NULL;
	*out_ud = NULL;
	if (!vcm)
		return;

	pthread_mutex_lock(&g_vcm_lock);
	for (int i = 0; i < MAX_VCM_SLOTS; i++) {
		if (g_vcms[i].vcm == vcm) {
			*out_cb = g_vcms[i].cb;
			*out_ud = g_vcms[i].userdata;
			break;
		}
	}
	pthread_mutex_unlock(&g_vcm_lock);
}

static void clear_vcm_cb(void *vcm)
{
	if (!vcm)
		return;
	pthread_mutex_lock(&g_vcm_lock);
	for (int i = 0; i < MAX_VCM_SLOTS; i++) {
		if (g_vcms[i].vcm == vcm) {
			g_vcms[i].vcm = NULL;
			g_vcms[i].cb = NULL;
			g_vcms[i].userdata = NULL;
		}
	}
	pthread_mutex_unlock(&g_vcm_lock);
}

/* Per-RdpgfxServerContext tracking & SurfaceBits bridge state */
#define MAX_CTX_SLOTS  16
#define MAX_SURFACES   8

struct bridge_surface {
	int active;
	int mapped;
	int has_pixels;
	uint16_t id;
	uint32_t width;
	uint32_t height;
	uint32_t out_x;
	uint32_t out_y;
	uint8_t *fb;
};

struct shim_slot {
	int in_use;
	int bridge_active;
	int closing;
	int init_thread_started;
	uint32_t fake_cid;
	uint32_t frames_decoded;
	pthread_t init_thread;
	pthread_mutex_t lock;

	void *ctx;
	void *vcm;

	pfn_rdpgfx_open_t orig_open;
	pfn_rdpgfx_close_t orig_close;
	pfn_caps_advertise_t orig_adv;
	pfn_caps_confirm_t orig_cfm;

	void *prog;
	void *rfx;
	uint32_t rfx_w;
	uint32_t rfx_h;
	void *nsc;
	wstream_t *stream;
	struct bridge_surface surfs[MAX_SURFACES];
};

static pthread_mutex_t g_slots_lock = PTHREAD_MUTEX_INITIALIZER;
static struct shim_slot g_slots[MAX_CTX_SLOTS];

static struct shim_slot *find_slot(void *ctx)
{
	for (int i = 0; i < MAX_CTX_SLOTS; i++) {
		if (__atomic_load_n(&g_slots[i].in_use, __ATOMIC_ACQUIRE) &&
		    g_slots[i].ctx == ctx)
			return &g_slots[i];
	}
	return NULL;
}

static struct shim_slot *alloc_slot(void *ctx, void *vcm)
{
	struct shim_slot *res = NULL;

	pthread_mutex_lock(&g_slots_lock);
	for (int i = 0; i < MAX_CTX_SLOTS; i++) {
		if (!g_slots[i].in_use) {
			memset(&g_slots[i], 0, sizeof(g_slots[i]));
			pthread_mutex_init(&g_slots[i].lock, NULL);
			g_slots[i].ctx = ctx;
			g_slots[i].vcm = vcm;
			g_slots[i].fake_cid = 0x7FFF0001u + (uint32_t)i;
			__atomic_store_n(&g_slots[i].in_use, 1, __ATOMIC_RELEASE);
			res = &g_slots[i];
			break;
		}
	}
	pthread_mutex_unlock(&g_slots_lock);
	return res;
}

static void cleanup_bridge_resources_locked(struct shim_slot *slot)
{
	for (int i = 0; i < MAX_SURFACES; i++) {
		free(slot->surfs[i].fb);
		memset(&slot->surfs[i], 0, sizeof(slot->surfs[i]));
	}
	if (slot->prog && g_api.prog_free) {
		g_api.prog_free(slot->prog);
		slot->prog = NULL;
	}
	if (slot->rfx && g_api.rfx_free) {
		g_api.rfx_free(slot->rfx);
		slot->rfx = NULL;
	}
	if (slot->nsc && g_api.nsc_free) {
		g_api.nsc_free(slot->nsc);
		slot->nsc = NULL;
	}
	if (slot->stream && g_api.stream_free) {
		g_api.stream_free(slot->stream, 1);
		slot->stream = NULL;
	}
	slot->rfx_w = 0;
	slot->rfx_h = 0;
}

static void stop_init_thread(struct shim_slot *slot)
{
	__atomic_store_n(&slot->closing, 1, __ATOMIC_RELEASE);
	if (slot->init_thread_started) {
		pthread_join(slot->init_thread, NULL);
		slot->init_thread_started = 0;
	}
}

static struct bridge_surface *get_surf(struct shim_slot *slot, uint16_t id,
				       int allocate)
{
	int free_idx = -1;

	for (int i = 0; i < MAX_SURFACES; i++) {
		if (slot->surfs[i].active && slot->surfs[i].id == id)
			return &slot->surfs[i];
		if (free_idx < 0 && !slot->surfs[i].active)
			free_idx = i;
	}
	if (!allocate || free_idx < 0)
		return NULL;
	memset(&slot->surfs[free_idx], 0, sizeof(slot->surfs[free_idx]));
	slot->surfs[free_idx].active = 1;
	slot->surfs[free_idx].id = id;
	return &slot->surfs[free_idx];
}

static void transmit_rects_locked(struct shim_slot *slot,
				  struct bridge_surface *surf,
				  const rect16_t *rects, uint32_t nb,
				  uint32_t frame_id)
{
	void **vtbl = (void **)slot->ctx;
	void *rctx = vtbl[CTX_SLOT_RDPCONTEXT];

	if (!rctx || !surf->fb || nb == 0)
		return;

	void *upd = *(void **)((char *)rctx + RDPCTX_OFF_UPDATE);
	void *settings = *(void **)((char *)rctx + RDPCTX_OFF_SETTINGS);

	if (!upd || !settings)
		return;

	pfn_surface_bits_t fn_sbits =
		*(pfn_surface_bits_t *)((char *)upd + RDPUPD_OFF_SURFACE_BITS);
	pfn_surface_frame_marker_t fn_marker =
		*(pfn_surface_frame_marker_t *)((char *)upd +
						RDPUPD_OFF_SURFACE_FRAME_MARKER);
	if (!fn_sbits)
		return;

	uint32_t desk_w = g_api.settings_get_u32(settings, KEY_DESKTOP_WIDTH);
	uint32_t desk_h = g_api.settings_get_u32(settings, KEY_DESKTOP_HEIGHT);
	int has_marker = g_api.settings_get_bool(settings,
						 KEY_SURFACE_FRAME_MARKER_ENABLED);
	int has_nsc = g_api.settings_get_bool(settings, KEY_NSCODEC);
	uint32_t nsc_id = g_api.settings_get_u32(settings, KEY_NSCODEC_ID);
	int has_rfx = g_api.settings_get_bool(settings, KEY_REMOTEFX_CODEC);
	uint32_t rfx_id = g_api.settings_get_u32(settings, KEY_REMOTEFX_CODEC_ID);

	g_api.update_lock(upd);

	if (has_marker && fn_marker) {
		surface_frame_marker_t fm = {
			.frameAction = SURFACECMD_FRAMEACTION_BEGIN,
			.frameId = frame_id,
		};
		fn_marker(rctx, &fm);
	}

	if (has_nsc && slot->nsc && slot->stream) {
		/*
		 * NSCodec tile streaming: 256x56 tiles (8x2-aligned for chroma
		 * subsampling; worst-case incompressible tile < 58 KB < 65535
		 * Fast-Path 16-bit PDU limit). Reads surf->fb top-down directly.
		 */
		for (uint32_t i = 0; i < nb; i++) {
			uint32_t x = rects[i].left & ~7u;
			uint32_t y = rects[i].top & ~1u;
			uint32_t r = (rects[i].right + 7u) & ~7u;
			uint32_t b = (rects[i].bottom + 1u) & ~1u;

			if (r > surf->width)
				r = surf->width;
			if (b > surf->height)
				b = surf->height;
			if (desk_w > 0 && surf->out_x + r > desk_w)
				r = (desk_w > surf->out_x) ? (desk_w - surf->out_x) : 0;
			if (desk_h > 0 && surf->out_y + b > desk_h)
				b = (desk_h > surf->out_y) ? (desk_h - surf->out_y) : 0;
			if (r <= x || b <= y)
				continue;

			for (uint32_t ty = y; ty < b; ty += 56u) {
				uint32_t tb = (ty + 56u < b) ? (ty + 56u) : b;

				for (uint32_t tx = x; tx < r; tx += 256u) {
					uint32_t tr = (tx + 256u < r) ? (tx + 256u) : r;
					uint32_t rw = tr - tx;
					uint32_t rh = tb - ty;
					const uint8_t *ptr = surf->fb +
						((size_t)ty * surf->width + tx) * 4u;

					slot->stream->pointer = slot->stream->buffer;
					slot->stream->length = 0;
					if (!g_api.nsc_compose(slot->nsc, slot->stream,
							       ptr, rw, rh,
							       surf->width * 4u))
						continue;

					size_t len = (size_t)(slot->stream->pointer -
							      slot->stream->buffer);
					surface_bits_command_t sbc;

					memset(&sbc, 0, sizeof(sbc));
					sbc.cmdType = CMDTYPE_SET_SURFACE_BITS;
					sbc.destLeft = surf->out_x + tx;
					sbc.destTop = surf->out_y + ty;
					sbc.destRight = surf->out_x + tr;
					sbc.destBottom = surf->out_y + tb;
					sbc.bmp.bpp = 32;
					sbc.bmp.codecID = (uint16_t)nsc_id;
					sbc.bmp.width = (uint16_t)rw;
					sbc.bmp.height = (uint16_t)rh;
					sbc.bmp.bitmapDataLength = (uint32_t)len;
					sbc.bmp.bitmapData = slot->stream->buffer;
					sbc.skipCompression = 0;
					fn_sbits(rctx, &sbc);
				}
			}
		}
	} else if (has_rfx && slot->rfx && slot->stream &&
		   g_api.rfx_encode_msgs && g_api.rfx_msg_get &&
		   g_api.rfx_write_msg && g_api.rfx_mlist_free &&
		   (desk_w == 0 || surf->out_x + surf->width <= desk_w) &&
		   (desk_h == 0 || surf->out_y + surf->height <= desk_h)) {
		if (slot->rfx_w != surf->width || slot->rfx_h != surf->height) {
			g_api.rfx_reset(slot->rfx, surf->width, surf->height);
			slot->rfx_w = surf->width;
			slot->rfx_h = surf->height;
		}
		rfx_rect_t *rrects = calloc(nb, sizeof(*rrects));

		if (rrects) {
			for (uint32_t i = 0; i < nb; i++) {
				rrects[i].x = rects[i].left;
				rrects[i].y = rects[i].top;
				rrects[i].width = rects[i].right - rects[i].left;
				rrects[i].height = rects[i].bottom - rects[i].top;
			}
			size_t nmsgs = 0;
			void *mlist = g_api.rfx_encode_msgs(
				slot->rfx, rrects, nb, surf->fb,
				surf->width, surf->height, surf->width * 4u,
				&nmsgs, 60000u);
			if (mlist) {
				for (size_t m = 0; m < nmsgs; m++) {
					const void *msg = g_api.rfx_msg_get(mlist, m);

					slot->stream->pointer = slot->stream->buffer;
					slot->stream->length = 0;
					if (g_api.rfx_write_msg(slot->rfx,
								slot->stream, msg)) {
						size_t len = (size_t)(slot->stream->pointer -
								      slot->stream->buffer);
						surface_bits_command_t sbc;

						memset(&sbc, 0, sizeof(sbc));
						sbc.cmdType = CMDTYPE_STREAM_SURFACE_BITS;
						sbc.destLeft = surf->out_x;
						sbc.destTop = surf->out_y;
						sbc.destRight = surf->out_x + surf->width;
						sbc.destBottom = surf->out_y + surf->height;
						sbc.bmp.bpp = 32;
						sbc.bmp.codecID = (uint16_t)rfx_id;
						sbc.bmp.width = (uint16_t)surf->width;
						sbc.bmp.height = (uint16_t)surf->height;
						sbc.bmp.bitmapDataLength = (uint32_t)len;
						sbc.bmp.bitmapData = slot->stream->buffer;
						sbc.skipCompression = 0;
						fn_sbits(rctx, &sbc);
					}
				}
				g_api.rfx_mlist_free(mlist);
			}
			free(rrects);
		}
	} else {
		/* Uncompressed bottom-up BGRX32 strip fallback (< 60 KB/PDU) */
		for (uint32_t i = 0; i < nb; i++) {
			uint32_t x = rects[i].left & ~3u;
			uint32_t y = rects[i].top & ~3u;
			uint32_t r = (rects[i].right + 3u) & ~3u;
			uint32_t b = (rects[i].bottom + 3u) & ~3u;

			if (r > surf->width)
				r = surf->width;
			if (b > surf->height)
				b = surf->height;
			if (desk_w > 0 && surf->out_x + r > desk_w)
				r = (desk_w > surf->out_x) ? (desk_w - surf->out_x) : 0;
			if (desk_h > 0 && surf->out_y + b > desk_h)
				b = (desk_h > surf->out_y) ? (desk_h - surf->out_y) : 0;
			if (r <= x || b <= y)
				continue;

			uint32_t rw = r - x;
			uint32_t step_h = 60000u / (rw * 4u);

			if (step_h == 0)
				step_h = 1;
			for (uint32_t ty = y; ty < b; ty += step_h) {
				uint32_t tb = (ty + step_h < b) ? (ty + step_h) : b;
				uint32_t rh = tb - ty;
				size_t bsz = (size_t)rw * rh * 4u;
				uint8_t *flipped = malloc(bsz);

				if (!flipped)
					continue;
				for (uint32_t row = 0; row < rh; row++) {
					const uint8_t *src = surf->fb +
						((size_t)(tb - 1u - row) * surf->width + x) * 4u;
					uint8_t *dst = flipped + (size_t)row * rw * 4u;

					memcpy(dst, src, (size_t)rw * 4u);
					for (uint32_t px = 0; px < rw; px++)
						dst[px * 4u + 3u] = 0xFFu;
				}

				surface_bits_command_t sbc;

				memset(&sbc, 0, sizeof(sbc));
				sbc.cmdType = CMDTYPE_SET_SURFACE_BITS;
				sbc.destLeft = surf->out_x + x;
				sbc.destTop = surf->out_y + ty;
				sbc.destRight = surf->out_x + r;
				sbc.destBottom = surf->out_y + tb;
				sbc.bmp.bpp = 32;
				sbc.bmp.codecID = 0;
				sbc.bmp.width = (uint16_t)rw;
				sbc.bmp.height = (uint16_t)rh;
				sbc.bmp.bitmapDataLength = (uint32_t)bsz;
				sbc.bmp.bitmapData = flipped;
				sbc.skipCompression = 0;
				fn_sbits(rctx, &sbc);
				free(flipped);
			}
		}
	}

	if (has_marker && fn_marker) {
		surface_frame_marker_t fm = {
			.frameAction = SURFACECMD_FRAMEACTION_END,
			.frameId = frame_id,
		};
		fn_marker(rctx, &fm);
	}

	g_api.update_unlock(upd);
}

static void send_frame_ack(struct shim_slot *slot, uint32_t frame_id)
{
	void **vtbl = (void **)slot->ctx;
	pfn_frame_ack_t fn_ack = (pfn_frame_ack_t)vtbl[CTX_SLOT_FRAME_ACKNOWLEDGE];

	if (!fn_ack || __atomic_load_n(&slot->closing, __ATOMIC_ACQUIRE))
		return;

	uint32_t total = __atomic_add_fetch(&slot->frames_decoded, 1,
					    __ATOMIC_RELAXED);
	rdpgfx_frame_acknowledge_pdu_t ack = {
		.queueDepth = 0,
		.frameId = frame_id,
		.totalFramesDecoded = total,
	};
	fn_ack(slot->ctx, &ack);
}

static uint32_t bridge_reset_graphics(void *ctx,
				      const rdpgfx_reset_graphics_pdu_t *pdu)
{
	struct shim_slot *slot = find_slot(ctx);

	(void)pdu;
	if (!slot)
		return 0;

	pthread_mutex_lock(&slot->lock);
	for (int i = 0; i < MAX_SURFACES; i++) {
		if (slot->surfs[i].active && slot->prog)
			g_api.prog_delete_surf(slot->prog, slot->surfs[i].id);
		free(slot->surfs[i].fb);
		memset(&slot->surfs[i], 0, sizeof(slot->surfs[i]));
	}
	slot->rfx_w = 0;
	slot->rfx_h = 0;
	pthread_mutex_unlock(&slot->lock);
	return 0;
}

static uint32_t bridge_create_surface(void *ctx,
				      const rdpgfx_create_surface_pdu_t *pdu)
{
	struct shim_slot *slot = find_slot(ctx);

	if (!slot || !pdu)
		return 0;

	pthread_mutex_lock(&slot->lock);
	if (!slot->prog)
		slot->prog = g_api.prog_new(0);
	if (!slot->nsc) {
		slot->nsc = g_api.nsc_new();
		if (slot->nsc)
			g_api.nsc_set_param(slot->nsc, NSC_COLOR_FORMAT,
					    PIXEL_FORMAT_BGRX32);
	}
	if (!slot->rfx && g_api.rfx_new && g_api.rfx_set_pf) {
		slot->rfx = g_api.rfx_new(1);
		if (slot->rfx)
			g_api.rfx_set_pf(slot->rfx, PIXEL_FORMAT_BGRX32);
	}
	if (!slot->stream)
		slot->stream = g_api.stream_new(NULL, 262144u);

	struct bridge_surface *surf = get_surf(slot, pdu->surfaceId, 1);

	if (surf) {
		free(surf->fb);
		surf->width = pdu->width;
		surf->height = pdu->height;
		surf->mapped = 0;
		surf->has_pixels = 0;
		surf->fb = calloc((size_t)pdu->width * pdu->height, 4u);
		if (slot->prog)
			g_api.prog_create_surf(slot->prog, pdu->surfaceId,
					       pdu->width, pdu->height);
	}
	pthread_mutex_unlock(&slot->lock);
	return 0;
}

static uint32_t bridge_delete_surface(void *ctx,
				      const rdpgfx_delete_surface_pdu_t *pdu)
{
	struct shim_slot *slot = find_slot(ctx);

	if (!slot || !pdu)
		return 0;

	pthread_mutex_lock(&slot->lock);
	struct bridge_surface *surf = get_surf(slot, pdu->surfaceId, 0);

	if (surf) {
		if (slot->prog)
			g_api.prog_delete_surf(slot->prog, pdu->surfaceId);
		free(surf->fb);
		memset(surf, 0, sizeof(*surf));
	}
	pthread_mutex_unlock(&slot->lock);
	return 0;
}

static uint32_t bridge_map_output(void *ctx,
				  const rdpgfx_map_surface_to_output_pdu_t *pdu)
{
	struct shim_slot *slot = find_slot(ctx);

	if (!slot || !pdu)
		return 0;

	pthread_mutex_lock(&slot->lock);
	struct bridge_surface *surf = get_surf(slot, pdu->surfaceId, 0);

	if (surf) {
		surf->mapped = 1;
		surf->out_x = pdu->outputOriginX;
		surf->out_y = pdu->outputOriginY;
		if (surf->has_pixels && surf->width > 0 && surf->height > 0) {
			rect16_t full = {
				.left = 0,
				.top = 0,
				.right = (uint16_t)surf->width,
				.bottom = (uint16_t)surf->height,
			};
			transmit_rects_locked(slot, surf, &full, 1,
					      slot->frames_decoded + 1u);
		}
	}
	pthread_mutex_unlock(&slot->lock);
	return 0;
}

static uint32_t bridge_map_scaled_output(
	void *ctx, const rdpgfx_map_surface_to_scaled_output_pdu_t *pdu)
{
	if (!pdu)
		return 0;
	rdpgfx_map_surface_to_output_pdu_t base = {
		.surfaceId = pdu->surfaceId,
		.reserved = pdu->reserved,
		.outputOriginX = pdu->outputOriginX,
		.outputOriginY = pdu->outputOriginY,
	};
	return bridge_map_output(ctx, &base);
}

static uint32_t bridge_solid_fill(void *ctx,
				  const rdpgfx_solid_fill_pdu_t *pdu)
{
	struct shim_slot *slot = find_slot(ctx);

	if (!slot || !pdu || !pdu->fillRects || pdu->fillRectCount == 0)
		return 0;

	pthread_mutex_lock(&slot->lock);
	struct bridge_surface *surf = get_surf(slot, pdu->surfaceId, 0);

	if (surf && surf->fb) {
		uint32_t px_val = ((uint32_t)pdu->fillPixel.B) |
				  ((uint32_t)pdu->fillPixel.G << 8) |
				  ((uint32_t)pdu->fillPixel.R << 16) |
				  0xFF000000u;

		for (uint16_t i = 0; i < pdu->fillRectCount; i++) {
			uint32_t l = pdu->fillRects[i].left;
			uint32_t t = pdu->fillRects[i].top;
			uint32_t r = pdu->fillRects[i].right;
			uint32_t b = pdu->fillRects[i].bottom;

			if (r > surf->width)
				r = surf->width;
			if (b > surf->height)
				b = surf->height;
			for (uint32_t y = t; y < b; y++) {
				uint32_t *row = (uint32_t *)(surf->fb +
					((size_t)y * surf->width + l) * 4u);
				for (uint32_t x = l; x < r; x++)
					row[x - l] = px_val;
			}
		}
		surf->has_pixels = 1;
		if (surf->mapped)
			transmit_rects_locked(slot, surf, pdu->fillRects,
					      pdu->fillRectCount,
					      slot->frames_decoded + 1u);
	}
	pthread_mutex_unlock(&slot->lock);
	return 0;
}

static uint32_t bridge_surface_to_surface(
	void *ctx, const rdpgfx_surface_to_surface_pdu_t *pdu)
{
	struct shim_slot *slot = find_slot(ctx);

	if (!slot || !pdu || !pdu->destPts || pdu->destPtsCount == 0)
		return 0;

	pthread_mutex_lock(&slot->lock);
	struct bridge_surface *src = get_surf(slot, pdu->surfaceIdSrc, 0);
	struct bridge_surface *dst = get_surf(slot, pdu->surfaceIdDest, 0);

	if (src && dst && src->fb && dst->fb) {
		uint32_t sl = pdu->rectSrc.left;
		uint32_t st = pdu->rectSrc.top;
		uint32_t sr = pdu->rectSrc.right;
		uint32_t sb = pdu->rectSrc.bottom;

		if (sr > src->width)
			sr = src->width;
		if (sb > src->height)
			sb = src->height;
		if (sr > sl && sb > st) {
			uint32_t cw = sr - sl;
			uint32_t ch = sb - st;
			rect16_t *dirty = calloc(pdu->destPtsCount, sizeof(*dirty));
			uint32_t dirty_n = 0;

			for (uint16_t k = 0; k < pdu->destPtsCount; k++) {
				uint32_t dx = pdu->destPts[k].x;
				uint32_t dy = pdu->destPts[k].y;

				if (dx >= dst->width || dy >= dst->height)
					continue;
				uint32_t w = (dx + cw <= dst->width) ?
					     cw : (dst->width - dx);
				uint32_t h = (dy + ch <= dst->height) ?
					     ch : (dst->height - dy);
				int same = (src == dst);
				uint8_t *tmp = NULL;

				if (same) {
					tmp = malloc((size_t)w * h * 4u);
					if (!tmp)
						continue;
					for (uint32_t r = 0; r < h; r++)
						memcpy(tmp + (size_t)r * w * 4u,
						       src->fb + ((size_t)(st + r) * src->width + sl) * 4u,
						       (size_t)w * 4u);
					for (uint32_t r = 0; r < h; r++)
						memcpy(dst->fb + ((size_t)(dy + r) * dst->width + dx) * 4u,
						       tmp + (size_t)r * w * 4u,
						       (size_t)w * 4u);
					free(tmp);
				} else {
					for (uint32_t r = 0; r < h; r++)
						memcpy(dst->fb + ((size_t)(dy + r) * dst->width + dx) * 4u,
						       src->fb + ((size_t)(st + r) * src->width + sl) * 4u,
						       (size_t)w * 4u);
				}
				if (dirty) {
					dirty[dirty_n].left = (uint16_t)dx;
					dirty[dirty_n].top = (uint16_t)dy;
					dirty[dirty_n].right = (uint16_t)(dx + w);
					dirty[dirty_n].bottom = (uint16_t)(dy + h);
					dirty_n++;
				}
			}
			dst->has_pixels = 1;
			if (dst->mapped && dirty && dirty_n > 0)
				transmit_rects_locked(slot, dst, dirty, dirty_n,
						      slot->frames_decoded + 1u);
			free(dirty);
		}
	}
	pthread_mutex_unlock(&slot->lock);
	return 0;
}

static void handle_surface_cmd(struct shim_slot *slot,
			       const rdpgfx_surface_command_t *cmd,
			       uint32_t frame_id, int send_ack)
{
	if (!cmd || !cmd->data || cmd->length == 0)
		goto out_ack;

	pthread_mutex_lock(&slot->lock);
	struct bridge_surface *surf = get_surf(slot, (uint16_t)cmd->surfaceId, 0);

	if (surf && surf->fb) {
		if ((cmd->codecId == RDPGFX_CODECID_CAPROGRESSIVE ||
		     cmd->codecId == RDPGFX_CODECID_CAPROGRESSIVE_V2) &&
		    slot->prog) {
			region16_t invalid;

			g_api.reg16_init(&invalid);
			int32_t rc = g_api.prog_decompress(
				slot->prog, cmd->data, cmd->length,
				surf->fb, PIXEL_FORMAT_BGRX32, surf->width * 4u,
				cmd->left, cmd->top, &invalid,
				(uint16_t)cmd->surfaceId, frame_id);
			uint32_t nb = 0;
			const rect16_t *rects = g_api.reg16_rects(&invalid, &nb);

			if (rc >= 0 && nb > 0) {
				surf->has_pixels = 1;
				if (surf->mapped)
					transmit_rects_locked(slot, surf, rects,
							      nb, frame_id);
			}
			g_api.reg16_uninit(&invalid);
		} else if (cmd->codecId == RDPGFX_CODECID_UNCOMPRESSED) {
			uint32_t l = cmd->left;
			uint32_t t = cmd->top;
			uint32_t w = cmd->width ? cmd->width : (cmd->right - cmd->left);
			uint32_t h = cmd->height ? cmd->height : (cmd->bottom - cmd->top);

			if (l < surf->width && t < surf->height) {
				if (l + w > surf->width)
					w = surf->width - l;
				if (t + h > surf->height)
					h = surf->height - t;
				size_t src_stride = (size_t)(cmd->width ? cmd->width : w) * 4u;

				for (uint32_t r = 0; r < h; r++) {
					if ((size_t)(r + 1u) * src_stride > cmd->length)
						break;
					memcpy(surf->fb + ((size_t)(t + r) * surf->width + l) * 4u,
					       cmd->data + (size_t)r * src_stride,
					       (size_t)w * 4u);
				}
				surf->has_pixels = 1;
				if (surf->mapped && w > 0 && h > 0) {
					rect16_t dirty = {
						.left = (uint16_t)l,
						.top = (uint16_t)t,
						.right = (uint16_t)(l + w),
						.bottom = (uint16_t)(t + h),
					};
					transmit_rects_locked(slot, surf, &dirty,
							      1, frame_id);
				}
			}
		}
	}
	pthread_mutex_unlock(&slot->lock);

out_ack:
	if (send_ack)
		send_frame_ack(slot, frame_id);
}

static uint32_t bridge_surface_command(void *ctx,
				       const rdpgfx_surface_command_t *cmd)
{
	struct shim_slot *slot = find_slot(ctx);

	if (!slot)
		return 0;
	handle_surface_cmd(slot, cmd, slot->frames_decoded + 1u, 0);
	return 0;
}

static uint32_t bridge_surface_frame_command(
	void *ctx, const rdpgfx_surface_command_t *cmd,
	const rdpgfx_start_frame_pdu_t *sf, const rdpgfx_end_frame_pdu_t *ef)
{
	struct shim_slot *slot = find_slot(ctx);
	uint32_t fid;

	if (!slot)
		return 0;
	fid = sf ? sf->frameId : (ef ? ef->frameId : (slot->frames_decoded + 1u));
	handle_surface_cmd(slot, cmd, fid, ef != NULL);
	return 0;
}

static uint32_t bridge_start_frame(void *ctx,
				   const rdpgfx_start_frame_pdu_t *sf)
{
	(void)ctx;
	(void)sf;
	return 0;
}

static uint32_t bridge_end_frame(void *ctx, const rdpgfx_end_frame_pdu_t *ef)
{
	struct shim_slot *slot = find_slot(ctx);

	if (slot && ef)
		send_frame_ack(slot, ef->frameId);
	return 0;
}

static uint32_t bridge_delete_enc_ctx(void *ctx, const void *pdu)
{
	(void)ctx;
	(void)pdu;
	return 0;
}

static uint32_t bridge_caps_confirm(void *ctx,
				    const rdpgfx_caps_confirm_pdu_t *pdu)
{
	(void)ctx;
	(void)pdu;
	return 0;
}

static void *bridge_init_worker(void *arg)
{
	struct shim_slot *slot = (struct shim_slot *)arg;

	usleep(25000);
	if (__atomic_load_n(&slot->closing, __ATOMIC_ACQUIRE))
		return NULL;

	pfn_dvc_cb_t dvc_cb = NULL;
	void *dvc_ud = NULL;

	lookup_vcm_cb(slot->vcm, &dvc_cb, &dvc_ud);
	if (dvc_cb && !__atomic_load_n(&slot->closing, __ATOMIC_ACQUIRE))
		dvc_cb(dvc_ud, slot->fake_cid, 0);

	if (__atomic_load_n(&slot->closing, __ATOMIC_ACQUIRE))
		return NULL;

	void **vtbl = (void **)slot->ctx;
	pfn_caps_advertise_t fn_adv =
		(pfn_caps_advertise_t)vtbl[CTX_SLOT_CAPS_ADVERTISE];
	if (fn_adv) {
		rdpgfx_capset_t cs = {
			.version = RDPGFX_CAPVERSION_106,
			.length = 4,
			.flags = RDPGFX_CAPS_FLAG_AVC_DISABLED,
		};
		rdpgfx_caps_advertise_pdu_t adv = {
			.capsSetCount = 1,
			.capsSets = &cs,
		};
		fn_adv(slot->ctx, &adv);
	}
	return NULL;
}

/*
 * Fallback sanitizer when native RDPGFX is active on a board without a VA-API
 * H.264 hardware encoder (e.g. FV01 QCS6490).
 */
static void sanitize_capset(rdpgfx_capset_t *cs)
{
	if (cs->version == RDPGFX_CAPVERSION_81)
		cs->flags &= ~RDPGFX_CAPS_FLAG_AVC420_ENABLED;
	else if (cs->version >= RDPGFX_CAPVERSION_10)
		cs->flags |= RDPGFX_CAPS_FLAG_AVC_DISABLED;
}

static uint32_t wrapped_caps_advertise(void *ctx,
				       const rdpgfx_caps_advertise_pdu_t *pdu)
{
	struct shim_slot *slot = find_slot(ctx);
	pfn_caps_advertise_t orig = slot ? slot->orig_adv : NULL;

	if (!orig)
		return 0;
	if (!pdu || !pdu->capsSets || pdu->capsSetCount == 0 ||
	    should_preserve_avc())
		return orig(ctx, pdu);

	uint16_t count = pdu->capsSetCount;
	rdpgfx_capset_t *copy = calloc(count, sizeof(*copy));

	if (!copy)
		return orig(ctx, pdu);

	uint16_t out_n = 0;

	for (uint16_t i = 0; i < count; i++) {
		rdpgfx_capset_t cs = pdu->capsSets[i];

		if (cs.version == RDPGFX_CAPVERSION_101 && count > 1)
			continue;
		sanitize_capset(&cs);
		copy[out_n++] = cs;
	}
	if (out_n == 0) {
		copy[0] = pdu->capsSets[0];
		sanitize_capset(&copy[0]);
		out_n = 1;
	}

	rdpgfx_caps_advertise_pdu_t mod = {
		.capsSetCount = out_n,
		.capsSets = copy,
	};
	uint32_t rc = orig(ctx, &mod);

	free(copy);
	return rc;
}

static uint32_t wrapped_caps_confirm(void *ctx,
				     const rdpgfx_caps_confirm_pdu_t *pdu)
{
	struct shim_slot *slot = find_slot(ctx);
	pfn_caps_confirm_t orig = slot ? slot->orig_cfm : NULL;

	if (!orig)
		return 0;
	if (!pdu || !pdu->capsSet || should_preserve_avc())
		return orig(ctx, pdu);

	rdpgfx_capset_t cs = *(pdu->capsSet);

	sanitize_capset(&cs);
	rdpgfx_caps_confirm_pdu_t mod = {
		.capsSet = &cs,
	};
	return orig(ctx, &mod);
}

static int wrapped_close(void *ctx)
{
	struct shim_slot *slot = find_slot(ctx);

	if (!slot)
		return 1;
	if (slot->bridge_active) {
		stop_init_thread(slot);
		pthread_mutex_lock(&slot->lock);
		cleanup_bridge_resources_locked(slot);
		pthread_mutex_unlock(&slot->lock);
		return 1;
	}
	return slot->orig_close ? slot->orig_close(ctx) : 1;
}

static int wrapped_open(void *ctx)
{
	struct shim_slot *slot = find_slot(ctx);
	void **vtbl = (void **)ctx;

	if (!slot || !slot->orig_open)
		return 0;

	pthread_once(&g_api_once, init_runtime_api);

	int can_bridge = 0;

	if (!allow_avc_override() && !force_rdpgfx_mode() && g_api.ready) {
		void *rctx = vtbl[CTX_SLOT_RDPCONTEXT];

		if (rctx) {
			void *settings = *(void **)((char *)rctx + RDPCTX_OFF_SETTINGS);

			if (settings &&
			    g_api.settings_get_bool(settings,
						    KEY_SURFACE_COMMANDS_ENABLED) &&
			    (force_bridge_mode() || !g_api.has_vaapi_h264)) {
				can_bridge = 1;
			}
		}
	}

	if (can_bridge) {
		slot->bridge_active = 1;
		__atomic_store_n(&slot->closing, 0, __ATOMIC_RELEASE);

		vtbl[CTX_SLOT_RESET_GRAPHICS] = (void *)bridge_reset_graphics;
		vtbl[CTX_SLOT_START_FRAME] = (void *)bridge_start_frame;
		vtbl[CTX_SLOT_END_FRAME] = (void *)bridge_end_frame;
		vtbl[CTX_SLOT_SURFACE_COMMAND] = (void *)bridge_surface_command;
		vtbl[CTX_SLOT_SURFACE_FRAME_COMMAND] =
			(void *)bridge_surface_frame_command;
		vtbl[CTX_SLOT_DELETE_ENCODING_CONTEXT] =
			(void *)bridge_delete_enc_ctx;
		vtbl[CTX_SLOT_CREATE_SURFACE] = (void *)bridge_create_surface;
		vtbl[CTX_SLOT_DELETE_SURFACE] = (void *)bridge_delete_surface;
		vtbl[CTX_SLOT_SOLID_FILL] = (void *)bridge_solid_fill;
		vtbl[CTX_SLOT_SURFACE_TO_SURFACE] =
			(void *)bridge_surface_to_surface;
		vtbl[CTX_SLOT_MAP_SURFACE_TO_OUTPUT] =
			(void *)bridge_map_output;
		vtbl[CTX_SLOT_MAP_SURFACE_SCALED_OUTPUT] =
			(void *)bridge_map_scaled_output;
		vtbl[CTX_SLOT_CAPS_CONFIRM] = (void *)bridge_caps_confirm;

		pfn_channel_id_assigned_t fn_cid =
			(pfn_channel_id_assigned_t)vtbl[CTX_SLOT_CHANNEL_ID_ASSIGNED];
		if (fn_cid)
			fn_cid(ctx, slot->fake_cid);

		if (pthread_create(&slot->init_thread, NULL,
				   bridge_init_worker, slot) == 0) {
			slot->init_thread_started = 1;
			return 1;
		}
		slot->bridge_active = 0;
	}

	if (vtbl[CTX_SLOT_CAPS_ADVERTISE] &&
	    vtbl[CTX_SLOT_CAPS_ADVERTISE] != (void *)wrapped_caps_advertise) {
		slot->orig_adv =
			(pfn_caps_advertise_t)vtbl[CTX_SLOT_CAPS_ADVERTISE];
		vtbl[CTX_SLOT_CAPS_ADVERTISE] = (void *)wrapped_caps_advertise;
	}
	if (vtbl[CTX_SLOT_CAPS_CONFIRM] &&
	    vtbl[CTX_SLOT_CAPS_CONFIRM] != (void *)wrapped_caps_confirm) {
		slot->orig_cfm =
			(pfn_caps_confirm_t)vtbl[CTX_SLOT_CAPS_CONFIRM];
		vtbl[CTX_SLOT_CAPS_CONFIRM] = (void *)wrapped_caps_confirm;
	}
	return slot->orig_open(ctx);
}

void *rdpgfx_server_context_new(void *vcm)
{
	static void *(*real_new)(void *) = NULL;
	void *ctx;
	struct shim_slot *slot;

	if (!real_new)
		real_new = dlsym(RTLD_NEXT, "rdpgfx_server_context_new");
	if (!real_new)
		return NULL;

	ctx = real_new(vcm);
	if (!ctx)
		return NULL;

	slot = alloc_slot(ctx, vcm);
	if (slot) {
		void **vtbl = (void **)ctx;

		slot->orig_open = (pfn_rdpgfx_open_t)vtbl[CTX_SLOT_OPEN];
		slot->orig_close = (pfn_rdpgfx_close_t)vtbl[CTX_SLOT_CLOSE];
		vtbl[CTX_SLOT_OPEN] = (void *)wrapped_open;
		vtbl[CTX_SLOT_CLOSE] = (void *)wrapped_close;
	}
	return ctx;
}

void rdpgfx_server_context_free(void *ctx)
{
	static void (*real_free)(void *) = NULL;

	if (!real_free)
		real_free = dlsym(RTLD_NEXT, "rdpgfx_server_context_free");
	if (ctx) {
		struct shim_slot *slot = find_slot(ctx);

		if (slot) {
			stop_init_thread(slot);
			clear_vcm_cb(slot->vcm);
			pthread_mutex_lock(&slot->lock);
			cleanup_bridge_resources_locked(slot);
			pthread_mutex_unlock(&slot->lock);
			pthread_mutex_destroy(&slot->lock);
			pthread_mutex_lock(&g_slots_lock);
			slot->ctx = NULL;
			slot->vcm = NULL;
			__atomic_store_n(&slot->in_use, 0, __ATOMIC_RELEASE);
			pthread_mutex_unlock(&g_slots_lock);
		}
	}
	if (real_free)
		real_free(ctx);
}
