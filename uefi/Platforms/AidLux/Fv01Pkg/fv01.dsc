##
# AidLux FV01 / A6490PF1 (Qualcomm QCS6490 / Kodiak) Platform DSC
# Model 0 = minimal (open-source bring-up)
# Model 1 = full (UFS + USB + SDCC + PMIC, default DTB)
# Model 2 = full-acpi (UFS + USB + SDCC + PMIC, default ACPI 6.4)
# SPDX-License-Identifier: BSD-2-Clause-Patent
##

[Defines]
  PLATFORM_NAME                  = fv01
  PLATFORM_GUID                  = 9C490F01-3B1E-482A-BD64-6490A6490F01
  PLATFORM_VERSION               = 0.2
  DSC_SPECIFICATION              = 0x00010005
  OUTPUT_DIRECTORY               = Build/fv01Pkg
  SUPPORTED_ARCHITECTURES        = AARCH64
  BUILD_TARGETS                  = RELEASE|DEBUG
  SKUID_IDENTIFIER               = DEFAULT
  FLASH_DEFINITION               = fv01Pkg/fv01.fdf
  USE_CUSTOM_DISPLAY_DRIVER      = 0
  SOC_TYPE                       = 0

!include KodiakPkg/KodiakPkg.dsc.inc

[BuildOptions]
  *_CLANGPDB_AARCH64_CC_FLAGS = -DFV01_DEVICE_MODEL=$(DEVICE_MODEL)

[PcdsFixedAtBuild]
  # DDR Base
  gArmTokenSpaceGuid.PcdSystemMemoryBase|0x80000000

  # UEFI Stack (matches "UEFI Stack" 0x9FF90000..0x9FFD0000 in MemoryMap.h)
  gArmPlatformTokenSpaceGuid.PcdCPUCoresStackBase|0x9FF90000
  gArmPlatformTokenSpaceGuid.PcdCPUCorePrimaryStackSize|0x40000

  # ACPI OEM Table ID ("QCS6490 ")
  gEfiMdeModulePkgTokenSpaceGuid.PcdAcpiDefaultOemTableId|0x2030393436534351
  gEfiMdeModulePkgTokenSpaceGuid.PcdAcpiDefaultOemRevision|0x6490

  # Dual-Track DTB / ACPI:
  # Model 0 & 1 default to Device Tree (fv01-unified-v10.dtb); Model 2 defaults to ACPI 6.4!
!if $(DEVICE_MODEL) == 2
  gEmbeddedTokenSpaceGuid.PcdDefaultDtPref|FALSE
!else
  gEmbeddedTokenSpaceGuid.PcdDefaultDtPref|TRUE
!endif

  # Connect ConIn (COM6 TerminalDxe + USB Keyboard) eagerly at boot instead of waiting for phone keypad!
  gEfiMdeModulePkgTokenSpaceGuid.PcdConInConnectOnDemand|FALSE

  # COM6 GENI UART5 (0x00994000) Default 115200 8N1 + VT-UTF8 Terminal
  gEfiMdePkgTokenSpaceGuid.PcdUartDefaultBaudRate|115200
  gEfiMdePkgTokenSpaceGuid.PcdUartDefaultDataBits|8
  gEfiMdePkgTokenSpaceGuid.PcdUartDefaultParity|1
  gEfiMdePkgTokenSpaceGuid.PcdUartDefaultStopBits|1
  gEfiMdePkgTokenSpaceGuid.PcdDefaultTerminalType|3

  # Expand PrintBufferSize from 320 -> 16000 for UEFI Shell & acpiview output
  gEfiMdePkgTokenSpaceGuid.PcdUefiLibMaxPrintBufferSize|16000
  gEfiShellPkgTokenSpaceGuid.PcdShellProfileMask|0xFF

  # SMBIOS Identity
  gSiliciumPkgTokenSpaceGuid.PcdSmbiosSystemManufacturer|"AidLux"
  gSiliciumPkgTokenSpaceGuid.PcdSmbiosSystemModel|"FV01 (A6490PF1)"
  gSiliciumPkgTokenSpaceGuid.PcdSmbiosSystemRetailModel|"fv01"
  gSiliciumPkgTokenSpaceGuid.PcdSmbiosSystemRetailSku|"A6490PF1_QCS6490"
  gSiliciumPkgTokenSpaceGuid.PcdSmbiosSystemBoardModel|"A6490PF1"
  gSiliciumPkgTokenSpaceGuid.PcdSmbiosProcessorModel|"Qualcomm QCS6490 @ 2.70 GHz"
  gSiliciumPkgTokenSpaceGuid.PcdSmbiosProcessorPartNumber|"QCS6490"

  # Simple FrameBuffer (ABL LT9611 1920x1080x32 continuous splash at 0xE1000000)
  gSiliciumPkgTokenSpaceGuid.PcdFrameBufferWidth|1920
  gSiliciumPkgTokenSpaceGuid.PcdFrameBufferHeight|1080
  gSiliciumPkgTokenSpaceGuid.PcdFrameBufferColorDepth|32

  # Platform PEI & UFS
  gQcomPkgTokenSpaceGuid.PcdPlatformType|"LA"
  gQcomPkgTokenSpaceGuid.PcdStorageIsUfs3|TRUE

