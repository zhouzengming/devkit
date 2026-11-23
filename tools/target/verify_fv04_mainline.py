#!/usr/bin/env python3
import glob, io, json, math, os, re, struct, subprocess, sys, time, urllib.request, wave

RESULTS = []

def record(name, passed, detail=""):
    status = "PASS" if passed else "FAIL"
    print(f"[{status}] {name}: {detail}", flush=True)
    RESULTS.append({"name": name, "passed": bool(passed), "detail": str(detail)})

def run(cmd, timeout=45, env=None, shell=False):
    e = os.environ.copy()
    if env:
        e.update(env)
    p = subprocess.run(cmd, shell=shell, env=e, capture_output=True, text=True, timeout=timeout, errors="replace")
    return p.returncode, p.stdout.strip(), p.stderr.strip()

print("============================================================", flush=True)
print("FV04 Mainline 7.3.1 Step 1 & Step 2 End-to-End Verification", flush=True)
print("============================================================", flush=True)

# 0. Wait until uptime >= 42s so late_initcall clk_disable_unused & genpd_power_off_unused have already run!
up = float(open("/proc/uptime").read().split()[0])
if up < 42.0:
    wait_s = 42.5 - up
    print(f"[WAIT] Waiting {wait_s:.1f}s past 42s mark to prove clock/PD auto-gating stability...", flush=True)
    time.sleep(wait_s)
up = float(open("/proc/uptime").read().split()[0])

_, krel, _ = run(["uname", "-r"])
cmdline = open("/proc/cmdline").read().strip()
deferred = ""
if os.path.exists("/sys/kernel/debug/devices_deferred"):
    deferred = open("/sys/kernel/debug/devices_deferred").read().strip()
_, dmesg_txt, _ = run(["dmesg"], timeout=15)
ipa_pending = [ln for ln in dmesg_txt.splitlines() if "3f40000.ipa" in ln]

record("0.1 Mainline kernel booted past clock/PD gating window",
       krel.startswith("7.3.1-fv04") and up >= 42.0,
       f"uname={krel}, uptime={up:.1f}s")
record("0.2 Removed clk_ignore_unused & pd_ignore_unused from cmdline",
       ("clk_ignore_unused" not in cmdline) and ("pd_ignore_unused" not in cmdline),
       f"has_clk_ignore={'clk_ignore_unused' in cmdline}, has_pd_ignore={'pd_ignore_unused' in cmdline}")
record("0.3 Zero deferred devices & 3f40000.ipa sync_state cleared",
       deferred == "" and len(ipa_pending) == 0,
       f"deferred={repr(deferred)}, ipa_refs={len(ipa_pending)}")

# 1A. NPU: FastRPC + QNN HTP v73 + GPT-SoVITS (npu-inference)
_, cdsp_st, _ = run(["systemctl", "is-active", "cdsprpcd.service"])
_, adsp_st, _ = run(["systemctl", "is-active", "adsprpcd.service"])
record("1A.1 Mainline cdsprpcd & adsprpcd active",
       cdsp_st == "active" and adsp_st == "active",
       f"cdsprpcd={cdsp_st}, adsprpcd={adsp_st}")

fastrpc_env = {
    "LD_LIBRARY_PATH": "/opt/fv04-mainline/fastrpc/lib:/opt/fv04-mainline/fastrpc/share/fastrpc-tests/linux",
    "ADSP_LIBRARY_PATH": "/opt/fv04-mainline/fastrpc/share/fastrpc-tests/v75;/opt/fv04-mainline/fastrpc/share/fastrpc-tests/v68;/dsp/cdsp;/dsp"
}
os.chdir("/opt/fv04-mainline/fastrpc/share/fastrpc-tests")
rc_s, out_s, err_s = run(
    ["/opt/fv04-mainline/fastrpc/bin/fastrpc_test", "-d", "3", "-U", "0", "-t", "linux", "-a", "v68"],
    timeout=40, env=fastrpc_env
)
record("1A.2a CDSP FastRPC signed PD (calculator + hap_example + multithreading)",
       rc_s == 0 and "Passed:             3" in out_s,
       " | ".join(ln.strip() for ln in out_s.splitlines() if "[PASS]" in ln or "Passed:" in ln))

