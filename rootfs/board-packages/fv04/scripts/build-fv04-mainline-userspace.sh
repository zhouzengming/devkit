#!/bin/bash
set -euo pipefail
WORK="/var/tmp/devkit-work/fv04-userspace-build"
PREFIX="/opt/fv04-mainline"
cd "$WORK"

echo "=== [STAGE 0] Ensure GL/Vulkan/DRM dev headers ==="
export DEBIAN_FRONTEND=noninteractive
[ -f /usr/include/vulkan/vulkan.h ] || apt-get install -y -qq libvulkan-dev >/dev/null

rm -rf "$WORK/src"
mkdir -p "$WORK/src" "$PREFIX/bin"
tar -xzf "$WORK/fv04-userspace-src.tar.gz" -C "$WORK/src"

echo "=== [STAGE 1] Build & install fastrpc-public -> $PREFIX/fastrpc ==="
cd "$WORK/src/fastrpc-public"
find . -type f -exec sed -i "s/\r$//" {} +
mkdir -p m4
if ! grep -q "FASTRPC_TEST_FILTER" test/fastrpc_test.c; then
  patch -p1 < "$WORK/src/fastrpc-public-local.patch"
fi
python3 "$WORK/src/patch_fastrpc_listener_shutdown.py" "$WORK/src/fastrpc-public"
chmod +x autogen.sh
./autogen.sh
./configure \
  --prefix="$PREFIX/fastrpc" \
  --with-config-base-dir="$PREFIX/fastrpc/share/qcom" \
  --with-systemdsystemunitdir="$PREFIX/fastrpc/lib/systemd/system" \
  --with-udevrulesdir="$PREFIX/fastrpc/lib/udev/rules.d" \
  --with-sysusersdir="$PREFIX/fastrpc/lib/sysusers.d"
make -j3
rm -rf "$PREFIX/fastrpc"
make install

mkdir -p "$PREFIX/fastrpc/share/fastrpc-tests/linux" \
         "$PREFIX/fastrpc/share/fastrpc-tests/v68" \
         "$PREFIX/fastrpc/share/fastrpc-tests/v75" \
         "$PREFIX/fastrpc/share/qcom/conf.d" \
         "$PREFIX/fastrpc/share/qcom/qcs8550" \
         "$PREFIX/fastrpc/share/qcom/hexagon"

if [ -x test/.libs/fastrpc_test ]; then
  install -m 0755 test/.libs/fastrpc_test "$PREFIX/fastrpc/bin/fastrpc_test"
elif [ -x test/fastrpc_test ]; then
  install -m 0755 test/fastrpc_test "$PREFIX/fastrpc/bin/fastrpc_test"
