// SPDX-License-Identifier: GPL-2.0-only
#include <EGL/egl.h>
#include <EGL/eglext.h>
#include <GLES3/gl31.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define W 128
#define H 128
#define N 4096

static void fail(const char *what) {
    fprintf(stderr, "FAIL: %s EGL=0x%x GL=0x%x\n", what, eglGetError(), glGetError());
    exit(1);
}

static GLuint shader(GLenum type, const char *source) {
    GLuint s = glCreateShader(type);
    glShaderSource(s, 1, &source, NULL);
    glCompileShader(s);
    GLint ok;
    glGetShaderiv(s, GL_COMPILE_STATUS, &ok);
    if (!ok) {
        char log[4096];
        glGetShaderInfoLog(s, sizeof(log), NULL, log);
        fprintf(stderr, "%s\n", log);
        fail("shader compile");
    }
    return s;
}

static GLuint program(GLuint first, GLuint second) {
    GLuint p = glCreateProgram();
    glAttachShader(p, first);
    if (second) glAttachShader(p, second);
    glLinkProgram(p);
    GLint ok;
    glGetProgramiv(p, GL_LINK_STATUS, &ok);
    if (!ok) {
        char log[4096];
        glGetProgramInfoLog(p, sizeof(log), NULL, log);
        fprintf(stderr, "%s\n", log);
        fail("program link");
    }
    return p;
}