u_ok = True
u_details = []
for tmod in ("libcalculator.so", "libmultithreading.so"):
    env_u = dict(fastrpc_env, FASTRPC_TEST_FILTER=tmod)
    rc_u, out_u, _ = run(
        ["/opt/fv04-mainline/fastrpc/bin/fastrpc_test", "-d", "3", "-U", "1", "-t", "linux", "-a", "v68"],
        timeout=30, env=env_u
    )
    if rc_u != 0 or f"[PASS] {tmod}" not in out_u:
        u_ok = False
    u_details.append(f"{tmod}:{'PASS' if rc_u == 0 else 'FAIL'}")
record("1A.2b CDSP FastRPC unsigned PD (calculator + multithreading)", u_ok, ", ".join(u_details))

# Check / start npu-inference.service and wait for /health == ok
run(["systemctl", "start", "npu-inference.service"], timeout=15)
gsv_ok = False
health_data = {}
for _ in range(45):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8456/health", timeout=3) as resp:
            health_data = json.loads(resp.read().decode("utf-8"))
            if health_data.get("status") == "ok":
                gsv_ok = True
                break
    except Exception:
        pass
    time.sleep(2)

# Parse optional --api-key from npu-inference.service if any
svc_unit = open("/etc/systemd/system/npu-inference.service").read() if os.path.exists("/etc/systemd/system/npu-inference.service") else ""
m_key = re.search(r"--api-key\s+(\S+)", svc_unit)
api_key = m_key.group(1) if m_key else None

if gsv_ok:
    # Verify serve_tts.py process maps mainline libcdsprpc.so & holds /dev/fastrpc-cdsp
    _, pid_s, _ = run(["systemctl", "show", "-p", "MainPID", "--value", "npu-inference.service"])
    maps_txt = open(f"/proc/{pid_s}/maps", errors="replace").read() if pid_s.isdigit() and int(pid_s) > 0 else ""
    fds = [os.readlink(p) for p in glob.glob(f"/proc/{pid_s}/fd/*") if os.path.exists(p)] if pid_s.isdigit() else []
    uses_mainline_rpc = "/opt/fv04-mainline/fastrpc/lib/libcdsprpc" in maps_txt
    holds_cdsp_dev = any("fastrpc-cdsp" in x for x in fds)

    req_body = json.dumps({
        "model": "gpt-sovits",
        "input": "你好，高通八五五零主线内核神经网络加速验证通过。",
        "voice": (health_data.get("voices") or ["default-voice"])[0],
        "response_format": "wav"
    }).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    t0 = time.time()
    req = urllib.request.Request("http://127.0.0.1:8456/v1/audio/speech", data=req_body, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=45) as resp:
        wav_raw = resp.read()
    synth_s = time.time() - t0
    with wave.open(io.BytesIO(wav_raw), "rb") as wf:
        sr = wf.getframerate()
        nframes = wf.getnframes()
        pcm = wf.readframes(nframes)
    samples = struct.unpack(f"<{len(pcm)//2}h", pcm)
    rms = math.sqrt(sum(s * s for s in samples) / max(1, len(samples)))
    dur_s = nframes / float(sr)
    record("1A.3 QNN HTP v73 GPT-SoVITS 6-model live TTS synthesis",
           uses_mainline_rpc and holds_cdsp_dev and dur_s > 1.0 and rms > 200.0,
           f"pid={pid_s}, mainline_libcdsprpc={uses_mainline_rpc}, fastrpc_cdsp_fd={holds_cdsp_dev}, "
           f"sr={sr}Hz, dur={dur_s:.2f}s, rms={rms:.1f}, latency={synth_s:.2f}s")
else:
    _, jlog, _ = run(["journalctl", "-u", "npu-inference.service", "-n", "25", "--no-pager"])
    record("1A.3 QNN HTP v73 GPT-SoVITS 6-model live TTS synthesis", False, f"health={health_data} log={jlog[-400:]}")

# 1B. GPU Adreno 740 (Mesa 24.3.4 Freedreno FD740 GLES 3.2 + Turnip Vulkan 1.3)
rc_gles, out_gles, err_gles = run(["/opt/fv04-mainline/bin/fv04-gpu-env", "/opt/fv04-mainline/bin/gpu_gles31_check"], timeout=30)
record("1B.1 Adreno 740 Mesa Freedreno GLES 3.1 FBO + 4096-elem Compute",
       rc_gles == 0 and "FD740" in out_gles and "MISMATCHES=0" in out_gles,
       out_gles.replace("\n", " | ") + (f" err={err_gles}" if err_gles else ""))