fi
cp -af test/linux/*.so "$PREFIX/fastrpc/share/fastrpc-tests/linux/"
cp -af test/v68/*.so "$PREFIX/fastrpc/share/fastrpc-tests/v68/"
cp -af test/v75/*.so "$PREFIX/fastrpc/share/fastrpc-tests/v75/"
ln -sfn /dsp/adsp "$PREFIX/fastrpc/share/qcom/qcs8550/adsp"
ln -sfn /dsp/cdsp "$PREFIX/fastrpc/share/qcom/qcs8550/cdsp"
ln -sfn /dsp/cdsp "$PREFIX/fastrpc/share/qcom/hexagon/v73"

SOC_MACHINE="$(cat /sys/devices/soc0/machine 2>/dev/null | tr -d '\r\n' || echo KalamaP)"
DT_MODEL="$(tr -d '\0\r\n' < /proc/device-tree/model 2>/dev/null || echo 'Qualcomm Technologies, Inc. KalamaP HDK')"
cat > "$PREFIX/fastrpc/share/qcom/conf.d/fv04.yaml" << EOF
machines:
  "$SOC_MACHINE":
    DSP_LIBRARY_PATH: "qcs8550;/dsp/cdsp;/dsp/adsp;/dsp;/usr/lib/rfsa/adsp"
    ADSP_ARCH: "v73"
    CDSP_ARCH: "v73"
  "$DT_MODEL":
    DSP_LIBRARY_PATH: "qcs8550;/dsp/cdsp;/dsp/adsp;/dsp;/usr/lib/rfsa/adsp"
    ADSP_ARCH: "v73"
    CDSP_ARCH: "v73"
  "FAIOT FV04 (A8550PF1 / QCS8550)":
    DSP_LIBRARY_PATH: "qcs8550;/dsp/cdsp;/dsp/adsp;/dsp;/usr/lib/rfsa/adsp"
    ADSP_ARCH: "v73"
    CDSP_ARCH: "v73"
  "Kalama":
    DSP_LIBRARY_PATH: "qcs8550;/dsp/cdsp;/dsp/adsp;/dsp;/usr/lib/rfsa/adsp"
    ADSP_ARCH: "v73"
    CDSP_ARCH: "v73"
EOF
echo "[STAGE 1 DONE] fastrpc-public installed to $PREFIX/fastrpc"

echo "=== [STAGE 2] Install isolated meson + ninja & download libdrm-2.4.124 + mesa-24.3.4 ==="
cd "$WORK"
if [ ! -x "$WORK/pytools/bin/meson" ]; then
  python3 -m pip install --disable-pip-version-check --target "$WORK/pytools" \
    'meson==1.3.2' 'ninja==1.11.1.1' 'packaging==24.2'
fi
export PATH="$WORK/pytools/bin:$PATH"
export PYTHONPATH="$WORK/pytools${PYTHONPATH:+:$PYTHONPATH}"

cp -af "$WORK/src/sources.sha256" "$WORK/sources.sha256"
if [ ! -f "$WORK/libdrm-2.4.124.tar.xz" ]; then
  curl -fL --connect-timeout 20 --max-time 300 -o "$WORK/libdrm-2.4.124.tar.xz.part" \
    "https://dri.freedesktop.org/libdrm/libdrm-2.4.124.tar.xz"
  mv "$WORK/libdrm-2.4.124.tar.xz.part" "$WORK/libdrm-2.4.124.tar.xz"
fi
if [ ! -f "$WORK/mesa-24.3.4.tar.xz" ]; then
  curl -fL --connect-timeout 20 --max-time 600 -o "$WORK/mesa-24.3.4.tar.xz.part" \
    "https://archive.mesa3d.org/mesa-24.3.4.tar.xz"
  mv "$WORK/mesa-24.3.4.tar.xz.part" "$WORK/mesa-24.3.4.tar.xz"
fi
sha256sum -c "$WORK/sources.sha256"

rm -rf "$WORK/libdrm-2.4.124" "$WORK/drm-build" "$WORK/mesa-24.3.4" "$WORK/mesa-build" "$PREFIX/mesa"
tar -xf "$WORK/libdrm-2.4.124.tar.xz" -C "$WORK"
tar -xf "$WORK/mesa-24.3.4.tar.xz" -C "$WORK"

sed "s|/data/fv01-build/gpu-userspace-20261107|$WORK|g" "$WORK/src/patch_mesa_gcc11.py" > "$WORK/patch_mesa_gcc11_fv04.py"
python3 "$WORK/patch_mesa_gcc11_fv04.py"

echo "=== [STAGE 3] Build libdrm-2.4.124 -> $PREFIX/mesa ==="
export PKG_CONFIG_PATH="$PREFIX/mesa/lib/pkgconfig:$PREFIX/mesa/share/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
meson setup "$WORK/drm-build" "$WORK/libdrm-2.4.124" --prefix="$PREFIX/mesa" --libdir=lib \
  -Dbuildtype=release -Dintel=disabled -Dradeon=disabled -Damdgpu=disabled \
  -Dnouveau=disabled -Dvmwgfx=disabled -Dvc4=disabled -Dfreedreno=enabled \
  -Detnaviv=disabled -Dtegra=disabled -Domap=disabled -Dexynos=disabled \
  -Dtests=false -Dman-pages=disabled -Dvalgrind=disabled
ninja -C "$WORK/drm-build" -j3
ninja -C "$WORK/drm-build" install

echo "=== [STAGE 4] Build Mesa 24.3.4 (Freedreno FD740 GLES3.2 + Turnip Vulkan 1.3) -> $PREFIX/mesa ==="
meson setup "$WORK/mesa-build" "$WORK/mesa-24.3.4" --prefix="$PREFIX/mesa" --libdir=lib \
  -Dbuildtype=release -Doptimization=2 -Db_ndebug=true \
  -Dplatforms= -Dgallium-drivers=freedreno -Dvulkan-drivers=freedreno \
  -Dfreedreno-kmds=msm -Degl=enabled -Dgles1=disabled -Dgles2=enabled \
  -Dglx=disabled -Dglvnd=disabled -Dgbm=enabled -Dllvm=disabled \
  -Ddraw-use-llvm=false -Dzstd=disabled -Dvalgrind=disabled \
  -Dlibunwind=disabled -Dlmsensors=disabled -Dgallium-va=disabled \
  -Dgallium-vdpau=disabled -Dgallium-opencl=disabled -Dgallium-rusticl=false \
  -Dbuild-tests=false -Dintel-clc=auto -Dvideo-codecs=
ninja -C "$WORK/mesa-build" -j3
ninja -C "$WORK/mesa-build" install

echo "=== [STAGE 5] Build GLES 3.1 Compute+FBO & Vulkan 1.3 Compute Hardware Verifiers ==="
cat > "$WORK/gpu_gles31_check.c" << 'EOF_GLES'
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES3/gl31.h>
#include <fcntl.h>
#include <gbm.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(void) {
    int fd = open("/dev/dri/renderD128", O_RDWR | O_CLOEXEC);
    if (fd < 0) { perror("open renderD128"); return 2; }
    struct gbm_device *gbm = gbm_create_device(fd);
    if (!gbm) { fprintf(stderr, "gbm_create_device failed\n"); return 3; }

    PFNEGLGETPLATFORMDISPLAYEXTPROC getPlatformDisplay =
        (PFNEGLGETPLATFORMDISPLAYEXTPROC)eglGetProcAddress("eglGetPlatformDisplayEXT");
    EGLDisplay dpy = getPlatformDisplay ? getPlatformDisplay(EGL_PLATFORM_GBM_KHR, gbm, NULL)
                                        : eglGetDisplay((EGLNativeDisplayType)gbm);
    EGLint maj = 0, min = 0;
    if (!eglInitialize(dpy, &maj, &min)) { fprintf(stderr, "eglInitialize failed\n"); return 4; }
    if (!eglBindAPI(EGL_OPENGL_ES_API)) { fprintf(stderr, "eglBindAPI failed\n"); return 5; }

    const EGLint cfg_att[] = { EGL_RENDERABLE_TYPE, EGL_OPENGL_ES3_BIT, EGL_NONE };
    EGLConfig cfg; EGLint ncfg = 0;
    if (!eglChooseConfig(dpy, cfg_att, &cfg, 1, &ncfg) || ncfg < 1) { fprintf(stderr, "eglChooseConfig failed\n"); return 6; }
    const EGLint ctx_att[] = { EGL_CONTEXT_CLIENT_VERSION, 3, EGL_NONE };
    EGLContext ctx = eglCreateContext(dpy, cfg, EGL_NO_CONTEXT, ctx_att);
    if (ctx == EGL_NO_CONTEXT || !eglMakeCurrent(dpy, EGL_NO_SURFACE, EGL_NO_SURFACE, ctx)) {
        fprintf(stderr, "eglMakeCurrent failed\n"); return 7;
    }

    const char *vendor = (const char *)glGetString(GL_VENDOR);
    const char *renderer = (const char *)glGetString(GL_RENDERER);
    const char *version = (const char *)glGetString(GL_VERSION);
    printf("GL_VENDOR=%s\nGL_RENDERER=%s\nGL_VERSION=%s\n", vendor ? vendor : "?", renderer ? renderer : "?", version ? version : "?");
    if (!renderer || strstr(renderer, "llvmpipe") || !strstr(renderer, "FD740")) {
        fprintf(stderr, "Unexpected renderer (expected FD740): %s\n", renderer ? renderer : "NULL");
        return 8;
    }

    /* 1. Offscreen 64x64 RGBA8 FBO clear + readback test */
    GLuint tex = 0, fbo = 0;
    glGenTextures(1, &tex);
    glBindTexture(GL_TEXTURE_2D, tex);
    glTexStorage2D(GL_TEXTURE_2D, 1, GL_RGBA8, 64, 64);
    glGenFramebuffers(1, &fbo);
    glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex, 0);
    glViewport(0, 0, 64, 64);
    glClearColor(0.2f, 0.6f, 0.8f, 1.0f);
    glClear(GL_COLOR_BUFFER_BIT);
    glFinish();
    unsigned char px[4] = {0};
    glReadPixels(32, 32, 1, 1, GL_RGBA, GL_UNSIGNED_BYTE, px);
    printf("FBO_PIXEL_RGBA=%u,%u,%u,%u\n", px[0], px[1], px[2], px[3]);
    if (abs((int)px[0] - 51) > 2 || abs((int)px[1] - 153) > 2 || abs((int)px[2] - 204) > 2 || px[3] != 255) {
        fprintf(stderr, "FBO pixel mismatch!\n"); return 9;
    }

    /* 2. GLES 3.1 Compute Shader 4096-element FMA dispatch */
    const char *cs_src =
        "#version 310 es\n"
        "layout(local_size_x = 64) in;\n"
        "layout(std430, binding = 0) readonly buffer A { float a[]; };\n"
        "layout(std430, binding = 1) readonly buffer B { float b[]; };\n"
        "layout(std430, binding = 2) writeonly buffer C { float c[]; };\n"
        "void main() { uint i = gl_GlobalInvocationID.x; c[i] = a[i] * 2.5 + b[i]; }\n";
    GLuint sh = glCreateShader(GL_COMPUTE_SHADER);
    glShaderSource(sh, 1, &cs_src, NULL);
    glCompileShader(sh);
    GLint ok = 0; glGetShaderiv(sh, GL_COMPILE_STATUS, &ok);
    if (!ok) { char log[512]; glGetShaderInfoLog(sh, sizeof(log), NULL, log); fprintf(stderr, "CS compile: %s\n", log); return 10; }
    GLuint prog = glCreateProgram();
    glAttachShader(prog, sh);
    glLinkProgram(prog);
    glGetProgramiv(prog, GL_LINK_STATUS, &ok);
    if (!ok) { fprintf(stderr, "CS link failed\n"); return 11; }

    const int N = 4096;
    float *ha = malloc(N * sizeof(float)), *hb = malloc(N * sizeof(float));
    for (int i = 0; i < N; i++) { ha[i] = (float)(i % 97) * 0.5f; hb[i] = (float)(i % 31) * 1.25f; }
    GLuint bufs[3];
    glGenBuffers(3, bufs);
    glBindBuffer(GL_SHADER_STORAGE_BUFFER, bufs[0]);
    glBufferData(GL_SHADER_STORAGE_BUFFER, N * sizeof(float), ha, GL_STATIC_DRAW);
    glBindBufferBase(GL_SHADER_STORAGE_BUFFER, 0, bufs[0]);
    glBindBuffer(GL_SHADER_STORAGE_BUFFER, bufs[1]);
    glBufferData(GL_SHADER_STORAGE_BUFFER, N * sizeof(float), hb, GL_STATIC_DRAW);
    glBindBufferBase(GL_SHADER_STORAGE_BUFFER, 1, bufs[1]);
    glBindBuffer(GL_SHADER_STORAGE_BUFFER, bufs[2]);
    glBufferData(GL_SHADER_STORAGE_BUFFER, N * sizeof(float), NULL, GL_DYNAMIC_READ);
    glBindBufferBase(GL_SHADER_STORAGE_BUFFER, 2, bufs[2]);

    glUseProgram(prog);
    glDispatchCompute(N / 64, 1, 1);
    glMemoryBarrier(GL_BUFFER_UPDATE_BARRIER_BIT | GL_SHADER_STORAGE_BARRIER_BIT);
    glFinish();

    glBindBuffer(GL_SHADER_STORAGE_BUFFER, bufs[2]);
    float *hc = glMapBufferRange(GL_SHADER_STORAGE_BUFFER, 0, N * sizeof(float), GL_MAP_READ_BIT);
    if (!hc) { fprintf(stderr, "glMapBufferRange failed\n"); return 12; }
    int mism = 0;
    for (int i = 0; i < N; i++) {
        float exp = ha[i] * 2.5f + hb[i];
        if (fabsf(hc[i] - exp) > 1e-4f) mism++;
    }
    printf("GLES31_COMPUTE_ELEMENTS=%d MISMATCHES=%d\n", N, mism);
    glUnmapBuffer(GL_SHADER_STORAGE_BUFFER);
    eglTerminate(dpy);
    gbm_device_destroy(gbm);
    close(fd);
    return mism == 0 ? 0 : 13;
}
EOF_GLES

