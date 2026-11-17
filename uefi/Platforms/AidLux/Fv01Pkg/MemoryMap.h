/**
  @file MemoryMap.h
  Zero-XPU-Conflict Memory Map for AidLux FV01 / A6490PF1 (Qualcomm QCS6490 / Kodiak).
  Cross-verified against FV01_V02.07 uefiplat.cfg, T01_LE uefiplat.cfg,
  live runtime-fdt-current.dts, and fv01-unified-v10.dtb.

  SPDX-License-Identifier: BSD-2-Clause-Patent
**/

#ifndef _FV01_MEMORY_MAP_H_
#define _FV01_MEMORY_MAP_H_

#include <Library/MemoryMapLib.h>

STATIC
EFI_MEMORY_REGION_DESCRIPTOR
gMemoryDescriptor[] = {
  // Name, Address, Length, HobOption, ResourceType, ResourceAttribute, MemoryType, ArmAttributes

  //
  // DDR Regions (8 GiB across [0x80000000..0xB9300000), [0xC0000000..0x180000000), [0x180000000..0x280000000))
  //
  {"HYP",                0x80000000, 0x00600000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // hyp@80000000 (no-map, QHEE EL2)
  {"Axon DMA",           0x80600000, 0x00100000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // V02.07 Axon DMA
  {"BOOT",               0x80700000, 0x00100000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // xbl-aop-mem@80700000 low (no-map)
  {"AOP CMD",            0x80800000, 0x00060000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // xbl-aop-mem@80700000 high (no-map)
  {"AOP CMD DB",         0x80860000, 0x00020000, AddMem,                MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // cmd-db@80860000 (CmdDbDxe EL1 UC)
  {"AOP Config",         0x80880000, 0x00004000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // reserved-xbl-uefi@80880000 +0x0..0x4000 (no-map fix)
  {"XBL Log Buffer",     0x80884000, 0x00010000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // reserved-xbl-uefi@80880000 +0x4000..0x14000
  {"SEC Guard Low",      0x808FE000, 0x00001000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // RamManagerDxe upper bound for [0x80894000, 0x808FE000)
  {"SECApps Guard",      0x808FF000, 0x00001000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // secdata-apss@808ff000 (no-map fix)
  {"SMEM",               0x80900000, 0x00200000, AddMem,                MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // smem@80900000 (SmemDxe EL1 UC)
  {"PIL Pre-Heap",       0x80B00000, 0x02B00000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // fw@80b00000 + wlan-fw@80c00000 + cdsp-secure-heap@81800000 (no-map fix)
  {"Sched Heap",         0x83600000, 0x00400000, AddMem,                SYS_MEM, SYS_MEM_CAP, BsData, WRITE_BACK_XN}, // XBL Scheduler Heap
  {"PIL Guard Low",      0x857FF000, 0x00001000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // RamManagerDxe upper bound for [0x83A00000, 0x857FF000)
  {"PIL Reserved",       0x85800000, 0x16F00000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // camera/adsp/cdsp/video/cvp/ipa/gpu/mpss/wlan (no-map)
  {"XBL DXE Heap",       0x9C700000, 0x03100000, AddMem,                SYS_MEM, SYS_MEM_CAP, BsData, WRITE_BACK_XN}, // Preserve live XBL DtbExtension/Scheduler heap until ExitBootServices
  {"FV Region",          0x9F800000, 0x00200000, AddMem,                SYS_MEM, SYS_MEM_CAP, BsData, WRITE_BACK_XN}, // V02.07 FV Region
  {"ABOOT FV",           0x9FA00000, 0x00200000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // ABL / ABOOT FV
  {"FD Reserved",        0x9FC00000, 0x00100000, AddMem,                SYS_MEM, SYS_MEM_CAP, BsData, WRITE_BACK}, // Live XBL Sec / GetXblHobAddresses scan window
  {"UEFI FD",            0x9FD00000, 0x00200000, AddMem,                SYS_MEM, SYS_MEM_CAP, BsData, WRITE_BACK}, // Mu-Silicium SILICIUM_UEFI.fd (2 MiB)
  {"SEC Heap",           0x9FF00000, 0x0008C000, AddMem,                SYS_MEM, SYS_MEM_CAP, BsData, WRITE_BACK_XN}, // V02.07 SEC Heap
  {"CPU Vectors",        0x9FF8C000, 0x00001000, AddMem,                SYS_MEM, SYS_MEM_CAP, BsData, WRITE_BACK}, // Required by V02.07 EnvDxe
  {"MMU PageTables",     0x9FF8D000, 0x00003000, AddMem,                SYS_MEM, SYS_MEM_CAP, BsData, WRITE_BACK_XN}, // V02.07 MMU PageTables
  {"UEFI Stack",         0x9FF90000, 0x00040000, AddMem,                SYS_MEM, SYS_MEM_CAP, BsData, WRITE_BACK_XN}, // Primary CPU Stack (256 KiB)
  {"Log Buffer",         0x9FFF7000, 0x00008000, AddMem,                SYS_MEM, SYS_MEM_CAP, RtData, WRITE_BACK_XN}, // UEFI Log Buffer
  {"Info Blk",           0x9FFFF000, 0x00001000, AddMem,                SYS_MEM, SYS_MEM_CAP, RtData, WRITE_BACK_XN}, // Qualcomm UEFI Info Blk
  {"Kernel",             0xA0000000, 0x09000000, AddMem,                SYS_MEM, SYS_MEM_CAP, BsData, WRITE_BACK_XN}, // ABL decompression window (reclaimed at ExitBootServices)
  {"Ramoops",            0xA9000000, 0x00200000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // ramoops@a9000000 pstore preserved
  {"Kernel High",        0xA9200000, 0x06E00000, AddMem,                SYS_MEM, SYS_MEM_CAP, BsData, WRITE_BACK_XN}, // Upper ABL window (reclaimed at ExitBootServices)
  {"HYP RESERVED",       0xB0000000, 0x09300000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // V02.07 HYP RESERVED truncated cleanly to Partition 0 end 0xB9300000
  {"HYP Carveout",       0xB9300000, 0x06D00000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // Hardware QHEE carveout [0xB9300000, 0xC0000000) outside HLOS RAM
  {"TZ Removed Low",     0xC0000000, 0x000C6000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // removed-region@c0000000 low hole fix (XPU Stage-2)
  {"TZ Stat 4K Page",    0xC00C6000, 0x00001000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // V02.07 TZ diagnostic shared 4K page
  {"TZ Removed Mid",     0xC00C7000, 0x01739000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // removed-region@c0000000 mid hole fix (XPU Stage-2)
  {"TZApps Reserved",    0xC1800000, 0x03900000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // removed-region@c0000000 QSEE TZApps [0xC1800000, 0xC5100000)
  {"TZ End Guard",       0xC5100000, 0x00001000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // Guard unlocking 174.992 MiB HLOS RAM [0xC5101000, 0xCFFFF000)
  {"Guest VM Guard",     0xCFFFF000, 0x00001000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // RamManagerDxe upper bound before Guest VM
  {"Guest VM",           0xD0000000, 0x10000000, HobOnlyNoCacheSetting, MEM_RES, UNCACHEABLE, Reserv, UNCACHED_UNBUFFERED_XN}, // pil-trustedvm / qrtr-shmem / neuron-block (no-map)
  {"DBI Dump",           0xE0000000, 0x00F00000, AddDev,                MMAP_IO, INITIALIZED, Reserv, UNCACHED_UNBUFFERED_XN}, // SDI/DBI Dump protected in GCD via AddDev instead of NoHob
  {"DBI Guard High",     0xE0F00000, 0x00001000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // RamManagerDxe lower bound after DBI Dump
  {"Display Guard Low",  0xE0FFF000, 0x00001000, AddMem,                SYS_MEM, SYS_MEM_CAP, Reserv, WRITE_BACK_XN}, // RamManagerDxe upper bound before Display Reserved
  {"Display Reserved",   0xE1000000, 0x02400000, AddMem,                MEM_RES, SYS_MEM_CAP, Reserv, WRITE_THROUGH_XN}, // 1920x1080x32bpp SimpleFbDxe HDMI cont_splash region (36 MiB)
  {"DXE Heap",           0xE3400000, 0x03100000, AddMem,                SYS_MEM, SYS_MEM_CAP, Conv,   WRITE_BACK_XN}, // Secondary UEFI Primary DXE Heap (49 MiB)

  //
  // Other & Register MMIO Regions (from FV01_V02.07 uefiplat.cfg)
  //
  {"IMEM Base",          0x14680000, 0x0002B000, NoHob,                 MMAP_IO, INITIALIZED, Conv,   NS_DEVICE}, // OCIMEM Base
  {"IMEM Cookie Base",   0x146AA000, 0x00001000, AddDev,                MMAP_IO, INITIALIZED, Conv,   NS_DEVICE}, // Shared IMEM Cookie Base
  {"IPC_ROUTER_TOP",     0x00400000, 0x00100000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // IPC Router & wlan-ce@4cd000
  {"SECURITY CONTROL",   0x00780000, 0x00010000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // QFPROM / Security Control (0x784180)
  {"PERIPH_SS_SDC1",     0x007C0000, 0x00100000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // SDC1 Controller
  {"QUP",                0x00900000, 0x00200000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // QUPv3_0/1 incl. UART5 COM6 0x00994000
  {"PRNG_CFG_PRNG",      0x010D0000, 0x00010000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // Hardware PRNG
  {"CRYPTO0 CRYPTO",     0x01DC0000, 0x00040000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // Crypto Engine 0 (adjacent to UFS 0x01D84000)
  {"TCSR_TCSR_REGS",     0x01FC0000, 0x00030000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // TCSR (0x01FC8004 / DloadCookie 0x01FD3000)
  {"PERIPH_SS",          0x08800000, 0x00200000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // Peripheral Subsystem & EUD 0x088E2000
  {"USB2 controller",    0x08C00000, 0x00400000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // Secondary DWC3 USB2 Host (4x USB-A Hub)
  {"USB",                0x0A600000, 0x04000000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // Primary DWC3 USB3 Type-C OTG
  {"AOSS",               0x0B000000, 0x04000000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // AOSS / SPMI / RPMh / Watchdog
  {"TLMM",               0x0F100000, 0x00300000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // TLMM GPIO Controller
  {"SMMU",               0x15000000, 0x00200000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // Apps SMMUv3 (0x15000000)
  {"APSS_HM",            0x17800000, 0x00E00000, AddDev,                MMAP_IO, UNCACHEABLE, MmIO,   NS_DEVICE}, // GICv3 Distributor 0x17A00000 & Redistributor 0x17A60000
};

#endif /* _FV01_MEMORY_MAP_H_ */
