/** @file
  AidLux FV01 Platform Boot Options Library.
  Registers built-in UEFI Shell and Reboot-to-Fastboot as LOAD_OPTION_CATEGORY_APP
  so they appear in BootManagerMenuApp without hijacking unattended OS BootOrder!

  SPDX-License-Identifier: BSD-2-Clause-Patent
**/

#include <Uefi.h>
#include <Library/DebugLib.h>
#include <Library/MemoryAllocationLib.h>
#include <Library/PcdLib.h>
#include <Library/PlatformBootOptionsLib.h>
#include <Library/UefiBootManagerLib.h>

STATIC EFI_GUID mFv01UefiShellFileGuid = {
  0x7C04A583, 0x9E3E, 0x4F1C, { 0xAD, 0x65, 0xE0, 0x52, 0x68, 0xD0, 0xB4, 0xD1 }
};

extern EFI_GUID gFv01RebootToFastbootFileGuid;

VOID
GetPlatformBootOptions (
  OUT EFI_PLATFORM_BOOT_OPTION **BootOption,
  OUT UINT8                     *BootOptionCount
  )
{
  EFI_PLATFORM_BOOT_OPTION *LocalOptions = NULL;

  LocalOptions = AllocateZeroPool (2 * sizeof (EFI_PLATFORM_BOOT_OPTION));
  if (LocalOptions == NULL) {
    *BootOption      = NULL;
    *BootOptionCount = 0;
    return;
  }

  LocalOptions[0].AppName       = L"UEFI Shell (with acpiview)";
  LocalOptions[0].AppGuid       = &mFv01UefiShellFileGuid;
  LocalOptions[0].LoadAttribute = LOAD_OPTION_CATEGORY_APP | LOAD_OPTION_ACTIVE;

  LocalOptions[1].AppName       = L"Reboot to Fastboot";
  LocalOptions[1].AppGuid       = &gFv01RebootToFastbootFileGuid;
  LocalOptions[1].LoadAttribute = LOAD_OPTION_CATEGORY_APP | LOAD_OPTION_ACTIVE;

  *BootOption      = LocalOptions;
  *BootOptionCount = 2;
}
