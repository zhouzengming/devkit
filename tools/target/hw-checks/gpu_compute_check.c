// SPDX-License-Identifier: GPL-2.0-only
#define CL_TARGET_OPENCL_VERSION 120
#include <CL/cl.h>
#include <math.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CHECK(call) do { cl_int e_ = (call); if (e_ != CL_SUCCESS) { fprintf(stderr, "%s failed: %d\n", #call, e_); return 1; } } while (0)
#define N 65536

int main(void) {
    cl_platform_id platforms[8]; cl_uint count = 0;
    CHECK(clGetPlatformIDs(8, platforms, &count));
    cl_device_id dev = NULL;
    for (cl_uint i = 0; i < count && !dev; ++i) {
        cl_uint n = 0;
        if (clGetDeviceIDs(platforms[i], CL_DEVICE_TYPE_GPU, 1, &dev, &n) != CL_SUCCESS) dev = NULL;
    }
    if (!dev) { fprintf(stderr, "No OpenCL GPU device; CPU fallback is disabled\n"); return 2; }
    char name[256] = {0}, vendor[256] = {0}, version[256] = {0};
    CHECK(clGetDeviceInfo(dev, CL_DEVICE_NAME, sizeof(name), name, NULL));
    CHECK(clGetDeviceInfo(dev, CL_DEVICE_VENDOR, sizeof(vendor), vendor, NULL));
    CHECK(clGetDeviceInfo(dev, CL_DEVICE_VERSION, sizeof(version), version, NULL));
    cl_device_type type = 0;
    CHECK(clGetDeviceInfo(dev, CL_DEVICE_TYPE, sizeof(type), &type, NULL));
    printf("device=%s\nvendor=%s\nversion=%s\ndevice_type=0x%lx\ncpu_fallback=disabled\n", name, vendor, version, (unsigned long)type);
    cl_int err;
    cl_context context = clCreateContext(NULL, 1, &dev, NULL, NULL, &err); CHECK(err);
    cl_command_queue queue = clCreateCommandQueue(context, dev, CL_QUEUE_PROFILING_ENABLE, &err); CHECK(err);
    const char *source = "__kernel void check(__global const float *a, __global const float *b, __global float *c) { size_t i=get_global_id(0); c[i]=a[i]*2.0f+b[i]; }";
    cl_program program = clCreateProgramWithSource(context, 1, &source, NULL, &err); CHECK(err);
    err = clBuildProgram(program, 1, &dev, "", NULL, NULL);
    if (err != CL_SUCCESS) {
        char log[8192]; clGetProgramBuildInfo(program, dev, CL_PROGRAM_BUILD_LOG, sizeof(log), log, NULL);
        fprintf(stderr, "OpenCL build failed %d: %s\n", err, log); return 3;
    }
    cl_kernel kernel = clCreateKernel(program, "check", &err); CHECK(err);
    float *a = malloc(N*sizeof(float)), *b = malloc(N*sizeof(float)), *c = malloc(N*sizeof(float));
    if (!a || !b || !c) return 4;
    for (int i=0;i<N;++i) { a[i]=(float)(i%251); b[i]=(float)((i*7)%509); }
    cl_mem ma=clCreateBuffer(context,CL_MEM_READ_ONLY|CL_MEM_COPY_HOST_PTR,N*sizeof(float),a,&err); CHECK(err);
    cl_mem mb=clCreateBuffer(context,CL_MEM_READ_ONLY|CL_MEM_COPY_HOST_PTR,N*sizeof(float),b,&err); CHECK(err);
    cl_mem mc=clCreateBuffer(context,CL_MEM_WRITE_ONLY,N*sizeof(float),NULL,&err); CHECK(err);
    CHECK(clSetKernelArg(kernel,0,sizeof(ma),&ma));
    CHECK(clSetKernelArg(kernel,1,sizeof(mb),&mb));
    CHECK(clSetKernelArg(kernel,2,sizeof(mc),&mc));
    size_t global=N; cl_event event;
    CHECK(clEnqueueNDRangeKernel(queue,kernel,1,NULL,&global,NULL,0,NULL,&event));
    CHECK(clEnqueueReadBuffer(queue,mc,CL_TRUE,0,N*sizeof(float),c,0,NULL,NULL));
    unsigned errors=0; double checksum=0;
    for (int i=0;i<N;++i) { if(c[i]!=a[i]*2.0f+b[i]) ++errors; checksum+=c[i]; }
    cl_ulong start=0,end=0;
    CHECK(clGetEventProfilingInfo(event,CL_PROFILING_COMMAND_START,sizeof(start),&start,NULL));
    CHECK(clGetEventProfilingInfo(event,CL_PROFILING_COMMAND_END,sizeof(end),&end,NULL));
    printf("elements=%d\nmismatches=%u\nchecksum=%.0f\nkernel_time_ns=%llu\nresult=%s\n", N,errors,checksum,(unsigned long long)(end-start),errors?"FAIL":"PASS");
    clReleaseEvent(event); clReleaseMemObject(ma); clReleaseMemObject(mb); clReleaseMemObject(mc);
    clReleaseKernel(kernel);clReleaseProgram(program);clReleaseCommandQueue(queue);clReleaseContext(context);
    free(a);free(b);free(c);return errors?5:0;
}
