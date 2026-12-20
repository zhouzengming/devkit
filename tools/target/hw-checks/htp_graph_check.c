// SPDX-License-Identifier: GPL-2.0-only
/* Minimal dynamic quantized graph: no CPU backend is loaded or registered. */
#include <dlfcn.h>
#include <inttypes.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include "QnnInterface.h"
#include "QnnOpDef.h"
#include "HTP/QnnHtpCommon.h"

#define N 1024
#define CHECK(call) do { Qnn_ErrorHandle_t e_=(call); if(e_!=QNN_SUCCESS) { fprintf(stderr,"%s failed: 0x%" PRIx64 "\n",#call,(uint64_t)e_); return 1; } printf("%s: OK\n",#call); fflush(stdout); } while(0)
static QNN_INTERFACE_VER_TYPE *api;
static void logger(const char *fmt,QnnLog_Level_t level,uint64_t timestamp,va_list args) {
    (void)timestamp;fprintf(stderr,"QNN[%d] ",level);vfprintf(stderr,fmt,args);fputc('\n',stderr);
}
static void event_info(QnnProfile_EventId_t id,int depth) {
    if(depth>5)return;
    QnnProfile_EventData_t data=QNN_PROFILE_EVENT_DATA_INIT;
    if(api->profileGetEventData(id,&data)==QNN_SUCCESS)
        printf("profile depth=%d type=%u unit=%u value=%" PRIu64 " id=%s\n",depth,data.type,data.unit,(uint64_t)data.value,data.identifier?data.identifier:"");
    const QnnProfile_EventId_t *children=NULL;uint32_t n=0;
    if(api->profileGetSubEvents(id,&children,&n)==QNN_SUCCESS)
        for(uint32_t i=0;i<n && i<60;++i)event_info(children[i],depth+1);
}
static Qnn_Tensor_t tensor(const char *name,Qnn_TensorType_t type,uint32_t *dims,void *buffer) {
    Qnn_Tensor_t t=QNN_TENSOR_INIT;
    t.v1.name=name;t.v1.type=type;t.v1.dataType=QNN_DATATYPE_UFIXED_POINT_8;
    t.v1.rank=4;t.v1.dimensions=dims;t.v1.memType=QNN_TENSORMEMTYPE_RAW;
    (void)buffer;t.v1.clientBuf.data=NULL;t.v1.clientBuf.dataSize=0;
    t.v1.quantizeParams.encodingDefinition=QNN_DEFINITION_DEFINED;
    t.v1.quantizeParams.quantizationEncoding=QNN_QUANTIZATION_ENCODING_SCALE_OFFSET;
    t.v1.quantizeParams.scaleOffsetEncoding.scale=1.0f;
    t.v1.quantizeParams.scaleOffsetEncoding.offset=0;
    return t;
}
int main(void) {
    setvbuf(stdout,NULL,_IONBF,0);
    void *library=dlopen("/usr/lib/libQnnHtp.so",RTLD_NOW|RTLD_LOCAL);
    if(!library){fprintf(stderr,"dlopen: %s\n",dlerror());return 2;}
    Qnn_ErrorHandle_t (*providers_fn)(const QnnInterface_t ***,uint32_t *)=dlsym(library,"QnnInterface_getProviders");
    if(!providers_fn)return 3;
    const QnnInterface_t **providers=NULL;uint32_t count=0;
    CHECK(providers_fn(&providers,&count));
    for(uint32_t i=0;i<count;++i){
        const QnnInterface_t *p=providers[i];
        printf("provider=%s backend_id=%u core_api=%u.%u.%u backend_api=%u.%u.%u\n",p->providerName?p->providerName:"",p->backendId,p->apiVersion.coreApiVersion.major,p->apiVersion.coreApiVersion.minor,p->apiVersion.coreApiVersion.patch,p->apiVersion.backendApiVersion.major,p->apiVersion.backendApiVersion.minor,p->apiVersion.backendApiVersion.patch);
        if(p->backendId==QNN_BACKEND_ID_HTP && p->apiVersion.coreApiVersion.major==2 && p->apiVersion.coreApiVersion.minor>=14)
            api=(QNN_INTERFACE_VER_TYPE*)&p->QNN_INTERFACE_VER_NAME;
    }
    if(!api){fprintf(stderr,"No compatible HTP provider\n");return 4;}
    puts("cpu_fallback=disabled; backend=HTP only");
    const char *build=NULL;CHECK(api->backendGetBuildId(&build));printf("build_id=%s\n",build?build:"");
    Qnn_LogHandle_t log=NULL;Qnn_BackendHandle_t backend=NULL;Qnn_DeviceHandle_t device=NULL;
    Qnn_ContextHandle_t context=NULL;Qnn_GraphHandle_t graph=NULL;Qnn_ProfileHandle_t profile=NULL;
    CHECK(api->logCreate(logger,QNN_LOG_LEVEL_INFO,&log));
    CHECK(api->backendCreate(log,NULL,&backend));
    CHECK(api->deviceCreate(log,NULL,&device));
    CHECK(api->contextCreate(backend,device,NULL,&context));
    CHECK(api->graphCreate(context,"fv01_quantized_add",NULL,&graph));
    uint8_t a[N],b[N],c[N];uint32_t dims[4]={1,1,1,N};
    Qnn_Tensor_t inputs[2]={tensor("input_a",QNN_TENSOR_TYPE_APP_WRITE,dims,a),tensor("input_b",QNN_TENSOR_TYPE_APP_WRITE,dims,b)};
    Qnn_Tensor_t output=tensor("output_sum",QNN_TENSOR_TYPE_APP_READ,dims,c);
    CHECK(api->tensorCreateGraphTensor(graph,&inputs[0]));
    CHECK(api->tensorCreateGraphTensor(graph,&inputs[1]));
    CHECK(api->tensorCreateGraphTensor(graph,&output));
    Qnn_OpConfig_t op=QNN_OPCONFIG_INIT;
    op.v1.name="add";op.v1.packageName=QNN_OP_PACKAGE_NAME_QTI_AISW;op.v1.typeName=QNN_OP_ELEMENT_WISE_ADD;
    op.v1.numOfInputs=2;op.v1.inputTensors=inputs;op.v1.numOfOutputs=1;op.v1.outputTensors=&output;
    CHECK(api->graphAddNode(graph,op));
    CHECK(api->graphFinalize(graph,NULL,NULL));
    inputs[0].v1.clientBuf.data=a;inputs[0].v1.clientBuf.dataSize=N;
    inputs[1].v1.clientBuf.data=b;inputs[1].v1.clientBuf.dataSize=N;
    output.v1.clientBuf.data=c;output.v1.clientBuf.dataSize=N;
    CHECK(api->profileCreate(backend,QNN_PROFILE_LEVEL_DETAILED,&profile));
    unsigned mismatches=0;uint64_t checksum=0;
    for(int run=0;run<3;++run){
        for(int i=0;i<N;++i){a[i]=(i+run*11)%61;b[i]=(i*7+run*13)%61;c[i]=255;}
        CHECK(api->graphExecute(graph,inputs,2,&output,1,profile,NULL));
        for(int i=0;i<N;++i){if(c[i]!=(unsigned)a[i]+b[i])++mismatches;checksum+=c[i];}
        const QnnProfile_EventId_t *events=NULL;uint32_t n=0;
        CHECK(api->profileGetEvents(profile,&events,&n));
        for(uint32_t i=0;i<n && i<30;++i)event_info(events[i],0);
    }
    printf("runs=3\nelements_per_run=%d\nmismatches=%u\nchecksum=%" PRIu64 "\nresult=%s\n",N,mismatches,checksum,mismatches?"FAIL":"PASS");
    api->profileFree(profile);api->contextFree(context,NULL);api->deviceFree(device);api->backendFree(backend);api->logFree(log);
    dlclose(library);return mismatches?5:0;
}