int main(int argc, char **argv) {
    PFNEGLGETPLATFORMDISPLAYEXTPROC platform_display =
        (PFNEGLGETPLATFORMDISPLAYEXTPROC)eglGetProcAddress("eglGetPlatformDisplayEXT");
    if (!platform_display) fail("EGL platform display");
    EGLDisplay d = platform_display(EGL_PLATFORM_SURFACELESS_MESA, EGL_DEFAULT_DISPLAY, NULL);
    EGLint major, minor;
    if (!eglInitialize(d, &major, &minor)) fail("eglInitialize");
    printf("EGL=%d.%d vendor=%s\n", major, minor, eglQueryString(d, EGL_VENDOR));
    if (!eglBindAPI(EGL_OPENGL_ES_API)) fail("eglBindAPI");
    EGLint cfgattrs[] = {EGL_SURFACE_TYPE, EGL_PBUFFER_BIT, EGL_RENDERABLE_TYPE,
        EGL_OPENGL_ES3_BIT_KHR, EGL_RED_SIZE, 8, EGL_GREEN_SIZE, 8,
        EGL_BLUE_SIZE, 8, EGL_ALPHA_SIZE, 8, EGL_NONE};
    EGLConfig cfg;
    EGLint count;
    if (!eglChooseConfig(d, cfgattrs, &cfg, 1, &count) || count != 1) fail("EGL config");
    EGLint ctxattrs[] = {EGL_CONTEXT_MAJOR_VERSION_KHR, 3,
        EGL_CONTEXT_MINOR_VERSION_KHR, 1, EGL_NONE};
    EGLContext ctx = eglCreateContext(d, cfg, EGL_NO_CONTEXT, ctxattrs);
    EGLint surfaceattrs[] = {EGL_WIDTH, W, EGL_HEIGHT, H, EGL_NONE};
    EGLSurface surface = eglCreatePbufferSurface(d, cfg, surfaceattrs);
    if (ctx == EGL_NO_CONTEXT || surface == EGL_NO_SURFACE ||
        !eglMakeCurrent(d, surface, surface, ctx)) fail("EGL GLES 3.1 context");
    const char *renderer = (const char *)glGetString(GL_RENDERER);
    printf("GL_VENDOR=%s\nGL_RENDERER=%s\nGL_VERSION=%s\n",
        glGetString(GL_VENDOR), renderer, glGetString(GL_VERSION));
    if (!renderer || (!strstr(renderer, "Adreno") && !strstr(renderer, "FD635") &&
        !strstr(renderer, "FD643")) ||
        strstr(renderer, "llvmpipe") || strstr(renderer, "softpipe")) fail("hardware renderer required");
    printf("cpu_fallback=disabled\n");
    const char *vs = "#version 310 es\nvoid main(){vec2 p=vec2(float((gl_VertexID<<1)&2),float(gl_VertexID&2));gl_Position=vec4(p*2.0-1.0,0,1);}";
    const char *fs = "#version 310 es\nprecision highp float;layout(location=0) out vec4 color;void main(){ivec2 p=ivec2(gl_FragCoord.xy)/8;color=((p.x+p.y)&1)==1?vec4(1,0,0,1):vec4(0,1,0,1);}";
    GLuint draw = program(shader(GL_VERTEX_SHADER, vs), shader(GL_FRAGMENT_SHADER, fs));
    glUseProgram(draw);
    glViewport(0, 0, W, H);
    glDisable(GL_DITHER);
    glClearColor(0, 0, 1, 1);
    glClear(GL_COLOR_BUFFER_BIT);
    glDrawArrays(GL_TRIANGLES, 0, 3);
    unsigned char pixels[W * H * 4];
    glReadPixels(0, 0, W, H, GL_RGBA, GL_UNSIGNED_BYTE, pixels);
    glFinish();
    if (glGetError() != GL_NO_ERROR) fail("draw/readback");
    unsigned render_errors = 0;
    for (int y = 0; y < H; ++y) for (int x = 0; x < W; ++x) {
        unsigned char *p = &pixels[(y * W + x) * 4];
        int red = ((x / 8 + y / 8) & 1) != 0;
        if (p[0] != (red ? 255 : 0) || p[1] != (red ? 0 : 255) ||
            p[2] != 0 || p[3] != 255) ++render_errors;
    }
    printf("render_pixels=%d render_mismatches=%u\n", W * H, render_errors);
    if (argc > 1) {
        FILE *out = fopen(argv[1], "wb");
        if (!out) fail("image output");
        fprintf(out, "P6\n%d %d\n255\n", W, H);
        for (int y = H - 1; y >= 0; --y) for (int x = 0; x < W; ++x)
            if (fwrite(&pixels[(y * W + x) * 4], 1, 3, out) != 3) fail("image write");
        fclose(out);
    }
    const char *cs = "#version 310 es\nlayout(local_size_x=64) in;layout(std430,binding=0) buffer Output{uint data[];};void main(){uint i=gl_GlobalInvocationID.x;data[i]=i*3u+7u;}";
    GLuint compute = program(shader(GL_COMPUTE_SHADER, cs), 0);
    glUseProgram(compute);
    GLuint buffer;
    glGenBuffers(1, &buffer);
    glBindBuffer(GL_SHADER_STORAGE_BUFFER, buffer);
    glBufferData(GL_SHADER_STORAGE_BUFFER, N * sizeof(GLuint), NULL, GL_DYNAMIC_READ);
    glBindBufferBase(GL_SHADER_STORAGE_BUFFER, 0, buffer);
    glDispatchCompute(N / 64, 1, 1);
    glMemoryBarrier(GL_BUFFER_UPDATE_BARRIER_BIT | GL_SHADER_STORAGE_BARRIER_BIT);
    glFinish();
    const GLuint *result = glMapBufferRange(GL_SHADER_STORAGE_BUFFER, 0,
        N * sizeof(GLuint), GL_MAP_READ_BIT);
    if (!result) fail("compute readback");
    unsigned compute_errors = 0;
    unsigned long long checksum = 0;
    for (unsigned i = 0; i < N; ++i) {
        if (result[i] != i * 3u + 7u) ++compute_errors;
        checksum += result[i];
    }
    glUnmapBuffer(GL_SHADER_STORAGE_BUFFER);
    if (glGetError() != GL_NO_ERROR) fail("compute dispatch");
    printf("compute_elements=%d compute_mismatches=%u checksum=%llu\n",
        N, compute_errors, checksum);
    printf("result=%s\n", render_errors || compute_errors ? "FAIL" : "PASS");
    return render_errors || compute_errors ? 2 : 0;
}
