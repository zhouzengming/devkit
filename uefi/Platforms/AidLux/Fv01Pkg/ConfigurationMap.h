/**
  @file ConfigurationMap.h
  Platform Configuration Map for AidLux FV01 / A6490PF1 (from FV01_V02.07 uefiplat.cfg).

  SPDX-License-Identifier: BSD-2-Clause-Patent
**/

#ifndef _FV01_CONFIGURATION_MAP_H_
#define _FV01_CONFIGURATION_MAP_H_

#include <Library/ConfigurationMapLib.h>

STATIC
EFI_CONFIGURATION_ENTRY_DESCRIPTOR
gConfigurationDescriptor[] = {
  {"NumCpusFuseAddr",                      0x5C04C},
  {"EnableShell",                          0x1},
  {"InitialPagePoolCount",                 0x700},
  {"SharedIMEMBaseAddr",                   0x146AA000},
  {"DloadCookieAddr",                      0x1FD3000},
  {"DloadCookieValue",                     0x10},
  {"NumCpus",                              0x8},
  {"NumActiveCores",                       0x8},
  {"MaxLogFileSize",                       0x400000},
  {"UefiMemUseThreshold",                  0xE1},
  {"USBHS1_Config",                        0x0},
  {"UsbFnIoRevNum",                        0x10001},
  {"PwrBtnShutdownFlag",                   0x0},
  {"Sdc1GpioConfigOn",                     0x1E92},
  {"Sdc2GpioConfigOn",                     0x1E92},
  {"Sdc1GpioConfigOff",                    0xA00},
  {"Sdc2GpioConfigOff",                    0xA00},
  {"EnableSDHCSwitch",                     0x1},
  {"EnableUfsIOC",                         0x1},
  {"UfsSmmuConfigForOtherBootDev",         0x1},
  {"UEFIExitUfsSSURequired",               0x0}, // Keep UFS active across ExitBootServices (Mu-Silicium convention)
  {"SecurityFlag",                         0xC4},
  {"DetectRetailUserAttentionHotkey",      0x0},
  {"DetectRetailUserAttentionHotkeyCode",  0x17},
  {"EnableOEMSetupAppInRetail",            0x0},
  {"EnableLogFsSyncInRetail",              0x0},
  {"ShmBridgememSize",                     0xA00000},
  {"EnableMultiThreading",                 0x1},
  {"MaxCoreCnt",                           0x8},
  {"EarlyInitCoreCnt",                     0x2},
  {"EnableUefiSecAppDebugLogDump",         0x0},
  {"AllowNonPersistentVarsInRetail",       0x1},
  {"EnableDisplayThread",                  0x0},
  {"EnableDisplayImageFv",                 0x0},
  {"DDRInfoNotifyFlag",                    0x0},
  {"EnableVariablePolicyEngine",           0x0},
  {"EnableACPIFallback",                   0x0},
  {"EnableMultiCoreFvDecompression",       0x1},
  {"EUDEnableAddr",                        0x88E2000},
  {"MinidumpTALoadingCfg",                 0x0},
};

#endif /* _FV01_CONFIGURATION_MAP_H_ */