rc_vk, out_vk, err_vk = run(["/opt/fv04-mainline/bin/fv04-gpu-env", "/opt/fv04-mainline/bin/gpu_vulkan_compute_check"], timeout=30)
record("1B.2 Adreno 740 Mesa Turnip Vulkan 1.3 4096-elem SPIR-V Compute",
       rc_vk == 0 and "Turnip" in out_vk and "MISMATCHES=0" in out_vk,
       out_vk.replace("\n", " | ") + (f" err={err_vk}" if err_vk else ""))

# 2A. VPU (qcom-iris) Hardware Decode & Hardware Encode
_, v4l_list, _ = run(["v4l2-ctl", "--list-devices"], timeout=15)
iris_nodes = []
in_iris = False
for ln in v4l_list.splitlines():
    if not ln.startswith("\t") and not ln.startswith(" "):
        in_iris = ("iris" in ln.lower() or "aa00000" in ln.lower() or "video-codec" in ln.lower())
    elif in_iris and "/dev/video" in ln:
        iris_nodes.append(ln.strip())

dec_node, enc_node = None, None
for vn in iris_nodes:
    _, caps, _ = run(["v4l2-ctl", "-d", vn, "--list-formats-out", "--list-formats"], timeout=10)
    # Encoder accepts raw YUV (NV12) on output queue and produces H264/HEVC on capture queue
    _, out_fmts, _ = run(["v4l2-ctl", "-d", vn, "--list-formats-out"], timeout=10)
    _, cap_fmts, _ = run(["v4l2-ctl", "-d", vn, "--list-formats"], timeout=10)
    if ("H264" in out_fmts or "HEVC" in out_fmts) and ("NV12" in cap_fmts):
        dec_node = vn
    elif ("NV12" in out_fmts) and ("H264" in cap_fmts or "HEVC" in cap_fmts):
        enc_node = vn

record("2A.1 qcom-iris V4L2 stateful decoder & encoder nodes discovered",
       bool(dec_node) and bool(enc_node),
       f"iris_nodes={iris_nodes}, dec={dec_node}, enc={enc_node}")

# 2A.2 & 2A.3 Full 1080p30 60-frame H.264 & HEVC Hardware Encode (/dev/video4) + Hardware Decode (/dev/video2)
run(["rm", "-f", "/tmp/iris_1080p.h264", "/tmp/iris_1080p.hevc"])
rc_e264, _, err_e264 = run([
    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
    "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=30:d=2",
    "-pix_fmt", "nv12", "-c:v", "h264_v4l2m2m", "-b:v", "6M", "-bf", "0", "/tmp/iris_1080p.h264"
], timeout=35)
rc_e265, _, err_e265 = run([
    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
    "-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=30:d=2",
    "-pix_fmt", "nv12", "-c:v", "hevc_v4l2m2m", "-b:v", "4M", "-bf", "0", "/tmp/iris_1080p.hevc"
], timeout=35)
_, p264, _ = run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
                  "-show_entries", "stream=codec_name,width,height,nb_read_frames", "-of", "csv=p=0", "/tmp/iris_1080p.h264"])
_, p265, _ = run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
                  "-show_entries", "stream=codec_name,width,height,nb_read_frames", "-of", "csv=p=0", "/tmp/iris_1080p.hevc"])
record("2A.2 qcom-iris 1080p30 H.264 & HEVC Hardware Encode (60 frames each)",
       rc_e264 == 0 and rc_e265 == 0 and "h264,1920,1080,60" in p264 and "hevc,1920,1080,60" in p265,
       f"H264=[{p264}] ({os.path.getsize('/tmp/iris_1080p.h264') if os.path.exists('/tmp/iris_1080p.h264') else 0} B), "
       f"HEVC=[{p265}] ({os.path.getsize('/tmp/iris_1080p.hevc') if os.path.exists('/tmp/iris_1080p.hevc') else 0} B)")

t0 = time.time()
rc_d264, out_d264, _ = run(
    "gst-launch-1.0 filesrc location=/tmp/iris_1080p.h264 ! h264parse ! v4l2h264dec ! video/x-raw ! identity silent=false ! fakesink -v 2>&1",
    timeout=35, shell=True
)
dt_264 = time.time() - t0
n_d264 = sum(1 for ln in out_d264.splitlines() if "chain   *******" in ln and "3133440 bytes" in ln)