gcc -O2 "$WORK/gpu_gles31_check.c" \
  -I"$PREFIX/mesa/include" -L"$PREFIX/mesa/lib" -Wl,-rpath,"$PREFIX/mesa/lib" \
  -lEGL -lGLESv2 -lgbm -lm -o "$PREFIX/bin/gpu_gles31_check"

cat > "$WORK/comp_fma.comp" << 'EOF_COMP'
#version 450
layout(local_size_x = 64) in;
layout(set = 0, binding = 0) readonly buffer BufA { float a[]; };
layout(set = 0, binding = 1) readonly buffer BufB { float b[]; };
layout(set = 0, binding = 2) writeonly buffer BufC { float c[]; };
void main() {
    uint i = gl_GlobalInvocationID.x;
    c[i] = a[i] * 3.0 + b[i];
}
EOF_COMP
glslangValidator -V "$WORK/comp_fma.comp" -o "$PREFIX/bin/comp_fma.spv"

cat > "$WORK/gpu_vulkan_compute_check.c" << 'EOF_VK'
#include <vulkan/vulkan.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define VK_CHECK(x) do { VkResult r = (x); if (r != VK_SUCCESS) { fprintf(stderr, "%s failed: %d\n", #x, r); return 2; } } while (0)

static uint32_t find_mem_type(VkPhysicalDevice pd, uint32_t bits, VkMemoryPropertyFlags req) {
    VkPhysicalDeviceMemoryProperties mp;
    vkGetPhysicalDeviceMemoryProperties(pd, &mp);
    for (uint32_t i = 0; i < mp.memoryTypeCount; i++)
        if ((bits & (1u << i)) && (mp.memoryTypes[i].propertyFlags & req) == req)
            return i;
    fprintf(stderr, "No matching memory type\n");
    exit(3);
}