[LibraryClasses]
  MemoryMapLib|fv01Pkg/Library/MemoryMapLib/MemoryMapLib.inf
  ConfigurationMapLib|fv01Pkg/Library/ConfigurationMapLib/ConfigurationMapLib.inf
  SerialPortLib|fv01Pkg/Library/Fv01GeniSerialPortLib/Fv01GeniSerialPortLib.inf
  AcpiTableUpdateLib|fv01Pkg/Library/AcpiTableUpdateLib/AcpiTableUpdateLib.inf
  DeviceBootManagerLib|fv01Pkg/Library/Fv01DeviceBootManagerLib/Fv01DeviceBootManagerLib.inf
  PlatformBootOptionsLib|fv01Pkg/Library/Fv01PlatformBootOptionsLib/Fv01PlatformBootOptionsLib.inf

  # UEFI Shell & acpiview Support Libraries
  ShellLib|ShellPkg/Library/UefiShellLib/UefiShellLib.inf
  ShellCommandLib|ShellPkg/Library/UefiShellCommandLib/UefiShellCommandLib.inf
  ShellCEntryLib|ShellPkg/Library/UefiShellCEntryLib/UefiShellCEntryLib.inf
  HandleParsingLib|ShellPkg/Library/UefiHandleParsingLib/UefiHandleParsingLib.inf
  OrderedCollectionLib|MdePkg/Library/BaseOrderedCollectionRedBlackTreeLib/BaseOrderedCollectionRedBlackTreeLib.inf
  BcfgCommandLib|ShellPkg/Library/UefiShellBcfgCommandLib/UefiShellBcfgCommandLib.inf
  AcpiViewCommandLib|ShellPkg/Library/UefiShellAcpiViewCommandLib/UefiShellAcpiViewCommandLib.inf

[Components]
  # Bidirectional Serial I/O + ANSI/VT-UTF8 Terminal Console over COM6
  MdeModulePkg/Universal/SerialDxe/SerialDxe.inf
  MdeModulePkg/Universal/Console/TerminalDxe/TerminalDxe.inf

  # Gate AcpiPlatformDxe & BootGraphicsResourceTableDxe on gEdkiiPlatformHasAcpiGuid
  MdeModulePkg/Universal/Acpi/AcpiPlatformDxe/AcpiPlatformDxe.inf {
    <LibraryClasses>
      NULL|EmbeddedPkg/Library/PlatformHasAcpiLib/PlatformHasAcpiLib.inf
  }
  MdeModulePkg/Universal/Acpi/BootGraphicsResourceTableDxe/BootGraphicsResourceTableDxe.inf {
    <LibraryClasses>
      NULL|EmbeddedPkg/Library/PlatformHasAcpiLib/PlatformHasAcpiLib.inf
  }

  # FV01 Cropped Boot-Safe Kodiak/QCS6490 ACPI Tables
  fv01/AcpiTables.inf

  # FV01 One-Click Reboot to Fastboot (PMIC SDAM 0x7148 + PSCI Cold Reset)
  fv01Pkg/Applications/RebootToFastboot/RebootToFastboot.inf

  # Built-in UEFI Shell with acpiview, bcfg, map, memmap, dmpstore, dh, drivers
  ShellPkg/Application/Shell/Shell.inf {
    <PcdsFixedAtBuild>
      gEfiShellPkgTokenSpaceGuid.PcdShellLibAutoInitialize|FALSE
    <LibraryClasses>
      NULL|ShellPkg/Library/UefiShellLevel2CommandsLib/UefiShellLevel2CommandsLib.inf
      NULL|ShellPkg/Library/UefiShellLevel1CommandsLib/UefiShellLevel1CommandsLib.inf
      NULL|ShellPkg/Library/UefiShellLevel3CommandsLib/UefiShellLevel3CommandsLib.inf
      NULL|ShellPkg/Library/UefiShellDriver1CommandsLib/UefiShellDriver1CommandsLib.inf
      NULL|ShellPkg/Library/UefiShellDebug1CommandsLib/UefiShellDebug1CommandsLib.inf
      NULL|ShellPkg/Library/UefiShellInstall1CommandsLib/UefiShellInstall1CommandsLib.inf
      NULL|ShellPkg/Library/UefiShellAcpiViewCommandLib/UefiShellAcpiViewCommandLib.inf
      NULL|ShellPkg/Library/UefiShellBcfgCommandLib/UefiShellBcfgCommandLib.inf
  }