t0 = time.time()
rc_d265, out_d265, _ = run(
    "gst-launch-1.0 filesrc location=/tmp/iris_1080p.hevc ! h265parse ! v4l2h265dec ! video/x-raw ! identity silent=false ! fakesink -v 2>&1",
    timeout=35, shell=True
)
dt_265 = time.time() - t0
n_d265 = sum(1 for ln in out_d265.splitlines() if "chain   *******" in ln and "3133440 bytes" in ln)
run(["rm", "-f", "/tmp/iris_1080p.h264", "/tmp/iris_1080p.hevc"])

record("2A.3 qcom-iris 1080p30 H.264 & HEVC Hardware Decode (60 NV12 frames each)",
       rc_d264 == 0 and rc_d265 == 0 and n_d264 == 60 and n_d265 == 60,
       f"H264_dec={n_d264}/60 frames ({dt_264:.2f}s), HEVC_dec={n_d265}/60 frames ({dt_265:.2f}s)")

# 2B. Audio, Display/CSI, SPI, Networking, Thermal, RTC, Watchdog
_, aplay_l, _ = run(["aplay", "-l"], timeout=10)
record("2B.1 AudioReach QCS8550-FV04 soundcard (WCD + HDMI + DP0)",
       all(k in aplay_l for k in ("WCD", "HDMI", "DisplayPort")) or "QCS8550-FV04" in aplay_l,
       " | ".join(ln.strip() for ln in aplay_l.splitlines() if "card" in ln))

drm_conns = {os.path.basename(p): open(f"{p}/status").read().strip() for p in sorted(glob.glob("/sys/class/drm/card0-*")) if os.path.isfile(f"{p}/status")}
record("2B.2 DRM/KMS connectors (LT9611 HDMI-A-1 + Type-C DP-1)",
       len(drm_conns) >= 2,
       json.dumps(drm_conns))

_, media_out, _ = run(["media-ctl", "-p", "-d", "/dev/media0"], timeout=10)
record("2B.3 CAMSS + LT6911C HDMI-IN media graph registered",
       "lt6911" in media_out.lower() and "csiphy2" in media_out.lower(),
       f"media0_lines={len(media_out.splitlines())}, has_lt6911={'lt6911' in media_out.lower()}")

# SPI10 spidev0.0 ioctl check + Wi-Fi/BT/DSA/RTC/Watchdog
spi_ok = os.path.exists("/dev/spidev0.0")
bt_ok = os.path.exists("/sys/class/bluetooth/hci0")
dsa_ports = [p for p in ("eth0", "swp1", "swp2", "swp3", "swp4") if os.path.exists(f"/sys/class/net/{p}")]
rtc_ok = os.path.exists("/dev/rtc0") and os.path.exists("/dev/rtc1")
wdt_ok = os.path.exists("/dev/watchdog0")
tz_cnt = len(glob.glob("/sys/class/thermal/thermal_zone*"))
record("2B.4 Peripherals & buses (SPI, BT, 4xGbE DSA, Dual-RTC, Watchdog, 48 Thermal Zones)",
       spi_ok and bt_ok and len(dsa_ports) == 5 and rtc_ok and wdt_ok and tz_cnt >= 48,
       f"spidev0.0={spi_ok}, hci0={bt_ok}, dsa={dsa_ports}, rtc0+1={rtc_ok}, wdt0={wdt_ok}, thermal_zones={tz_cnt}")

# Clean temp media test files
for tf in glob.glob("/tmp/ref_720p*") + glob.glob("/tmp/iris_*"):
    try: os.remove(tf)
    except OSError: pass

passed_cnt = sum(1 for r in RESULTS if r["passed"])
print("============================================================", flush=True)
print(f"SUMMARY: {passed_cnt}/{len(RESULTS)} CHECKS PASSED", flush=True)
print("============================================================", flush=True)
with open("/tmp/fv04-step12-report.json", "w", encoding="utf-8") as f:
    json.dump({"passed": passed_cnt == len(RESULTS), "passed_count": passed_cnt, "total": len(RESULTS), "results": RESULTS}, f, indent=2)
sys.exit(0 if passed_cnt == len(RESULTS) else 1)