int main(int argc, char **argv) {
    const char *spv_path = argc > 1 ? argv[1] : "/opt/fv04-mainline/bin/comp_fma.spv";
    FILE *fp = fopen(spv_path, "rb");
    if (!fp) { perror("fopen spv"); return 1; }
    fseek(fp, 0, SEEK_END); long spv_sz = ftell(fp); fseek(fp, 0, SEEK_SET);
    uint32_t *spv = malloc(spv_sz);
    if (fread(spv, 1, spv_sz, fp) != (size_t)spv_sz) return 1;
    fclose(fp);

    VkApplicationInfo ai = { .sType = VK_STRUCTURE_TYPE_APPLICATION_INFO, .apiVersion = VK_API_VERSION_1_2 };
    VkInstanceCreateInfo ici = { .sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO, .pApplicationInfo = &ai };
    VkInstance inst; VK_CHECK(vkCreateInstance(&ici, NULL, &inst));

    uint32_t npd = 0; VK_CHECK(vkEnumeratePhysicalDevices(inst, &npd, NULL));
    if (npd == 0) { fprintf(stderr, "No Vulkan physical devices!\n"); return 4; }
    VkPhysicalDevice pds[8]; npd = npd > 8 ? 8 : npd;
    VK_CHECK(vkEnumeratePhysicalDevices(inst, &npd, pds));

    VkPhysicalDevice pd = VK_NULL_HANDLE;
    VkPhysicalDeviceProperties prop;
    for (uint32_t i = 0; i < npd; i++) {
        vkGetPhysicalDeviceProperties(pds[i], &prop);
        printf("VK_DEVICE[%u]=%s (vendor=0x%x device=0x%x type=%d)\n",
               i, prop.deviceName, prop.vendorID, prop.deviceID, prop.deviceType);
        if (strstr(prop.deviceName, "Turnip") || strstr(prop.deviceName, "Adreno")) {
            pd = pds[i]; break;
        }
    }
    if (pd == VK_NULL_HANDLE) { fprintf(stderr, "Turnip Adreno 740 not found!\n"); return 5; }
    vkGetPhysicalDeviceProperties(pd, &prop);
    printf("SELECTED_VK_DEVICE=%s\n", prop.deviceName);

    uint32_t qfi = 0, nqf = 0;
    vkGetPhysicalDeviceQueueFamilyProperties(pd, &nqf, NULL);
    VkQueueFamilyProperties qfp[8]; vkGetPhysicalDeviceQueueFamilyProperties(pd, &nqf, qfp);
    for (uint32_t i = 0; i < nqf; i++) if (qfp[i].queueFlags & VK_QUEUE_COMPUTE_BIT) { qfi = i; break; }

    float prio = 1.0f;
    VkDeviceQueueCreateInfo qci = { .sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO, .queueFamilyIndex = qfi, .queueCount = 1, .pQueuePriorities = &prio };
    VkDeviceCreateInfo dci = { .sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO, .queueCreateInfoCount = 1, .pQueueCreateInfos = &qci };
    VkDevice dev; VK_CHECK(vkCreateDevice(pd, &dci, NULL, &dev));
    VkQueue q; vkGetDeviceQueue(dev, qfi, 0, &q);

    const uint32_t N = 4096;
    VkDeviceSize bsz = N * sizeof(float);
    VkBuffer bufs[3]; VkDeviceMemory mems[3]; void *ptrs[3];
    for (int i = 0; i < 3; i++) {
        VkBufferCreateInfo bci = { .sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO, .size = bsz, .usage = VK_BUFFER_USAGE_STORAGE_BUFFER_BIT, .sharingMode = VK_SHARING_MODE_EXCLUSIVE };
        VK_CHECK(vkCreateBuffer(dev, &bci, NULL, &bufs[i]));
        VkMemoryRequirements mr; vkGetBufferMemoryRequirements(dev, bufs[i], &mr);
        VkMemoryAllocateInfo mai = {
            .sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
            .allocationSize = mr.size,
            .memoryTypeIndex = find_mem_type(pd, mr.memoryTypeBits, VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT)
        };
        VK_CHECK(vkAllocateMemory(dev, &mai, NULL, &mems[i]));
        VK_CHECK(vkBindBufferMemory(dev, bufs[i], mems[i], 0));
        VK_CHECK(vkMapMemory(dev, mems[i], 0, bsz, 0, &ptrs[i]));
    }
    float *a = ptrs[0], *b = ptrs[1], *c = ptrs[2];
    for (uint32_t i = 0; i < N; i++) { a[i] = (float)(i % 101) * 0.25f; b[i] = (float)(i % 53) * 0.75f; c[i] = -1.0f; }

    VkDescriptorSetLayoutBinding binds[3] = {
        { 0, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL },
        { 1, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL },
        { 2, VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 1, VK_SHADER_STAGE_COMPUTE_BIT, NULL },
    };
    VkDescriptorSetLayoutCreateInfo dslci = { .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO, .bindingCount = 3, .pBindings = binds };
    VkDescriptorSetLayout dsl; VK_CHECK(vkCreateDescriptorSetLayout(dev, &dslci, NULL, &dsl));
    VkPipelineLayoutCreateInfo plci = { .sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO, .setLayoutCount = 1, .pSetLayouts = &dsl };
    VkPipelineLayout pl; VK_CHECK(vkCreatePipelineLayout(dev, &plci, NULL, &pl));

    VkShaderModuleCreateInfo smci = { .sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO, .codeSize = (size_t)spv_sz, .pCode = spv };
    VkShaderModule sm; VK_CHECK(vkCreateShaderModule(dev, &smci, NULL, &sm));
    VkComputePipelineCreateInfo cpci = {
        .sType = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO,
        .stage = { .sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO, .stage = VK_SHADER_STAGE_COMPUTE_BIT, .module = sm, .pName = "main" },
        .layout = pl
    };
    VkPipeline pipe; VK_CHECK(vkCreateComputePipelines(dev, VK_NULL_HANDLE, 1, &cpci, NULL, &pipe));

    VkDescriptorPoolSize dps = { VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 3 };
    VkDescriptorPoolCreateInfo dpci = { .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO, .maxSets = 1, .poolSizeCount = 1, .pPoolSizes = &dps };
    VkDescriptorPool dp; VK_CHECK(vkCreateDescriptorPool(dev, &dpci, NULL, &dp));
    VkDescriptorSetAllocateInfo dsai = { .sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO, .descriptorPool = dp, .descriptorSetCount = 1, .pSetLayouts = &dsl };
    VkDescriptorSet ds; VK_CHECK(vkAllocateDescriptorSets(dev, &dsai, &ds));

    VkDescriptorBufferInfo dbis[3]; VkWriteDescriptorSet wds[3];
    for (int i = 0; i < 3; i++) {
        dbis[i] = (VkDescriptorBufferInfo){ bufs[i], 0, bsz };
        wds[i] = (VkWriteDescriptorSet){ .sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, .dstSet = ds, .dstBinding = i, .descriptorCount = 1, .descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .pBufferInfo = &dbis[i] };
    }
    vkUpdateDescriptorSets(dev, 3, wds, 0, NULL);

    VkCommandPoolCreateInfo cmpci = { .sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO, .queueFamilyIndex = qfi };
    VkCommandPool cmp; VK_CHECK(vkCreateCommandPool(dev, &cmpci, NULL, &cmp));
    VkCommandBufferAllocateInfo cbai = { .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO, .commandPool = cmp, .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY, .commandBufferCount = 1 };
    VkCommandBuffer cb; VK_CHECK(vkAllocateCommandBuffers(dev, &cbai, &cb));
    VkCommandBufferBeginInfo cbbi = { .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO };
    VK_CHECK(vkBeginCommandBuffer(cb, &cbbi));
    vkCmdBindPipeline(cb, VK_PIPELINE_BIND_POINT_COMPUTE, pipe);
    vkCmdBindDescriptorSets(cb, VK_PIPELINE_BIND_POINT_COMPUTE, pl, 0, 1, &ds, 0, NULL);
    vkCmdDispatch(cb, N / 64, 1, 1);
    VK_CHECK(vkEndCommandBuffer(cb));

    VkSubmitInfo si = { .sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .commandBufferCount = 1, .pCommandBuffers = &cb };
    VK_CHECK(vkQueueSubmit(q, 1, &si, VK_NULL_HANDLE));
    VK_CHECK(vkQueueWaitIdle(q));

    uint32_t mism = 0;
    for (uint32_t i = 0; i < N; i++) {
        float exp = a[i] * 3.0f + b[i];
        if (fabsf(c[i] - exp) > 1e-4f) mism++;
    }
    printf("VULKAN_COMPUTE_ELEMENTS=%u MISMATCHES=%u\n", N, mism);
    vkDestroyDevice(dev, NULL);
    vkDestroyInstance(inst, NULL);
    return mism == 0 ? 0 : 6;
}
EOF_VK

gcc -O2 "$WORK/gpu_vulkan_compute_check.c" -lvulkan -lm -o "$PREFIX/bin/gpu_vulkan_compute_check"

cat > "$PREFIX/bin/fv04-gpu-env" << 'EOF_ENV'
#!/bin/sh
P=/opt/fv04-mainline/mesa
export LD_LIBRARY_PATH="$P/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export LIBGL_DRIVERS_PATH="$P/lib/dri"
export GBM_BACKENDS_PATH="$P/lib/gbm"
export MESA_LOADER_DRIVER_OVERRIDE=msm
export LIBGL_ALWAYS_SOFTWARE=false
export EGL_PLATFORM="${EGL_PLATFORM:-surfaceless}"
ICD="$P/share/vulkan/icd.d/freedreno_icd.aarch64.json"
if [ -f "$ICD" ]; then
    export VK_DRIVER_FILES="$ICD"
    export VK_ICD_FILENAMES="$ICD"
fi
exec "$@"
EOF_ENV
chmod 0755 "$PREFIX/bin/fv04-gpu-env"

echo "ALL_USERSPACE_BUILD_DONE"
